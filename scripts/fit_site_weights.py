"""Calibrate the settle-site score weights against how founded cities performed (issue 432).

Reads archived bot runs (`<base>.jsonl`, `<base>_events.jsonl`, `<base>_settle.jsonl`), joins each
founded city with the settle-log breakdown of the candidate at its tile (latest decision before
founding), measures the yields it realised over the next 30 / 60 turns, and fits a ridge model on
the raw component values. Pure Python (no numpy). Read-only on the data.

    python scripts/fit_site_weights.py runs runs/archive --horizon 30 60
"""

from __future__ import annotations

import argparse
import contextlib
import json
import random
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Raw components the fit uses. Ring yields and the centre resource are not computed live, so
# they read 0 in every log and cannot be fitted. "capital_gap" is |distance - ideal|.
FEATURES = (
    "food",
    "production",
    "luxuries",
    "strategics",
    "defense",
    "water",
    "overlap",
    "capital_gap",
)
SHORT_FEATURES = ("food", "production", "overlap", "capital_gap")
YIELD_KEYS = ("food", "production", "science", "culture", "gold")
CAPITAL_IDEAL = 6


@dataclass
class FoundedCity:
    run: str
    save: str
    turn: int
    x: int
    y: int
    city_id: int
    raw: dict[str, float]
    series: list[dict] = field(default_factory=list)  # Per-turn yields, founding turn on.

    def total(self, horizon: int, keys=YIELD_KEYS) -> float | None:
        """Summed yields over the `horizon` turns after founding; None if the run ended earlier."""
        window = self.series[1 : horizon + 1]
        if len(window) < horizon:
            return None
        return float(sum(row.get(k, 0.0) for row in window for k in keys))


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            with contextlib.suppress(json.JSONDecodeError):
                rows.append(json.loads(line))
    return rows


def features_from_breakdown(breakdown: dict, ideal: int = CAPITAL_IDEAL) -> dict[str, float]:
    """The fit's raw features from a logged breakdown (`name: [raw, weighted]`)."""

    def raw(name: str) -> float:
        value = breakdown.get(name)
        return float(value[0]) if value else 0.0

    capital = raw("capital_distance")
    return {
        "food": raw("food"),
        "production": raw("production"),
        "luxuries": raw("luxuries"),
        "strategics": raw("strategics"),
        "defense": raw("defense"),
        "water": raw("water"),
        "overlap": raw("overlap"),
        "capital_gap": abs(capital - ideal) if capital else 0.0,
    }


def chosen_candidate(decisions: list[dict], turn: int, x: int, y: int) -> dict | None:
    """The candidate at (x, y) from the latest decision at or before `turn` that logged one."""
    best = None
    for d in decisions:
        if d.get("turn", 0) > turn:
            continue
        for cand in d.get("candidates") or []:
            if cand.get("x") == x and cand.get("y") == y and cand.get("breakdown"):
                best = cand
    return best


def load_run(base: Path) -> list[FoundedCity]:
    """Founded cities of one run with their site features and yield series (capital excluded)."""
    settle = Path(str(base) + "_settle.jsonl")
    events = Path(str(base) + "_events.jsonl")
    main = Path(str(base) + ".jsonl")
    if not (settle.exists() and events.exists() and main.exists()):
        return []
    decisions = read_jsonl(settle)
    if not any(c.get("breakdown") for d in decisions for c in d.get("candidates") or []):
        return []
    gained = [e for e in read_jsonl(events) if e.get("kind") == "city_gained"]
    gained.sort(key=lambda e: e["turn"])
    by_city: dict[int, dict[int, dict]] = {}
    for rec in read_jsonl(main):
        for row in rec.get("city_yields") or []:
            by_city.setdefault(row["city_id"], {})[rec["turn"]] = row
    out = []
    for i, e in enumerate(gained):
        if i == 0 or e["turn"] <= 2:  # The capital.
            continue
        cand = chosen_candidate(decisions, e["turn"], e["x"], e["y"])
        if cand is None:
            continue
        turns = by_city.get(e["city_id"], {})
        series = [turns[t] for t in range(e["turn"], max(turns, default=0) + 1) if t in turns]
        out.append(
            FoundedCity(
                run=base.name,
                save=base.name[:9],
                turn=e["turn"],
                x=e["x"],
                y=e["y"],
                city_id=e["city_id"],
                raw=features_from_breakdown(cand["breakdown"]),
                series=series,
            )
        )
    return out


def find_runs(roots: list[Path]) -> list[Path]:
    bases = set()
    for root in roots:
        for p in root.rglob("*_settle.jsonl"):
            bases.add(p.with_name(p.name[: -len("_settle.jsonl")]))
    return sorted(bases, key=lambda p: p.name)


def dedupe(cities: list[FoundedCity]) -> list[FoundedCity]:
    """One city per (save, founding turn, site): repeats of the same game share the key. The
    run with the longest yield record wins (ties: the latest run, which has the current code)."""
    keep: dict[tuple, FoundedCity] = {}
    for c in sorted(cities, key=lambda c: (len(c.series), c.run)):
        keep[(c.save, c.turn, c.x, c.y)] = c
    return sorted(keep.values(), key=lambda c: (c.save, c.turn))


# ---- Ridge regression in pure Python ----------------------------------------------------


def solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting for a small dense system."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        m[col], m[piv] = m[piv], m[col]
        if abs(m[col][col]) < 1e-12:
            raise ValueError("singular system")
        for r in range(col + 1, n):
            f = m[r][col] / m[col][col]
            for c in range(col, n + 1):
                m[r][c] -= f * m[col][c]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (m[i][n] - sum(m[i][j] * x[j] for j in range(i + 1, n))) / m[i][i]
    return x


def ridge(xs: list[list[float]], ys: list[float], lam: float) -> tuple[list[float], float]:
    """Ridge on standardised features: returns (coefficients per raw unit, intercept)."""
    n, p = len(xs), len(xs[0])
    means = [sum(r[j] for r in xs) / n for j in range(p)]
    sds = []
    for j in range(p):
        var = sum((r[j] - means[j]) ** 2 for r in xs) / n
        sds.append(var**0.5 or 1.0)
    ym = sum(ys) / n
    z = [[(r[j] - means[j]) / sds[j] for j in range(p)] for r in xs]
    a = [
        [sum(z[k][i] * z[k][j] for k in range(n)) + (lam if i == j else 0.0) for j in range(p)]
        for i in range(p)
    ]
    b = [sum(z[k][i] * (ys[k] - ym) for k in range(n)) for i in range(p)]
    beta = solve(a, b)
    coef = [beta[j] / sds[j] for j in range(p)]
    return coef, ym - sum(coef[j] * means[j] for j in range(p))


def design(cities: list[FoundedCity], horizon: int, outcome: str, names: tuple[str, ...]):
    """Rows (features + founding turn), outcome values and the cities that have the window."""
    xs, ys, kept = [], [], []
    for c in cities:
        keys = ("production",) if outcome == "production" else YIELD_KEYS
        y = c.total(horizon, keys)
        if y is None:
            continue
        xs.append([c.raw[n] for n in names] + [float(c.turn)])
        ys.append(y)
        kept.append(c)
    return xs, ys, kept


def fit(cities, horizon, outcome, lam, names=FEATURES, boots=500, seed=1):
    """Ridge fit with a bootstrap over cities. The founding turn is a control column."""
    xs, ys, kept = design(cities, horizon, outcome, names)
    n = len(ys)
    if n < 6:
        return None
    cols = [j for j in range(len(names)) if len({r[j] for r in xs}) > 1] + [len(names)]
    labels = [names[j] for j in cols[:-1]] + ["founding_turn"]
    sub = [[r[j] for j in cols] for r in xs]
    coef, _ = ridge(sub, ys, lam)
    rng = random.Random(seed)
    samples = []
    for _ in range(boots):
        idx = [rng.randrange(n) for _ in range(n)]
        try:
            c, _ = ridge([sub[i] for i in idx], [ys[i] for i in idx], lam)
        except ValueError:
            continue
        samples.append(c)
    rows = {}
    sds = {}
    for k, label in enumerate(labels):
        vals = sorted(s[k] for s in samples)
        rows[label] = (coef[k], vals[int(0.025 * len(vals))], vals[int(0.975 * len(vals)) - 1])
        col = [r[k] for r in sub]
        m = sum(col) / n
        sds[label] = (sum((v - m) ** 2 for v in col) / n) ** 0.5
    return {
        "n": n,
        "coef": rows,
        "sd": sds,
        "mean_y": sum(ys) / n,
        "samples": samples,
        "labels": labels,
    }


def to_score_scale(coef, samples, labels, food_weight: float = 2.0):
    """Coefficients as score weights relative to the food coefficient (food = `food_weight`).

    Overlap and capital_gap come out negative: a penalty per unit. The interval is the bootstrap
    2.5-97.5 percentile of the ratio, over resamples whose food coefficient is positive."""
    out = {}
    if "food" not in labels or coef["food"][0] <= 0:
        return out
    fi = labels.index("food")
    base = coef["food"][0]
    for k, label in enumerate(labels):
        if label in ("food", "founding_turn"):
            continue
        ratios = sorted(s[k] / s[fi] * food_weight for s in samples if s[fi] > 0)
        if not ratios:
            continue
        lo = ratios[int(0.025 * len(ratios))]
        hi = ratios[max(int(0.975 * len(ratios)) - 1, 0)]
        out[label] = (coef[label][0] / base * food_weight, lo, hi)
    return out


def report(cities, horizon, outcome, lam, boots, names=FEATURES) -> None:
    res = fit(cities, horizon, outcome, lam, names=names, boots=boots)
    print(f"\n== outcome: {outcome} yields, {horizon} turns after founding, lambda={lam} ==")
    if res is None:
        print("too few cities with a full window")
        return
    print(f"cities: {res['n']}  mean outcome: {res['mean_y']:.1f}")
    scale = to_score_scale(res["coef"], res["samples"], res["labels"])
    print(
        f"{'component':<14}{'yield/unit':>11}{'95% low':>9}{'95% high':>9}{'sd':>7}"
        f"{'score wt':>10}{'low':>8}{'high':>8}  sign-stable"
    )
    for label in res["labels"]:
        c, lo, hi = res["coef"][label]
        sw = scale.get(label)
        sws = f"{sw[0]:>10.2f}{sw[1]:>8.2f}{sw[2]:>8.2f}" if sw else f"{'':>26}"
        stable = "yes" if lo > 0 or hi < 0 else "no"
        print(f"{label:<14}{c:>11.3f}{lo:>9.3f}{hi:>9.3f}{res['sd'][label]:>7.2f}{sws}  {stable}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("roots", nargs="+", type=Path, help="directories holding run files")
    ap.add_argument("--horizon", type=int, nargs="+", default=[20, 30, 60])
    ap.add_argument(
        "--features",
        nargs="+",
        choices=FEATURES,
        default=None,
        help="restrict the fit to these components (default: all, then a short list)",
    )
    ap.add_argument("--lam", type=float, default=10.0, help="ridge strength (standardised)")
    ap.add_argument("--boots", type=int, default=500)
    ap.add_argument(
        "--outcome", choices=("total", "production"), nargs="+", default=["total", "production"]
    )
    args = ap.parse_args(argv)
    runs = find_runs(args.roots)
    raw: list[FoundedCity] = []
    for base in runs:
        raw.extend(load_run(base))
    cities = dedupe(raw)
    saves = sorted({c.save for c in cities})
    print(
        f"runs scanned: {len(runs)}; founded cities joined: {len(raw)}; "
        f"after dedup (save, turn, site): {len(cities)}; saves: {', '.join(saves)}"
    )
    for h in args.horizon:
        print(f"with a full {h}-turn window: {sum(c.total(h) is not None for c in cities)}")
    for h in args.horizon:
        for o in args.outcome:
            if args.features:
                report(cities, h, o, args.lam, args.boots, tuple(args.features))
                continue
            report(cities, h, o, args.lam, args.boots)
            report(cities, h, o, args.lam, args.boots, SHORT_FEATURES)
    return 0


if __name__ == "__main__":
    sys.exit(main())
