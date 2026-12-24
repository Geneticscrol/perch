"""Pure-Python schema:1 JSONL parser, validator, and dwell analytics for PERCH."""

from __future__ import annotations

import codecs
import json
import math
import re
import time
from typing import Any

SCHEMA_VERSION: int = 1
DEFAULT_BUSY_THRESHOLD: int = 10
DEFAULT_SSID_TTL_S: float = 180.0

VALID_MSG_TYPES: frozenset[str] = frozenset({"hello", "census", "tx", "fault"})
VALID_TX_STATUSES: frozenset[str] = frozenset(
    {"ok", "armed", "disarmed", "blocked", "error"}
)

_ESP_IDF_LOG_RE = re.compile(r"^[IWEVD]\s*\(\d+\)\s+")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


class LineBuffer:
    """Incremental line framer for serial byte/string streams."""

    def __init__(self, max_len: int = 8192) -> None:
        if max_len < 1:
            raise ValueError("max_len must be >= 1")
        self.max_len = int(max_len)
        self._buf = ""
        self._discard_until_nl = False
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.dropped_oversized: int = 0

    def reset(self) -> None:
        self._buf = ""
        self._discard_until_nl = False
        self._decoder.reset()

    def feed(self, chunk: str | bytes | bytearray) -> list[str]:
        if isinstance(chunk, (bytes, bytearray)):
            text = self._decoder.decode(bytes(chunk), final=False)
        elif isinstance(chunk, str):
            text = chunk
        else:
            raise TypeError(f"Expected str, bytes, or bytearray; got {type(chunk).__name__}")

        if not text:
            return []

        if self._discard_until_nl and "\n" not in text:
            return []

        self._buf += text
        lines: list[str] = []

        while "\n" in self._buf:
            head, self._buf = self._buf.split("\n", 1)
            if self._discard_until_nl:
                self._discard_until_nl = False
                continue
            line = head.rstrip("\r")
            if len(line) > self.max_len:
                self.dropped_oversized += 1
                continue
            if line:
                lines.append(line)

        if self._discard_until_nl:
            self._buf = ""
        elif len(self._buf) > self.max_len:
            self.dropped_oversized += 1
            self._buf = ""
            self._discard_until_nl = True

        return lines


def parse_json_line(line: str) -> dict[str, Any] | None:
    """Parse a JSON object line, skipping empty/ESP-IDF log lines and recovering from leading noise."""
    if not isinstance(line, str):
        return None
    s = line.strip()
    if not s:
        return None
    if _ESP_IDF_LOG_RE.match(s):
        return None
    if not s.startswith("{"):
        idx = s.find("{")
        if idx < 0:
            return None
        s = s[idx:]
    try:
        obj = json.loads(s)
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def validate_message(obj: Any, require_schema: bool = True) -> tuple[bool, str]:
    """Validate a parsed PERCH telemetry object against schema:1."""
    if not isinstance(obj, dict):
        return False, "message must be a JSON object"

    has_schema = "schema" in obj
    schema = obj.get("schema")
    if require_schema:
        if not has_schema or schema is None:
            return False, "missing required schema version (expected 1)"
        if not _is_int(schema) or schema != SCHEMA_VERSION:
            return False, f"unsupported schema version: {schema!r}"
    elif has_schema and schema is not None:
        if not _is_int(schema) or schema != SCHEMA_VERSION:
            return False, f"unsupported schema version: {schema!r}"

    t = obj.get("t")
    if not isinstance(t, str) or t not in VALID_MSG_TYPES:
        return False, f"unknown message type: {t!r}"

    if t == "hello":
        fw = obj.get("fw")
        board = obj.get("board")
        salted = obj.get("salted")
        channels = obj.get("channels")
        dwell_ms = obj.get("dwell_ms")
        if not isinstance(fw, str) or not fw.strip():
            return False, "hello.fw must be a non-empty string"
        if not isinstance(board, str) or not board.strip():
            return False, "hello.board must be a non-empty string"
        if not isinstance(salted, bool):
            return False, "hello.salted must be a boolean"
        if not _is_int(channels) or channels < 1:
            return False, "hello.channels must be an integer >= 1"
        if not _is_num(dwell_ms) or dwell_ms <= 0:
            return False, "hello.dwell_ms must be a positive number"
        if obj.get("lock_ch") is not None and (
            not _is_int(obj["lock_ch"]) or obj["lock_ch"] < 0
        ):
            return False, "hello.lock_ch must be an integer >= 0"
        for bkey in ("fpga_strobe", "log_to_fs", "tx_capable"):
            if obj.get(bkey) is not None and not isinstance(obj[bkey], bool):
                return False, f"hello.{bkey} must be a boolean"
        return True, ""

    if t == "census":
        if not _is_num(obj.get("uptime_s")) or obj["uptime_s"] < 0:
            return False, "census.uptime_s must be a non-negative number"
        if not _is_int(obj.get("ch")) or obj["ch"] < 1:
            return False, "census.ch must be an integer >= 1"
        if not _is_num(obj.get("dwell_ms")) or obj["dwell_ms"] <= 0:
            return False, "census.dwell_ms must be a positive number"
        if not _is_num(obj.get("mgmt_rate")) or obj["mgmt_rate"] < 0:
            return False, "census.mgmt_rate must be a non-negative number"
        for ikey in ("beacons", "probes", "other_mgmt", "stations"):
            if not _is_int(obj.get(ikey)) or obj[ikey] < 0:
                return False, f"census.{ikey} must be an integer >= 0"

        ch_counts = obj.get("ch_counts")
        if not isinstance(ch_counts, list) or len(ch_counts) < 1:
            return False, "census.ch_counts must be a non-empty list"
        for idx, val in enumerate(ch_counts):
            if not _is_int(val) or val < 0:
                return False, f"census.ch_counts[{idx}] must be an integer >= 0"

        ssids = obj.get("ssids")
        if not isinstance(ssids, list):
            return False, "census.ssids must be a list"
        for idx, row in enumerate(ssids):
            if not isinstance(row, dict):
                return False, f"census.ssids[{idx}] must be an object"
            if not isinstance(row.get("ssid"), str):
                return False, f"census.ssids[{idx}].ssid must be a string"
            if row.get("ch") is not None and (not _is_int(row["ch"]) or row["ch"] < 0):
                return False, f"census.ssids[{idx}].ch must be an integer >= 0 or null"
            if row.get("rssi") is not None and not _is_num(row["rssi"]):
                return False, f"census.ssids[{idx}].rssi must be a finite number or null"
            if not isinstance(row.get("hidden"), bool):
                return False, f"census.ssids[{idx}].hidden must be a boolean"
            if not isinstance(row.get("ht"), bool):
                return False, f"census.ssids[{idx}].ht must be a boolean"
            if row.get("bss") is not None and not isinstance(row["bss"], str):
                return False, f"census.ssids[{idx}].bss must be a string"

        tx = obj.get("tx")
        if tx is not None:
            if not isinstance(tx, dict):
                return False, "census.tx must be an object"
            if tx.get("enabled") is not None and not isinstance(tx["enabled"], bool):
                return False, "census.tx.enabled must be a boolean"
            if tx.get("armed") is not None and not isinstance(tx["armed"], bool):
                return False, "census.tx.armed must be a boolean"
            if tx.get("frames") is not None and (
                not _is_int(tx["frames"]) or tx["frames"] < 0
            ):
                return False, "census.tx.frames must be an integer >= 0"
        return True, ""

    if t == "tx":
        if not _is_num(obj.get("uptime_s")) or obj["uptime_s"] < 0:
            return False, "tx.uptime_s must be a non-negative number"
        if not _is_int(obj.get("ch")) or obj["ch"] < 0:
            return False, "tx.ch must be an integer >= 0"
        if not isinstance(obj.get("kind"), str) or not obj["kind"].strip():
            return False, "tx.kind must be a non-empty string"
        if not isinstance(obj.get("status"), str) or obj["status"] not in VALID_TX_STATUSES:
            return False, f"tx.status must be one of {sorted(VALID_TX_STATUSES)}"
        if not _is_int(obj.get("tx_frames")) or obj["tx_frames"] < 0:
            return False, "tx.tx_frames must be an integer >= 0"
        if obj.get("msg") is not None and not isinstance(obj["msg"], str):
            return False, "tx.msg must be a string"
        return True, ""

    # t == "fault"
    if not isinstance(obj.get("msg"), str) or not obj["msg"].strip():
        return False, "fault.msg must be a non-empty string"
    if obj.get("uptime_s") is not None and (
        not _is_num(obj["uptime_s"]) or obj["uptime_s"] < 0
    ):
        return False, "fault.uptime_s must be a non-negative number"
    if obj.get("code") is not None and not isinstance(obj["code"], str):
        return False, "fault.code must be a string"
    return True, ""


def _empty_channel_stat(ch: int) -> dict[str, Any]:
    return {
        "ch": ch,
        "last": 0,
        "total": 0,
        "samples": 0,
        "avg": 0.0,
        "peak": 0,
    }


class PerchState:
    """Rolling telemetry state, dwell analytics, busy-channel detection, and SSID table."""

    def __init__(
        self,
        busy_threshold: int = DEFAULT_BUSY_THRESHOLD,
        ssid_ttl_s: float = DEFAULT_SSID_TTL_S,
        max_events: int = 50,
    ) -> None:
        self.busy_threshold = max(0, int(busy_threshold))
        self.ssid_ttl_s = max(0.0, float(ssid_ttl_s))
        self.max_events = max(1, int(max_events))
        self.malformed_count: int = 0
        self.last_error: str = ""
        self.reset()

    def reset(self, channels: int = 13) -> None:
        self.channels = max(1, int(channels))
        self.hello: dict[str, Any] | None = None
        self.last_census: dict[str, Any] | None = None
        self.last_tx: dict[str, Any] | None = None
        self.last_fault: dict[str, Any] | None = None
        self.cycles: int = 0
        self.last_update: float | None = None
        self.tx_capable: bool = False
        self.tx_status: dict[str, Any] = {
            "enabled": False,
            "armed": False,
            "frames": 0,
        }
        self.tx_events: list[dict[str, Any]] = []
        self.faults: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.ssids: dict[str, dict[str, Any]] = {}
        self.channel_stats: dict[int, dict[str, Any]] = {
            ch: _empty_channel_stat(ch) for ch in range(1, self.channels + 1)
        }

    def _ensure_channels(self, count: int) -> None:
        if count > self.channels:
            for ch in range(self.channels + 1, count + 1):
                self.channel_stats[ch] = _empty_channel_stat(ch)
            self.channels = count

    def _push_event(self, bucket: list[dict[str, Any]], item: dict[str, Any]) -> None:
        bucket.append(item)
        if len(bucket) > self.max_events:
            del bucket[: len(bucket) - self.max_events]

    def _resolve_now(self, now: float | None) -> float:
        if now is not None:
            return float(now)
        if self.last_update is not None:
            return self.last_update
        return time.monotonic()

    def prune_ssids(self, now: float | None = None) -> int:
        ts = self._resolve_now(now)
        expired = [
            key
            for key, row in self.ssids.items()
            if (ts - row["last_seen"]) > self.ssid_ttl_s
        ]
        for key in expired:
            del self.ssids[key]
        return len(expired)

    def ingest(self, obj: Any, now: float | None = None) -> bool:
        ok, reason = validate_message(obj)
        if not ok:
            self.malformed_count += 1
            self.last_error = reason
            return False

        ts = float(now) if now is not None else time.monotonic()
        self.last_update = ts
        self.last_error = ""
        t = obj["t"]

        if t == "hello":
            channels = int(obj["channels"])
            self.reset(channels=channels)
            self.last_update = ts
            self.hello = dict(obj)
            self.tx_capable = bool(obj.get("tx_capable", False))
            self.tx_status = {
                "enabled": self.tx_capable,
                "armed": False,
                "frames": 0,
            }
            self._push_event(self.events, dict(obj))
            return True

        if t == "census":
            self.last_census = dict(obj)
            self.cycles += 1
            ch_counts = obj["ch_counts"]
            self._ensure_channels(len(ch_counts))
            for idx, raw_cnt in enumerate(ch_counts):
                ch = idx + 1
                cnt = int(raw_cnt)
                stat = self.channel_stats[ch]
                stat["last"] = cnt
                stat["total"] += cnt
                stat["samples"] += 1
                stat["avg"] = stat["total"] / stat["samples"]
                if cnt > stat["peak"]:
                    stat["peak"] = cnt

            if isinstance(obj.get("tx"), dict):
                tx_obj = obj["tx"]
                self.tx_status = {
                    "enabled": bool(tx_obj.get("enabled", self.tx_capable)),
                    "armed": bool(tx_obj.get("armed", False)),
                    "frames": int(tx_obj.get("frames", self.tx_status.get("frames", 0))),
                }

            for row in obj["ssids"]:
                bss = row.get("bss") or ""
                ssid = row.get("ssid") or ""
                ch = row.get("ch")
                key = bss if bss else (f"ssid:{ssid}" if ssid else f"hidden:{ch}")
                self.ssids[key] = {
                    "ssid": ssid,
                    "ch": ch,
                    "rssi": row.get("rssi"),
                    "hidden": bool(row.get("hidden", False)),
                    "ht": bool(row.get("ht", False)),
                    "bss": bss,
                    "last_seen": ts,
                }

            self.prune_ssids(now=ts)
            return True

        if t == "tx":
            event = dict(obj)
            self.last_tx = event
            self._push_event(self.tx_events, event)
            self._push_event(self.events, event)
            status = event["status"]
            armed = self.tx_status.get("armed", False)
            if status == "armed":
                armed = True
            elif status == "disarmed":
                armed = False
            self.tx_status = {
                "enabled": True,
                "armed": armed,
                "frames": int(event["tx_frames"]),
            }
            return True

        # t == "fault"
        event = dict(obj)
        self.last_fault = event
        self._push_event(self.faults, event)
        self._push_event(self.events, event)
        return True

    def _compute_busy_metrics(self) -> tuple[float, float, list[int]]:
        non_zero = [s["last"] for s in self.channel_stats.values() if s["last"] > 0]
        mean_non_zero = (sum(non_zero) / len(non_zero)) if non_zero else 0.0
        threshold = float(max(self.busy_threshold, 2.0 * mean_non_zero))
        busy = sorted(
            ch
            for ch, s in self.channel_stats.items()
            if s["last"] > 0 and s["last"] >= threshold
        )
        return mean_non_zero, threshold, busy

    def busy_channels(self) -> list[int]:
        _, _, busy = self._compute_busy_metrics()
        return busy

    def dwell_summary(self) -> dict[str, Any]:
        mean_non_zero, threshold, busy = self._compute_busy_metrics()
        busy_set = set(busy)

        peak_ch: int | None = None
        peak_count = 0
        for ch in sorted(self.channel_stats):
            last_val = self.channel_stats[ch]["last"]
            if last_val > 0 and (peak_ch is None or last_val > peak_count):
                peak_ch = ch
                peak_count = last_val

        quietest_ch: int | None = None
        quietest_avg: float | None = None
        for ch in sorted(self.channel_stats):
            stat = self.channel_stats[ch]
            if stat["samples"] > 0:
                if quietest_ch is None or stat["avg"] < quietest_avg:  # type: ignore[operator]
                    quietest_ch = ch
                    quietest_avg = stat["avg"]

        active_ch = self.last_census.get("ch") if self.last_census else None
        per_channel = {
            ch: {**self.channel_stats[ch], "busy": ch in busy_set}
            for ch in sorted(self.channel_stats)
        }

        return {
            "cycles": self.cycles,
            "channels": self.channels,
            "active_ch": active_ch,
            "mean_non_zero": mean_non_zero,
            "threshold": threshold,
            "busy_channels": busy,
            "peak_ch": peak_ch,
            "peak_count": peak_count,
            "quietest_ch": quietest_ch,
            "total_frames": sum(s["total"] for s in self.channel_stats.values()),
            "per_channel": per_channel,
        }

    def sorted_ssids(
        self,
        now: float | None = None,
        query: str = "",
        channel: int | None = None,
        hide_hidden: bool = False,
        sort_by: str = "rssi",
        stale_after_s: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = self._resolve_now(now)
        q = (query or "").strip().lower()
        ch_filter = int(channel) if channel is not None and int(channel) > 0 else None

        rows: list[dict[str, Any]] = []
        for entry in self.ssids.values():
            if hide_hidden and (entry["hidden"] or not entry["ssid"]):
                continue
            if ch_filter is not None and entry["ch"] != ch_filter:
                continue
            if q:
                hay_ssid = (entry["ssid"] or "").lower()
                hay_bss = (entry["bss"] or "").lower()
                if q not in hay_ssid and q not in hay_bss:
                    continue
            age_s = max(0.0, ts - entry["last_seen"])
            stale = bool(stale_after_s is not None and age_s >= stale_after_s)
            rows.append(
                {
                    **entry,
                    "age_s": age_s,
                    "stale": stale,
                }
            )

        if sort_by == "ch":
            rows.sort(
                key=lambda r: (
                    r["ch"] is None,
                    r["ch"] if r["ch"] is not None else 999,
                    r["rssi"] is None,
                    -(r["rssi"] if r["rssi"] is not None else 0),
                    (r["ssid"] or "").lower(),
                )
            )
        elif sort_by == "ssid":
            rows.sort(
                key=lambda r: (
                    (r["ssid"] or "").lower(),
                    r["ch"] is None,
                    r["ch"] if r["ch"] is not None else 999,
                )
            )
        elif sort_by == "recent":
            rows.sort(
                key=lambda r: (
                    -r["last_seen"],
                    r["rssi"] is None,
                    -(r["rssi"] if r["rssi"] is not None else 0),
                )
            )
        else:
            # Default: "rssi" descending; rssi=0 sorts above negative values; None sorts last
            rows.sort(
                key=lambda r: (
                    r["rssi"] is None,
                    -(r["rssi"] if r["rssi"] is not None else 0),
                    r["ch"] is None,
                    r["ch"] if r["ch"] is not None else 999,
                    (r["ssid"] or "").lower(),
                )
            )

        return rows
