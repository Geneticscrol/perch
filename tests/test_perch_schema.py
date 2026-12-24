"""Unit and schema:1 validation tests for host/perch_parser.py and demo JSONL fixtures."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOST_DIR = REPO_ROOT / "host"
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import perch_parser as pp  # noqa: E402


def make_hello(**overrides):
    msg = {
        "t": "hello",
        "schema": 1,
        "fw": "perch-0.3",
        "board": "shrike-fi",
        "salted": True,
        "channels": 13,
        "dwell_ms": 300,
        "lock_ch": 0,
        "fpga_strobe": True,
        "log_to_fs": False,
        "tx_capable": False,
    }
    msg.update(overrides)
    return msg


def make_census(**overrides):
    msg = {
        "t": "census",
        "schema": 1,
        "uptime_s": 10,
        "ch": 6,
        "dwell_ms": 300,
        "mgmt_rate": 12.5,
        "beacons": 8,
        "probes": 3,
        "other_mgmt": 1,
        "stations": 5,
        "ch_counts": [0, 0, 0, 0, 0, 12, 0, 0, 0, 0, 0, 0, 0],
        "ssids": [
            {
                "ssid": "Lab-AP",
                "ch": 6,
                "rssi": -48,
                "hidden": False,
                "ht": True,
                "bss": "a1b2c3d4",
            }
        ],
    }
    msg.update(overrides)
    return msg


def make_tx(**overrides):
    msg = {
        "t": "tx",
        "schema": 1,
        "uptime_s": 15,
        "ch": 6,
        "kind": "probe_req",
        "status": "ok",
        "tx_frames": 1,
        "msg": "burst 1/3",
    }
    msg.update(overrides)
    return msg


def make_fault(**overrides):
    msg = {
        "t": "fault",
        "schema": 1,
        "uptime_s": 1,
        "code": "ch_set",
        "msg": "esp_wifi_set_channel failed",
    }
    msg.update(overrides)
    return msg


class TestConstantsAndFixtures(unittest.TestCase):
    def test_contract_constants(self) -> None:
        self.assertEqual(pp.SCHEMA_VERSION, 1)
        self.assertEqual(pp.DEFAULT_BUSY_THRESHOLD, 10)

    def test_demo_fixtures_exist_and_have_exact_parity(self) -> None:
        examples_path = REPO_ROOT / "examples" / "demo_census.jsonl"
        companion_path = REPO_ROOT / "companion" / "demo.jsonl"
        self.assertTrue(examples_path.is_file(), f"Missing {examples_path}")
        self.assertTrue(companion_path.is_file(), f"Missing {companion_path}")

        examples_bytes = examples_path.read_bytes()
        companion_bytes = companion_path.read_bytes()
        self.assertGreater(len(examples_bytes), 0)
        self.assertEqual(examples_bytes, companion_bytes, "Demo JSONL fixtures must match byte-for-byte")

        examples_lines = [
            json.loads(line)
            for line in examples_bytes.decode("utf-8").splitlines()
            if line.strip()
        ]
        companion_lines = [
            json.loads(line)
            for line in companion_bytes.decode("utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(examples_lines, companion_lines)
        self.assertGreaterEqual(len(examples_lines), 2)
        self.assertEqual(examples_lines[0]["t"], "hello")
        self.assertEqual(examples_lines[0]["schema"], 1)
        self.assertEqual(examples_lines[0]["fw"], "perch-0.3")

    def test_demo_fixtures_validate_and_ingest_cleanly(self) -> None:
        demo_path = REPO_ROOT / "examples" / "demo_census.jsonl"
        raw_lines = demo_path.read_text(encoding="utf-8").splitlines()
        self.assertTrue(raw_lines)

        buf = pp.LineBuffer()
        fed_lines = buf.feed(demo_path.read_bytes() + b"\n")
        self.assertEqual(len(fed_lines), len([l for l in raw_lines if l.strip()]))

        state = pp.PerchState()
        census_count = 0
        for idx, line in enumerate(fed_lines):
            obj = pp.parse_json_line(line)
            self.assertIsNotNone(obj, f"Line {idx + 1} failed to parse")
            ok, reason = pp.validate_message(obj)
            self.assertTrue(ok, f"Line {idx + 1} failed validation: {reason}")
            self.assertEqual(obj.get("schema"), 1)
            self.assertTrue(state.ingest(obj, now=float(idx)))
            if obj["t"] == "census":
                census_count += 1
                self.assertEqual(len(obj["ch_counts"]), 13)

        self.assertGreaterEqual(census_count, 1)
        summary = state.dwell_summary()
        self.assertEqual(summary["cycles"], census_count)
        self.assertIsNotNone(summary["peak_ch"])
        self.assertGreater(len(state.sorted_ssids(now=float(len(fed_lines)))), 0)


class TestLineBuffer(unittest.TestCase):
    def test_cross_read_partial_chunks_and_utf8_split(self) -> None:
        buf = pp.LineBuffer()
        payload = '{"t":"fault","schema":1,"uptime_s":1,"code":"utf8","msg":"Café — Lab"}\n'.encode("utf-8")
        emitted: list[str] = []
        # Feed 1 byte at a time to split both JSON tokens and multi-byte UTF-8 sequences
        for i in range(len(payload)):
            emitted.extend(buf.feed(payload[i : i + 1]))
        self.assertEqual(len(emitted), 1)
        obj = pp.parse_json_line(emitted[0])
        self.assertIsNotNone(obj)
        self.assertEqual(obj["msg"], "Café — Lab")

    def test_crlf_lf_mixed_and_blank_lines(self) -> None:
        buf = pp.LineBuffer()
        out = buf.feed('{"t":"fault","schema":1,"msg":"a"}\r\n\r\n\n{"t":"fault","schema":1,"msg":"b"}\n')
        self.assertEqual(
            out,
            [
                '{"t":"fault","schema":1,"msg":"a"}',
                '{"t":"fault","schema":1,"msg":"b"}',
            ],
        )

    def test_str_bytes_and_invalid_utf8_replacement(self) -> None:
        buf = pp.LineBuffer()
        out_bytes = buf.feed(b'{"t":"fault","schema":1,"msg":"\xff\xfe"}\n')
        self.assertEqual(len(out_bytes), 1)
        self.assertIn("\ufffd", out_bytes[0])
        out_str = buf.feed('{"t":"fault","schema":1,"msg":"ok"}\n')
        self.assertEqual(len(out_str), 1)
        with self.assertRaises(TypeError):
            buf.feed(12345)  # type: ignore[arg-type]

    def test_oversized_line_drop_and_recovery(self) -> None:
        buf = pp.LineBuffer(max_len=8192)
        huge = ("x" * 9000) + "\n"
        valid = '{"t":"fault","schema":1,"msg":"recovered"}\n'
        self.assertEqual(buf.feed(huge[:4000]), [])
        self.assertEqual(buf.feed(huge[4000:8500]), [])
        # Completing the oversized line and sending a valid line must drop the huge one and emit valid
        out = buf.feed(huge[8500:] + valid)
        self.assertEqual(out, [valid.strip()])
        self.assertGreaterEqual(buf.dropped_oversized, 1)

        # Also check single-feed oversized line with newline
        buf2 = pp.LineBuffer(max_len=8192)
        out2 = buf2.feed(("y" * 8193) + "\n" + valid)
        self.assertEqual(out2, [valid.strip()])
        self.assertEqual(buf2.dropped_oversized, 1)


class TestParseJsonLine(unittest.TestCase):
    def test_esp_idf_prefixes_and_non_json_ignored(self) -> None:
        for line in (
            "",
            "   ",
            "I (1234) perch: radio up, promiscuous",
            "W (42) wifi: beacon timeout",
            "E (99) perch: set_channel failed",
            "D (5) nvs: init",
            "V (1) heap: ok",
            "booting esp32s3...",
        ):
            self.assertIsNone(pp.parse_json_line(line))

    def test_leading_garbage_recovery(self) -> None:
        obj = pp.parse_json_line('junk_prefix: {"t":"hello","schema":1}')
        self.assertEqual(obj, {"t": "hello", "schema": 1})

    def test_malformed_and_non_dict_json(self) -> None:
        for line in (
            '{"t":"census",',
            "[1, 2, 3]",
            '"just a string"',
            "12345",
            "null",
            "true",
        ):
            self.assertIsNone(pp.parse_json_line(line))

    def test_escaped_quotes_and_backslashes_in_ssid(self) -> None:
        raw = '{"t":"census","schema":1,"ssids":[{"ssid":"Cafe \\"Free\\" \\\\ Lab"}]}'
        obj = pp.parse_json_line(raw)
        self.assertIsNotNone(obj)
        self.assertEqual(obj["ssids"][0]["ssid"], 'Cafe "Free" \\ Lab')


class TestValidateMessage(unittest.TestCase):
    def test_valid_hello_census_tx_fault(self) -> None:
        self.assertEqual(pp.validate_message(make_hello()), (True, ""))
        self.assertEqual(pp.validate_message(make_census()), (True, ""))
        self.assertEqual(
            pp.validate_message(
                make_census(tx={"enabled": True, "armed": False, "frames": 2})
            ),
            (True, ""),
        )
        for status in ("ok", "armed", "disarmed", "blocked", "error"):
            ok, reason = pp.validate_message(make_tx(status=status))
            self.assertTrue(ok, f"status={status} rejected: {reason}")
        self.assertEqual(pp.validate_message(make_fault()), (True, ""))

    def test_wrong_or_missing_schema_rejected(self) -> None:
        for bad_schema in (0, 2, "1", True, None):
            ok, _ = pp.validate_message(make_hello(schema=bad_schema))
            self.assertFalse(ok, f"schema={bad_schema!r} should be rejected")

        missing_hello = make_hello()
        del missing_hello["schema"]
        ok_missing, _ = pp.validate_message(missing_hello)
        self.assertFalse(ok_missing, "Message missing schema:1 must be rejected under schema:1 contract")

        missing_census = make_census()
        del missing_census["schema"]
        self.assertFalse(pp.validate_message(missing_census)[0])

    def test_unknown_type_and_invalid_fields_rejected(self) -> None:
        for bad_t in ("hop", "unknown", "", None, 123):
            ok, _ = pp.validate_message({"t": bad_t, "schema": 1})
            self.assertFalse(ok)

        self.assertFalse(pp.validate_message([])[0])  # type: ignore[arg-type]
        self.assertFalse(pp.validate_message(make_tx(status="pending"))[0])
        self.assertFalse(pp.validate_message(make_tx(kind=""))[0])
        self.assertFalse(pp.validate_message(make_census(ch_counts=[]))[0])
        self.assertFalse(pp.validate_message(make_census(ch_counts=[-1]))[0])
        self.assertFalse(pp.validate_message(make_census(ssids="bad"))[0])
        self.assertFalse(pp.validate_message(make_fault(msg=""))[0])

    def test_forward_compat_extra_fields_accepted(self) -> None:
        hello = make_hello(future_field="v2", extra_num=42)
        census = make_census(
            future_metric=99.9,
            ssids=[
                {
                    "ssid": "AP",
                    "ch": 1,
                    "rssi": -50,
                    "hidden": False,
                    "ht": True,
                    "bss": "00112233",
                    "he": True,
                }
            ],
        )
        tx = make_tx(seq=7)
        fault = make_fault(detail={"subcode": 3})
        for msg in (hello, census, tx, fault):
            ok, reason = pp.validate_message(msg)
            self.assertTrue(ok, f"Forward-compat extra fields rejected: {reason}")


class TestPerchState(unittest.TestCase):
    def test_hello_resets_accumulated_state(self) -> None:
        st = pp.PerchState()
        self.assertTrue(st.ingest(make_hello(tx_capable=False), now=0.0))
        self.assertTrue(st.ingest(make_census(), now=1.0))
        self.assertEqual(st.cycles, 1)
        self.assertEqual(len(st.sorted_ssids(now=1.0)), 1)

        # Reboot / second hello must reset SSIDs, dwell stats, cycles, and update tx_capable
        self.assertTrue(st.ingest(make_hello(channels=11, tx_capable=True), now=5.0))
        self.assertEqual(st.cycles, 0)
        self.assertTrue(st.tx_capable)
        self.assertEqual(st.sorted_ssids(now=5.0), [])
        summary = st.dwell_summary()
        self.assertEqual(summary["channels"], 11)
        self.assertEqual(summary["total_frames"], 0)
        self.assertIsNone(summary["peak_ch"])
        self.assertIsNone(summary["quietest_ch"])

    def test_null_safe_rssi_and_channel_sorting(self) -> None:
        st = pp.PerchState()
        st.ingest(make_hello(), now=0.0)
        census = make_census(
            ssids=[
                {"ssid": "Weak", "ch": 1, "rssi": -127, "hidden": False, "ht": False, "bss": "11111111"},
                {"ssid": "NullRssi", "ch": None, "rssi": None, "hidden": False, "ht": False, "bss": "22222222"},
                {"ssid": "ZeroDbm", "ch": 6, "rssi": 0, "hidden": False, "ht": True, "bss": "33333333"},
                {"ssid": "Mid", "ch": 11, "rssi": -55, "hidden": False, "ht": True, "bss": "44444444"},
            ]
        )
        self.assertTrue(st.ingest(census, now=1.0))
        by_rssi = st.sorted_ssids(now=1.0, sort_by="rssi")
        self.assertEqual(
            [r["ssid"] for r in by_rssi],
            ["ZeroDbm", "Mid", "Weak", "NullRssi"],
            "rssi=0 must sort above -55/-127, and rssi=None must sort last",
        )
        by_ch = st.sorted_ssids(now=1.0, sort_by="ch")
        self.assertEqual([r["ssid"] for r in by_ch], ["Weak", "ZeroDbm", "Mid", "NullRssi"])

    def test_ssid_ttl_expiry_and_refresh_deterministic_now(self) -> None:
        st = pp.PerchState(ssid_ttl_s=180.0)
        st.ingest(make_hello(), now=0.0)
        st.ingest(
            make_census(
                ssids=[
                    {"ssid": "Alpha", "ch": 1, "rssi": -60, "hidden": False, "ht": True, "bss": "aaaa0001"},
                    {"ssid": "Beta", "ch": 6, "rssi": -70, "hidden": False, "ht": False, "bss": "bbbb0002"},
                ]
            ),
            now=0.0,
        )
        # Just before TTL expiry
        self.assertEqual(len(st.sorted_ssids(now=179.9)), 2)
        # Refresh only Alpha at t=100.0
        st.ingest(
            make_census(
                ssids=[
                    {"ssid": "Alpha", "ch": 1, "rssi": -58, "hidden": False, "ht": True, "bss": "aaaa0001"},
                ]
            ),
            now=100.0,
        )
        # At t=180.1, Beta (last_seen=0.0) expires while Alpha (last_seen=100.0) stays
        self.assertEqual(st.prune_ssids(now=180.1), 1)
        remaining = st.sorted_ssids(now=180.1)
        self.assertEqual([r["ssid"] for r in remaining], ["Alpha"])
        # At t=280.1, Alpha also expires (also verify ingest() auto-prunes)
        st.ingest(make_census(ssids=[]), now=280.1)
        self.assertEqual(st.sorted_ssids(now=280.1), [])

    def test_dwell_summary_and_busy_channels_rule(self) -> None:
        st = pp.PerchState(busy_threshold=10)
        st.ingest(make_hello(), now=0.0)

        # All-zero dwell: no busy channels, no division by zero
        st.ingest(make_census(ch_counts=[0] * 13, ssids=[]), now=1.0)
        self.assertEqual(st.busy_channels(), [])
        s0 = st.dwell_summary()
        self.assertIsNone(s0["peak_ch"])
        self.assertEqual(s0["mean_non_zero"], 0.0)
        self.assertEqual(s0["threshold"], 10.0)

        # Low non-zero counts [2, 3, 0, ...]: mean=2.5, 2*mean=5 < 10 -> threshold=10 -> none busy
        c_low = [2, 3] + [0] * 11
        st.ingest(make_census(ch_counts=c_low, ssids=[]), now=2.0)
        self.assertEqual(st.busy_channels(), [])

        # Spike on ch 6: [2, 0, 0, 0, 0, 14, 4, 0...]: mean_non_zero = (2+14+4)/3 = 6.666..., 2*mean = 13.333...
        c_spike = [2, 0, 0, 0, 0, 14, 4, 0, 0, 0, 0, 0, 0]
        st.ingest(make_census(ch=6, ch_counts=c_spike, ssids=[]), now=3.0)
        self.assertEqual(st.busy_channels(), [6])

        summary = st.dwell_summary()
        self.assertEqual(summary["peak_ch"], 6)
        self.assertEqual(summary["peak_count"], 14)
        self.assertEqual(summary["per_channel"][6]["last"], 14)
        self.assertEqual(summary["per_channel"][6]["samples"], 3)
        self.assertEqual(summary["per_channel"][6]["total"], 14)
        self.assertAlmostEqual(summary["per_channel"][6]["avg"], 14 / 3)
        self.assertEqual(summary["per_channel"][6]["peak"], 14)
        # Channels 3..5, 8..13 had 0 on every sample -> avg 0.0; lowest avg is 0.0 at ch 3
        self.assertEqual(summary["quietest_ch"], 3)

        # Custom threshold: busy_threshold=20 raises floor above 14
        st_custom = pp.PerchState(busy_threshold=20)
        st_custom.ingest(make_hello(), now=0.0)
        st_custom.ingest(make_census(ch_counts=c_spike, ssids=[]), now=1.0)
        self.assertEqual(st_custom.busy_channels(), [])

    def test_tx_capable_and_tx_state_tracking(self) -> None:
        st = pp.PerchState()
        self.assertFalse(st.tx_capable)
        st.ingest(make_hello(tx_capable=True), now=0.0)
        self.assertTrue(st.tx_capable)
        self.assertFalse(st.tx_status["armed"])

        st.ingest(make_tx(status="armed", tx_frames=0), now=1.0)
        self.assertTrue(st.tx_status["armed"])
        st.ingest(make_tx(status="ok", tx_frames=3), now=2.0)
        self.assertEqual(st.tx_status["frames"], 3)
        st.ingest(make_tx(status="disarmed", tx_frames=3), now=3.0)
        self.assertFalse(st.tx_status["armed"])
        self.assertEqual(len(st.tx_events), 3)


if __name__ == "__main__":
    unittest.main()
