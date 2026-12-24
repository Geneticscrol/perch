(function (root) {
  "use strict";

  const SCHEMA_VERSION = 1;
  const DEFAULT_BUSY_THRESHOLD = 10;
  const DEFAULT_SSID_TTL_S = 180.0;

  const VALID_MSG_TYPES = new Set(["hello", "census", "tx", "fault"]);
  const VALID_TX_STATUSES = new Set(["ok", "armed", "disarmed", "blocked", "error"]);
  const ESP_IDF_LOG_RE = /^[IWEVD]\s*\(\d+\)\s+/;

  function isInt(value) {
    return typeof value === "number" && Number.isInteger(value);
  }

  function isNum(value) {
    return typeof value === "number" && Number.isFinite(value);
  }

  function isPlainObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
  }

  class LineBuffer {
    constructor(maxLen = 8192) {
      if (!isInt(maxLen) || maxLen < 1) {
        throw new RangeError("maxLen must be an integer >= 1");
      }
      this.maxLen = maxLen;
      this.max_len = maxLen;
      this._buf = "";
      this._discardUntilNl = false;
      this._decoder = typeof TextDecoder !== "undefined" ? new TextDecoder("utf-8") : null;
      this.droppedOversized = 0;
    }

    get dropped_oversized() {
      return this.droppedOversized;
    }

    reset() {
      this._buf = "";
      this._discardUntilNl = false;
      if (typeof TextDecoder !== "undefined") {
        this._decoder = new TextDecoder("utf-8");
      }
    }

    feed(chunk) {
      let text;
      if (typeof chunk === "string") {
        text = chunk;
      } else if (
        chunk instanceof ArrayBuffer ||
        (typeof ArrayBuffer !== "undefined" && ArrayBuffer.isView(chunk))
      ) {
        if (!this._decoder) {
          throw new Error("TextDecoder is not available in this environment");
        }
        text = this._decoder.decode(chunk, { stream: true });
      } else {
        throw new TypeError("Expected string, ArrayBuffer, or ArrayBufferView");
      }

      if (!text) return [];
      if (this._discardUntilNl && text.indexOf("\n") < 0) {
        return [];
      }

      this._buf += text;
      const lines = [];

      let nl = this._buf.indexOf("\n");
      while (nl >= 0) {
        const head = this._buf.slice(0, nl);
        this._buf = this._buf.slice(nl + 1);
        if (this._discardUntilNl) {
          this._discardUntilNl = false;
          nl = this._buf.indexOf("\n");
          continue;
        }
        const line = head.replace(/\r+$/, "");
        if (line.length > this.maxLen) {
          this.droppedOversized += 1;
        } else if (line.length > 0) {
          lines.push(line);
        }
        nl = this._buf.indexOf("\n");
      }

      if (this._discardUntilNl) {
        this._buf = "";
      } else if (this._buf.length > this.maxLen) {
        this.droppedOversized += 1;
        this._buf = "";
        this._discardUntilNl = true;
      }

      return lines;
    }
  }

  function parseJsonLine(line) {
    if (typeof line !== "string") return null;
    let s = line.trim();
    if (!s) return null;
    if (ESP_IDF_LOG_RE.test(s)) return null;
    if (!s.startsWith("{")) {
      const idx = s.indexOf("{");
      if (idx < 0) return null;
      s = s.slice(idx);
    }
    try {
      const obj = JSON.parse(s);
      return isPlainObject(obj) ? obj : null;
    } catch (_) {
      return null;
    }
  }

  function validateMessage(obj, requireSchema = true) {
    if (!isPlainObject(obj)) {
      return [false, "message must be a JSON object"];
    }

    const hasSchema = Object.prototype.hasOwnProperty.call(obj, "schema");
    const schema = hasSchema ? obj.schema : undefined;
    if (requireSchema) {
      if (!hasSchema || schema === undefined || schema === null) {
        return [false, "missing required schema version (expected 1)"];
      }
      if (!isInt(schema) || schema !== SCHEMA_VERSION) {
        return [false, `unsupported schema version: ${String(schema)}`];
      }
    } else if (hasSchema && schema !== undefined && schema !== null) {
      if (!isInt(schema) || schema !== SCHEMA_VERSION) {
        return [false, `unsupported schema version: ${String(schema)}`];
      }
    }

    const t = obj.t;
    if (typeof t !== "string" || !VALID_MSG_TYPES.has(t)) {
      return [false, `unknown message type: ${String(t)}`];
    }

    if (t === "hello") {
      if (typeof obj.fw !== "string" || !obj.fw.trim()) {
        return [false, "hello.fw must be a non-empty string"];
      }
      if (typeof obj.board !== "string" || !obj.board.trim()) {
        return [false, "hello.board must be a non-empty string"];
      }
      if (typeof obj.salted !== "boolean") {
        return [false, "hello.salted must be a boolean"];
      }
      if (!isInt(obj.channels) || obj.channels < 1) {
        return [false, "hello.channels must be an integer >= 1"];
      }
      if (!isNum(obj.dwell_ms) || obj.dwell_ms <= 0) {
        return [false, "hello.dwell_ms must be a positive number"];
      }
      if (obj.lock_ch !== undefined && obj.lock_ch !== null) {
        if (!isInt(obj.lock_ch) || obj.lock_ch < 0) {
          return [false, "hello.lock_ch must be an integer >= 0"];
        }
      }
      for (const bkey of ["fpga_strobe", "log_to_fs", "tx_capable"]) {
        if (obj[bkey] !== undefined && obj[bkey] !== null && typeof obj[bkey] !== "boolean") {
          return [false, `hello.${bkey} must be a boolean`];
        }
      }
      return [true, ""];
    }

    if (t === "census") {
      if (!isNum(obj.uptime_s) || obj.uptime_s < 0) {
        return [false, "census.uptime_s must be a non-negative number"];
      }
      if (!isInt(obj.ch) || obj.ch < 1) {
        return [false, "census.ch must be an integer >= 1"];
      }
      if (!isNum(obj.dwell_ms) || obj.dwell_ms <= 0) {
        return [false, "census.dwell_ms must be a positive number"];
      }
      if (!isNum(obj.mgmt_rate) || obj.mgmt_rate < 0) {
        return [false, "census.mgmt_rate must be a non-negative number"];
      }
      for (const ikey of ["beacons", "probes", "other_mgmt", "stations"]) {
        if (!isInt(obj[ikey]) || obj[ikey] < 0) {
          return [false, `census.${ikey} must be an integer >= 0`];
        }
      }

      if (!Array.isArray(obj.ch_counts) || obj.ch_counts.length < 1) {
        return [false, "census.ch_counts must be a non-empty list"];
      }
      for (let i = 0; i < obj.ch_counts.length; i += 1) {
        if (!isInt(obj.ch_counts[i]) || obj.ch_counts[i] < 0) {
          return [false, `census.ch_counts[${i}] must be an integer >= 0`];
        }
      }

      if (!Array.isArray(obj.ssids)) {
        return [false, "census.ssids must be a list"];
      }
      for (let i = 0; i < obj.ssids.length; i += 1) {
        const row = obj.ssids[i];
        if (!isPlainObject(row)) {
          return [false, `census.ssids[${i}] must be an object`];
        }
        if (typeof row.ssid !== "string") {
          return [false, `census.ssids[${i}].ssid must be a string`];
        }
        if (row.ch !== undefined && row.ch !== null && (!isInt(row.ch) || row.ch < 0)) {
          return [false, `census.ssids[${i}].ch must be an integer >= 0 or null`];
        }
        if (row.rssi !== undefined && row.rssi !== null && !isNum(row.rssi)) {
          return [false, `census.ssids[${i}].rssi must be a finite number or null`];
        }
        if (typeof row.hidden !== "boolean") {
          return [false, `census.ssids[${i}].hidden must be a boolean`];
        }
        if (typeof row.ht !== "boolean") {
          return [false, `census.ssids[${i}].ht must be a boolean`];
        }
        if (row.bss !== undefined && row.bss !== null && typeof row.bss !== "string") {
          return [false, `census.ssids[${i}].bss must be a string`];
        }
      }

      if (obj.tx !== undefined && obj.tx !== null) {
        if (!isPlainObject(obj.tx)) {
          return [false, "census.tx must be an object"];
        }
        if (obj.tx.enabled !== undefined && obj.tx.enabled !== null && typeof obj.tx.enabled !== "boolean") {
          return [false, "census.tx.enabled must be a boolean"];
        }
        if (obj.tx.armed !== undefined && obj.tx.armed !== null && typeof obj.tx.armed !== "boolean") {
          return [false, "census.tx.armed must be a boolean"];
        }
        if (obj.tx.frames !== undefined && obj.tx.frames !== null && (!isInt(obj.tx.frames) || obj.tx.frames < 0)) {
          return [false, "census.tx.frames must be an integer >= 0"];
        }
      }
      return [true, ""];
    }

    if (t === "tx") {
      if (!isNum(obj.uptime_s) || obj.uptime_s < 0) {
        return [false, "tx.uptime_s must be a non-negative number"];
      }
      if (!isInt(obj.ch) || obj.ch < 0) {
        return [false, "tx.ch must be an integer >= 0"];
      }
      if (typeof obj.kind !== "string" || !obj.kind.trim()) {
        return [false, "tx.kind must be a non-empty string"];
      }
      if (typeof obj.status !== "string" || !VALID_TX_STATUSES.has(obj.status)) {
        return [false, "tx.status invalid"];
      }
      if (!isInt(obj.tx_frames) || obj.tx_frames < 0) {
        return [false, "tx.tx_frames must be an integer >= 0"];
      }
      if (obj.msg !== undefined && obj.msg !== null && typeof obj.msg !== "string") {
        return [false, "tx.msg must be a string"];
      }
      return [true, ""];
    }

    // t === "fault"
    if (typeof obj.msg !== "string" || !obj.msg.trim()) {
      return [false, "fault.msg must be a non-empty string"];
    }
    if (obj.uptime_s !== undefined && obj.uptime_s !== null && (!isNum(obj.uptime_s) || obj.uptime_s < 0)) {
      return [false, "fault.uptime_s must be a non-negative number"];
    }
    if (obj.code !== undefined && obj.code !== null && typeof obj.code !== "string") {
      return [false, "fault.code must be a string"];
    }
    return [true, ""];
  }

  function emptyChannelStat(ch) {
    return {
      ch,
      last: 0,
      total: 0,
      samples: 0,
      avg: 0,
      peak: 0,
    };
  }

  class PerchState {
    constructor(busyThresholdOrOpts = DEFAULT_BUSY_THRESHOLD, ssidTtlS = DEFAULT_SSID_TTL_S, maxEvents = 50) {
      let busy = DEFAULT_BUSY_THRESHOLD;
      let ttl = DEFAULT_SSID_TTL_S;
      let maxEv = maxEvents;
      if (isPlainObject(busyThresholdOrOpts)) {
        const opts = busyThresholdOrOpts;
        if (opts.busyThreshold !== undefined) busy = opts.busyThreshold;
        else if (opts.busy_threshold !== undefined) busy = opts.busy_threshold;
        if (opts.ssidTtlS !== undefined) ttl = opts.ssidTtlS;
        else if (opts.ssid_ttl_s !== undefined) ttl = opts.ssid_ttl_s;
        if (opts.maxEvents !== undefined) maxEv = opts.maxEvents;
        else if (opts.max_events !== undefined) maxEv = opts.max_events;
      } else {
        busy = busyThresholdOrOpts;
        ttl = ssidTtlS;
      }
      this.busyThreshold = Math.max(0, Math.trunc(Number(busy) || 0));
      this.ssidTtlS = Math.max(0, Number(ttl));
      this.maxEvents = Math.max(1, Math.trunc(Number(maxEv) || 50));
      this.malformedCount = 0;
      this.lastError = "";
      this.reset();
    }

    get malformed_count() {
      return this.malformedCount;
    }

    get last_error() {
      return this.lastError;
    }

    get busy_threshold() {
      return this.busyThreshold;
    }

    set busy_threshold(val) {
      this.busyThreshold = Math.max(0, Math.trunc(Number(val) || 0));
    }

    get ssid_ttl_s() {
      return this.ssidTtlS;
    }

    reset(channels = 13) {
      this.channels = Math.max(1, Math.trunc(Number(channels) || 13));
      this.hello = null;
      this.lastCensus = null;
      this.lastTx = null;
      this.lastFault = null;
      this.cycles = 0;
      this.lastUpdate = null;
      this.txCapable = false;
      this.txStatus = { enabled: false, armed: false, frames: 0 };
      this.txEvents = [];
      this.faults = [];
      this.events = [];
      this.ssids = new Map();
      this.channelStats = {};
      for (let ch = 1; ch <= this.channels; ch += 1) {
        this.channelStats[ch] = emptyChannelStat(ch);
      }
    }

    _ensureChannels(count) {
      if (count > this.channels) {
        for (let ch = this.channels + 1; ch <= count; ch += 1) {
          this.channelStats[ch] = emptyChannelStat(ch);
        }
        this.channels = count;
      }
    }

    _pushEvent(bucket, item) {
      bucket.push(item);
      if (bucket.length > this.maxEvents) {
        bucket.splice(0, bucket.length - this.maxEvents);
      }
    }

    _resolveNow(now) {
      if (now !== undefined && now !== null) return Number(now);
      if (this.lastUpdate !== null) return this.lastUpdate;
      return Date.now() / 1000;
    }

    pruneSsids(now = null) {
      const ts = this._resolveNow(now);
      let removed = 0;
      for (const [key, row] of this.ssids.entries()) {
        if (ts - row.last_seen > this.ssidTtlS) {
          this.ssids.delete(key);
          removed += 1;
        }
      }
      return removed;
    }

    prune_ssids(now = null) {
      return this.pruneSsids(now);
    }

    ingest(obj, now = null) {
      const [ok, reason] = validateMessage(obj);
      if (!ok) {
        this.malformedCount += 1;
        this.lastError = reason;
        return false;
      }

      const ts = now !== undefined && now !== null ? Number(now) : Date.now() / 1000;
      this.lastUpdate = ts;
      this.lastError = "";
      const t = obj.t;

      if (t === "hello") {
        this.reset(obj.channels);
        this.lastUpdate = ts;
        this.hello = { ...obj };
        this.txCapable = Boolean(obj.tx_capable);
        this.txStatus = {
          enabled: this.txCapable,
          armed: false,
          frames: 0,
        };
        this._pushEvent(this.events, { ...obj });
        return true;
      }

      if (t === "census") {
        this.lastCensus = { ...obj };
        this.cycles += 1;
        this._ensureChannels(obj.ch_counts.length);
        for (let i = 0; i < obj.ch_counts.length; i += 1) {
          const ch = i + 1;
          const cnt = obj.ch_counts[i];
          const stat = this.channelStats[ch];
          stat.last = cnt;
          stat.total += cnt;
          stat.samples += 1;
          stat.avg = stat.total / stat.samples;
          if (cnt > stat.peak) stat.peak = cnt;
        }

        if (isPlainObject(obj.tx)) {
          this.txStatus = {
            enabled: obj.tx.enabled !== undefined ? Boolean(obj.tx.enabled) : this.txCapable,
            armed: Boolean(obj.tx.armed),
            frames: obj.tx.frames !== undefined ? obj.tx.frames : this.txStatus.frames,
          };
        }

        for (const row of obj.ssids) {
          const bss = row.bss || "";
          const ssid = row.ssid || "";
          const ch = row.ch ?? null;
          const key = bss ? bss : (ssid ? `ssid:${ssid}` : `hidden:${ch}`);
          this.ssids.set(key, {
            ssid,
            ch,
            rssi: row.rssi ?? null,
            hidden: Boolean(row.hidden),
            ht: Boolean(row.ht),
            bss,
            last_seen: ts,
          });
        }

        this.pruneSsids(ts);
        return true;
      }

      if (t === "tx") {
        const event = { ...obj };
        this.lastTx = event;
        this._pushEvent(this.txEvents, event);
        this._pushEvent(this.events, event);
        let armed = Boolean(this.txStatus.armed);
        if (event.status === "armed") armed = true;
        else if (event.status === "disarmed") armed = false;
        this.txStatus = {
          enabled: true,
          armed,
          frames: event.tx_frames,
        };
        return true;
      }

      // t === "fault"
      const event = { ...obj };
      this.lastFault = event;
      this._pushEvent(this.faults, event);
      this._pushEvent(this.events, event);
      return true;
    }

    _computeBusyMetrics() {
      let sum = 0;
      let count = 0;
      for (let ch = 1; ch <= this.channels; ch += 1) {
        const stat = this.channelStats[ch];
        if (stat && stat.last > 0) {
          sum += stat.last;
          count += 1;
        }
      }
      const meanNonZero = count > 0 ? sum / count : 0;
      const threshold = Math.max(this.busyThreshold, 2 * meanNonZero);
      const busy = [];
      for (let ch = 1; ch <= this.channels; ch += 1) {
        const stat = this.channelStats[ch];
        if (stat && stat.last > 0 && stat.last >= threshold) {
          busy.push(ch);
        }
      }
      return { meanNonZero, threshold, busy };
    }

    busyChannels() {
      return this._computeBusyMetrics().busy;
    }

    busy_channels() {
      return this.busyChannels();
    }

    dwellSummary() {
      const { meanNonZero, threshold, busy } = this._computeBusyMetrics();
      const busySet = new Set(busy);

      let peakCh = null;
      let peakCount = 0;
      let quietestCh = null;
      let quietestAvg = Infinity;
      let totalFrames = 0;
      const perChannel = {};

      for (let ch = 1; ch <= this.channels; ch += 1) {
        const stat = this.channelStats[ch];
        totalFrames += stat.total;
        if (stat.last > 0 && (peakCh === null || stat.last > peakCount)) {
          peakCh = ch;
          peakCount = stat.last;
        }
        if (stat.samples > 0 && (quietestCh === null || stat.avg < quietestAvg)) {
          quietestCh = ch;
          quietestAvg = stat.avg;
        }
        perChannel[ch] = {
          ch: stat.ch,
          last: stat.last,
          total: stat.total,
          samples: stat.samples,
          avg: stat.avg,
          peak: stat.peak,
          busy: busySet.has(ch),
        };
      }

      return {
        cycles: this.cycles,
        channels: this.channels,
        active_ch: this.lastCensus ? this.lastCensus.ch : null,
        mean_non_zero: meanNonZero,
        threshold,
        busy_channels: busy,
        peak_ch: peakCh,
        peak_count: peakCount,
        quietest_ch: quietestCh,
        total_frames: totalFrames,
        per_channel: perChannel,
      };
    }

    dwell_summary() {
      return this.dwellSummary();
    }

    sortedSsids(opts = {}) {
      const {
        query = "",
        search = "",
        channel = null,
        hideHidden = false,
        hide_hidden = false,
        sortBy = "rssi",
        sort_by = null,
        now = null,
        staleAfterS = null,
        stale_after_s = null,
      } = opts || {};

      const ts = this._resolveNow(now);
      const q = String(query || search || "").trim().toLowerCase();
      const chFilter = channel !== null && channel !== "" && Number(channel) > 0 ? Number(channel) : null;
      const hide = Boolean(hideHidden || hide_hidden);
      const sort = sort_by || sortBy || "rssi";
      const staleLim = stale_after_s !== null ? stale_after_s : staleAfterS;

      const rows = [];
      for (const entry of this.ssids.values()) {
        if (hide && (entry.hidden || !entry.ssid)) continue;
        if (chFilter !== null && entry.ch !== chFilter) continue;
        if (q) {
          const haySsid = (entry.ssid || "").toLowerCase();
          const hayBss = (entry.bss || "").toLowerCase();
          if (!haySsid.includes(q) && !hayBss.includes(q)) continue;
        }
        const ageS = Math.max(0, ts - entry.last_seen);
        const stale = Boolean(staleLim !== null && staleLim !== undefined && ageS >= staleLim);
        rows.push({
          ...entry,
          age_s: ageS,
          stale,
        });
      }

      const cmpNullableNumAsc = (a, b) => {
        if (a == null && b == null) return 0;
        if (a == null) return 1;
        if (b == null) return -1;
        return a - b;
      };

      const cmpNullableNumDesc = (a, b) => {
        if (a == null && b == null) return 0;
        if (a == null) return 1;
        if (b == null) return -1;
        return b - a;
      };

      const cmpStr = (a, b) => {
        const sa = (a || "").toLowerCase();
        const sb = (b || "").toLowerCase();
        if (sa < sb) return -1;
        if (sa > sb) return 1;
        return 0;
      };

      rows.sort((a, b) => {
        if (sort === "ch") {
          return (
            cmpNullableNumAsc(a.ch, b.ch) ||
            cmpNullableNumDesc(a.rssi, b.rssi) ||
            cmpStr(a.ssid, b.ssid)
          );
        }
        if (sort === "ssid") {
          return cmpStr(a.ssid, b.ssid) || cmpNullableNumAsc(a.ch, b.ch);
        }
        if (sort === "recent") {
          return b.last_seen - a.last_seen || cmpNullableNumDesc(a.rssi, b.rssi);
        }
        // Default "rssi": rssi=0 sorts above negative values; null sorts last
        return (
          cmpNullableNumDesc(a.rssi, b.rssi) ||
          cmpNullableNumAsc(a.ch, b.ch) ||
          cmpStr(a.ssid, b.ssid)
        );
      });

      return rows;
    }

    sorted_ssids(opts = {}) {
      return this.sortedSsids(opts);
    }
  }

  const api = {
    SCHEMA_VERSION,
    DEFAULT_BUSY_THRESHOLD,
    DEFAULT_SSID_TTL_S,
    VALID_MSG_TYPES,
    VALID_TX_STATUSES,
    LineBuffer,
    parseJsonLine,
    validateMessage,
    PerchState,
  };

  if (typeof globalThis !== "undefined") {
    globalThis.PerchParser = api;
  } else if (root && typeof root === "object") {
    root.PerchParser = api;
  }

  if (typeof exports === "object" && exports !== null) {
    exports.SCHEMA_VERSION = SCHEMA_VERSION;
    exports.DEFAULT_BUSY_THRESHOLD = DEFAULT_BUSY_THRESHOLD;
    exports.DEFAULT_SSID_TTL_S = DEFAULT_SSID_TTL_S;
    exports.VALID_MSG_TYPES = VALID_MSG_TYPES;
    exports.VALID_TX_STATUSES = VALID_TX_STATUSES;
    exports.LineBuffer = LineBuffer;
    exports.parseJsonLine = parseJsonLine;
    exports.validateMessage = validateMessage;
    exports.PerchState = PerchState;
    exports.default = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
