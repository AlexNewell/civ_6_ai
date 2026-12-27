"""Start Civilization VI from its Steam install and wait until the bot can connect.

usage: launch_civ.py [--dx12] [--wait SECONDS] [--game-dir DIR]

The game folder is found from Steam itself: the Steam folder in the Windows registry, then every
library listed in its `steamapps/libraryfolders.vdf`. Nothing about one computer is written in
this file. `--game-dir` or the `CIV6_GAME_DIR` environment variable overrides the search.

If the game is already running it is not started again. After starting it, the script waits for
the FireTuner port (127.0.0.1:4318, the port `scripts/run_game.py` connects to) to accept a
connection, so a run can be started straight after. Steam must be running, and the game must
have the tuner enabled (`EnableTuner 1` in its AppOptions.txt), as for any bot run.
"""

import argparse
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

GAME_FOLDER = "Sid Meier's Civilization VI"
BINARIES = Path("Base") / "Binaries" / "Win64Steam"
EXES = {"dx11": "CivilizationVI.exe", "dx12": "CivilizationVI_DX12.exe"}
TUNER = ("127.0.0.1", 4318)


def library_paths(vdf_text: str) -> list[Path]:
    """The library folders listed in Steam's libraryfolders.vdf (each `"path" "..."` entry)."""
    return [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', vdf_text)]


def steam_dir() -> Path | None:
    """Steam's folder, from the registry key Steam writes for the current user."""
    try:
        import winreg
    except ImportError:  # Not Windows.
        return None
    for root, key, value in (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
    ):
        try:
            with winreg.OpenKey(root, key) as k:
                return Path(winreg.QueryValueEx(k, value)[0])
        except OSError:
            continue
    return None


def find_game(steam: Path | None) -> Path | None:
    """The Civ VI install folder in any Steam library, or None."""
    if steam is None:
        return None
    libraries = [steam]
    vdf = steam / "steamapps" / "libraryfolders.vdf"
    if vdf.is_file():
        libraries += library_paths(vdf.read_text(encoding="utf-8", errors="replace"))
    for library in libraries:
        game = library / "steamapps" / "common" / GAME_FOLDER
        if (game / BINARIES).is_dir():
            return game
    return None


def running() -> bool:
    """True if a Civ VI process is running (either build)."""
    if os.name != "nt":
        return False
    out = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, check=False
    ).stdout
    return any(f'"{exe}"' in out for exe in EXES.values())


def tuner_open(timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(TUNER, timeout=timeout):
            return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dx12", action="store_true", help="start the DirectX 12 build")
    parser.add_argument(
        "--wait", type=float, default=180.0, help="seconds to wait for the tuner port (0: none)"
    )
    parser.add_argument("--game-dir", type=Path, default=os.environ.get("CIV6_GAME_DIR"))
    args = parser.parse_args(argv)

    if running():
        print("Civ VI is already running; not starting another.")
    else:
        game = Path(args.game_dir) if args.game_dir else find_game(steam_dir())
        if game is None:
            print("Civ VI not found in any Steam library; pass --game-dir.", file=sys.stderr)
            return 2
        exe = game / BINARIES / EXES["dx12" if args.dx12 else "dx11"]
        if not exe.is_file():
            print(f"No game executable at {exe.name} in the install.", file=sys.stderr)
            return 2
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        subprocess.Popen([str(exe)], cwd=exe.parent, creationflags=flags, close_fds=True)
        print(f"Started {exe.name}.")

    if args.wait <= 0:
        return 0
    deadline = time.monotonic() + args.wait
    while time.monotonic() < deadline:
        if tuner_open():
            print(f"Tuner port {TUNER[1]} is open: the bot can connect.")
            return 0
        time.sleep(2)
    print(
        f"Tuner port {TUNER[1]} did not open in {args.wait:.0f}s. Is EnableTuner set?",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
