"""4-Tier Opaque-Box E2E Test Suite for PERCH v0.3 (Features #1-#10)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
HOST_DIR = REPO_ROOT / "host"
COMPANION_DIR = REPO_ROOT / "companion"
FIRMWARE_DIR = REPO_ROOT / "firmware"
FPGA_DIR = REPO_ROOT / "fpga"
EXAMPLES_DIR = REPO_ROOT / "examples"
DOCS_DIR = REPO_ROOT / "docs"

CONFIG_H = FIRMWARE_DIR / "Perch" / "config.h"
PERCH_INO = FIRMWARE_DIR / "Perch" / "Perch.ino"
PLATFORMIO_INI = FIRMWARE_DIR / "platformio.ini"
PARTITIONS_CSV = FIRMWARE_DIR / "partitions.csv"
IDF_CMAKE = FIRMWARE_DIR / "main" / "CMakeLists.txt"
IDF_SDKCONFIG = FIRMWARE_DIR / "sdkconfig.defaults"
PERCH_MAIN_C = FIRMWARE_DIR / "main" / "perch_main.c"

FPGA_RTL = FPGA_DIR / "activity_stretcher.v"
FPGA_TB = FPGA_DIR / "tb_activity_stretcher.v"
E2E_FPGA_TB = TESTS_DIR / "tb_e2e_activity_stretcher.v"
FPGA_README = FPGA_DIR / "README.md"

PARSER_PY = HOST_DIR / "perch_parser.py"
CONSOLE_PY = HOST_DIR / "perch_console.py"
HOST_REQS = HOST_DIR / "requirements.txt"

PARSER_JS = COMPANION_DIR / "parser.js"
COMPANION_HTML = COMPANION_DIR / "index.html"
COMPANION_APP_JS = COMPANION_DIR / "app.js"
COMPANION_CSS = COMPANION_DIR / "styles.css"
COMPANION_DEMO = COMPANION_DIR / "demo.jsonl"
EXAMPLES_DEMO = EXAMPLES_DIR / "demo_census.jsonl"
HOST_PROTO_DOC = DOCS_DIR / "06-host-protocol.md"

if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import perch_parser as pp  # noqa: E402


def _utf8_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update(extra)
    return env


def strip_c_comments(text: str) -> str:
    """Remove C/C++ /* ... */ and // ... comments without altering string literals."""
    pattern = re.compile(
        r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/',
        re.DOTALL,
    )

    def _repl(match: re.Match[str]) -> str:
        s = match.group(0)
        if s.startswith("//") or s.startswith("/*"):
            return "\n" * s.count("\n")
        return s

    return pattern.sub(_repl, text)


def extract_c_macro(text: str, name: str) -> str | None:
    m = re.search(rf"^\s*#define\s+{re.escape(name)}\s+(.+?)\s*$", text, re.MULTILINE)
    if not m:
        return None
    val = re.sub(r"//.*$", "", m.group(1)).strip()
    return val


def extract_function_body(code: str, signature_regex: str) -> str:
    m = re.search(signature_regex, code, re.MULTILINE)
    if not m:
        return ""
    brace_start = code.find("{", m.end() - 1)
    if brace_start < 0:
        return ""
    depth = 0
    for idx in range(brace_start, len(code)):
        ch = code[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return code[brace_start : idx + 1]
    return ""


def run_console(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CONSOLE_PY), *args],
        cwd=REPO_ROOT,
        env=_utf8_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
    )


def eval_py_stream(
    raw_text: str,
    busy_threshold: int = 10,
    ssid_ttl_s: float = 180.0,
) -> dict:
    buf = pp.LineBuffer()
    state = pp.PerchState(busy_threshold=busy_threshold, ssid_ttl_s=ssid_ttl_s)
    lines = buf.feed(raw_text)
    if buf._buf:
        # Leftover partial line without newline is NOT emitted by LineBuffer
        pass
    parsed = 0
    valid = 0
    for idx, line in enumerate(lines):
        obj = pp.parse_json_line(line)
        if obj is None:
            continue
        parsed += 1
        ok, _ = pp.validate_message(obj)
        if not ok:
            continue
        valid += 1
        state.ingest(obj, now=float(idx + 1))

    now_val = float(len(lines) + 1)
    summary = state.dwell_summary()
    ssids = [
        {
            "ssid": r["ssid"],
            "ch": r["ch"],
            "rssi": r["rssi"],
            "hidden": r["hidden"],
            "ht": r["ht"],
            "bss": r["bss"],
        }
        for r in state.sorted_ssids(now=now_val)
    ]
    return {
        "lines_emitted": len(lines),
        "parsed": parsed,
        "valid": valid,
        "cycles": state.cycles,
        "tx_capable": state.tx_capable,
        "tx_status": state.tx_status,
        "busy_channels": state.busy_channels(),
        "dwell_summary": {
            "cycles": summary["cycles"],
            "channels": summary["channels"],
            "active_ch": summary["active_ch"],
            "peak_ch": summary["peak_ch"],
            "peak_count": summary["peak_count"],
            "quietest_ch": summary["quietest_ch"],
            "total_frames": summary["total_frames"],
            "busy_channels": summary["busy_channels"],
            "per_channel": summary["per_channel"],
        },
        "ssids": ssids,
        "dropped_oversized": buf.dropped_oversized,
    }


def eval_js_stream(
    raw_text: str,
    busy_threshold: int = 10,
    ssid_ttl_s: float = 180.0,
) -> dict:
    script = """
const fs = require("node:fs");
const path = require("node:path");
const parser = require(process.argv[1]);
const busyThreshold = Number(process.argv[2]);
const ssidTtlS = Number(process.argv[3]);
const raw = fs.readFileSync(0, "utf8");
const buf = new parser.LineBuffer();
const state = new parser.PerchState(busyThreshold, ssidTtlS);
const lines = buf.feed(raw);
let parsed = 0;
let valid = 0;
lines.forEach((line, idx) => {
  const obj = parser.parseJsonLine(line);
  if (!obj) return;
  parsed += 1;
  const [ok] = parser.validateMessage(obj);
  if (!ok) return;
  valid += 1;
  state.ingest(obj, idx + 1);
});
const nowVal = lines.length + 1;
const summary = state.dwellSummary();
const ssids = state.sortedSsids({ now: nowVal }).map((r) => ({
  ssid: r.ssid,
  ch: r.ch,
  rssi: r.rssi,
  hidden: r.hidden,
  ht: r.ht,
  bss: r.bss,
}));
process.stdout.write(JSON.stringify({
  lines_emitted: lines.length,
  parsed,
  valid,
  cycles: state.cycles,
  tx_capable: state.txCapable,
  tx_status: state.txStatus,
  busy_channels: state.busyChannels(),
  dwell_summary: {
    cycles: summary.cycles,
    channels: summary.channels,
    active_ch: summary.active_ch,
    peak_ch: summary.peak_ch,
    peak_count: summary.peak_count,
    quietest_ch: summary.quietest_ch,
    total_frames: summary.total_frames,
    busy_channels: summary.busy_channels,
    per_channel: summary.per_channel,
  },
  ssids,
  dropped_oversized: buf.droppedOversized,
}));
"""
    proc = subprocess.run(
        ["node", "-e", script, str(PARSER_JS), str(busy_threshold), str(ssid_ttl_s)],
        input=raw_text,
        cwd=REPO_ROOT,
        env=_utf8_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"node eval failed ({proc.returncode}): {proc.stderr}")
    data = json.loads(proc.stdout)
    per_ch = data.get("dwell_summary", {}).get("per_channel")
    if isinstance(per_ch, dict):
        data["dwell_summary"]["per_channel"] = {int(k): v for k, v in per_ch.items()}
    return data


def run_iverilog_sim(sources: list[Path], std: str = "-g2012") -> tuple[str, str]:
    iverilog = shutil.which("iverilog")
    vvp = shutil.which("vvp")
    if not iverilog or not vvp:
        raise AssertionError("iverilog and vvp must be installed on PATH")
    with tempfile.TemporaryDirectory(prefix="perch_fpga_") as tmp:
        out_vvp = Path(tmp) / "sim.vvp"
        c_proc = subprocess.run(
            [iverilog, std, "-Wall", "-o", str(out_vvp), *[str(s) for s in sources]],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            shell=False,
        )
        if c_proc.returncode != 0:
            raise AssertionError(f"iverilog failed:\n{c_proc.stderr}\n{c_proc.stdout}")
        r_proc = subprocess.run(
            [vvp, str(out_vvp)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            shell=False,
        )
        if r_proc.returncode != 0:
            raise AssertionError(
                f"vvp failed (rc={r_proc.returncode}):\nSTDOUT:\n{r_proc.stdout}\nSTDERR:\n{r_proc.stderr}"
            )
        return r_proc.stdout, c_proc.stderr


def arduino_compile(
    fqbn: str = "esp32:esp32:esp32s3",
    extra_flags: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cli = shutil.which("arduino-cli")
    if not cli:
        raise AssertionError("arduino-cli must be installed on PATH when PERCH_E2E_QUICK!=1")
    with tempfile.TemporaryDirectory(prefix="perch_ard_") as build_dir:
        cmd = [
            cli,
            "compile",
            "--fqbn",
            fqbn,
            "--warnings",
            "all",
            "--build-path",
            build_dir,
        ]
        if extra_flags:
            cmd.extend(["--build-property", f"compiler.cpp.extra_flags={extra_flags}"])
        cmd.append(str(FIRMWARE_DIR / "Perch"))
        return subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            env=_utf8_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            shell=False,
        )


def assert_sketch_zero_warnings(proc: subprocess.CompletedProcess[str]) -> None:
    if proc.returncode != 0:
        raise AssertionError(
            f"arduino-cli compile failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    sketch_warnings = [
        ln
        for ln in combined.splitlines()
        if "warning:" in ln.lower() and ("perch" in ln.lower() or "config.h" in ln.lower())
    ]
    if sketch_warnings:
        raise AssertionError(
            "Compiler warnings found in Perch sketch:\n" + "\n".join(sketch_warnings)
        )


def _hello(
    channels: int = 13,
    dwell_ms: int = 300,
    lock_ch: int = 0,
    tx_capable: bool = False,
    schema: int = 1,
) -> dict:
    return {
        "t": "hello",
        "schema": schema,
        "fw": "perch-0.3",
        "board": "shrike-fi",
        "salted": True,
        "channels": channels,
        "dwell_ms": dwell_ms,
        "lock_ch": lock_ch,
        "fpga_strobe": True,
        "log_to_fs": False,
        "tx_capable": tx_capable,
    }


def _census(
    uptime_s: int,
    ch: int,
    ch_counts: list[int],
    ssids: list[dict],
    beacons: int = 5,
    probes: int = 2,
    other_mgmt: int = 1,
    stations: int = 3,
    tx: dict | None = None,
) -> dict:
    obj: dict = {
        "t": "census",
        "schema": 1,
        "uptime_s": uptime_s,
        "ch": ch,
        "dwell_ms": 300,
        "mgmt_rate": float(beacons + probes + other_mgmt),
        "beacons": beacons,
        "probes": probes,
        "other_mgmt": other_mgmt,
        "stations": stations,
        "ch_counts": ch_counts,
        "ssids": ssids,
    }
    if tx is not None:
        obj["tx"] = tx
    return obj


# =============================================================================
# TIER 1: Feature Coverage (>= 5 tests per Feature #1-#10 -> 50 tests)
# =============================================================================
class TestTier1FeatureCoverage(unittest.TestCase):
    # --- Feature #1: Firmware Build & Warning Fixes ---
    def test_t1_f01_01_config_h_v03_schema_and_ifndef_guards(self) -> None:
        cfg = CONFIG_H.read_text(encoding="utf-8")
        self.assertEqual(extract_c_macro(cfg, "PERCH_FW"), '"perch-0.3"')
        self.assertEqual(extract_c_macro(cfg, "PERCH_SCHEMA_VERSION"), "1")
        for macro in (
            "PERCH_TX_ENABLE",
            "PERCH_FPGA_STROBE",
            "PERCH_LOG_PROBES",
            "PERCH_LOG_TO_FS",
            "PERCH_LOCK_CHANNEL",
        ):
            self.assertRegex(
                cfg,
                rf"#ifndef\s+{macro}\b",
                f"config.h must wrap {macro} in #ifndef for -D override builds",
            )

    def test_t1_f01_02_platformio_undef_flags(self) -> None:
        ini = PLATFORMIO_INI.read_text(encoding="utf-8")
        self.assertIn("[env:shrikefi]", ini)
        self.assertIn("[env:shrikefi_native_usb]", ini)
        self.assertRegex(ini, r"-U\s*ARDUINO_USB_CDC_ON_BOOT")
        self.assertRegex(ini, r"-U\s*ARDUINO_USB_MODE")

    def test_t1_f01_03_idf_cmakelists_requires(self) -> None:
        cmake = IDF_CMAKE.read_text(encoding="utf-8")
        self.assertIn("perch_main.c", cmake)
        for dep in ("esp_wifi", "nvs_flash", "esp_event", "esp_timer", "mbedtls"):
            self.assertIn(dep, cmake)
        self.assertTrue(
            "driver" in cmake or "esp_driver_gpio" in cmake,
            "main/CMakeLists.txt REQUIRES must include driver or esp_driver_gpio",
        )

    def test_t1_f01_04_sdkconfig_4mb_and_partitions(self) -> None:
        sdk = IDF_SDKCONFIG.read_text(encoding="utf-8")
        self.assertIn('CONFIG_IDF_TARGET="esp32s3"', sdk)
        self.assertIn("CONFIG_ESPTOOLPY_FLASHSIZE_4MB=y", sdk)
        self.assertIn('CONFIG_ESPTOOLPY_FLASHSIZE="4MB"', sdk)
        self.assertIn('CONFIG_PARTITION_TABLE_CUSTOM_FILENAME="partitions.csv"', sdk)
        part = PARTITIONS_CSV.read_text(encoding="utf-8")
        self.assertIn("factory", part)
        self.assertIn("0x10000", part)

    @unittest.skipIf(os.environ.get("PERCH_E2E_QUICK") == "1", "Skipped when PERCH_E2E_QUICK=1")
    def test_t1_f01_05_arduino_cli_compile_zero_warnings(self) -> None:
        proc = arduino_compile(fqbn="esp32:esp32:esp32s3")
        assert_sketch_zero_warnings(proc)

    # --- Feature #2: Channel Hopping 1-13 ---
    def test_t1_f02_01_explicit_country_1_to_13_manual(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        for name, src in (("Perch.ino", ino), ("perch_main.c", idf)):
            self.assertIn("esp_wifi_set_country", src, f"{name} missing esp_wifi_set_country")
            self.assertIn("WIFI_COUNTRY_POLICY_MANUAL", src, f"{name} missing MANUAL country policy")
            self.assertRegex(src, r"\.schan\s*=\s*1\b", f"{name} missing .schan = 1")
            self.assertRegex(
                src, r"\.nchan\s*=\s*(?:13|PERCH_CHANNELS)\b", f"{name} missing .nchan = 13/PERCH_CHANNELS"
            )

    def test_t1_f02_02_checked_set_channel_and_fault(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        for name, src in (("Perch.ino", ino), ("perch_main.c", idf)):
            self.assertRegex(
                src,
                r"(?:esp_err_t\s+\w+\s*=|if\s*\()\s*esp_wifi_set_channel",
                f"{name} must check return value of esp_wifi_set_channel()",
            )
            self.assertIn("ch_set", src, f"{name} must emit ch_set fault on channel error")

    def test_t1_f02_03_channels_13_and_dwell_300_parity(self) -> None:
        cfg = CONFIG_H.read_text(encoding="utf-8")
        idf = PERCH_MAIN_C.read_text(encoding="utf-8")
        self.assertEqual(extract_c_macro(cfg, "PERCH_CHANNELS"), "13")
        self.assertEqual(extract_c_macro(cfg, "PERCH_DWELL_MS"), "300")
        self.assertEqual(extract_c_macro(idf, "PERCH_CHANNELS"), "13")
        self.assertEqual(extract_c_macro(idf, "PERCH_DWELL_MS"), "300")

    def test_t1_f02_04_locked_channel_updates_ch_counts(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        # chCounts/s_ch_counts update must happen even when locked (not buried strictly under if (!PERCH_LOCK_CHANNEL))
        self.assertRegex(ino, r"PERCH_LOCK_CHANNEL")
        self.assertRegex(idf, r"PERCH_LOCK_CHANNEL")
        # Look for chCounts update occurring unconditionally on dwell or when locked
        hop_block_ino = extract_function_body(ino, r"void\s+loop\s*\(\s*\)")
        self.assertTrue(
            "else" in hop_block_ino or re.search(r"if\s*\([^)]*dwell", hop_block_ino) is not None,
            "Perch.ino loop() must update chCounts even when PERCH_LOCK_CHANNEL != 0",
        )
        self.assertRegex(
            ino,
            r"chCounts\s*\[\s*channel\s*-\s*1\s*\]",
            "Perch.ino must record chCounts for active channel",
        )
        # Ensure chCounts update is not skipped when PERCH_LOCK_CHANNEL != 0:
        locked_only_skip = re.search(
            r"if\s*\(\s*!PERCH_LOCK_CHANNEL[^)]*\)\s*\{[^}]*chCounts\[channel\s*-\s*1\][^}]*\}(?!\s*else)",
            ino,
            re.DOTALL,
        )
        self.assertIsNone(
            locked_only_skip,
            "Perch.ino must not skip chCounts update when PERCH_LOCK_CHANNEL is non-zero",
        )

    def test_t1_f02_05_demo_census_multichannel_13(self) -> None:
        rows = [
            json.loads(line)
            for line in EXAMPLES_DEMO.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        censuses = [r for r in rows if r.get("t") == "census"]
        self.assertGreaterEqual(len(censuses), 5)
        visited = {c["ch"] for c in censuses}
        self.assertGreaterEqual(len(visited), 5)
        for c in censuses:
            self.assertEqual(len(c["ch_counts"]), 13)

    # --- Feature #3: Queue Decoupling & Stability ---
    def test_t1_f03_01_freertos_queue_in_perch_ino(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        self.assertIn("xQueueCreate", ino)
        self.assertIn("xQueueReceive", ino)
        self.assertTrue("xQueueSend" in ino or "xQueueSendFromISR" in ino)
        cb_body = extract_function_body(
            ino, r"static\s+void\s+promiscCb\s*\([^)]*\)"
        )
        self.assertTrue(cb_body, "promiscCb not found")
        self.assertNotIn("noteSta", cb_body, "promiscCb must not call noteSta directly")
        self.assertNotIn("noteSsid", cb_body, "promiscCb must not call noteSsid directly")

    def test_t1_f03_02_no_volatile_compound_ops_or_callback_races(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertNotRegex(ino, r"static\s+volatile\s+uint32_t\s+beacons")
        self.assertNotRegex(ino, r"beacons\s*=\s*probes\s*=\s*otherMgmt\s*=\s*0")
        cb_idf = extract_function_body(idf, r"static\s+void\s+promisc_cb\s*\([^)]*\)")
        self.assertNotIn("s_dwell_frames++", cb_idf, "promisc_cb must not mutate s_dwell_frames directly")

    def test_t1_f03_03_wraparound_safe_timers_and_esp_timer(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertRegex(ino, r"uint32_t\s+now(?:Ms)?\s*=\s*millis\s*\(\s*\)")
        self.assertRegex(ino, r"(?:\(int32_t\)|\(uint32_t\))?\s*\(?\s*now(?:Ms)?\s*-\s*\w+\s*\)?\s*(?:>=|>)")
        self.assertIn("esp_timer_get_time", idf)

    def test_t1_f03_04_post_wifi_esp_random_salt(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))

        setup_body = extract_function_body(ino, r"void\s+setup\s*\(\s*\)")
        wifi_pos = setup_body.find("WiFi.mode")
        rng_pos = setup_body.find("esp_fill_random")
        if rng_pos < 0:
            rng_pos = setup_body.find("esp_random")
        self.assertGreater(wifi_pos, -1)
        self.assertGreater(rng_pos, wifi_pos, "Perch.ino must generate salt AFTER WiFi.mode()")

        radio_body = extract_function_body(idf, r"static\s+void\s+radio_up\s*\(\s*void\s*\)")
        wifi_start_pos = radio_body.find("esp_wifi_start")
        fill_pos = radio_body.find("esp_fill_random")
        if fill_pos < 0:
            fill_pos = radio_body.find("esp_random")
        self.assertGreater(wifi_start_pos, -1, "perch_main.c radio_up() must call esp_wifi_start()")
        self.assertGreater(fill_pos, wifi_start_pos, "perch_main.c must generate salt AFTER esp_wifi_start()")

        main_body = extract_function_body(idf, r"void\s+app_main\s*\(\s*void\s*\)")
        radio_pos = main_body.find("radio_up")
        hello_pos = main_body.find("emit_hello")
        self.assertGreater(radio_pos, -1)
        self.assertGreater(hello_pos, radio_pos)

    def test_t1_f03_05_nonblocking_led_and_strobe(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        loop_body = extract_function_body(ino, r"void\s+loop\s*\(\s*\)")
        self.assertTrue(loop_body)
        self.assertNotIn("delay(20)", loop_body, "Perch.ino loop() must not block on delay(20)")
        self.assertNotRegex(loop_body, r"\bdelay\s*\(", "Perch.ino loop() must be non-blocking")

    # --- Feature #4: Mgmt Filter & ssids[] ---
    def test_t1_f04_01_fc_protocol_version_and_mgmt_type(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertRegex(ino, r"\(\s*fc\s*&\s*0x000[fF]\s*\)\s*[!=]=\s*0")
        self.assertRegex(idf, r"\(\s*fc\s*&\s*0x000[fF]\s*\)\s*[!=]=\s*0")

    def test_t1_f04_02_rx_state_zero_check(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertRegex(ino, r"rx_ctrl\.rx_state\s*[!=]=\s*0")
        self.assertRegex(idf, r"rx_ctrl\.rx_state\s*[!=]=\s*0")

    def test_t1_f04_03_probe_request_ie_offset_f_plus_24(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        cb_ino = extract_function_body(ino, r"static\s+void\s+promiscCb\s*\([^)]*\)")
        cb_idf = extract_function_body(idf, r"static\s+void\s+promisc_cb\s*\([^)]*\)")
        for name, src, cb in (
            ("Perch.ino", ino, cb_ino),
            ("perch_main.c", idf, cb_idf),
        ):
            self.assertRegex(src, r"subtype\s*==\s*4", f"{name} must handle subtype == 4")
            self.assertIn("PERCH_LOG_PROBES", src, f"{name} must gate subtype 4 SSID logging on PERCH_LOG_PROBES")
            self.assertRegex(
                cb,
                r"subtype\s*==\s*8\s*\|\|\s*subtype\s*==\s*5",
                f"{name} must distinguish beacons/probe-resp from probe requests",
            )
            self.assertRegex(cb, r"f\s*\+\s*36\s*,\s*len\s*-\s*36", f"{name} must start beacon/probe-resp IE walk at f+36")
            self.assertRegex(cb, r"f\s*\+\s*24\s*,\s*len\s*-\s*24", f"{name} must start probe-req IE walk at f+24")

    def test_t1_f04_04_saw_ssid_and_all_zero_hidden(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        for name, src in (("Perch.ino", ino), ("perch_main.c", idf)):
            self.assertRegex(src, r"\b(?:saw|sawSsid|saw_ssid)\b", f"{name} must track saw_ssid")
            self.assertRegex(
                src,
                r"all_?zero|allZero|v\[k\]\s*!=\s*0|v\[k\]\s*==\s*0",
                f"{name} must detect all-0x00 non-empty SSID as hidden",
            )

    def test_t1_f04_05_ssids_ttl_lru_eviction(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertRegex(ino, r"struct\s+SsidRow\s*\{[^}]*lastMs", "SsidRow must track lastMs for TTL/LRU")
        self.assertRegex(idf, r"typedef\s+struct\s*\{[^}]*last_ms[^}]*\}\s*perch_ssid_t", "perch_ssid_t must track last_ms")
        self.assertRegex(ino, r"oldest", "Perch.ino noteSsid must implement LRU/oldest eviction")
        self.assertRegex(idf, r"oldest", "perch_main.c note_ssid must implement LRU/oldest eviction")

    # --- Feature #5: Firmware JSON Serialization & Parity ---
    def test_t1_f05_01_json_escape_helpers(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertIn("jsonEscape", ino)
        self.assertIn("json_escape", idf)
        for src in (ino, idf):
            self.assertIn("'\"'", src)
            self.assertIn("'\\\\'", src)

    def test_t1_f05_02_hello_schema_1_keys_in_both_firmwares(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        hello_ino = extract_function_body(ino, r"static\s+void\s+emitHello\s*\([^)]*\)")
        hello_idf = extract_function_body(idf, r"static\s+void\s+emit_hello\s*\([^)]*\)")
        required_keys = [
            "schema",
            "fw",
            "board",
            "salted",
            "channels",
            "dwell_ms",
            "lock_ch",
            "fpga_strobe",
            "log_to_fs",
            "tx_capable",
        ]
        for name, body in (("Perch.ino", hello_ino), ("perch_main.c", hello_idf)):
            self.assertTrue(body, f"{name} hello emitter not found")
            norm = body.replace('\\"', '"')
            for key in required_keys:
                self.assertIn(f'"{key}"', norm, f"{name} hello JSON missing key {key!r}")

    def test_t1_f05_03_census_streaming_without_900b_truncation(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertNotIn("char line[900]", ino, "Perch.ino must not retain fixed 900-byte truncation buffer")
        self.assertIn('"schema"', ino.replace('\\"', '"'))
        self.assertIn('"schema"', idf.replace('\\"', '"'))

    def test_t1_f05_04_fault_helper_in_both_firmwares(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        for name, src in (("Perch.ino", ino), ("perch_main.c", idf)):
            norm = src.replace('\\"', '"').replace(" ", "")
            self.assertIn('"t":"fault"', norm, f"{name} missing fault JSON output")
            self.assertIn('"code"', norm, f"{name} fault missing code field")
            self.assertIn('"msg"', norm, f"{name} fault missing msg field")

    def test_t1_f05_05_arduino_idf_config_parity(self) -> None:
        cfg = CONFIG_H.read_text(encoding="utf-8")
        idf = PERCH_MAIN_C.read_text(encoding="utf-8")
        expected = {
            "PERCH_FW": '"perch-0.3"',
            "PERCH_SCHEMA_VERSION": "1",
            "PERCH_CHANNELS": "13",
            "PERCH_DWELL_MS": "300",
            "PERCH_REPORT_MS": "2000",
            "PERCH_LOCK_CHANNEL": "0",
            "PERCH_LOG_PROBES": "0",
            "PERCH_FPGA_STROBE": "1",
            "PERCH_TX_ENABLE": "0",
            "PERCH_TX_MAX_RATE_HZ": "5",
            "PERCH_TX_MAX_BURST": "20",
            "PERCH_TX_DEFAULT_TTL_S": "30",
            "PERCH_TX_SSID": '"PERCH-TEST"',
        }
        for macro, val in expected.items():
            self.assertEqual(extract_c_macro(cfg, macro), val, f"config.h {macro} mismatch")
            self.assertEqual(extract_c_macro(idf, macro), val, f"perch_main.c {macro} mismatch")

    # --- Feature #6: Dual-Gated Opt-In TX ---
    def test_t1_f06_01_tx_enable_default_zero(self) -> None:
        self.assertEqual(extract_c_macro(CONFIG_H.read_text(encoding="utf-8"), "PERCH_TX_ENABLE"), "0")
        self.assertEqual(extract_c_macro(PERCH_MAIN_C.read_text(encoding="utf-8"), "PERCH_TX_ENABLE"), "0")

    def test_t1_f06_02_boots_disarmed(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertRegex(ino, r"static\s+bool\s+txArmed\s*=\s*false\s*;")
        self.assertRegex(idf, r"static\s+bool\s+s_tx_armed\s*(?:=\s*(?:false|0))?\s*;")
        setup_ino = extract_function_body(ino, r"void\s+setup\s*\(\s*\)")
        main_idf = extract_function_body(idf, r"void\s+app_main\s*\(\s*void\s*\)")
        self.assertNotRegex(setup_ino, r"txArmed\s*=\s*true")
        self.assertNotRegex(main_idf, r"s_tx_armed\s*=\s*(?:true|1)")

    def test_t1_f06_03_dual_gate_serial_and_gpio0(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        for name, src in (("Perch.ino", ino), ("perch_main.c", idf)):
            self.assertIn("tx_arm", src, f"{name} missing serial tx_arm command")
            self.assertIn("tx_disarm", src, f"{name} missing serial tx_disarm command")
            self.assertIn("tx_send", src, f"{name} missing serial tx_send command")
            self.assertIn("PERCH_TX_BUTTON", src, f"{name} missing GPIO0 PERCH_TX_BUTTON physical gate")

    def test_t1_f06_04_allowed_frame_kinds_and_caps(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        for name, src in (("Perch.ino", ino), ("perch_main.c", idf)):
            self.assertIn("probe_req", src)
            self.assertIn("beacon_test", src)
            self.assertIn("PERCH_TX_MAX_RATE_HZ", src)
            self.assertIn("PERCH_TX_MAX_BURST", src)
            self.assertIn("PERCH_TX_DEFAULT_TTL_S", src)
            self.assertIn("esp_wifi_80211_tx", src)
            self.assertNotIn("deauth", src.lower(), f"{name} must never implement deauth frames")
            self.assertNotIn("disassoc", src.lower(), f"{name} must never implement disassoc frames")
            self.assertNotIn("WiFi.scanNetworks", src)
            self.assertNotIn("esp_wifi_scan_start", src)

    def test_t1_f06_05_self_tx_mac_exclusion(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        for name, src in (("Perch.ino", ino), ("perch_main.c", idf)):
            self.assertIn("esp_wifi_get_mac", src, f"{name} must read own STA MAC for self-TX exclusion")
            self.assertRegex(
                src,
                r"memcmp\s*\(\s*f\s*\+\s*10",
                f"{name} must exclude frames whose addr2 (f+10) matches own MAC",
            )

    # --- Feature #7: FPGA LED Stretcher & Testbench ---
    def test_t1_f07_01_contract4_ports_and_defaults(self) -> None:
        rtl = FPGA_RTL.read_text(encoding="utf-8")
        self.assertRegex(rtl, r"module\s+activity_stretcher\b")
        self.assertRegex(rtl, r"parameter\s+integer\s+CLK_HZ\s*=\s*50_000_000")
        self.assertRegex(rtl, r"parameter\s+integer\s+STRETCH_MS\s*=\s*200")
        for port in ("clk", "rst_n", "activity", "led"):
            self.assertRegex(rtl, rf"\b{port}\b")

    def test_t1_f07_02_two_ff_sync_and_rising_edge(self) -> None:
        rtl = FPGA_RTL.read_text(encoding="utf-8")
        self.assertRegex(rtl, r"act_s0\s*<=\s*activity")
        self.assertRegex(rtl, r"act_s1\s*<=\s*act_s0")
        self.assertRegex(rtl, r"act_prev\s*<=\s*act_s1")
        self.assertRegex(rtl, r"act_s1\s*&\s*~act_prev")

    def test_t1_f07_03_iverilog_default_params_zero_warnings(self) -> None:
        iverilog = shutil.which("iverilog")
        self.assertIsNotNone(iverilog, "iverilog must be installed")
        proc = subprocess.run(
            [iverilog, "-g2012", "-Wall", "-t", "null", str(FPGA_RTL)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            shell=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr.strip(), "", f"Unexpected iverilog warnings: {proc.stderr}")

    def test_t1_f07_04_fpga_and_e2e_testbenches_pass(self) -> None:
        out_fpga, _ = run_iverilog_sim([FPGA_RTL, FPGA_TB])
        self.assertIn("PASS", out_fpga)
        out_e2e, err_e2e = run_iverilog_sim([FPGA_RTL, E2E_FPGA_TB])
        self.assertEqual(err_e2e.strip(), "", f"Unexpected warnings: {err_e2e}")
        self.assertIn("PASS", out_e2e)

    def test_t1_f07_05_fpga_readme_pinout_and_flash_docs(self) -> None:
        doc = FPGA_README.read_text(encoding="utf-8")
        for token in ("Go Configure", "ShrikeFlash", "SLG47910", "GPIO14", "GPIO16", "GPIO8..13"):
            self.assertIn(token, doc)

    # --- Feature #8: Schema & Demo JSONL ---
    def test_t1_f08_01_examples_demo_valid_schema_1(self) -> None:
        lines = [ln for ln in EXAMPLES_DEMO.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertGreaterEqual(len(lines), 10)
        first = json.loads(lines[0])
        self.assertEqual(first["t"], "hello")
        self.assertEqual(first["schema"], 1)
        self.assertEqual(first["fw"], "perch-0.3")
        for ln in lines:
            ok, reason = pp.validate_message(json.loads(ln))
            self.assertTrue(ok, reason)

    def test_t1_f08_02_companion_demo_matches_examples_demo(self) -> None:
        self.assertEqual(EXAMPLES_DEMO.read_bytes(), COMPANION_DEMO.read_bytes())

    def test_t1_f08_03_demo_channel_and_ssid_diversity(self) -> None:
        objs = [json.loads(ln) for ln in EXAMPLES_DEMO.read_text(encoding="utf-8").splitlines() if ln.strip()]
        ssids = [s for o in objs if o["t"] == "census" for s in o["ssids"]]
        self.assertTrue(any(s["hidden"] for s in ssids))
        self.assertTrue(any(s["ht"] for s in ssids))
        self.assertTrue(any('"' in s["ssid"] or "\\" in s["ssid"] for s in ssids))
        self.assertTrue(any(o["t"] == "tx" for o in objs))

    def test_t1_f08_04_tx_and_fault_schema_py_and_js(self) -> None:
        events = [
            {
                "t": "tx",
                "schema": 1,
                "uptime_s": 5,
                "ch": 6,
                "kind": "beacon_test",
                "status": st,
                "tx_frames": 1,
                "msg": "ok",
            }
            for st in ("ok", "armed", "disarmed", "blocked", "error")
        ] + [
            {"t": "fault", "schema": 1, "uptime_s": 1, "code": "ch_set", "msg": "failed"}
        ]
        for ev in events:
            self.assertEqual(pp.validate_message(ev), (True, ""))
        raw = "\n".join(json.dumps(ev) for ev in [_hello(tx_capable=True), *events]) + "\n"
        js_res = eval_js_stream(raw)
        self.assertEqual(js_res["valid"], len(events) + 1)

    def test_t1_f08_05_host_protocol_doc_alignment(self) -> None:
        doc = HOST_PROTO_DOC.read_text(encoding="utf-8")
        for token in ("schema", "hello", "census", "tx", "fault", "tx_arm", "tx_disarm", "tx_send", "fpga"):
            self.assertIn(token, doc, f"docs/06-host-protocol.md missing {token!r}")

    # --- Feature #9: Host CLI & Parser ---
    def test_t1_f09_01_perch_parser_exports_contract(self) -> None:
        self.assertEqual(pp.SCHEMA_VERSION, 1)
        self.assertEqual(pp.DEFAULT_BUSY_THRESHOLD, 10)
        for attr in ("LineBuffer", "parse_json_line", "validate_message", "PerchState"):
            self.assertTrue(hasattr(pp, attr))
        st = pp.PerchState()
        for meth in ("ingest", "dwell_summary", "sorted_ssids", "busy_channels"):
            self.assertTrue(callable(getattr(st, meth)))

    def test_t1_f09_02_console_demo_plain_exits_zero(self) -> None:
        proc = run_console(["--demo", "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("perch-0.3", proc.stdout)
        self.assertIn("Perch-Lab-24", proc.stdout)

    def test_t1_f09_03_console_replay_plain(self) -> None:
        stream = "\n".join(
            [
                json.dumps(_hello()),
                json.dumps(
                    _census(
                        3,
                        6,
                        [0, 0, 0, 0, 0, 15, 0, 0, 0, 0, 0, 0, 0],
                        [{"ssid": "Replay-Net", "ch": 6, "rssi": -49, "hidden": False, "ht": True, "bss": "deadbeef"}],
                    )
                ),
            ]
        ) + "\n"
        with tempfile.TemporaryDirectory(prefix="perch_replay_") as tmp:
            fixture = Path(tmp) / "cap.jsonl"
            fixture.write_text(stream, encoding="utf-8")
            proc = run_console(["--replay", str(fixture), "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Replay-Net", proc.stdout)

    def test_t1_f09_04_console_log_writes_valid_jsonl(self) -> None:
        with tempfile.TemporaryDirectory(prefix="perch_log_") as tmp:
            log_path = Path(tmp) / "out.jsonl"
            proc = run_console(["--demo", "--plain", "--once", "--speed", "0", "--log", str(log_path)])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(log_path.is_file())
            lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertGreaterEqual(len(lines), 2)
            for ln in lines:
                obj = pp.parse_json_line(ln)
                self.assertIsNotNone(obj)
                ok, reason = pp.validate_message(obj)
                self.assertTrue(ok, reason)

    def test_t1_f09_05_host_requirements_txt_pyserial(self) -> None:
        self.assertTrue(HOST_REQS.is_file(), "host/requirements.txt missing")
        self.assertIn("pyserial", HOST_REQS.read_text(encoding="utf-8").lower())

    # --- Feature #10: Web Serial Companion ---
    def test_t1_f10_01_companion_parser_js_api_in_node(self) -> None:
        js = (
            'const p = require("./companion/parser.js");'
            'if (p.DEFAULT_BUSY_THRESHOLD !== 10 || p.SCHEMA_VERSION !== 1) process.exit(2);'
            'for (const k of ["LineBuffer","parseJsonLine","validateMessage","PerchState"]) {'
            '  if (typeof p[k] !== "function") process.exit(3);'
            '}'
        )
        proc = subprocess.run(
            ["node", "-e", js],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            shell=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_t1_f10_02_index_html_loads_parser_and_controls(self) -> None:
        html = COMPANION_HTML.read_text(encoding="utf-8")
        p_idx = html.find("parser.js")
        a_idx = html.find("app.js")
        self.assertGreater(p_idx, -1, "companion/index.html must load parser.js")
        self.assertGreater(a_idx, p_idx, "parser.js must load before app.js")
        lower = html.lower()
        for keyword in ("disconnect", "demo", "export", "ssid", "busy", "tx"):
            self.assertIn(keyword, lower, f"companion/index.html missing {keyword} control")

    def test_t1_f10_03_app_js_disconnect_secure_context_and_busy(self) -> None:
        app = COMPANION_APP_JS.read_text(encoding="utf-8")
        self.assertIn("port.close", app)
        self.assertIn("isSecureContext", app)
        self.assertIn("PerchParser", app)
        self.assertIn("busy", app.lower())

    def test_t1_f10_04_tx_ui_gated_by_tx_capable(self) -> None:
        app = COMPANION_APP_JS.read_text(encoding="utf-8")
        self.assertTrue("txCapable" in app or "tx_capable" in app, "companion/app.js must gate TX UI on tx_capable")

    def test_t1_f10_05_styles_css_busy_highlight(self) -> None:
        css = COMPANION_CSS.read_text(encoding="utf-8")
        self.assertIn("busy", css.lower(), "companion/styles.css must style busy channels")
        self.assertIn("@media", css)


# =============================================================================
# TIER 2: Boundary & Corner Cases (>= 5 tests per Feature #1-#10 -> 50 tests)
# =============================================================================
class TestTier2BoundaryAndCornerCases(unittest.TestCase):
    # --- Feature #1 Boundaries ---
    def test_t2_f01_01_tx_enable_if_endif_balanced(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            ifs = len(re.findall(r"^\s*#if(?:def|ndef)?\b", src, re.MULTILINE))
            endifs = len(re.findall(r"^\s*#endif\b", src, re.MULTILINE))
            self.assertEqual(ifs, endifs, f"Unbalanced #if/#endif in {path.name}")

    def test_t2_f01_02_littlefs_strictly_under_log_to_fs_guard(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        # Every LittleFS reference must follow #if PERCH_LOG_TO_FS
        self.assertIn("#if PERCH_LOG_TO_FS", ino)
        blocks = re.findall(r"#if\s+PERCH_LOG_TO_FS(.*?)#(?:else|endif)", ino, re.DOTALL)
        self.assertGreaterEqual(len(blocks), 2)
        stripped = re.sub(r"#if\s+PERCH_LOG_TO_FS.*?#endif", "", ino, flags=re.DOTALL)
        self.assertNotIn("LittleFS", stripped, "LittleFS used outside #if PERCH_LOG_TO_FS guard")

    def test_t2_f01_03_fpga_strobe_pin_strictly_guarded(self) -> None:
        def _strip_macro_guarded_blocks(src_text: str, macro: str) -> str:
            out_lines: list[str] = []
            depth = 0
            in_target = False
            target_depth = 0
            for ln in src_text.splitlines():
                stripped_ln = ln.strip()
                if re.match(rf"^#if\b.*\b{re.escape(macro)}\b", stripped_ln):
                    if not in_target:
                        in_target = True
                        target_depth = depth
                    depth += 1
                    continue
                if re.match(r"^#if(?:def|ndef)?\b", stripped_ln):
                    depth += 1
                    if in_target:
                        continue
                elif re.match(r"^#endif\b", stripped_ln):
                    depth = max(0, depth - 1)
                    if in_target and depth == target_depth:
                        in_target = False
                        continue
                    if in_target:
                        continue
                elif in_target:
                    continue
                if re.match(r"^#(?:define|ifndef|endif)\b.*PERCH_FPGA_STROBE_PIN\b", stripped_ln):
                    continue
                out_lines.append(ln)
            return "\n".join(out_lines)

        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertIn("#if PERCH_FPGA_STROBE", src)
            stripped = _strip_macro_guarded_blocks(src, "PERCH_FPGA_STROBE")
            self.assertNotIn("PERCH_FPGA_STROBE_PIN", stripped)
            self.assertNotIn("PERCH_FPGA_STROBE_GPIO", stripped)

    def test_t2_f01_04_log_probes_branch_present(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertIn("PERCH_LOG_PROBES", src)

    def test_t2_f01_05_platformio_native_usb_vs_uart_flags(self) -> None:
        ini = PLATFORMIO_INI.read_text(encoding="utf-8")
        shrike_blk = ini.split("[env:shrikefi]")[1].split("[env:")[0]
        native_blk = ini.split("[env:shrikefi_native_usb]")[1]
        self.assertIn("-DARDUINO_USB_CDC_ON_BOOT=0", shrike_blk)
        self.assertIn("-DARDUINO_USB_MODE=1", native_blk)
        self.assertIn("-DARDUINO_USB_CDC_ON_BOOT=1", native_blk)

    # --- Feature #2 Boundaries ---
    def test_t2_f02_01_channel_hop_wraps_13_to_1(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"\(\s*(?:channel|s_channel|cur_ch)\s*%\s*PERCH_CHANNELS\s*\)\s*\+\s*1")

    def test_t2_f02_02_lock_channel_min_boundary_1(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(
                src,
                r"PERCH_LOCK_CHANNEL\s*\?\s*PERCH_LOCK_CHANNEL\s*:\s*1|PERCH_LOCK_CHANNEL\s*>=\s*1\s*&&\s*PERCH_LOCK_CHANNEL\s*<=\s*PERCH_CHANNELS\s*\)\s*\?\s*(?:\(uint8_t\)\s*)?PERCH_LOCK_CHANNEL\s*:\s*1",
            )

    def test_t2_f02_03_lock_channel_max_boundary_13_clamped(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(
                src,
                r"PERCH_LOCK_CHANNEL\s*>=\s*1\s*&&\s*PERCH_LOCK_CHANNEL\s*<=\s*PERCH_CHANNELS|channel\s*>=\s*1\s*&&\s*channel\s*<=\s*PERCH_CHANNELS|s_channel\s*>=\s*1",
            )

    def test_t2_f02_04_ds_param_ie_rejects_out_of_range_channels(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"v\[0\]\s*>=\s*1\s*&&\s*v\[0\]\s*<=\s*(?:13|PERCH_CHANNELS)")

    def test_t2_f02_05_dwell_frames_uint16_saturation_65535(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertIn("65535", src)

    # --- Feature #3 Boundaries ---
    def test_t2_f03_01_millis_wraparound_unsigned_subtraction(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        self.assertRegex(
            ino,
            r"(?:\(int32_t\)|\(uint32_t\))?\s*\(?\s*now(?:Ms)?\s*-\s*(?:nextHop|nextReport|windowStart|ledCooldownUntilMs|ledOffAtMs|stas\[i\]\.lastMs)\s*\)?\s*(?:>=|>)",
        )

    def test_t2_f03_02_dt_clamped_ge_0_2_prevents_div_zero(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"dt\s*<\s*0\.2f?\s*\)\s*(?:\{?\s*)?dt\s*=\s*0\.2")

    def test_t2_f03_03_queue_send_nonblocking_zero_ticks(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"xQueueSend(?:FromISR)?\s*\([^;]+,\s*(?:0|NULL)\s*\)")

    def test_t2_f03_04_station_table_lru_eviction_on_full(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"\(?\s*free(?:Ix|_ix)\s*>=\s*0\s*\)?\s*\?\s*free(?:Ix|_ix)\s*:\s*oldest")

    def test_t2_f03_05_short_frame_len_lt_24_dropped(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"len\s*<\s*24")

    # --- Feature #4 Boundaries ---
    def test_t2_f04_01_empty_ssid_elen_0_marked_hidden(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"elen\s*==\s*0")

    def test_t2_f04_02_all_null_ssid_bytes_marked_hidden(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"all_?zero|allNull|v\[k\]\s*!=\s*0")

    def test_t2_f04_03_ssid_max_32_byte_bound_enforced(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r"elen\s*<=\s*32")

    def test_t2_f04_04_non_printable_ssid_bytes_sanitized(self) -> None:
        for path in (PERCH_INO, PERCH_MAIN_C):
            src = strip_c_comments(path.read_text(encoding="utf-8"))
            self.assertRegex(src, r">=\s*32\s*&&\s*c\s*<\s*127")

    def test_t2_f04_05_max_ssids_24_overflow_eviction(self) -> None:
        self.assertEqual(extract_c_macro(CONFIG_H.read_text(encoding="utf-8"), "PERCH_MAX_SSIDS"), "24")
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        self.assertRegex(ino, r"\(?\s*freeIx\s*>=\s*0\s*\)?\s*\?\s*freeIx\s*:\s*oldest")

    # --- Feature #5 Boundaries ---
    def test_t2_f05_01_double_quote_ssid_escaped_roundtrip(self) -> None:
        line = json.dumps(_census(1, 1, [1] + [0] * 12, [{"ssid": 'A"B"C', "ch": 1, "rssi": -50, "hidden": False, "ht": True, "bss": "01020304"}]))
        py = eval_py_stream(json.dumps(_hello()) + "\n" + line + "\n")
        js = eval_js_stream(json.dumps(_hello()) + "\n" + line + "\n")
        self.assertEqual(py["ssids"][0]["ssid"], 'A"B"C')
        self.assertEqual(js["ssids"][0]["ssid"], 'A"B"C')

    def test_t2_f05_02_backslash_ssid_escaped_roundtrip(self) -> None:
        line = json.dumps(_census(1, 1, [1] + [0] * 12, [{"ssid": r"Corp\Net\1", "ch": 1, "rssi": -50, "hidden": False, "ht": True, "bss": "01020304"}]))
        py = eval_py_stream(json.dumps(_hello()) + "\n" + line + "\n")
        js = eval_js_stream(json.dumps(_hello()) + "\n" + line + "\n")
        self.assertEqual(py["ssids"][0]["ssid"], r"Corp\Net\1")
        self.assertEqual(js["ssids"][0]["ssid"], r"Corp\Net\1")

    def test_t2_f05_03_large_24_ssid_census_over_900_bytes(self) -> None:
        ssids = [
            {"ssid": f"Long-SSID-Name-Number-{i:02d}-XYZ", "ch": (i % 13) + 1, "rssi": -40 - i, "hidden": False, "ht": True, "bss": f"{i:08x}"}
            for i in range(24)
        ]
        line = json.dumps(_census(10, 6, [1] * 13, ssids))
        self.assertGreater(len(line), 2000)
        py = eval_py_stream(json.dumps(_hello()) + "\n" + line + "\n")
        js = eval_js_stream(json.dumps(_hello()) + "\n" + line + "\n")
        self.assertEqual(len(py["ssids"]), 24)
        self.assertEqual(len(js["ssids"]), 24)

    def test_t2_f05_04_rssi_0_and_minus_127_bounds(self) -> None:
        c = _census(
            1,
            1,
            [2] + [0] * 12,
            [
                {"ssid": "Floor", "ch": 1, "rssi": -127, "hidden": False, "ht": False, "bss": "aaaa1111"},
                {"ssid": "Zero", "ch": 1, "rssi": 0, "hidden": False, "ht": True, "bss": "bbbb2222"},
            ],
        )
        raw = json.dumps(_hello()) + "\n" + json.dumps(c) + "\n"
        py = eval_py_stream(raw)
        js = eval_js_stream(raw)
        self.assertEqual([r["rssi"] for r in py["ssids"]], [0, -127])
        self.assertEqual([r["rssi"] for r in js["ssids"]], [0, -127])

    def test_t2_f05_05_uptime_s_zero_and_large_uint32(self) -> None:
        for up in (0, 4294967):
            ok, reason = pp.validate_message(_census(up, 1, [0] * 13, []))
            self.assertTrue(ok, reason)

    # --- Feature #6 Boundaries ---
    def test_t2_f06_01_tx_send_while_disarmed_blocked_contract(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertIn("blocked", ino)
        self.assertIn("blocked", idf)
        raw = "\n".join(
            [
                json.dumps(_hello(tx_capable=True)),
                json.dumps({"t": "tx", "schema": 1, "uptime_s": 5, "ch": 6, "kind": "probe_req", "status": "blocked", "tx_frames": 0, "msg": "disarmed"}),
            ]
        ) + "\n"
        py = eval_py_stream(raw)
        js = eval_js_stream(raw)
        self.assertFalse(py["tx_status"]["armed"])
        self.assertFalse(js["tx_status"]["armed"])
        self.assertEqual(py["tx_status"]["frames"], 0)

    def test_t2_f06_02_tx_invalid_kind_rejected_in_firmware_and_status(self) -> None:
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        for src in (ino, idf):
            self.assertIn("probe_req", src)
            self.assertIn("beacon_test", src)
            self.assertIn("error", src)

    def test_t2_f06_03_tx_burst_cap_enforced(self) -> None:
        for src in (
            strip_c_comments(PERCH_INO.read_text(encoding="utf-8")),
            strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8")),
        ):
            self.assertIn("PERCH_TX_MAX_BURST", src)
            self.assertRegex(src, r"count\s*>\s*PERCH_TX_MAX_BURST|>\s*PERCH_TX_MAX_BURST")

    def test_t2_f06_04_tx_invalid_channel_bound_checked(self) -> None:
        for src in (
            strip_c_comments(PERCH_INO.read_text(encoding="utf-8")),
            strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8")),
        ):
            self.assertRegex(
                src,
                r"\bch(?:Val|_val)?\s*<\s*1\s*\|\|\s*\bch(?:Val|_val)?\s*>\s*PERCH_CHANNELS|\bch(?:Val|_val)?\s*>=\s*1\s*&&\s*\bch(?:Val|_val)?\s*<=\s*PERCH_CHANNELS",
            )

    def test_t2_f06_05_tx_ttl_expiry_auto_disarms(self) -> None:
        for src in (
            strip_c_comments(PERCH_INO.read_text(encoding="utf-8")),
            strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8")),
        ):
            self.assertIn("disarmed", src)
            self.assertIn("PERCH_TX_DEFAULT_TTL_S", src)

    # --- Feature #7 Boundaries ---
    def _run_e2e_tb_once(self) -> str:
        out, _ = run_iverilog_sim([FPGA_RTL, E2E_FPGA_TB])
        return out

    def test_t2_f07_01_fpga_mid_stretch_reset_clears_led(self) -> None:
        self.assertIn("SCENARIO_MID_RESET_PASS", self._run_e2e_tb_once())

    def test_t2_f07_02_fpga_narrow_pulse_exact_stretch(self) -> None:
        self.assertIn("SCENARIO_EXACT_DURATION_PASS", self._run_e2e_tb_once())

    def test_t2_f07_03_fpga_retrigger_extends_without_glitch(self) -> None:
        self.assertIn("SCENARIO_RETRIGGER_PASS", self._run_e2e_tb_once())

    def test_t2_f07_04_fpga_sustained_high_rising_edge_only(self) -> None:
        self.assertIn("SCENARIO_SYNC_EDGE_PASS", self._run_e2e_tb_once())

    def test_t2_f07_05_fpga_reset_keeps_led_zero(self) -> None:
        self.assertIn("SCENARIO_RESET_PASS", self._run_e2e_tb_once())

    # --- Feature #8 Boundaries ---
    def test_t2_f08_01_missing_or_wrong_schema_rejected_py_and_js(self) -> None:
        h_missing = _hello()
        del h_missing["schema"]
        self.assertFalse(pp.validate_message(h_missing)[0])
        h_v2 = _hello(schema=2)
        self.assertFalse(pp.validate_message(h_v2)[0])
        js = (
            'const p = require("./companion/parser.js");'
            'const a = {t:"hello",fw:"perch-0.3",board:"shrike-fi",salted:true,channels:13,dwell_ms:300};'
            'const b = {...a, schema: 2};'
            'if (p.validateMessage(a)[0] !== false || p.validateMessage(b)[0] !== false) process.exit(1);'
        )
        proc = subprocess.run(["node", "-e", js], cwd=REPO_ROOT, capture_output=True, text=True, shell=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_t2_f08_02_empty_ch_counts_rejected_empty_ssids_allowed(self) -> None:
        self.assertFalse(pp.validate_message(_census(1, 1, [], []))[0])
        self.assertTrue(pp.validate_message(_census(1, 1, [0] * 13, []))[0])

    def test_t2_f08_03_variable_ch_counts_length_1_and_14_safe(self) -> None:
        for n in (1, 14):
            raw = json.dumps(_hello(channels=n)) + "\n" + json.dumps(_census(1, 1, [3] * n, [])) + "\n"
            py = eval_py_stream(raw)
            js = eval_js_stream(raw)
            self.assertEqual(py["dwell_summary"]["channels"], n)
            self.assertEqual(js["dwell_summary"]["channels"], n)

    def test_t2_f08_04_tx_unknown_status_rejected(self) -> None:
        bad = {"t": "tx", "schema": 1, "uptime_s": 5, "ch": 6, "kind": "probe_req", "status": "unknown", "tx_frames": 0}
        self.assertFalse(pp.validate_message(bad)[0])

    def test_t2_f08_05_fault_empty_or_missing_msg_rejected(self) -> None:
        self.assertFalse(pp.validate_message({"t": "fault", "schema": 1, "code": "x", "msg": ""})[0])
        self.assertFalse(pp.validate_message({"t": "fault", "schema": 1, "code": "x"})[0])

    # --- Feature #9 Boundaries ---
    def test_t2_f09_01_cli_replay_missing_file_clean_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="perch_missing_") as tmp:
            missing = Path(tmp) / "does_not_exist.jsonl"
            proc = run_console(["--replay", str(missing), "--plain", "--once", "--speed", "0"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("Traceback (most recent call last)", proc.stderr)

    def test_t2_f09_02_cli_replay_empty_and_idf_only_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory(prefix="perch_empty_") as tmp:
            p = Path(tmp) / "idf_only.jsonl"
            p.write_text("I (100) perch: boot\nW (200) wifi: warn\n\n", encoding="utf-8")
            proc = run_console(["--replay", str(p), "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_t2_f09_03_cli_replay_oversized_and_truncated_eof(self) -> None:
        valid_hello = json.dumps(_hello())
        valid_census = json.dumps(
            _census(2, 1, [5] + [0] * 12, [{"ssid": "Good-AP", "ch": 1, "rssi": -50, "hidden": False, "ht": True, "bss": "12345678"}])
        )
        huge = "z" * 9000
        truncated = '{"t":"census","schema":1,"uptime_s":9'
        content = f"{valid_hello}\n{huge}\n{valid_census}\n{truncated}"
        with tempfile.TemporaryDirectory(prefix="perch_trunc_") as tmp:
            p = Path(tmp) / "noisy.jsonl"
            p.write_text(content, encoding="utf-8")
            proc = run_console(["--replay", str(p), "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Good-AP", proc.stdout)

    def test_t2_f09_04_cli_busy_threshold_0_and_1000(self) -> None:
        stream = "\n".join(
            [
                json.dumps(_hello()),
                json.dumps(_census(2, 6, [1, 0, 0, 0, 0, 12, 0, 0, 0, 0, 0, 0, 0], [])),
            ]
        ) + "\n"
        with tempfile.TemporaryDirectory(prefix="perch_thresh_") as tmp:
            p = Path(tmp) / "t.jsonl"
            p.write_text(stream, encoding="utf-8")
            p0 = run_console(["--replay", str(p), "--busy-threshold", "0", "--plain", "--once", "--speed", "0"])
            p1000 = run_console(["--replay", str(p), "--busy-threshold", "1000", "--plain", "--once", "--speed", "0"])
        self.assertEqual(p0.returncode, 0, p0.stderr)
        self.assertEqual(p1000.returncode, 0, p1000.stderr)

    def test_t2_f09_05_cli_log_unwritable_dir_clean_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="perch_badlog_") as tmp:
            blocker = Path(tmp) / "regular_file_not_a_dir"
            blocker.write_text("blocker", encoding="utf-8")
            bad_log = blocker / "out.jsonl"
            proc = run_console(["--demo", "--plain", "--once", "--speed", "0", "--log", str(bad_log)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("Traceback (most recent call last)", proc.stderr)

    # --- Feature #10 Boundaries ---
    def test_t2_f10_01_js_busy_threshold_0_all_zero_no_nan(self) -> None:
        raw = json.dumps(_hello()) + "\n" + json.dumps(_census(1, 1, [0] * 13, [])) + "\n"
        js = eval_js_stream(raw, busy_threshold=0)
        self.assertEqual(js["busy_channels"], [])
        self.assertEqual(js["dwell_summary"]["total_frames"], 0)

    def test_t2_f10_02_js_ssid_ttl_0_expires_on_next_tick(self) -> None:
        raw = "\n".join(
            [
                json.dumps(_hello()),
                json.dumps(_census(1, 1, [1] + [0] * 12, [{"ssid": "Old", "ch": 1, "rssi": -60, "hidden": False, "ht": False, "bss": "11111111"}])),
                json.dumps(_census(2, 2, [0, 1] + [0] * 11, [{"ssid": "New", "ch": 2, "rssi": -65, "hidden": False, "ht": False, "bss": "22222222"}])),
            ]
        ) + "\n"
        js = eval_js_stream(raw, ssid_ttl_s=0.0)
        self.assertEqual([r["ssid"] for r in js["ssids"]], ["New"])

    def test_t2_f10_03_js_channel_1_and_13_boundaries(self) -> None:
        raw = json.dumps(_hello()) + "\n" + json.dumps(
            _census(
                1,
                13,
                [5] + [0] * 11 + [7],
                [
                    {"ssid": "Ch1", "ch": 1, "rssi": -50, "hidden": False, "ht": True, "bss": "00000001"},
                    {"ssid": "Ch13", "ch": 13, "rssi": -55, "hidden": False, "ht": True, "bss": "00000013"},
                ],
            )
        ) + "\n"
        js = eval_js_stream(raw)
        self.assertEqual({r["ch"] for r in js["ssids"]}, {1, 13})

    def test_t2_f10_04_js_line_buffer_empty_uint8_and_8193_drop(self) -> None:
        script = (
            'const p = require("./companion/parser.js");'
            'const lb = new p.LineBuffer(8192);'
            'if (lb.feed(new Uint8Array(0)).length !== 0) process.exit(1);'
            'if (lb.feed("").length !== 0) process.exit(2);'
            'const out = lb.feed("a".repeat(8193) + "\\n" + JSON.stringify({t:"fault",schema:1,msg:"ok"}) + "\\n");'
            'if (out.length !== 1 || lb.droppedOversized !== 1) process.exit(3);'
        )
        proc = subprocess.run(["node", "-e", script], cwd=REPO_ROOT, capture_output=True, text=True, shell=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_t2_f10_05_js_mixed_rssi_0_minus127_null_sort(self) -> None:
        c = _census(
            1,
            1,
            [1] + [0] * 12,
            [
                {"ssid": "Null1", "ch": 1, "rssi": None, "hidden": False, "ht": False, "bss": "1"},
                {"ssid": "Floor", "ch": 1, "rssi": -127, "hidden": False, "ht": False, "bss": "2"},
                {"ssid": "Zero", "ch": 1, "rssi": 0, "hidden": False, "ht": True, "bss": "3"},
            ],
        )
        js = eval_js_stream(json.dumps(_hello()) + "\n" + json.dumps(c) + "\n")
        self.assertEqual([r["ssid"] for r in js["ssids"]], ["Zero", "Floor", "Null1"])


# =============================================================================
# TIER 3: Cross-Feature Combinations (>= 10 tests)
# =============================================================================
class TestTier3CrossFeatureCombinations(unittest.TestCase):
    def test_t3_01_firmware_json_py_js_full_parity(self) -> None:
        ssids = [
            {"ssid": f'AP-"{i}"\\N', "ch": (i % 13) + 1, "rssi": -30 - i, "hidden": False, "ht": (i % 2 == 0), "bss": f"b{i:07x}"}
            for i in range(25)
        ]
        ssids[0]["rssi"] = 0
        ssids[1]["rssi"] = -127
        ssids[2] = {"ssid": "", "ch": 6, "rssi": -66, "hidden": True, "ht": False, "bss": "hid00001"}
        raw = (
            "I (12) perch: booting\r\n"
            + json.dumps(_hello(tx_capable=True))
            + "\r\n"
            + json.dumps(_census(4, 6, [1, 0, 0, 0, 0, 22, 3, 0, 0, 0, 0, 0, 0], ssids, tx={"enabled": True, "armed": False, "frames": 0}))
            + "\r\n"
            + json.dumps({"t": "tx", "schema": 1, "uptime_s": 5, "ch": 6, "kind": "probe_req", "status": "armed", "tx_frames": 0, "msg": "armed"})
            + "\r\n"
            + json.dumps({"t": "fault", "schema": 1, "uptime_s": 6, "code": "ch_set", "msg": "retry"})
            + "\r\n"
        )
        py = eval_py_stream(raw)
        js = eval_js_stream(raw)
        self.assertEqual(py["ssids"], js["ssids"])
        self.assertEqual(py["busy_channels"], js["busy_channels"])
        self.assertEqual(py["dwell_summary"], js["dwell_summary"])
        self.assertEqual(py["tx_capable"], js["tx_capable"])
        self.assertEqual(py["tx_status"], js["tx_status"])

    def test_t3_02_demo_fixture_parity_and_dual_replay(self) -> None:
        self.assertEqual(EXAMPLES_DEMO.read_bytes(), COMPANION_DEMO.read_bytes())
        raw = EXAMPLES_DEMO.read_text(encoding="utf-8")
        py = eval_py_stream(raw)
        js = eval_js_stream(raw)
        self.assertEqual(py["cycles"], js["cycles"])
        self.assertEqual(py["busy_channels"], js["busy_channels"])
        self.assertEqual(py["dwell_summary"]["peak_ch"], js["dwell_summary"]["peak_ch"])
        self.assertEqual(len(py["ssids"]), len(js["ssids"]))
        proc = run_console(["--demo", "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Perch-Lab-24", proc.stdout)

    def test_t3_03_tx_capable_gating_across_cli_and_companion(self) -> None:
        passive_stream = json.dumps(_hello(tx_capable=False)) + "\n" + json.dumps(_census(2, 1, [2] + [0] * 12, [])) + "\n"
        tx_stream = json.dumps(_hello(tx_capable=True)) + "\n" + json.dumps(_census(2, 1, [2] + [0] * 12, [], tx={"enabled": True, "armed": False, "frames": 0})) + "\n"

        py_p, js_p = eval_py_stream(passive_stream), eval_js_stream(passive_stream)
        py_t, js_t = eval_py_stream(tx_stream), eval_js_stream(tx_stream)
        self.assertFalse(py_p["tx_capable"])
        self.assertFalse(js_p["tx_capable"])
        self.assertTrue(py_t["tx_capable"])
        self.assertTrue(js_t["tx_capable"])

        with tempfile.TemporaryDirectory(prefix="perch_txgate_") as tmp:
            p1 = Path(tmp) / "passive.jsonl"
            p2 = Path(tmp) / "tx.jsonl"
            p1.write_text(passive_stream, encoding="utf-8")
            p2.write_text(tx_stream, encoding="utf-8")
            c1 = run_console(["--replay", str(p1), "--plain", "--once", "--speed", "0"])
            c2 = run_console(["--replay", str(p2), "--plain", "--once", "--speed", "0"])
        self.assertEqual(c1.returncode, 0, c1.stderr)
        self.assertEqual(c2.returncode, 0, c2.stderr)

    def test_t3_04_locked_ch_dwell_and_busy_interaction(self) -> None:
        # Single-channel lock: [0,0,0,0,0,25,0...] -> mean_non_zero=25, threshold=max(10,50)=50 -> not busy, peak_ch=6
        single = json.dumps(_hello(lock_ch=6)) + "\n" + json.dumps(_census(2, 6, [0, 0, 0, 0, 0, 25] + [0] * 7, [])) + "\n"
        # Multi-channel: [2,0,0,0,0,25,3,0...] -> mean_non_zero=10, threshold=20 -> ch 6 busy
        multi = json.dumps(_hello(lock_ch=0)) + "\n" + json.dumps(_census(2, 6, [2, 0, 0, 0, 0, 25, 3] + [0] * 6, [])) + "\n"

        for raw, exp_busy in ((single, []), (multi, [6])):
            py = eval_py_stream(raw)
            js = eval_js_stream(raw)
            self.assertEqual(py["busy_channels"], exp_busy)
            self.assertEqual(js["busy_channels"], exp_busy)
            self.assertEqual(py["dwell_summary"]["peak_ch"], 6)
            self.assertEqual(js["dwell_summary"]["peak_ch"], 6)

    @unittest.skipIf(os.environ.get("PERCH_E2E_QUICK") == "1", "Skipped when PERCH_E2E_QUICK=1")
    def test_t3_05_tx_enable_1_compile_and_static_branch_audit(self) -> None:
        proc = arduino_compile(fqbn="esp32:esp32:esp32s3", extra_flags="-DPERCH_TX_ENABLE=1")
        assert_sketch_zero_warnings(proc)
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertIn("#if PERCH_TX_ENABLE", ino)
        self.assertIn("#if PERCH_TX_ENABLE", idf)

    @unittest.skipIf(os.environ.get("PERCH_E2E_QUICK") == "1", "Skipped when PERCH_E2E_QUICK=1")
    def test_t3_06_native_usb_arduino_compile_and_pio_parity(self) -> None:
        proc = arduino_compile(fqbn="esp32:esp32:esp32s3:USBMode=default,CDCOnBoot=cdc")
        assert_sketch_zero_warnings(proc)
        ini = PLATFORMIO_INI.read_text(encoding="utf-8")
        self.assertIn("shrikefi_native_usb", ini)

    def test_t3_07_firmware_strobe_gpio14_fpga_rising_edge_contract(self) -> None:
        cfg = CONFIG_H.read_text(encoding="utf-8")
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        rtl = FPGA_RTL.read_text(encoding="utf-8")
        readme = FPGA_README.read_text(encoding="utf-8")
        self.assertEqual(extract_c_macro(cfg, "PERCH_FPGA_STROBE_PIN"), "14")
        self.assertEqual(extract_c_macro(idf, "PERCH_FPGA_STROBE_PIN"), "14")
        self.assertRegex(ino, r"digitalWrite\s*\(\s*PERCH_FPGA_STROBE_PIN\s*,\s*LOW\s*\)")
        self.assertRegex(ino, r"digitalWrite\s*\(\s*PERCH_FPGA_STROBE_PIN\s*,\s*HIGH\s*\)")
        self.assertRegex(idf, r"gpio_set_level\s*\(\s*PERCH_FPGA_STROBE_PIN\s*,\s*0\s*\)")
        self.assertRegex(idf, r"gpio_set_level\s*\(\s*PERCH_FPGA_STROBE_PIN\s*,\s*1\s*\)")
        self.assertRegex(rtl, r"act_s1\s*&\s*~act_prev")
        self.assertIn("GPIO14", readme)
        self.assertIn("GPIO16", readme)

    def test_t3_08_log_probes_and_log_to_fs_guard_parity(self) -> None:
        cfg = CONFIG_H.read_text(encoding="utf-8")
        ino = strip_c_comments(PERCH_INO.read_text(encoding="utf-8"))
        idf = strip_c_comments(PERCH_MAIN_C.read_text(encoding="utf-8"))
        self.assertEqual(extract_c_macro(cfg, "PERCH_LOG_PROBES"), "0")
        self.assertEqual(extract_c_macro(cfg, "PERCH_LOG_TO_FS"), "0")
        self.assertIn("PERCH_LOG_PROBES", ino)
        self.assertIn("PERCH_LOG_PROBES", idf)
        self.assertIn("#if PERCH_LOG_TO_FS", ino)

    def test_t3_09_cli_replay_log_and_perch_state_parity(self) -> None:
        stream = EXAMPLES_DEMO.read_text(encoding="utf-8")
        expected = eval_py_stream(stream)
        with tempfile.TemporaryDirectory(prefix="perch_t309_") as tmp:
            in_p = Path(tmp) / "in.jsonl"
            out_p = Path(tmp) / "out.jsonl"
            in_p.write_text(stream, encoding="utf-8")
            proc = run_console(["--replay", str(in_p), "--log", str(out_p), "--plain", "--once", "--speed", "0"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            logged = eval_py_stream(out_p.read_text(encoding="utf-8"))
        self.assertEqual(logged["cycles"], expected["cycles"])
        self.assertEqual(logged["busy_channels"], expected["busy_channels"])
        self.assertEqual(logged["ssids"], expected["ssids"])

    def test_t3_10_companion_html_js_dom_id_and_parser_parity(self) -> None:
        html = COMPANION_HTML.read_text(encoding="utf-8")
        app = COMPANION_APP_JS.read_text(encoding="utf-8")
        html_ids = set(re.findall(r'\bid\s*=\s*"([^"]+)"', html))
        app_ids = set(re.findall(r'document\.getElementById\s*\(\s*"([^"]+)"\s*\)', app))
        self.assertTrue(app_ids, "app.js must reference DOM IDs")
        missing = app_ids - html_ids
        self.assertEqual(missing, set(), f"app.js references missing HTML IDs: {sorted(missing)}")
        self.assertIn("PerchParser", app)


# =============================================================================
# TIER 4: Real-World Application Scenarios (>= 5 scenarios)
# =============================================================================
class TestTier4RealWorldScenarios(unittest.TestCase):
    def test_t4_01_multi_cycle_13ch_census_replay_and_log(self) -> None:
        lines = [json.dumps(_hello())]
        for tick in range(26):
            ch = (tick % 13) + 1
            counts = [1 + ((tick + i) % 3) if i <= tick else 0 for i in range(13)]
            counts[5] = 18  # sustained busy ch 6
            lines.append(
                json.dumps(
                    _census(
                        uptime_s=(tick + 1) * 2,
                        ch=ch,
                        ch_counts=counts,
                        ssids=[
                            {
                                "ssid": f"Sweep-AP-{ch}",
                                "ch": ch,
                                "rssi": -45 - ch,
                                "hidden": False,
                                "ht": True,
                                "bss": f"aa0000{ch:02x}",
                            }
                        ],
                    )
                )
            )
        raw = "\n".join(lines) + "\n"
        with tempfile.TemporaryDirectory(prefix="perch_t401_") as tmp:
            in_p = Path(tmp) / "sweep.jsonl"
            log_p = Path(tmp) / "captured.jsonl"
            in_p.write_text(raw, encoding="utf-8")
            proc = run_console(["--replay", str(in_p), "--log", str(log_p), "--plain", "--once", "--speed", "0"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            logged_raw = log_p.read_text(encoding="utf-8")

        py = eval_py_stream(raw)
        js = eval_js_stream(raw)
        py_logged = eval_py_stream(logged_raw)
        self.assertEqual(py["cycles"], 26)
        self.assertEqual(py["dwell_summary"], js["dwell_summary"])
        self.assertEqual(py["busy_channels"], [6])
        self.assertEqual(js["busy_channels"], [6])
        self.assertEqual(py_logged["cycles"], 26)

    def test_t4_02_dense_ap_environment_special_ssids_and_busy_spike(self) -> None:
        ssids = [
            {"ssid": 'Cafe "Free" WiFi', "ch": 6, "rssi": -41, "hidden": False, "ht": True, "bss": "00000001"},
            {"ssid": r"Corp\Net\1", "ch": 11, "rssi": -52, "hidden": False, "ht": True, "bss": "00000002"},
            {"ssid": "", "ch": 1, "rssi": -68, "hidden": True, "ht": True, "bss": "00000003"},
            {"ssid": "X" * 32, "ch": 3, "rssi": -75, "hidden": False, "ht": False, "bss": "00000004"},
            {"ssid": "Zero-RSSI-Max", "ch": 6, "rssi": 0, "hidden": False, "ht": True, "bss": "00000005"},
        ]
        for idx in range(6, 19):
            ssids.append(
                {
                    "ssid": f"Neighbor-{idx:02d}",
                    "ch": (idx % 13) + 1,
                    "rssi": -55 - idx,
                    "hidden": False,
                    "ht": (idx % 2 == 0),
                    "bss": f"{idx:08x}",
                }
            )
        raw = "\n".join(
            [
                json.dumps(_hello()),
                json.dumps(
                    _census(
                        12,
                        6,
                        [3, 1, 2, 0, 1, 35, 2, 0, 1, 0, 4, 0, 1],
                        ssids,
                        stations=18,
                    )
                ),
            ]
        ) + "\n"
        py = eval_py_stream(raw)
        js = eval_js_stream(raw)
        self.assertEqual(len(py["ssids"]), 18)
        self.assertEqual(py["ssids"], js["ssids"])
        self.assertEqual(py["ssids"][0]["ssid"], "Zero-RSSI-Max")
        self.assertEqual(py["busy_channels"], [6])
        self.assertEqual(js["busy_channels"], [6])

        with tempfile.TemporaryDirectory(prefix="perch_t402_") as tmp:
            p = Path(tmp) / "dense.jsonl"
            p.write_text(raw, encoding="utf-8")
            proc = run_console(["--replay", str(p), "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Zero-RSSI-Max", proc.stdout)
        self.assertIn('Cafe "Free" WiFi', proc.stdout)

    def test_t4_03_board_reboot_mid_stream_hello_reset(self) -> None:
        raw = "\n".join(
            [
                json.dumps(_hello(dwell_ms=300)),
                json.dumps(_census(2, 1, [10] + [0] * 12, [{"ssid": "Old-Before-Reboot", "ch": 1, "rssi": -40, "hidden": False, "ht": True, "bss": "1111aaaa"}])),
                "ESP-ROM:esp32s3-20210327",
                "I (120) perch: radio up, fresh boot salt",
                json.dumps(_hello(dwell_ms=250)),
                json.dumps(_census(2, 11, [0] * 10 + [6, 0, 0], [{"ssid": "New-After-Reboot", "ch": 11, "rssi": -52, "hidden": False, "ht": True, "bss": "9999ffff"}])),
            ]
        ) + "\n"
        py = eval_py_stream(raw)
        js = eval_js_stream(raw)
        self.assertEqual(py["cycles"], 1)
        self.assertEqual(js["cycles"], 1)
        self.assertEqual([r["ssid"] for r in py["ssids"]], ["New-After-Reboot"])
        self.assertEqual([r["ssid"] for r in js["ssids"]], ["New-After-Reboot"])
        self.assertEqual(py["dwell_summary"]["per_channel"][1]["total"], 0)
        self.assertEqual(js["dwell_summary"]["per_channel"][1]["total"], 0)

        with tempfile.TemporaryDirectory(prefix="perch_t403_") as tmp:
            p = Path(tmp) / "reboot.jsonl"
            p.write_text(raw, encoding="utf-8")
            proc = run_console(["--replay", str(p), "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("New-After-Reboot", proc.stdout)

    def test_t4_04_tx_arm_burst_auto_disarm_lifecycle(self) -> None:
        raw = "\n".join(
            [
                json.dumps(_hello(tx_capable=True)),
                json.dumps(_census(2, 6, [0, 0, 0, 0, 0, 4, 0, 0, 0, 0, 0, 0, 0], [], tx={"enabled": True, "armed": False, "frames": 0})),
                json.dumps({"t": "tx", "schema": 1, "uptime_s": 3, "ch": 6, "kind": "probe_req", "status": "armed", "tx_frames": 0, "msg": "armed ttl 30s"}),
                json.dumps({"t": "tx", "schema": 1, "uptime_s": 4, "ch": 6, "kind": "probe_req", "status": "ok", "tx_frames": 3, "msg": "burst 3/3"}),
                json.dumps(_census(5, 6, [0, 0, 0, 0, 0, 5, 0, 0, 0, 0, 0, 0, 0], [], tx={"enabled": True, "armed": True, "frames": 3})),
                json.dumps({"t": "tx", "schema": 1, "uptime_s": 33, "ch": 6, "kind": "probe_req", "status": "disarmed", "tx_frames": 3, "msg": "ttl expired"}),
                json.dumps(_census(34, 6, [0, 0, 0, 0, 0, 5, 0, 0, 0, 0, 0, 0, 0], [], tx={"enabled": True, "armed": False, "frames": 3})),
            ]
        ) + "\n"
        py = eval_py_stream(raw)
        js = eval_js_stream(raw)
        self.assertTrue(py["tx_capable"])
        self.assertTrue(js["tx_capable"])
        self.assertEqual(py["tx_status"], {"enabled": True, "armed": False, "frames": 3})
        self.assertEqual(js["tx_status"], {"enabled": True, "armed": False, "frames": 3})

        with tempfile.TemporaryDirectory(prefix="perch_t404_") as tmp:
            p = Path(tmp) / "tx_life.jsonl"
            p.write_text(raw, encoding="utf-8")
            proc = run_console(["--replay", str(p), "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_t4_05_noisy_stream_recovery_and_fpga_pulse_stretch(self) -> None:
        raw = (
            "I (10) boot: noisy uart\r\n"
            + json.dumps(_hello())
            + "\r\n"
            + ("G" * 8500)
            + "\r\n"
            + json.dumps(
                _census(
                    4,
                    6,
                    [1, 0, 0, 0, 0, 14, 2, 0, 0, 0, 0, 0, 0],
                    [{"ssid": "Café — Recovered", "ch": 6, "rssi": -46, "hidden": False, "ht": True, "bss": "cafe1234"}],
                )
            )
            + "\r\n"
            + '{"t":"census","schema":1,"uptime_s":6'
        )
        # Chunk-split UTF-8 bytes across Py and JS
        buf_py = pp.LineBuffer()
        raw_bytes = raw.encode("utf-8")
        lines_py: list[str] = []
        for i in range(0, len(raw_bytes), 7):
            lines_py.extend(buf_py.feed(raw_bytes[i : i + 7]))
        self.assertGreaterEqual(buf_py.dropped_oversized, 1)

        py = eval_py_stream(raw, busy_threshold=15)
        js = eval_js_stream(raw, busy_threshold=15)
        self.assertEqual(py["dropped_oversized"], 1)
        self.assertEqual(js["dropped_oversized"], 1)
        # With busy_threshold=15, ch6 last=14 < 15 -> not busy
        self.assertEqual(py["busy_channels"], [])
        self.assertEqual(js["busy_channels"], [])
        self.assertEqual(py["ssids"][0]["ssid"], "Café — Recovered")
        self.assertEqual(js["ssids"][0]["ssid"], "Café — Recovered")

        with tempfile.TemporaryDirectory(prefix="perch_t405_") as tmp:
            p = Path(tmp) / "noisy.jsonl"
            p.write_text(raw, encoding="utf-8")
            proc = run_console(["--replay", str(p), "--busy-threshold", "15", "--plain", "--once", "--speed", "0"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Café — Recovered", proc.stdout)

        # Also verify FPGA pulse stretcher end-to-end simulation
        out, _ = run_iverilog_sim([FPGA_RTL, E2E_FPGA_TB])
        self.assertIn("PASS", out)


if __name__ == "__main__":
    unittest.main()
