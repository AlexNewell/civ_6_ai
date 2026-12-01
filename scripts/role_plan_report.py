"""Report what the log-only role allocator would have done against what the handlers did (#448).

A static program: it reads `<run>_bot.log` and prints. It makes no game or network calls. A run is
given as `runs/<name>` (the turn log's stem or file name, with or without `.jsonl`).

It joins each turn's `role_plan` end line with the same turn's `military_roles` line, and prints,
per turn:

- mission: units the allocator sent to a camp mission, and how many of them the handlers had on
  the camp (role `camp`);
- released: garrison or cover units of cities whose reachable net threat is at most
  `--net-max` (default 5; a calm city counts as 0) that the allocator gave to the mission, and
  how many such units the handlers held;
- taken: units the allocator took from a city whose net is above `--net-max` (should be 0).

A run with no `role_plan` lines (from before the allocator) prints "not measured", never 0.

    role_plan_report.py runs/<name> [runs/<name2> ...] [--from 30] [--to 90] [--net-max 5]
"""

import argparse
import json
import re
import sys
from pathlib import Path

BOT_LINE = re.compile(r"^\S+ \S+ civ6_ai\.(?P<logger>\S+) (?P<level>[A-Z]+) (?P<msg>.*)$")
NOT_MEASURED = "not measured"
CITY_ROLES = ("garrison", "cover")


def bot_log(spec: str) -> Path:
    path = Path(spec)
    stem = path.name.removesuffix(".jsonl").removesuffix("_bot.log")
    return path.with_name(f"{stem}_bot.log")


def read_lines(path: Path) -> tuple[dict[int, dict], dict[int, dict]]:
    """The last `role_plan` end line and `military_roles` line of each turn."""
    plans: dict[int, dict] = {}
    roles: dict[int, dict] = {}
    if not path.exists():
        return plans, roles
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = BOT_LINE.match(line)
        if not m:
            continue
        name, _, payload = m["msg"].partition(" ")
        if name not in ("role_plan", "military_roles"):
            continue
        try:
            row = json.loads(payload)
        except json.JSONDecodeError:
            continue  # A torn final line.
        turn = row.get("turn")
        if not isinstance(turn, int):
            continue
        if name == "role_plan" and row.get("phase") == "end":
            plans[turn] = row
        elif name == "military_roles":
            roles[turn] = row
    return plans, roles


def city_net(unit: dict) -> float:
    """Reachable net threat of the unit's city; a calm city (no reading) is 0."""
    net = (unit.get("city") or {}).get("net")
    return 0.0 if net is None else float(net)


def turn_row(plan: dict, roles: dict | None, net_max: float) -> dict:
    handled = {u["u"]: u for u in (roles or {}).get("units", [])}
    mission = [u for u in plan["units"] if u["job"] == "mission"]
    on_camp = [u for u in mission if handled.get(u["u"], {}).get("role") == "camp"]
    released, held, taken = [], [], []
    for u in plan["units"]:
        h = handled.get(u["u"])
        if h is None or h.get("role") not in CITY_ROLES or "city" not in h:
            continue
        low = city_net(h) <= net_max
        if low and u["job"] == "mission":
            released.append(u["u"])
        elif low:
            held.append(u["u"])
        elif u["job"] == "mission":
            taken.append(u["u"])
    return {
        "turn": plan["turn"],
        "mission": len(mission),
        "mission_on_camp": len(on_camp),
        "released": len(released),
        "held": len(held),
        "taken": len(taken),
        "ms": plan.get("ms"),
        "replans": plan.get("replans"),
    }


def report(spec: str, first: int | None, last: int | None, net_max: float) -> int:
    plans, roles = read_lines(bot_log(spec))
    print(f"== {spec}")
    turns = [
        t for t in sorted(plans) if (first is None or t >= first) and (last is None or t <= last)
    ]
    if not turns:
        print(f"role_plan lines: {NOT_MEASURED}")
        return 0
    rows = [turn_row(plans[t], roles.get(t), net_max) for t in turns]
    print("turn mission(on camp) released(held) taken  ms replans")
    for r in rows:
        print(
            f"{r['turn']:>4} {r['mission']:>7}({r['mission_on_camp']}) "
            f"{r['released']:>8}({r['held']}) {r['taken']:>5} {r['ms']!s:>5} {r['replans']}"
        )
    n = len(rows)
    two = sum(r["mission"] >= 2 for r in rows)
    print(
        f"turns {n}: mission >= 2 on {two}; allocator took a defender from a city over net "
        f"{net_max:g} on {sum(r['taken'] > 0 for r in rows)}; "
        f"mean allocator ms {sum(r['ms'] or 0 for r in rows) / n:.2f}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--from", dest="first", type=int)
    ap.add_argument("--to", dest="last", type=int)
    ap.add_argument("--net-max", type=float, default=5.0)
    args = ap.parse_args(argv)
    for spec in args.runs:
        report(spec, args.first, args.last, args.net_max)
    return 0


if __name__ == "__main__":
    sys.exit(main())
