"""Replay saved settle decisions with new vs old site weights (issue 432).

For every logged decision, each candidate's logged raw components are re-weighted under both
weight sets; the pick is the best `net_score` among candidates that were not rejected (the log is
sorted that way). Decisions where the two picks differ are listed. Loyalty, travel and fog
penalties are kept as logged; only the site-quality components change. Read-only on the data.

    python scripts/replay_site_weights.py runs runs/archive
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from civ6_ai.policies.settling import SettlingSettings  # noqa: E402
from fit_site_weights import find_runs, read_jsonl  # noqa: E402

WATER_FRESH, WATER_COAST = 2.0, 1.0


def weigh(breakdown: dict, s: SettlingSettings) -> float:
    """The weighted site-quality total of a logged breakdown under settings `s`.

    Raw values are what the log holds; a capital distance of 0 means "no capital known" (the
    first city) and costs nothing."""

    def raw(name: str) -> float:
        value = breakdown.get(name)
        return float(value[0]) if value else 0.0

    water = raw("water")
    bonus = s.fresh_water_bonus if water >= WATER_FRESH else s.coast_bonus if water > 0 else 0.0
    distance = raw("capital_distance")
    total = (
        raw("food") * s.food_weight
        + raw("production") * s.production_weight
        + raw("luxuries") * s.luxury_weight
        + raw("strategics") * s.strategic_weight
        + raw("defense") * s.defense_weight
        + bonus
        + raw("inner_ring") * s.inner_ring_weight
        + raw("outer_ring") * s.outer_ring_weight
        + raw("water_grade") * s.water_grade_weight
        - raw("centre_resource") * s.centre_resource_penalty
        - raw("overlap") * s.overlap_penalty
    )
    if distance:
        total -= abs(distance - s.capital_ideal_distance) * s.capital_distance_weight
    return total


def logged_total(breakdown: dict) -> float:
    return sum(float(v[1]) for v in breakdown.values())


def pick(candidates: list[dict], s: SettlingSettings) -> tuple[dict, float] | None:
    """The best non-rejected candidate and its net score under `s`."""
    best = None
    for c in candidates:
        if c.get("rejected") or not c.get("breakdown"):
            continue
        net = c["net_score"] + weigh(c["breakdown"], s) - logged_total(c["breakdown"])
        key = (-net, c.get("distance", 0), c["x"], c["y"])
        if best is None or key < best[0]:
            best = (key, c, net)
    return None if best is None else (best[1], best[2])


@dataclass
class Change:
    save: str
    run: str
    turn: int
    old: tuple[int, int]
    new: tuple[int, int]
    old_net: float
    new_net: float
    recorded: tuple[int, int] | None
    own_cities: int


def replay_run(base: Path, old: SettlingSettings, new: SettlingSettings):
    """(decisions compared, changes) for one run."""
    path = Path(str(base) + "_settle.jsonl")
    compared, changes = 0, []
    for d in read_jsonl(path):
        cands = d.get("candidates") or []
        if not any(c.get("breakdown") for c in cands):
            continue
        a, b = pick(cands, old), pick(cands, new)
        if a is None or b is None:
            continue
        compared += 1
        if (a[0]["x"], a[0]["y"]) != (b[0]["x"], b[0]["y"]):
            target = d.get("target")
            changes.append(
                Change(
                    base.name[:9],
                    base.name,
                    d.get("turn", 0),
                    (a[0]["x"], a[0]["y"]),
                    (b[0]["x"], b[0]["y"]),
                    a[1],
                    b[1],
                    tuple(target) if target else None,
                    len(d.get("own_cities") or []),
                )
            )
    return compared, changes


def group(changes: list[Change]) -> list[tuple[Change, int, int, int]]:
    """One row per situation (save, cities owned, old pick, new pick): the first change, the
    last turn it held, and how many decisions (repeats across runs count once per run/turn)."""
    rows: dict[tuple, list[Change]] = {}
    for c in sorted(changes, key=lambda c: (c.save, c.turn, c.run)):
        rows.setdefault((c.save, c.own_cities, c.old, c.new), []).append(c)
    out = []
    for cs in rows.values():
        turns = {c.turn for c in cs}
        out.append((cs[0], min(turns), max(turns), len(cs)))
    return sorted(out, key=lambda r: (r[0].save, r[1]))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("roots", nargs="+", type=Path)
    args = ap.parse_args(argv)
    new = SettlingSettings()
    old = SettlingSettings.legacy_site_weights()
    runs = find_runs(args.roots)
    total, changes = 0, []
    for base in runs:
        n, ch = replay_run(base, old, new)
        total += n
        changes += ch
    rows = group(changes)
    print(f"runs: {len(runs)}; decisions with a breakdown: {total}; pick changes: {len(changes)}")
    print(f"distinct situations (save, cities owned, old pick, new pick): {len(rows)}")
    print(
        f"{'save':<10}{'cities':>7}{'turns':>9}  {'old pick':<10}{'new pick':<10}"
        f"{'old net':>8}{'new net':>8}{'n':>5}"
    )
    for c, first, last, n in rows:
        print(
            f"{c.save:<10}{c.own_cities:>7}{f'{first}-{last}':>9}  "
            f"{f'{c.old[0]},{c.old[1]}':<10}{f'{c.new[0]},{c.new[1]}':<10}"
            f"{c.old_net:>8.1f}{c.new_net:>8.1f}{n:>5}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
