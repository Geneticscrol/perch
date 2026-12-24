#!/usr/bin/env python3
"""PERCH host console for the Shrike-Fi 802.11 management-frame census stream.

Passive-by-default JSONL reader with channel dwell analytics, busy-channel
highlighting, offline --demo / --replay support, and gated TX commands
(sent only when connected to live hardware reporting hello.tx_capable == True
and confirmed with --yes or an interactive prompt).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, TextIO

try:
    from .perch_parser import (
        DEFAULT_BUSY_THRESHOLD,
        DEFAULT_SSID_TTL_S,
        LineBuffer,
        PerchState,
        parse_json_line,
    )
except ImportError:
    _HERE = str(Path(__file__).resolve().parent)
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from perch_parser import (
        DEFAULT_BUSY_THRESHOLD,
        DEFAULT_SSID_TTL_S,
        LineBuffer,
        PerchState,
        parse_json_line,
    )

try:
    import serial
except ImportError:
    serial = None  # type: ignore[assignment]

try:
    from rich import box
    from rich.console import Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    HAS_RICH = True
except ImportError:
    HAS_RICH = False


DEMO_FIXTURE_PATH = Path(__file__).resolve().parent.parent / "examples" / "demo_census.jsonl"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="PERCH census console (schema:1)")
    p.add_argument("--port", default=None, help="UART or USB-CDC device (e.g. COM5, /dev/ttyACM0)")
    p.add_argument("--baud", type=int, default=115200, help="Serial baud rate (default: 115200)")
    p.add_argument("--demo", action="store_true", help="Replay bundled examples/demo_census.jsonl")
    p.add_argument("--replay", default=None, help="Replay a captured .jsonl file")
    p.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="Replay speed multiplier (0 for instant, default: 1.0)",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Exit after one pass in --demo or --replay mode",
    )
    p.add_argument("--log", default=None, help="Append received JSONL lines to file")
    p.add_argument(
        "--busy-threshold",
        type=int,
        default=DEFAULT_BUSY_THRESHOLD,
        help=f"Minimum frame threshold for busy-channel highlight (default: {DEFAULT_BUSY_THRESHOLD})",
    )
    p.add_argument(
        "--ssid-ttl",
        type=float,
        default=DEFAULT_SSID_TTL_S,
        help=f"Seconds before unseen SSIDs expire (default: {DEFAULT_SSID_TTL_S})",
    )
    p.add_argument(
        "--plain",
        action="store_true",
        help="Force plain text output without rich dashboard",
    )
    p.add_argument(
        "--reconnect",
        action="store_true",
        help="Automatically retry opening/reading serial port after errors",
    )

    tx_group = p.add_argument_group("Gated TX controls (live serial + hello.tx_capable=true only)")
    tx_group.add_argument("--tx-arm", action="store_true", help="Send tx_arm command")
    tx_group.add_argument("--tx-probe", action="store_true", help="Arm (if needed) and send probe_req burst")
    tx_group.add_argument("--tx-beacon", action="store_true", help="Arm (if needed) and send beacon_test burst")
    tx_group.add_argument("--tx-disarm", action="store_true", help="Send tx_disarm command")
    tx_group.add_argument("--tx-ch", type=int, default=6, help="TX channel (default: 6)")
    tx_group.add_argument("--tx-count", type=int, default=3, help="TX burst frame count (default: 3)")
    tx_group.add_argument("--tx-ssid", default="PERCH-TEST", help="TX SSID (default: PERCH-TEST)")
    tx_group.add_argument("--tx-ttl", type=int, default=30, help="TX arm TTL in seconds (default: 30)")
    tx_group.add_argument(
        "--yes",
        action="store_true",
        help="Confirm live TX command without interactive prompt",
    )

    args = p.parse_args(argv)

    if args.demo and args.replay:
        p.error("use either --demo or --replay, not both")
    if not args.port and not args.demo and not args.replay:
        p.error("--port is required unless --demo or --replay is used")

    has_tx_flag = any([args.tx_arm, args.tx_probe, args.tx_beacon, args.tx_disarm])
    if has_tx_flag and (args.demo or args.replay):
        p.error("--tx-* flags require a live --port connection")
    if args.tx_probe and args.tx_beacon:
        p.error("use either --tx-probe or --tx-beacon, not both")
    if args.tx_ch < 1:
        p.error("--tx-ch must be >= 1")
    if args.tx_count < 1:
        p.error("--tx-count must be >= 1")
    if args.tx_ttl < 1:
        p.error("--tx-ttl must be >= 1")
    if args.speed < 0:
        p.error("--speed must be >= 0")

    return args


def _fmt_ch(ch: Any) -> str:
    return "-" if ch is None else str(ch)


def _fmt_rssi(rssi: Any) -> str:
    return "-" if rssi is None else str(rssi)


def format_hello_line(obj: dict[str, Any]) -> str:
    return (
        f"PERCH {obj.get('fw')} on {obj.get('board')}  "
        f"schema={obj.get('schema', 'legacy')}  "
        f"channels={obj.get('channels')} dwell={obj.get('dwell_ms')}ms  "
        f"salted={obj.get('salted')} fpga={obj.get('fpga_strobe')} "
        f"tx_capable={obj.get('tx_capable', False)}"
    )


def format_plain_snapshot(state: PerchState) -> str:
    """Render a deterministic, null-safe plain text snapshot."""
    lines: list[str] = []
    stamp = time.strftime("%H:%M:%S")
    census = state.last_census
    summary = state.dwell_summary()

    if state.hello:
        lines.append(format_hello_line(state.hello))

    if census:
        lines.append(
            f"[{stamp}] ch={census.get('ch')} uptime={census.get('uptime_s')}s "
            f"mgmt/s={census.get('mgmt_rate')} beacons={census.get('beacons')} "
            f"probes={census.get('probes')} other={census.get('other_mgmt')} "
            f"stations={census.get('stations')}"
        )
    else:
        lines.append(f"[{stamp}] waiting for census...")

    busy_set = set(summary["busy_channels"])
    peak_ch = summary["peak_ch"]
    quiet_ch = summary["quietest_ch"]
    busy_text = ",".join(str(c) for c in summary["busy_channels"]) or "none"
    lines.append(
        f"  dwell  cycles={summary['cycles']} total={summary['total_frames']} "
        f"peak=ch{peak_ch if peak_ch is not None else '-'}({summary['peak_count']}) "
        f"quiet=ch{quiet_ch if quiet_ch is not None else '-'} "
        f"busy=[{busy_text}] thr={summary['threshold']:.1f}"
    )

    per_ch = summary["per_channel"]
    max_last = max((s["last"] for s in per_ch.values()), default=0) or 1
    bar_parts: list[str] = []
    for ch in range(1, summary["channels"] + 1):
        st = per_ch[ch]
        n = st["last"]
        glyph = "|" * max(1, int(6 * n / max_last)) if n > 0 else "."
        tag = ""
        if ch == summary["active_ch"]:
            tag += "*"
        if ch in busy_set:
            tag += "!"
        bar_parts.append(f"{ch}:{n}({glyph}){tag}")
    lines.append("  ch     " + " ".join(bar_parts))

    tx_st = state.tx_status
    tx_label = "ARMED" if tx_st.get("armed") else ("READY" if state.tx_capable else "PASSIVE")
    if state.last_tx:
        lt = state.last_tx
        lines.append(
            f"  tx     state={tx_label} frames={tx_st.get('frames', 0)} "
            f"last={lt.get('kind')}:{lt.get('status')} ch={lt.get('ch')} ({lt.get('msg', '')})"
        )
    elif state.tx_capable:
        lines.append(f"  tx     state={tx_label} frames={tx_st.get('frames', 0)}")

    if state.last_fault:
        lf = state.last_fault
        lines.append(f"  fault  code={lf.get('code', '-')} msg={lf.get('msg', '')}")

    lines.append(f"  {'SSID':<24} {'ch':>3} {'rssi':>5}  {'bss':<8}  flags")
    rows = state.sorted_ssids(stale_after_s=30.0)
    if not rows:
        lines.append("  (no SSIDs observed yet)")
    else:
        for row in rows:
            name = row["ssid"] or "(hidden)"
            flags = []
            if row["hidden"]:
                flags.append("hidden")
            if row["ht"]:
                flags.append("ht")
            if row["stale"]:
                flags.append("stale")
            lines.append(
                f"  {name[:24]:<24} {_fmt_ch(row.get('ch')):>3} "
                f"{_fmt_rssi(row.get('rssi')):>5}  {row.get('bss', '')[:8]:<8}  "
                f"{','.join(flags)}"
            )
    return "\n".join(lines)


def render_rich_dashboard(state: PerchState, source_label: str) -> Any:
    """Build a Rich renderable Group for live terminal display."""
    summary = state.dwell_summary()
    census = state.last_census
    hello = state.hello

    hdr = Text()
    if hello:
        hdr.append(f"PERCH {hello.get('fw')} ", style="bold cyan")
        hdr.append(f"on {hello.get('board')}  ")
        hdr.append(f"channels={hello.get('channels')}  dwell={hello.get('dwell_ms')}ms  ")
        hdr.append(f"salted={hello.get('salted')}  fpga={hello.get('fpga_strobe')}  ")
    else:
        hdr.append("PERCH ", style="bold cyan")
        hdr.append(f"({source_label})  ")

    if state.tx_status.get("armed"):
        hdr.append("TX: ARMED", style="bold red")
    elif state.tx_capable:
        hdr.append("TX: CAPABLE (DISARMED)", style="yellow")
    else:
        hdr.append("TX: PASSIVE", style="green")

    if census:
        hdr.append(
            f"\nch {census.get('ch')}  uptime {census.get('uptime_s')}s  "
            f"mgmt/s {census.get('mgmt_rate')}  beacons {census.get('beacons')}  "
            f"probes {census.get('probes')}  other {census.get('other_mgmt')}  "
            f"stations {census.get('stations')}"
        )

    busy_list = ", ".join(str(c) for c in summary["busy_channels"]) or "none"
    peak_txt = (
        f"Ch {summary['peak_ch']} ({summary['peak_count']})"
        if summary["peak_ch"] is not None
        else "-"
    )
    quiet_txt = f"Ch {summary['quietest_ch']}" if summary["quietest_ch"] is not None else "-"
    hdr.append(
        f"\ncycles={summary['cycles']}  total={summary['total_frames']}  "
        f"peak={peak_txt}  quietest={quiet_txt}  "
        f"busy=[{busy_list}] (thr={summary['threshold']:.1f})"
    )

    ch_table = Table(box=box.SIMPLE_HEAD, expand=True, title="Channel Dwell Occupancy")
    ch_table.add_column("Ch", justify="right", width=4)
    ch_table.add_column("Last", justify="right", width=6)
    ch_table.add_column("Avg", justify="right", width=6)
    ch_table.add_column("Peak", justify="right", width=6)
    ch_table.add_column("Bar", min_width=20)
    ch_table.add_column("State", width=14)

    max_last = max((s["last"] for s in summary["per_channel"].values()), default=0) or 1
    for ch in range(1, summary["channels"] + 1):
        st = summary["per_channel"][ch]
        width = int(round((st["last"] / max_last) * 24)) if st["last"] > 0 else 0
        bar_str = ("#" * width) if width > 0 else "."
        tags = []
        style = None
        if ch == summary["active_ch"]:
            tags.append("ACTIVE")
        if st["busy"]:
            tags.append("BUSY")
            style = "bold yellow"
        if ch == summary["peak_ch"]:
            tags.append("PEAK")
            style = "bold red" if st["busy"] else "bold cyan"
        ch_table.add_row(
            str(ch),
            str(st["last"]),
            f"{st['avg']:.1f}",
            str(st["peak"]),
            bar_str,
            ",".join(tags),
            style=style,
        )

    ssid_table = Table(box=box.SIMPLE_HEAD, expand=True, title="Observed SSIDs")
    ssid_table.add_column("SSID", min_width=18)
    ssid_table.add_column("Ch", justify="right", width=4)
    ssid_table.add_column("RSSI", justify="right", width=6)
    ssid_table.add_column("BSS", width=10)
    ssid_table.add_column("Age", justify="right", width=6)
    ssid_table.add_column("Flags", width=16)

    for row in state.sorted_ssids(stale_after_s=30.0):
        flags = []
        if row["hidden"]:
            flags.append("hidden")
        if row["ht"]:
            flags.append("ht")
        if row["stale"]:
            flags.append("stale")
        style = "dim" if row["stale"] else None
        ssid_table.add_row(
            row["ssid"] or "(hidden)",
            _fmt_ch(row.get("ch")),
            _fmt_rssi(row.get("rssi")),
            row.get("bss", ""),
            f"{row['age_s']:.0f}s",
            ",".join(flags),
            style=style,
        )

    footer_parts: list[str] = []
    if state.last_tx:
        lt = state.last_tx
        footer_parts.append(
            f"TX: {lt.get('kind')} {lt.get('status')} ch={lt.get('ch')} "
            f"frames={lt.get('tx_frames')} {lt.get('msg', '')}"
        )
    if state.last_fault:
        lf = state.last_fault
        footer_parts.append(f"FAULT: [{lf.get('code', '-')}] {lf.get('msg', '')}")
    if state.malformed_count:
        footer_parts.append(f"malformed={state.malformed_count}")

    items: list[Any] = [Panel(hdr, title="PERCH Host Console"), ch_table, ssid_table]
    if footer_parts:
        items.append(Panel(" | ".join(footer_parts), title="Events"))
    return Group(*items)


def _send_json_cmd(ser: Any, cmd: dict[str, Any]) -> None:
    payload = (json.dumps(cmd, separators=(",", ":")) + "\n").encode("utf-8")
    ser.write(payload)
    ser.flush()


def _maybe_send_tx_commands(args: argparse.Namespace, state: PerchState, ser: Any) -> None:
    has_tx_flag = any([args.tx_arm, args.tx_probe, args.tx_beacon, args.tx_disarm])
    if not has_tx_flag:
        return

    if not state.tx_capable:
        print(
            "[perch] board reported tx_capable=false; skipping gated TX commands.",
            file=sys.stderr,
        )
        return

    needs_confirm = any([args.tx_arm, args.tx_probe, args.tx_beacon])
    if needs_confirm and not args.yes:
        if not sys.stdin.isatty():
            print(
                "[perch] refusing live TX without --yes in non-interactive mode.",
                file=sys.stderr,
            )
            return
        try:
            ans = input(
                f"Confirm live TX on ch={args.tx_ch} ssid={args.tx_ssid!r}? [y/N]: "
            ).strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            print("[perch] TX cancelled by user.", file=sys.stderr)
            return

    if args.tx_arm or args.tx_probe or args.tx_beacon:
        _send_json_cmd(ser, {"cmd": "tx_arm", "ttl_s": args.tx_ttl})
    if args.tx_probe:
        _send_json_cmd(
            ser,
            {
                "cmd": "tx_send",
                "kind": "probe_req",
                "ch": args.tx_ch,
                "ssid": args.tx_ssid,
                "count": args.tx_count,
            },
        )
    if args.tx_beacon:
        _send_json_cmd(
            ser,
            {
                "cmd": "tx_send",
                "kind": "beacon_test",
                "ch": args.tx_ch,
                "ssid": args.tx_ssid,
                "count": args.tx_count,
            },
        )
    if args.tx_disarm:
        _send_json_cmd(ser, {"cmd": "tx_disarm"})


class _LogWriteError(Exception):
    """Raised when writing or flushing the --log file fails with OSError."""


def _process_line(
    raw_line: str,
    state: PerchState,
    log_fh: TextIO | None,
) -> dict[str, Any] | None:
    obj = parse_json_line(raw_line)
    if obj is None:
        return None
    if state.ingest(obj):
        if log_fh is not None:
            try:
                log_fh.write(raw_line + "\n")
                log_fh.flush()
            except OSError as exc:
                raise _LogWriteError(str(exc)) from exc
        return obj
    return None


def _run_replay(args: argparse.Namespace, state: PerchState, log_fh: TextIO | None) -> int:
    source = DEMO_FIXTURE_PATH if args.demo else Path(args.replay)
    try:
        if not source.is_file():
            print(f"[perch] replay file not found: {source}", file=sys.stderr)
            return 1
        raw_bytes = source.read_bytes()
    except OSError as exc:
        print(f"[perch] cannot read replay file {source}: {exc}", file=sys.stderr)
        return 1

    use_rich = HAS_RICH and (not args.plain) and sys.stdout.isatty()

    def play_pass(live: Any | None) -> None:
        buf = LineBuffer()
        lines = buf.feed(raw_bytes)
        prev_uptime: float | None = None
        for idx, raw_line in enumerate(lines):
            obj = _process_line(raw_line, state, log_fh)
            if obj is None:
                continue
            kind = obj.get("t")
            if args.speed > 0 and kind in ("census", "tx"):
                uptime = obj.get("uptime_s")
                if isinstance(uptime, (int, float)) and prev_uptime is not None:
                    dt = max(0.05, min(1.5, float(uptime) - prev_uptime))
                    time.sleep(dt / args.speed)
                else:
                    time.sleep(0.25 / args.speed)
                if isinstance(uptime, (int, float)):
                    prev_uptime = float(uptime)
            elif args.speed > 0 and kind == "hello" and idx > 0:
                time.sleep(0.1 / args.speed)

            if live is not None:
                live.update(render_rich_dashboard(state, str(source.name)))
            elif kind in ("census", "tx", "fault"):
                print(format_plain_snapshot(state))
                print()

        if live is None and state.hello and state.last_census is None:
            print(format_plain_snapshot(state))

    if use_rich:
        with Live(
            render_rich_dashboard(state, str(source.name)),
            refresh_per_second=4,
            screen=False,
        ) as live:
            while True:
                play_pass(live)
                if args.once:
                    break
    else:
        while True:
            play_pass(None)
            if args.once:
                break

    return 0


def _run_serial(args: argparse.Namespace, state: PerchState, log_fh: TextIO | None) -> int:
    if serial is None:
        print("pyserial is required for live serial ports: pip install pyserial", file=sys.stderr)
        return 1

    use_rich = HAS_RICH and (not args.plain) and sys.stdout.isatty()
    has_tx_prompt = (
        any([args.tx_arm, args.tx_probe, args.tx_beacon]) and not args.yes
    )
    buf = LineBuffer()

    while True:
        try:
            with serial.Serial(
                args.port,
                args.baud,
                timeout=0.5,
                rtscts=False,
                dsrdtr=False,
            ) as ser:
                buf.reset()
                tx_sent_for_boot = False
                live_ctx = (
                    Live(
                        render_rich_dashboard(state, args.port),
                        refresh_per_second=4,
                        screen=False,
                    )
                    if use_rich and not has_tx_prompt
                    else None
                )
                try:
                    if live_ctx is not None:
                        live_ctx.__enter__()
                    while True:
                        waiting = getattr(ser, "in_waiting", 0) or 0
                        chunk = ser.read(waiting if waiting > 0 else 1)
                        if not chunk:
                            continue
                        for raw_line in buf.feed(chunk):
                            obj = _process_line(raw_line, state, log_fh)
                            if obj is None:
                                continue
                            kind = obj.get("t")
                            if kind == "hello":
                                tx_sent_for_boot = False
                                if not tx_sent_for_boot:
                                    _maybe_send_tx_commands(args, state, ser)
                                    tx_sent_for_boot = True
                                if live_ctx is None:
                                    print(format_hello_line(obj))
                            elif live_ctx is not None:
                                live_ctx.update(render_rich_dashboard(state, args.port))
                            elif kind in ("census", "tx", "fault"):
                                print(format_plain_snapshot(state))
                                print()
                finally:
                    if live_ctx is not None:
                        live_ctx.__exit__(None, None, None)
        except (serial.SerialException, OSError) as exc:
            print(f"[perch] serial error on {args.port}: {exc}", file=sys.stderr)
            if not args.reconnect:
                return 1
            buf.reset()
            time.sleep(2.0)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    state = PerchState(
        busy_threshold=args.busy_threshold,
        ssid_ttl_s=args.ssid_ttl,
    )
    log_fh: TextIO | None = None
    try:
        if args.log is not None:
            if not args.log:
                print("[perch] cannot open log file '': empty path", file=sys.stderr)
                return 1
            log_path = Path(args.log)
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_fh = log_path.open("a", encoding="utf-8")
            except OSError as exc:
                print(f"[perch] cannot open log file {args.log}: {exc}", file=sys.stderr)
                return 1

        if args.demo or args.replay:
            return _run_replay(args, state, log_fh)
        return _run_serial(args, state, log_fh)
    except _LogWriteError as exc:
        print(f"[perch] error writing log file {args.log}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[perch] interrupted; exiting.", file=sys.stderr)
        return 0
    finally:
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
