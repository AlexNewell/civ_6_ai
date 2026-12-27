"""Start Civilization VI through Steam and wait until its main menu is ready for the bot.

usage: launch_civ.py [--direct [--dx12]] [--wait SECONDS] [--game-dir DIR]

By default the game is started through Steam (`steam://rungameid/289070`), as the Play button
does. Live (2026-12-27): starting `CivilizationVI.exe` directly twice stuck on the startup
spinner with every game log empty; through Steam the menu was ready in about 100 seconds.
`--direct` starts the executable instead (`--dx12` picks that build). Its folder is found from
Steam itself: the Steam folder in the Windows registry, then every library in its
`steamapps/libraryfolders.vdf`, so nothing about one computer is written here. `--game-dir` or
the `CIV6_GAME_DIR` environment variable overrides the search.

If the game is already running it is not started again. The script then waits until the game
is ready: the tuner answers and the main menu (its `LoadGameMenu` Lua state) or a game is up.
The tuner port alone is not enough: it opens early in startup, before the menu can load a save.
Steam must be running, and the game must have `EnableTuner 1` in its AppOptions.txt.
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
STEAM_APP = "steam://rungameid/289070"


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


def menu_ready(timeout: float = 15.0) -> bool:
    """True once the tuner answers and the main menu or a game is up (what `run_game.py --load`
    needs to load a save)."""
    if not tuner_open():
        return False
    try:
        import asyncio

        from civ_mcp.connection import GameConnection
    except ImportError:  # Run outside the project's environment: the port is all we can check.
        return True

    async def check() -> bool:
        connection = GameConnection()
        try:
            await asyncio.wait_for(connection.connect(), timeout)
            names = set(connection.lua_states.values())
            return "LoadGameMenu" in names or connection.ingame_index is not None
        finally:
            await connection.disconnect()

    try:
        return asyncio.run(check())
    except Exception:  # Not answering yet, mid-load, or the state list is not built yet.
        return False


def client_connected() -> bool:
    """True while a bot run or another tuner client is connected (one client at a time)."""
    try:
        from close_civ import busy, processes

        return bool(busy(processes()))
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--direct", action="store_true", help="start the executable, not Steam")
    parser.add_argument("--dx12", action="store_true", help="with --direct: the DirectX 12 build")
    parser.add_argument(
        "--wait", type=float, default=600.0, help="seconds to wait for the menu (0: none)"
    )
    parser.add_argument("--game-dir", type=Path, default=os.environ.get("CIV6_GAME_DIR"))
    args = parser.parse_args(argv)

    if running():
        print("Civ VI is already running; not starting another.")
        if client_connected():
            print("A bot run or the observer is connected, so the menu is not checked.")
            return 0
    elif args.direct:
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
    else:
        if os.name != "nt":
            print("Starting through Steam needs Windows; use --direct.", file=sys.stderr)
            return 2
        os.startfile(STEAM_APP)  # noqa: S606 - the Steam URL, as the Play button sends it.
        print("Asked Steam to start Civ VI.")

    if args.wait <= 0:
        return 0
    deadline = time.monotonic() + args.wait
    while time.monotonic() < deadline:
        if menu_ready():
            print("Civ VI is ready: the menu is up and the tuner answers.")
            return 0
        time.sleep(5)
    print(
        f"Civ VI was not ready after {args.wait:.0f}s. If its window shows Not Responding, close "
        "it with scripts/close_civ.py and launch again. Is EnableTuner set?",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
