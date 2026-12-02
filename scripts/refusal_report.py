"""Summarise the unit actions the game refused in a run, by reason and by operation (issue 451).

Usage: python scripts/refusal_report.py <run>
`<run>` is the run's turn log (`.jsonl`), whose `_bot.log` beside it holds the `action_refused`
lines, or the bot log itself.
"""

import sys
from pathlib import Path

from civ6_ai.refusals import read_refusals, summarise


def bot_log_for(path: Path) -> Path:
    """The bot log for a run given as its turn log, its name without a suffix, or the bot log."""
    if path.name.endswith("_bot.log"):
        return path
    base = path.stem if path.suffix == ".jsonl" else path.name
    return path.with_name(f"{base}_bot.log")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    log = bot_log_for(Path(argv[1]))
    if not log.exists():
        print(f"no bot log at {log}")
        return 1
    result = summarise(read_refusals(log.read_text(encoding="utf-8", errors="replace")))
    print(
        f"{result['total']} refused unit actions, {result['no_reason_or_context']} with "
        "neither reason nor context"
    )
    print("by operation:")
    for op, n in result["by_op"].most_common():
        print(f"  {n:4d}  {op}")
    print("by reason:")
    for reason, n in result["by_reason"].most_common():
        print(f"  {n:4d}  {reason}")
    print("by reason and operation:")
    for (reason, op), n in result["by_reason_op"].most_common():
        print(f"  {n:4d}  {reason}  [{op}]")
    turns = result["by_turn"]
    if turns:
        print("by turn: " + " ".join(f"T{t}={n}" for t, n in sorted(turns.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
