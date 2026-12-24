#!/usr/bin/env python3
"""Unified Windows-safe E2E test runner for PERCH v0.3.

Executes:
  1. python -m unittest tests/test_perch_schema.py -v
  2. node --test tests/test_companion_parser.mjs
  3. python -m unittest tests/test_e2e_perch.py -v

Pass --quick to set PERCH_E2E_QUICK=1 (skips multi-minute arduino-cli builds
during rapid iteration). Default runs the full suite.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfig = getattr(stream, "reconfigure", None)
        if callable(reconfig):
            reconfig(encoding="utf-8", errors="replace")


def _build_env(quick: bool) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if quick:
        env["PERCH_E2E_QUICK"] = "1"
    else:
        env.pop("PERCH_E2E_QUICK", None)
    return env


def _run_suite(name: str, cmd: list[str], env: dict[str, str]) -> tuple[str, int, float]:
    print(f"\n=== [{name}] {' '.join(cmd)} ===", flush=True)
    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    elapsed = time.monotonic() - t0
    if proc.stdout:
        sys.stdout.write(proc.stdout)
        if not proc.stdout.endswith("\n"):
            sys.stdout.write("\n")
    if proc.stderr:
        sys.stderr.write(proc.stderr)
        if not proc.stderr.endswith("\n"):
            sys.stderr.write("\n")
    sys.stdout.flush()
    sys.stderr.flush()
    return name, proc.returncode, elapsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PERCH v0.3 unified E2E test runner")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Set PERCH_E2E_QUICK=1 to skip slow arduino-cli compile checks",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = parse_args(argv)
    env = _build_env(quick=args.quick)

    node_exe = shutil.which("node")
    if not node_exe:
        print("[run_e2e] ERROR: node executable not found on PATH.", file=sys.stderr)
        return 1

    suites: list[tuple[str, list[str]]] = [
        (
            "Python Schema & Unit",
            [sys.executable, "-m", "unittest", "tests/test_perch_schema.py", "-v"],
        ),
        (
            "Companion JS Parser",
            [node_exe, "--test", "tests/test_companion_parser.mjs"],
        ),
        (
            "PERCH 4-Tier E2E",
            [sys.executable, "-m", "unittest", "tests/test_e2e_perch.py", "-v"],
        ),
    ]

    mode_label = "QUICK (PERCH_E2E_QUICK=1)" if args.quick else "FULL"
    print(f"PERCH v0.3 Test Runner — Mode: {mode_label}", flush=True)

    results: list[tuple[str, int, float]] = []
    for name, cmd in suites:
        results.append(_run_suite(name, cmd, env))

    print("\n=== Summary ===", flush=True)
    all_ok = True
    for name, rc, elapsed in results:
        status = "PASS" if rc == 0 else f"FAIL (rc={rc})"
        if rc != 0:
            all_ok = False
        print(f"  {name:<24} {status:<14} ({elapsed:.2f}s)", flush=True)

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
