(function () {
  "use strict";

  const {
    LineBuffer,
    parseJsonLine,
    validateMessage,
    PerchState,
    DEFAULT_BUSY_THRESHOLD,
  } = globalThis.PerchParser;

  const connectBtn = document.getElementById("connect");
  const disconnectBtn = document.getElementById("disconnect");
  const demoBtn = document.getElementById("demo");
  const loadBtn = document.getElementById("loadBtn");
  const fileInput = document.getElementById("fileInput");
  const pauseBtn = document.getElementById("pause");
  const exportBtn = document.getElementById("export");

  const serialBannerEl = document.getElementById("serialBanner");
  const statusEl = document.getElementById("status");
  const rowsEl = document.getElementById("rows");
  const barsEl = document.getElementById("bars");

  const chEl = document.getElementById("ch");
  const uptimeEl = document.getElementById("uptime");
  const rateEl = document.getElementById("rate");
  const beaconsEl = document.getElementById("beacons");
  const probesEl = document.getElementById("probes");
  const otherMgmtEl = document.getElementById("otherMgmt");
  const stationsEl = document.getElementById("stations");
  const txStateEl = document.getElementById("txState");

  const dwellCyclesEl = document.getElementById("dwellCycles");
  const dwellPeakEl = document.getElementById("dwellPeak");
  const dwellBusyEl = document.getElementById("dwellBusy");
  const dwellQuietestEl = document.getElementById("dwellQuietest");
  const busyThresholdEl = document.getElementById("busyThreshold");

  const ssidSearchEl = document.getElementById("ssidSearch");
  const chFilterEl = document.getElementById("chFilter");
  const hideHiddenEl = document.getElementById("hideHidden");
  const sortByEl = document.getElementById("sortBy");

  const txPanelEl = document.getElementById("txPanel");
  const txLastEl = document.getElementById("txLast");
  const txModeNoteEl = document.getElementById("txModeNote");
  const txTtlEl = document.getElementById("txTtl");
  const txArmBtn = document.getElementById("txArmBtn");
  const txDisarmBtn = document.getElementById("txDisarmBtn");
  const txKindEl = document.getElementById("txKind");
  const txChEl = document.getElementById("txCh");
  const txSsidEl = document.getElementById("txSsid");
  const txCountEl = document.getElementById("txCount");
  const txConfirmEl = document.getElementById("txConfirm");
  const txSendBtn = document.getElementById("txSendBtn");

  const state = new PerchState(DEFAULT_BUSY_THRESHOLD, 180.0);
  const rawLines = [];

  let activePort = null;
  let activeReader = null;
  let userDisconnecting = false;
  let isPaused = false;
  let replayToken = 0;
  let writeLock = Promise.resolve();

  function setStatus(text, isError = false) {
    const suffix = state.malformedCount > 0 ? ` (${state.malformedCount} malformed skipped)` : "";
    statusEl.textContent = text + suffix;
    statusEl.classList.toggle("is-error", Boolean(isError));
  }

  function checkSerialSupport() {
    if (!window.isSecureContext) {
      serialBannerEl.textContent =
        "Web Serial requires HTTPS or http://localhost (secure context). Demo Mode and Load .jsonl remain fully available.";
      serialBannerEl.hidden = false;
      connectBtn.disabled = true;
      return false;
    }
    if (!("serial" in navigator)) {
      serialBannerEl.textContent =
        "Web Serial requires Chrome or Edge. Demo Mode and Load .jsonl work in this browser.";
      serialBannerEl.hidden = false;
      connectBtn.disabled = true;
      return false;
    }
    serialBannerEl.hidden = true;
    return true;
  }

  function syncChannelOptions(channels) {
    const prev = chFilterEl.value;
    const count = Math.max(1, channels || 13);
    if (chFilterEl.options.length === count + 1) return;
    chFilterEl.replaceChildren();
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "All channels";
    chFilterEl.appendChild(allOpt);
    for (let ch = 1; ch <= count; ch += 1) {
      const opt = document.createElement("option");
      opt.value = String(ch);
      opt.textContent = `Ch ${ch}`;
      chFilterEl.appendChild(opt);
    }
    if (prev && Number(prev) <= count) {
      chFilterEl.value = prev;
    }
    txChEl.max = String(count);
  }

  function updateTxPanel() {
    const capable = Boolean(state.hello && state.hello.tx_capable === true);
    txPanelEl.hidden = !capable;

    if (!capable) {
      txStateEl.textContent = "Passive";
      return;
    }

    const armed = Boolean(state.txStatus && state.txStatus.armed);
    const frames = state.txStatus ? state.txStatus.frames : 0;
    txStateEl.textContent = armed ? `Armed (${frames})` : `Ready (${frames})`;

    if (state.lastTx) {
      const lt = state.lastTx;
      txLastEl.textContent = `${lt.kind} · ${lt.status} · ch ${lt.ch} · ${lt.tx_frames} frames${lt.msg ? ` · ${lt.msg}` : ""}`;
    } else {
      txLastEl.textContent = armed ? "Armed" : "Disarmed";
    }

    const liveTxAllowed = Boolean(activePort && activePort.writable && !userDisconnecting && capable);
    txArmBtn.disabled = !liveTxAllowed;
    txDisarmBtn.disabled = !liveTxAllowed;
    txSendBtn.disabled = !(liveTxAllowed && txConfirmEl.checked);
    txModeNoteEl.textContent = liveTxAllowed
      ? "Connected to tx_capable hardware. Arm before sending a bounded test burst."
      : "Demo/Replay mode (no live serial port): TX actions are disabled.";
  }

  function renderBars(summary) {
    const count = summary.channels || 13;
    const per = summary.per_channel || {};
    const busySet = new Set(summary.busy_channels || []);
    let maxVal = 1;
    for (let ch = 1; ch <= count; ch += 1) {
      const s = per[ch];
      if (s && s.last > maxVal) maxVal = s.last;
    }

    barsEl.style.gridTemplateColumns = `repeat(${count}, minmax(0, 1fr))`;
    barsEl.replaceChildren();

    for (let ch = 1; ch <= count; ch += 1) {
      const stat = per[ch] || { ch, last: 0, total: 0, samples: 0, avg: 0, peak: 0 };
      const col = document.createElement("div");
      col.title = `Ch ${ch} · last ${stat.last} · avg ${stat.avg.toFixed(1)} · peak ${stat.peak}`;
      if (ch === summary.active_ch) col.classList.add("is-active");
      if (busySet.has(ch)) col.classList.add("is-busy");
      if (ch === summary.peak_ch) col.classList.add("is-peak");

      const num = document.createElement("small");
      num.className = "bar-count";
      num.textContent = String(stat.last);

      const bar = document.createElement("i");
      const px = stat.last > 0 ? Math.max(4, Math.round((stat.last / maxVal) * 66)) : 2;
      bar.style.height = `${px}px`;

      const label = document.createElement("span");
      label.textContent = String(ch);

      col.appendChild(num);
      col.appendChild(bar);
      col.appendChild(label);
      barsEl.appendChild(col);
    }
  }

  function renderAll() {
    const census = state.lastCensus;
    const summary = state.dwellSummary();
    syncChannelOptions(summary.channels);

    chEl.textContent = census ? String(census.ch) : "–";
    uptimeEl.textContent = census ? `${census.uptime_s}s` : "–";
    rateEl.textContent = census ? String(census.mgmt_rate) : "–";
    beaconsEl.textContent = census ? String(census.beacons) : "–";
    probesEl.textContent = census ? String(census.probes) : "–";
    otherMgmtEl.textContent = census ? String(census.other_mgmt) : "–";
    stationsEl.textContent = census ? String(census.stations) : "–";

    dwellCyclesEl.textContent = String(summary.cycles);
    dwellPeakEl.textContent =
      summary.peak_ch !== null ? `Ch ${summary.peak_ch} (${summary.peak_count})` : "–";
    dwellBusyEl.textContent =
      summary.busy_channels.length > 0
        ? summary.busy_channels.map((c) => `Ch ${c}`).join(", ")
        : `None (thr ${summary.threshold.toFixed(1)})`;
    dwellQuietestEl.textContent =
      summary.quietest_ch !== null ? `Ch ${summary.quietest_ch}` : "–";

    renderBars(summary);
    updateTxPanel();

    const rows = state.sortedSsids({
      query: ssidSearchEl.value,
      channel: chFilterEl.value || null,
      hideHidden: hideHiddenEl.checked,
      sortBy: sortByEl.value,
      staleAfterS: 30,
    });

    rowsEl.replaceChildren();
    for (const row of rows) {
      const tr = document.createElement("tr");
      if (row.stale) tr.classList.add("is-stale");

      const tdSsid = document.createElement("td");
      tdSsid.textContent = row.ssid || "(hidden)";
      tr.appendChild(tdSsid);

      const tdCh = document.createElement("td");
      tdCh.textContent = row.ch !== null && row.ch !== undefined ? String(row.ch) : "–";
      tr.appendChild(tdCh);

      const tdRssi = document.createElement("td");
      if (row.rssi !== null && row.rssi !== undefined) {
        const wrap = document.createElement("span");
        wrap.className = "rssi-cell";
        const val = document.createElement("span");
        val.textContent = String(row.rssi);
        const meter = document.createElement("span");
        meter.className = "rssi-meter";
        const fill = document.createElement("i");
        const pct = Math.max(0, Math.min(100, Math.round(((row.rssi + 100) / 70) * 100)));
        fill.style.width = `${pct}%`;
        meter.appendChild(fill);
        wrap.appendChild(val);
        wrap.appendChild(meter);
        tdRssi.appendChild(wrap);
      } else {
        tdRssi.textContent = "–";
      }
      tr.appendChild(tdRssi);

      const tdFlags = document.createElement("td");
      const flags = [];
      if (row.hidden) flags.push("hidden");
      if (row.ht) flags.push("ht");
      if (row.stale) flags.push("stale");
      tdFlags.textContent = flags.join(", ");
      tr.appendChild(tdFlags);

      const tdAge = document.createElement("td");
      tdAge.textContent = row.age_s !== null && row.age_s !== undefined ? `${Math.round(row.age_s)}s` : "–";
      tr.appendChild(tdAge);

      const tdBss = document.createElement("td");
      tdBss.textContent = row.bss || "";
      tr.appendChild(tdBss);

      rowsEl.appendChild(tr);
    }
  }

  function handleParsedLine(rawLine, nowOverride = null) {
    const obj = parseJsonLine(rawLine);
    if (!obj) {
      if (rawLine.trim().startsWith("{")) {
        state.malformedCount += 1;
      }
      return null;
    }
    const [ok] = validateMessage(obj);
    if (!ok) {
      state.malformedCount += 1;
      return null;
    }

    rawLines.push(rawLine);
    exportBtn.disabled = rawLines.length === 0;

    state.ingest(obj, nowOverride);

    if (!isPaused) {
      renderAll();
    }

    if (obj.t === "hello") {
      setStatus(
        `Board up · ${obj.fw} · ${obj.channels} ch · dwell ${obj.dwell_ms} ms${obj.tx_capable ? " · tx_capable" : ""}`
      );
    } else if (obj.t === "fault") {
      setStatus(`Device fault [${obj.code || "fault"}]: ${obj.msg}`, true);
    } else if (obj.t === "tx") {
      setStatus(`TX ${obj.kind} (${obj.status}) on ch ${obj.ch}: ${obj.msg || ""}`);
    }
    return obj;
  }

  async function sendSerialCommand(cmdObj) {
    if (!activePort || !activePort.writable || userDisconnecting) {
      setStatus("Cannot send TX command: no live serial connection.", true);
      return;
    }
    const payload = new TextEncoder().encode(JSON.stringify(cmdObj) + "\n");
    writeLock = writeLock.then(async () => {
      const writer = activePort.writable.getWriter();
      try {
        await writer.write(payload);
      } finally {
        writer.releaseLock();
      }
    });
    try {
      await writeLock;
    } catch (err) {
      setStatus(`Serial write failed: ${err && err.message ? err.message : String(err)}`, true);
    }
  }

  async function readLoop(port) {
    const reader = port.readable.getReader();
    activeReader = reader;
    const buffer = new LineBuffer();
    setStatus("Listening on serial port.");
    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        if (value) {
          for (const line of buffer.feed(value)) {
            handleParsedLine(line);
          }
        }
      }
    } finally {
      try {
        reader.releaseLock();
      } catch (_) {}
      activeReader = null;
    }
  }

  async function disconnectActivePort() {
    if (!activePort) return;
    userDisconnecting = true;
    disconnectBtn.disabled = true;
    try {
      if (activeReader) {
        await activeReader.cancel();
      }
    } catch (_) {}
  }

  function resetSession(threshold) {
    state.busyThreshold = threshold;
    state.malformedCount = 0;
    state.reset();
    rawLines.length = 0;
    exportBtn.disabled = true;
    renderAll();
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function replayText(text, label, animate = true) {
    replayToken += 1;
    const myToken = replayToken;

    if (activePort) {
      await disconnectActivePort();
    }

    isPaused = false;
    pauseBtn.textContent = "Pause";
    pauseBtn.disabled = false;

    const thr = Math.max(1, Number(busyThresholdEl.value) || DEFAULT_BUSY_THRESHOLD);
    resetSession(thr);

    const lb = new LineBuffer();
    const lines = lb.feed(text.endsWith("\n") ? text : `${text}\n`);
    let simNow = Date.now() / 1000;

    setStatus(`Replaying ${label}...`);
    for (const line of lines) {
      if (myToken !== replayToken) return;
      while (isPaused && myToken === replayToken) {
        await sleep(100);
      }
      if (myToken !== replayToken) return;

      const obj = handleParsedLine(line, simNow);
      simNow += 2.0;
      if (animate && obj && (obj.t === "census" || obj.t === "tx")) {
        await sleep(obj.t === "tx" ? 200 : 420);
      }
    }
    if (myToken === replayToken) {
      setStatus(`Replay complete (${label} · ${state.cycles} census frames).`);
      renderAll();
    }
  }

  connectBtn.addEventListener("click", async () => {
    if (!checkSerialSupport()) return;
    replayToken += 1;
    let port;
    try {
      port = await navigator.serial.requestPort();
      await port.open({ baudRate: 115200 });
    } catch (err) {
      setStatus(err && err.message ? err.message : "Connect cancelled.", true);
      return;
    }

    activePort = port;
    userDisconnecting = false;
    isPaused = false;
    pauseBtn.textContent = "Pause";
    pauseBtn.disabled = false;
    connectBtn.disabled = true;
    disconnectBtn.disabled = false;
    resetSession(Math.max(1, Number(busyThresholdEl.value) || DEFAULT_BUSY_THRESHOLD));

    let hadError = false;
    try {
      await readLoop(port);
    } catch (err) {
      hadError = true;
      if (!userDisconnecting) {
        setStatus(`Serial error: ${err && err.message ? err.message : String(err)}`, true);
      }
    } finally {
      try {
        await writeLock;
      } catch (_) {}
      try {
        await port.close();
      } catch (_) {}
      activePort = null;
      activeReader = null;
      const cleanDisconnect = userDisconnecting || !hadError;
      userDisconnecting = false;
      connectBtn.disabled = false;
      disconnectBtn.disabled = true;
      updateTxPanel();
      if (cleanDisconnect) {
        setStatus("Disconnected.");
      }
    }
  });

  disconnectBtn.addEventListener("click", () => {
    disconnectActivePort();
  });

  demoBtn.addEventListener("click", async () => {
    try {
      const resp = await fetch("./demo.jsonl", { cache: "no-store" });
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      const text = await resp.text();
      await replayText(text, "demo.jsonl", true);
    } catch (err) {
      setStatus(`Failed to load demo.jsonl: ${err && err.message ? err.message : String(err)}`, true);
    }
  });

  loadBtn.addEventListener("click", () => {
    fileInput.value = "";
    fileInput.click();
  });

  fileInput.addEventListener("change", async () => {
    const file = fileInput.files && fileInput.files[0];
    if (!file) return;
    try {
      const text = await file.text();
      await replayText(text, file.name, false);
    } catch (err) {
      setStatus(`Failed to read ${file.name}: ${err && err.message ? err.message : String(err)}`, true);
    }
  });

  pauseBtn.addEventListener("click", () => {
    isPaused = !isPaused;
    pauseBtn.textContent = isPaused ? "Resume" : "Pause";
    if (!isPaused) {
      renderAll();
    }
  });

  exportBtn.addEventListener("click", () => {
    if (!rawLines.length) return;
    const blob = new Blob([rawLines.join("\n") + "\n"], { type: "application/x-ndjson;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    a.href = url;
    a.download = `perch-census-${stamp}.jsonl`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  });

  busyThresholdEl.addEventListener("input", () => {
    const val = Math.max(1, Math.trunc(Number(busyThresholdEl.value) || DEFAULT_BUSY_THRESHOLD));
    state.busyThreshold = val;
    renderAll();
  });

  for (const el of [ssidSearchEl, chFilterEl, hideHiddenEl, sortByEl]) {
    el.addEventListener("input", renderAll);
    el.addEventListener("change", renderAll);
  }

  txConfirmEl.addEventListener("change", updateTxPanel);

  txArmBtn.addEventListener("click", () => {
    const ttl = Math.max(1, Math.min(120, Math.trunc(Number(txTtlEl.value) || 30)));
    sendSerialCommand({ cmd: "tx_arm", ttl_s: ttl });
  });

  txDisarmBtn.addEventListener("click", () => {
    sendSerialCommand({ cmd: "tx_disarm" });
  });

  txSendBtn.addEventListener("click", () => {
    if (!txConfirmEl.checked) return;
    const ch = Math.max(1, Math.min(state.channels || 13, Math.trunc(Number(txChEl.value) || 6)));
    const count = Math.max(1, Math.min(20, Math.trunc(Number(txCountEl.value) || 3)));
    const ssid = (txSsidEl.value || "PERCH-TEST").slice(0, 32);
    const kind = txKindEl.value === "beacon_test" ? "beacon_test" : "probe_req";
    sendSerialCommand({ cmd: "tx_send", kind, ch, ssid, count });
  });

  checkSerialSupport();
  renderAll();
})();
