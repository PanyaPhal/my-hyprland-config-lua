#!/usr/bin/python3
"""Serialize and toggle the custom Waybar popup processes."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

REQUEST_NS = time.monotonic_ns()

BASE = Path(__file__).resolve().parent
POPUPS = {
    "wifi": (BASE / "system-settings-popup.py", ["wifi"]),
    "bluetooth": (BASE / "system-settings-popup.py", ["bluetooth"]),
    "audio": (BASE / "system-settings-popup.py", ["audio"]),
    "battery": (BASE / "system-settings-popup.py", ["battery"]),
    "monitor-scale": (BASE / "monitor-scale-popup.py", []),
}
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
LOCK_PATH = RUNTIME / f"waybar-custom-popup-{os.getuid()}.lock"
STATE_PATH = RUNTIME / f"waybar-custom-popup-{os.getuid()}.json"


def process_info(pid: int) -> tuple[int, str] | None:
    """Return Linux process start time and command line, or None if gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        # comm is parenthesized and may contain spaces or parentheses.
        fields = stat[stat.rfind(")") + 2 :].split()
        if fields[0] == "Z":
            return None
        start_time = int(fields[19])  # field 22 in proc(5), after pid/comm
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        return start_time, cmdline
    except (OSError, ValueError, IndexError):
        return None


def stop_record(record: dict) -> None:
    try:
        pid = int(record["pid"])
        expected_start = int(record["start_time"])
        expected_script = str(Path(record["script"]).resolve())
    except (KeyError, TypeError, ValueError, OSError):
        return
    info = process_info(pid)
    if not info or info[0] != expected_start or expected_script not in info[1].split():
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return


def read_record() -> dict | None:
    try:
        value = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def write_record(record: dict | None) -> None:
    temporary = STATE_PATH.with_name(STATE_PATH.name + f".{os.getpid()}.tmp")
    if record is None:
        try:
            STATE_PATH.unlink()
        except FileNotFoundError:
            pass
        return
    temporary.write_text(json.dumps(record), encoding="utf-8")
    os.replace(temporary, STATE_PATH)


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in POPUPS:
        print("Usage: popup-toggle.py {wifi|bluetooth|audio|battery|monitor-scale}", file=sys.stderr)
        return 2
    requested = sys.argv[1]
    script, arguments = POPUPS[requested]
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a", encoding="ascii") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = read_record()
        alive = False
        if record:
            try:
                pid = int(record["pid"])
                info = process_info(pid)
                alive = bool(
                    info
                    and info[0] == int(record["start_time"])
                    and str(Path(record["script"]).resolve()) in info[1].split()
                )
            except (KeyError, TypeError, ValueError, OSError):
                alive = False
        if alive and record.get("module") == requested:
            stop_record(record)
            write_record(None)
            return 0
        if alive:
            stop_record(record)
        write_record(None)

        popup_env = os.environ.copy()
        popup_env["WAYBAR_POPUP_REQUEST_NS"] = str(REQUEST_NS)
        process = subprocess.Popen(
            [str(script), *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=popup_env,
        )
        # Popen returns after exec succeeds, so one procfs identity read is
        # enough; avoid polling here so popup startup is never delayed.
        info = process_info(process.pid)
        if not info:
            # Never leave an untracked window if procfs cannot verify it.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            return 1
        write_record({
            "module": requested,
            "pid": process.pid,
            "start_time": info[0],
            "script": str(script.resolve()),
        })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
