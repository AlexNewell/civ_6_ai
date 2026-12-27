"""Close Civilization VI: ask it to close, then end it if it has not gone.

usage: close_civ.py [--timeout SECONDS] [--no-force] [--even-if-busy]

The pair of `scripts/launch_civ.py`. The game is asked to close the way a window close does
(`taskkill` without `/F`). Civ often answers that with its own "exit?" prompt and stays open, so
after `--timeout` seconds it is ended (`taskkill /F`) unless `--no-force` is given. An unsaved game
is lost either way: save first if it matters.

It refuses while a script that talks to the game is running (`CLIENTS`: a bot run, a live queue,
the observer or a read-only tool), since closing under it ends it mid-turn. `--even-if-busy`
closes anyway.
"""

import argparse
import json
import os
import subprocess
import sys
import time

EXES = ("CivilizationVI.exe", "CivilizationVI_DX12.exe")
# Scripts that talk to the game. `run_queue.py --live` plays inside its own process (Codex on
# PR 486), and the read-only tools hold the tuner while they read.
CLIENTS = (
    "run_game",
    "observe_game",
    "run_queue",
    "verify_game",
    "check_saves",
    "site_report",
    "tile_report",
    "probe_",
    "spike_",
)


def busy(processes: list[dict]) -> list[str]:
    """The command lines of Python processes that are connected to the game as a client."""
    return [
        p.get("CommandLine") or ""
        for p in processes
        if (p.get("Name") or "").lower().startswith("python")
        and any(c in (p.get("CommandLine") or "") for c in CLIENTS)
    ]


def processes() -> list[dict]:
    """Every process with its name and command line (Windows)."""
    out = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process | Select-Object Name,CommandLine"
            " | ConvertTo-Json -Compress",
        ],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=True,
    ).stdout
    found = json.loads(out or "[]")
    return found if isinstance(found, list) else [found]


def running() -> list[str]:
    """The Civ VI executables that are running."""
    out = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, check=False
    ).stdout
    return [exe for exe in EXES if f'"{exe}"' in out]


def taskkill(exe: str, force: bool) -> None:
    command = ["taskkill", "/IM", exe] + (["/F"] if force else [])
    subprocess.run(command, capture_output=True, text=True, check=False)


def wait_gone(timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not running():
            return True
        time.sleep(1)
    return not running()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--timeout", type=float, default=20.0, help="seconds to wait for a close")
    parser.add_argument("--no-force", action="store_true", help="never end it with taskkill /F")
    parser.add_argument("--even-if-busy", action="store_true", help="close under a bot run too")
    args = parser.parse_args(argv)

    if os.name != "nt":
        print("This script closes the Windows game only.", file=sys.stderr)
        return 2
    exes = running()
    if not exes:
        print("Civ VI is not running.")
        return 0
    if not args.even_if_busy:
        clients = busy(processes())
        if clients:
            print(
                f"A bot run or the observer is connected ({len(clients)} process(es)); not "
                "closing. Stop it first, or pass --even-if-busy.",
                file=sys.stderr,
            )
            return 1
    for exe in exes:
        taskkill(exe, force=False)
    if wait_gone(args.timeout):
        print("Civ VI closed.")
        return 0
    if args.no_force:
        print(f"Civ VI is still open after {args.timeout:.0f}s (--no-force).", file=sys.stderr)
        return 1
    for exe in running():
        taskkill(exe, force=True)
    if wait_gone(10):
        print("Civ VI did not close when asked, so it was ended.")
        return 0
    print("Civ VI is still running after being ended.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
