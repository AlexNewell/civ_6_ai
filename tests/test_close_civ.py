import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import close_civ  # noqa: E402


def test_a_bot_run_or_the_observer_counts_as_a_connected_client():
    procs = [
        {"Name": "python.exe", "CommandLine": "python scripts/run_game.py --load STD_T1_01"},
        {"Name": "python3.12.exe", "CommandLine": "python scripts/observe_game.py --label x"},
        {"Name": "python.exe", "CommandLine": "python -m pytest"},
        {"Name": "notepad.exe", "CommandLine": "notepad run_game.txt"},
        {"Name": None, "CommandLine": None},
    ]
    assert len(close_civ.busy(procs)) == 2


def test_nothing_connected_is_not_busy():
    assert close_civ.busy([{"Name": "python.exe", "CommandLine": "python -m pytest"}]) == []


def test_a_live_queue_run_counts_as_a_connected_client():
    # Codex on PR 486: run_queue.py --live plays the game in its own process.
    procs = [{"Name": "python.exe", "CommandLine": "python scripts/run_queue.py --live"}]
    assert len(close_civ.busy(procs)) == 1
