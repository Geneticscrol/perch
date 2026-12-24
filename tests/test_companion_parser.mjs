import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "..");

const require = createRequire(import.meta.url);
const parser = require(path.join(REPO_ROOT, "companion", "parser.js"));

const {
  SCHEMA_VERSION,
  DEFAULT_BUSY_THRESHOLD,
  LineBuffer,
  parseJsonLine,
  validateMessage,
  PerchState,
} = parser;

function makeHello(overrides = {}) {
  return {
    t: "hello",
    schema: 1,
    fw: "perch-0.3",
    board: "shrike-fi",
    salted: true,
    channels: 13,
    dwell_ms: 300,
    lock_ch: 0,
    fpga_strobe: true,
    log_to_fs: false,
    tx_capable: false,
    ...overrides,
  };
}

function makeCensus(overrides = {}) {
  return {
    t: "census",
    schema: 1,
    uptime_s: 10,
    ch: 6,
    dwell_ms: 300,
    mgmt_rate: 12.5,
    beacons: 8,
    probes: 3,
    other_mgmt: 1,
    stations: 5,
    ch_counts: [0, 0, 0, 0, 0, 12, 0, 0, 0, 0, 0, 0, 0],
    ssids: [
      {
        ssid: "Lab-AP",
        ch: 6,
        rssi: -48,
        hidden: false,
        ht: true,
        bss: "a1b2c3d4",
      },
    ],
    ...overrides,
  };
}

function makeTx(overrides = {}) {
  return {
    t: "tx",
    schema: 1,
    uptime_s: 15,
    ch: 6,
    kind: "probe_req",
    status: "ok",
    tx_frames: 1,
    msg: "burst 1/3",
    ...overrides,
  };
}

function makeFault(overrides = {}) {
  return {
    t: "fault",
    schema: 1,
    uptime_s: 1,
    code: "ch_set",
    msg: "esp_wifi_set_channel failed",
    ...overrides,
  };
}

test("Contract constants exported cleanly", () => {
  assert.equal(SCHEMA_VERSION, 1);
  assert.equal(DEFAULT_BUSY_THRESHOLD, 10);
  assert.equal(typeof LineBuffer, "function");
  assert.equal(typeof parseJsonLine, "function");
  assert.equal(typeof validateMessage, "function");
  assert.equal(typeof PerchState, "function");
});

test("companion/demo.jsonl and examples/demo_census.jsonl parity and schema:1 validation", () => {
  const examplesPath = path.join(REPO_ROOT, "examples", "demo_census.jsonl");
  const companionPath = path.join(REPO_ROOT, "companion", "demo.jsonl");
  const examplesBuf = fs.readFileSync(examplesPath);
  const companionBuf = fs.readFileSync(companionPath);

  assert.ok(examplesBuf.length > 0);
  assert.equal(Buffer.compare(examplesBuf, companionBuf), 0, "demo.jsonl must match examples/demo_census.jsonl");

  const lb = new LineBuffer();
  const lines = lb.feed(Uint8Array.from([...companionBuf, 0x0a]));
  assert.ok(lines.length >= 2);

  const state = new PerchState();
  let censusCount = 0;
  lines.forEach((line, idx) => {
    const obj = parseJsonLine(line);
    assert.ok(obj !== null, `Line ${idx + 1} failed to parse`);
    const [ok, reason] = validateMessage(obj);
    assert.equal(ok, true, `Line ${idx + 1} invalid: ${reason}`);
    assert.equal(obj.schema, 1);
    assert.equal(state.ingest(obj, idx), true);
    if (obj.t === "census") {
      censusCount += 1;
      assert.equal(obj.ch_counts.length, 13);
    }
  });

  assert.ok(censusCount >= 1);
  const summary = state.dwellSummary();
  assert.equal(summary.cycles, censusCount);
  assert.ok(summary.peak_ch !== null);
  assert.ok(state.sortedSsids({ now: lines.length }).length > 0);
});

test("LineBuffer handles cross-read chunks, UTF-8 bytes, CRLF/LF, and >8192 oversized drops", () => {
  const buf = new LineBuffer();
  const payload = Buffer.from(
    '{"t":"fault","schema":1,"uptime_s":1,"code":"utf8","msg":"Café — Lab"}\n',
    "utf8"
  );
  const emitted = [];
  for (let i = 0; i < payload.length; i += 1) {
    emitted.push(...buf.feed(payload.subarray(i, i + 1)));
  }
  assert.equal(emitted.length, 1);
  assert.equal(parseJsonLine(emitted[0]).msg, "Café — Lab");

  const bufCrLf = new LineBuffer();
  const crlfOut = bufCrLf.feed(
    '{"t":"fault","schema":1,"msg":"a"}\r\n\r\n\n{"t":"fault","schema":1,"msg":"b"}\n'
  );
  assert.deepEqual(crlfOut, [
    '{"t":"fault","schema":1,"msg":"a"}',
    '{"t":"fault","schema":1,"msg":"b"}',
  ]);

  const bufHuge = new LineBuffer(8192);
  const huge = `${"x".repeat(9000)}\n`;
  const valid = '{"t":"fault","schema":1,"msg":"recovered"}\n';
  assert.deepEqual(bufHuge.feed(huge.slice(0, 4000)), []);
  assert.deepEqual(bufHuge.feed(huge.slice(4000, 8500)), []);
  assert.deepEqual(bufHuge.feed(huge.slice(8500) + valid), [valid.trim()]);
  assert.ok(bufHuge.droppedOversized >= 1);
});

test("parseJsonLine handles ESP-IDF prefixes, leading garbage, malformed JSON, and escaped SSIDs", () => {
  for (const line of [
    "",
    "   ",
    "I (1234) perch: radio up",
    "W (42) wifi: timeout",
    "E (99) perch: error",
    "booting...",
    '{"t":"census",',
    "[1,2,3]",
    '"str"',
    "null",
    "123",
  ]) {
    assert.equal(parseJsonLine(line), null);
  }

  assert.deepEqual(parseJsonLine('noise: {"t":"hello","schema":1}'), {
    t: "hello",
    schema: 1,
  });

  const escaped = '{"t":"census","schema":1,"ssids":[{"ssid":"Cafe \\"Free\\" \\\\ Lab"}]}';
  const obj = parseJsonLine(escaped);
  assert.equal(obj.ssids[0].ssid, 'Cafe "Free" \\ Lab');
});

test("validateMessage enforces schema:1 hello, census, tx, fault, and forward-compat extra fields", () => {
  assert.deepEqual(validateMessage(makeHello()), [true, ""]);
  assert.deepEqual(validateMessage(makeCensus()), [true, ""]);
  assert.deepEqual(
    validateMessage(makeCensus({ tx: { enabled: true, armed: false, frames: 2 } })),
    [true, ""]
  );
  for (const status of ["ok", "armed", "disarmed", "blocked", "error"]) {
    const [ok, reason] = validateMessage(makeTx({ status }));
    assert.equal(ok, true, `status=${status} failed: ${reason}`);
  }
  assert.deepEqual(validateMessage(makeFault()), [true, ""]);

  for (const badSchema of [0, 2, "1", true, null]) {
    assert.equal(validateMessage(makeHello({ schema: badSchema }))[0], false);
  }
  const missingSchema = makeHello();
  delete missingSchema.schema;
  assert.equal(
    validateMessage(missingSchema)[0],
    false,
    "Message missing schema:1 must be rejected under schema:1 contract"
  );

  for (const badType of ["hop", "evil", "", null, 42]) {
    assert.equal(validateMessage({ t: badType, schema: 1 })[0], false);
  }
  assert.equal(validateMessage([])[0], false);
  assert.equal(validateMessage(makeTx({ status: "pending" }))[0], false);
  assert.equal(validateMessage(makeCensus({ ch_counts: [] }))[0], false);
  assert.equal(validateMessage(makeFault({ msg: "" }))[0], false);

  // Forward-compat extra fields allowed
  assert.equal(validateMessage(makeHello({ extra_flag: true }))[0], true);
  assert.equal(validateMessage(makeCensus({ extra_num: 123 }))[0], true);
  assert.equal(validateMessage(makeTx({ seq: 9 }))[0], true);
  assert.equal(validateMessage(makeFault({ extra: "info" }))[0], true);
});

test("PerchState handles hello reset, null-safe rssi=0/null/-127 sort, TTL, dwell, busy rule, and TX", () => {
  const st = new PerchState(DEFAULT_BUSY_THRESHOLD, 180.0);
  assert.equal(st.ingest(makeHello({ tx_capable: false }), 0), true);
  assert.equal(
    st.ingest(
      makeCensus({
        ssids: [
          { ssid: "Weak", ch: 1, rssi: -127, hidden: false, ht: false, bss: "11111111" },
          { ssid: "NullRssi", ch: null, rssi: null, hidden: false, ht: false, bss: "22222222" },
          { ssid: "ZeroDbm", ch: 6, rssi: 0, hidden: false, ht: true, bss: "33333333" },
          { ssid: "Mid", ch: 11, rssi: -55, hidden: false, ht: true, bss: "44444444" },
        ],
      }),
      1
    ),
    true
  );

  const sorted = st.sortedSsids({ now: 1, sortBy: "rssi" });
  assert.deepEqual(
    sorted.map((r) => r.ssid),
    ["ZeroDbm", "Mid", "Weak", "NullRssi"]
  );

  // Second hello resets state and updates txCapable
  assert.equal(st.ingest(makeHello({ channels: 11, tx_capable: true }), 5), true);
  assert.equal(st.cycles, 0);
  assert.equal(st.txCapable, true);
  assert.deepEqual(st.sortedSsids({ now: 5 }), []);

  // Deterministic TTL expiry & refresh
  st.ingest(
    makeCensus({
      ch_counts: new Array(11).fill(0),
      ssids: [
        { ssid: "Alpha", ch: 1, rssi: -60, hidden: false, ht: true, bss: "aaaa0001" },
        { ssid: "Beta", ch: 6, rssi: -70, hidden: false, ht: false, bss: "bbbb0002" },
      ],
    }),
    10
  );
  assert.equal(st.sortedSsids({ now: 189.9 }).length, 2);
  st.ingest(
    makeCensus({
      ch_counts: new Array(11).fill(0),
      ssids: [{ ssid: "Alpha", ch: 1, rssi: -58, hidden: false, ht: true, bss: "aaaa0001" }],
    }),
    100
  );
  assert.equal(st.pruneSsids(190.1), 1);
  assert.deepEqual(
    st.sortedSsids({ now: 190.1 }).map((r) => r.ssid),
    ["Alpha"]
  );
  st.ingest(makeCensus({ ch_counts: new Array(11).fill(0), ssids: [] }), 290.1);
  assert.deepEqual(st.sortedSsids({ now: 290.1 }), []);

  // Busy-channel rule: max(busy_threshold, 2 * mean_non_zero)
  const stBusy = new PerchState(10, 180);
  stBusy.ingest(makeHello(), 0);
  stBusy.ingest(makeCensus({ ch_counts: new Array(13).fill(0), ssids: [] }), 1);
  assert.deepEqual(stBusy.busyChannels(), []);

  stBusy.ingest(
    makeCensus({
      ch_counts: [2, 3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
      ssids: [],
    }),
    2
  );
  assert.deepEqual(stBusy.busyChannels(), []);

  const spike = [2, 0, 0, 0, 0, 14, 4, 0, 0, 0, 0, 0, 0];
  stBusy.ingest(makeCensus({ ch: 6, ch_counts: spike, ssids: [] }), 3);
  assert.deepEqual(stBusy.busyChannels(), [6]);
  const summary = stBusy.dwellSummary();
  assert.equal(summary.peak_ch, 6);
  assert.equal(summary.peak_count, 14);
  assert.equal(summary.quietest_ch, 3);
  assert.equal(summary.per_channel[6].samples, 3);

  const stCustom = new PerchState(20, 180);
  stCustom.ingest(makeHello(), 0);
  stCustom.ingest(makeCensus({ ch_counts: spike, ssids: [] }), 1);
  assert.deepEqual(stCustom.busyChannels(), []);

  // TX state tracking
  stBusy.ingest(makeHello({ tx_capable: true }), 4);
  stBusy.ingest(makeTx({ status: "armed", tx_frames: 0 }), 5);
  assert.equal(stBusy.txStatus.armed, true);
  stBusy.ingest(makeTx({ status: "ok", tx_frames: 3 }), 6);
  assert.equal(stBusy.txStatus.frames, 3);
  stBusy.ingest(makeTx({ status: "disarmed", tx_frames: 3 }), 7);
  assert.equal(stBusy.txStatus.armed, false);
});
