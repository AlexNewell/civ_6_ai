"""Measure real settler trips against the planner's estimate, by delay cause (epic #440, slice 1).

Offline only: reads the archived settle logs (`<base>_settle.jsonl`, one decision per settler per
turn) and, when present, the threat map (`<base>_threatmap.jsonl`) and bot log (`<base>_bot.log`).
Nothing here talks to the game or changes bot behaviour.

A trip starts at a settler's first decision that has a target; its first estimate is the `turns` of
that target's candidate. The trip ends when the settler founds a city (actual = found turn minus
first decision turn), is lost or disbanded, or the run ends while it is still walking (censored).
Each decision turn is given a category (walk, escort_move, escort_gather, flee, refused move,
terrain step, hold by reason). The extra turns (actual minus estimate) are then attributed:

* the first `estimate` walking turns on the final target are the expected walk and cost nothing;
* a walking turn beyond that is "slower than estimated" (plain move), or an escort_move / terrain
  step excess, by its category;
* a walking turn spent on a target that was later replaced is a retarget cost;
* hold, escort_gather, flee, refused and no_site turns are delays under their own name;
* if the settler was faster than the estimate, the shortfall is a negative "faster" entry.

Runs that replay the same save with the same code give identical trips, so trips are de-duplicated
by (save, unit id, first decision turn, outcome and site).

Slice 2 (the trip model, `expected_trip_turns` in `civ6_ai.movement`):

* `--fit` fits the model's delay terms by least absolute error on the founded trips that have a
  threat-map reading, and reports the error on a held-out half, the other way round, and with each
  save left out in turn, against the plain walk estimate;
* a run made with the model logs `expected_turns` and `route_heat` per candidate; when the logs
  have them, the report scores the logged expected turns against the real trips, next to the walk
  estimate (the live check of the model).

    settler_trips.py [runs folder ...]      (default: ./runs and its archive/*/ folders)
    settler_trips.py --fit [runs folder ...]

    settler_trips.py [runs folder ...]      (default: ./runs and its archive/*/ folders)
    settler_trips.py --fit [runs folder ...]
"""

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

from civ6_ai.movement import MovementSettings, expected_trip_turns, straight_line
from civ6_ai.state.reader import STANDARD_MAP_WIDTH
from civ6_ai.state.reader import hex_distance as _hex_distance

WALKING = {"walk", "escort_move", "terrain_step"}
MAP_WIDTH = STANDARD_MAP_WIDTH  # The standard map; x wraps at this width.
NEAR_HOSTILE = 6  # A hostile this many tiles from the settler counts as "near".
HEAT_RADIUS = 1  # "Near the route": within this many tiles of a route cell.


# ---------------------------------------------------------------- hex geometry


def hex_distance(a: tuple[int, int], b: tuple[int, int], map_width: int | None = MAP_WIDTH) -> int:
    """Tiles between two tiles, the short way round the map seam (the repo's own helper)."""
    return _hex_distance(a[0], a[1], b[0], b[1], map_width)


def hex_line(
    a: tuple[int, int], b: tuple[int, int], map_width: int | None = MAP_WIDTH
) -> list[tuple[int, int]]:
    """The straight line of tiles from a to b, both included (the repo's own helper)."""
    return [(x, y) for x, y in straight_line(a[0], a[1], b[0], b[1], map_width)]


# ---------------------------------------------------------------- row categories


def hold_cause(reason: str) -> str:
    r = reason.lower()
    if "escort could not move" in r:
        return "hold: escort could not move"
    if "escort joins first" in r:
        return "hold: waiting for an escort to join"
    if "stays inside" in r or "waits inside" in r:
        return "hold: hostiles near the city"
    if "every step towards the site was refused" in r:
        return "hold: every step refused"
    if "no escort is free" in r:
        return "hold: hostile on route, no escort free"
    if "would not hold" in r:
        return "hold: escort too weak"
    if "fleeing to a city was refused" in r:
        return "hold: flee refused"
    if "no reachable tile is safer" in r:
        return "hold: no safer tile"
    return "hold: other"


def row_category(row: dict) -> str:
    """What this decision turn was spent on."""
    action = row.get("action", "")
    reason = str(row.get("reason") or "")
    result = str(row.get("result") or "")
    if action == "hold":
        return hold_cause(reason)
    if action == "flee":
        return "flee"
    if action == "no_site":
        return "no_site"
    if action == "escort_gather":
        return "refused move" if result.startswith("Error") else "escort_gather"
    if action == "escort_move":
        return "refused move" if result.startswith("Error") else "escort_move"
    if action == "move":
        if reason.startswith("move refused"):
            return "refused move"
        if "long move was refused" in reason:
            return "terrain_step"
        if result.startswith("Error"):
            return "refused move"
        return "walk"
    return action or "other"


def is_walking(category: str) -> bool:
    return category in WALKING


# ---------------------------------------------------------------- trip reconstruction


def _is_retreat(row: dict) -> bool:
    """A flee, or a hold because fleeing was refused: its `target` is where to retreat to."""
    return row.get("action") == "flee" or "fleeing to a city" in str(row.get("reason") or "")


def _target(row: dict) -> tuple[int, int] | None:
    """The settlement target of a decision; None for a retreat, whose target is not a plan."""
    if _is_retreat(row):
        return None
    t = row.get("target")
    return (int(t[0]), int(t[1])) if t else None


def _estimate(row: dict, target: tuple[int, int] | None) -> int | None:
    if target is None:
        return None
    for c in row.get("candidates") or []:
        if (c.get("x"), c.get("y")) == target:
            return c.get("turns")
    return None


def _path_threat(row: dict, target: tuple[int, int] | None) -> bool | None:
    if target is None:
        return None
    for c in row.get("candidates") or []:
        if (c.get("x"), c.get("y")) == target:
            return bool(c.get("path_threat"))
    return None


def _logged(row: dict, target: tuple[int, int] | None, key: str) -> float | None:
    """A candidate field the bot logged for the target (`expected_turns`, `route_heat`), if any."""
    if target is None:
        return None
    for c in row.get("candidates") or []:
        if (c.get("x"), c.get("y")) == target:
            return c.get(key)
    return None


def _hostiles_near(row: dict) -> int:
    return sum(
        1 for t in row.get("threats") or [] if t.get("distance_to_settler", 99) <= NEAR_HOSTILE
    )


def build_trips(rows: list[dict], run_end: int | None = None) -> list[dict]:
    """One trip per settler unit that had a target, from a run's settle decisions (any order).

    `run_end` is the run's last turn; a trip with no ending whose last decision is within a turn
    of it is censored, otherwise the settler vanished (lost).
    """
    by_unit: dict[int, dict[int, dict]] = defaultdict(dict)
    for row in rows:
        if row.get("unit_id") is None:
            continue
        by_unit[row["unit_id"]][row["turn"]] = row  # one decision per turn, the last wins
    last_turn_seen = max((r["turn"] for r in rows), default=0)
    end = run_end if run_end is not None else last_turn_seen
    trips = []
    for unit, turns in by_unit.items():
        seq = [turns[t] for t in sorted(turns)]
        start = next((i for i, r in enumerate(seq) if _target(r) is not None), None)
        if start is None:
            continue
        seq = seq[start:]
        trips.append(_trip(unit, seq, end))
    return trips


def _found_site(row: dict) -> tuple[int, int] | None:
    """Where a found decision founded: the FOUNDED result, else the target, else where it stood.
    A settler that steps onto an adjacent site and founds logs its old position in x and y."""
    m = re.match(r"FOUNDED\|(\d+),(\d+)", str(row.get("result") or ""))
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return _target(row) or (row.get("x"), row.get("y"))


def _trip(unit: int, seq: list[dict], end: int) -> dict:
    first = seq[0]
    first_turn = first["turn"]
    target0 = _target(first)
    est = _estimate(first, target0)
    terminal = None
    for i, r in enumerate(seq):
        if r["action"] in ("found", "disband"):
            terminal = r
            seq_walk = seq[:i]
            break
    else:
        seq_walk = seq
    last = seq[-1]
    if terminal is not None and terminal["action"] == "found":
        outcome = "founded"
        end_turn = terminal["turn"]
    elif terminal is not None:
        outcome = "disbanded"
        end_turn = terminal["turn"]
    elif last["turn"] >= end - 1:
        outcome = "censored"
        end_turn = last["turn"] + 1
    else:
        outcome = "lost"
        end_turn = last["turn"] + 1
    elapsed = end_turn - first_turn
    # Targets over the trip; a change after the first is a retarget.
    # The founding decision can name a new site (founding where it stands, or an adjacent step);
    # it counts as the last target but not as an elapsed turn.
    founding = _found_site(terminal) if outcome == "founded" else None
    plan = [(i, _target(r)) for i, r in enumerate(seq_walk)]
    if founding is not None:
        plan.append((len(seq_walk), founding))
    targets = []
    for _, t in plan:
        if t is not None and (not targets or targets[-1] != t):
            targets.append(t)
    final_target = targets[-1] if targets else target0
    # The final stint: the last time the target changed to the final target, so a trip that goes
    # A, B, A counts the B turns (and the first A turns) as retarget cost.
    final_start, previous = 0, None
    for i, t in plan:
        if t is None:
            continue
        if t != previous and t == final_target:
            final_start = i
        previous = t
    cats = [row_category(r) for r in seq_walk]
    causes, walk_budget = Counter(), est or 0
    for i, cat in enumerate(cats):
        # A decision stands for its own turn; turns until the next decision (or the end of the
        # trip) with no logged decision, such as a settler with no moves left, are their own cause.
        next_turn = seq_walk[i + 1]["turn"] if i + 1 < len(seq_walk) else end_turn
        if next_turn - seq_walk[i]["turn"] > 1:
            causes["no decision logged"] += next_turn - seq_walk[i]["turn"] - 1
        if i < final_start:
            causes["retarget" if is_walking(cat) else cat] += 1
        elif is_walking(cat):
            if walk_budget > 0:
                walk_budget -= 1
            else:
                causes["slower than estimated" if cat == "walk" else cat] += 1
        else:
            causes[cat] += 1
    if walk_budget > 0 and outcome == "founded":
        causes["faster than estimated"] = -walk_budget
    return {
        "unit_id": unit,
        "first_turn": first_turn,
        "end_turn": end_turn,
        "outcome": outcome,
        "site": _found_site(terminal) if outcome == "founded" else None,
        "start": (first.get("x"), first.get("y")),
        "last_pos": (last.get("x"), last.get("y")),
        "last_turn": last["turn"],
        "first_target": target0,
        "estimate": est,
        "elapsed": elapsed,
        "error": (elapsed - est) if (est is not None and outcome == "founded") else None,
        "retargets": max(0, len(targets) - 1),
        "turns": [
            (r["turn"], r["action"], row_category(r), str(r.get("reason") or "")) for r in seq_walk
        ],
        "causes": dict(causes),
        "walk_first": bool(
            first["action"] == "found" and _found_site(first) == (first.get("x"), first.get("y"))
        ),
        "path_threat": _path_threat(first, target0),
        "expected_logged": _logged(first, target0, "expected_turns"),
        "heat_logged": _logged(first, target0, "route_heat"),
        "hostiles_near": _hostiles_near(first),
        "hostiles_max": max((_hostiles_near(r) for r in seq_walk), default=0),
        "escort_first": first["action"] in ("escort_move", "escort_gather"),
        "escort_any": any(r["action"] in ("escort_move", "escort_gather") for r in seq_walk),
        "route_threat": None,
        "route_threat_near": None,
    }


# ---------------------------------------------------------------- threat-map join


def route_threat(heat: dict[tuple[int, int], float], a, b) -> tuple[float, float]:
    """Highest threat-map value on the straight route a to b, and within HEAT_RADIUS of it."""
    line = hex_line(a, b)
    on = max((heat.get(c, 0.0) for c in line), default=0.0)
    near = on
    if heat:
        cells = set(line)
        for (x, y), v in heat.items():
            if v > near and any(hex_distance((x, y), c) <= HEAT_RADIUS for c in cells):
                near = v
    return on, near


def load_heat(path: Path, turns: set[int]) -> dict[int, dict[tuple[int, int], float]]:
    out: dict[int, dict[tuple[int, int], float]] = {}
    if not path.exists() or not turns:
        return out
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("turn") in turns:
                out[rec["turn"]] = {(c[0], c[1]): c[2] for c in rec.get("heat") or []}
    return out


def attach_threat(trips: list[dict], heat_by_turn: dict[int, dict]) -> None:
    for t in trips:
        heat = heat_by_turn.get(t["first_turn"])
        if t["heat_logged"] is not None:  # The bot logged the route heat it used.
            t["route_threat"] = t["heat_logged"]
        elif heat is not None and t["first_target"] is not None and None not in t["start"]:
            t["route_threat"], t["route_threat_near"] = route_threat(
                heat, t["start"], t["first_target"]
            )


# ---------------------------------------------------------------- files


def run_end_turn(turn_log: Path) -> int | None:
    if not turn_log.exists():
        return None
    last = None
    for line in turn_log.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r'\{"turn": (\d+)', line)
        if m:
            last = int(m.group(1))
    return last


def save_of(name: str) -> str:
    m = re.match(r"(.+?)_\d{8}T\d{6}Z", name)
    return m.group(1) if m else name


def read_rows(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def classify_lost(trip: dict, log: Path) -> str:
    """Captured only if the bot log has a `military_capture` record for a settler that matches the
    trip: unit kind UNIT_SETTLER, lost within a turn or two of the trip's last decision, and taken
    within two tiles of where it was last seen. The record has no unit id, and
    `military_capture_unknown` is not evidence; otherwise the settler is just lost."""
    last_pos, last_turn = trip.get("last_pos"), trip.get("last_turn")
    if not log.exists() or last_pos is None or last_turn is None or None in last_pos:
        return "lost"
    mark = "military_capture "
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        _, found, rest = line.partition(mark)
        if not found:
            continue
        try:
            rec = json.loads(rest)
            if rec.get("unit") != "UNIT_SETTLER":
                continue
            at, lost = rec["from"], rec["lost"]
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            continue
        near = hex_distance((at[0], at[1]), (last_pos[0], last_pos[1])) <= 2
        if last_turn - 1 <= lost <= last_turn + 2 and near:
            return "captured"
    return "lost"


def settle_files(roots: list[Path]) -> list[Path]:
    files = []
    for root in roots:
        files += sorted(root.glob("*_settle.jsonl"))
        files += sorted(root.glob("archive/*/*_settle.jsonl"))
    return files


def collect(roots: list[Path]) -> tuple[list[dict], dict]:
    """All trips across the runs, de-duplicated, plus counts of what was read."""
    trips, seen, info = [], {}, {"runs": 0, "raw": 0, "dup": 0, "no_walk": 0}
    per_save_runs: dict[str, int] = Counter()
    for file in settle_files(roots):
        base = file.name[: -len("_settle.jsonl")]
        rows = read_rows(file)
        if not rows:
            continue
        info["runs"] += 1
        save = save_of(base)
        per_save_runs[save] += 1
        run = build_trips(rows, run_end_turn(file.with_name(base + ".jsonl")))
        for t in run:
            t["run"], t["save"] = base, save
            if t["outcome"] == "lost":
                t["outcome"] = classify_lost(t, file.with_name(base + "_bot.log"))
        attach_threat(
            run,
            load_heat(file.with_name(base + "_threatmap.jsonl"), {t["first_turn"] for t in run}),
        )
        for t in run:
            info["raw"] += 1
            if t["walk_first"]:
                info["no_walk"] += 1
                continue
            # The whole measured trajectory is the identity, so different code versions that
            # share endpoints stay distinct and only true replays collapse.
            key = (
                save,
                t["unit_id"],
                t["first_turn"],
                t["end_turn"],
                t["outcome"],
                t["site"],
                t["estimate"],
                tuple((turn, action, category) for turn, action, category, _ in t["turns"]),
            )
            if key in seen:
                seen[key]["copies"] += 1
                info["dup"] += 1
                continue
            t["copies"] = 1
            seen[key] = t
            trips.append(t)
    info["per_save_runs"] = dict(per_save_runs)
    return trips, info


# ---------------------------------------------------------------- statistics


def pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3:
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if sx == 0 or sy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / (sx * sy)


def summarise(trips: list[dict]) -> dict:
    """Error and cause figures for one group of trips."""
    done = [t for t in trips if t["outcome"] == "founded" and t["estimate"] is not None]
    out = {"n": len(done), "outcomes": Counter(t["outcome"] for t in trips)}
    if not done:
        return out
    est = [t["estimate"] for t in done]
    act = [t["elapsed"] for t in done]
    err = [t["error"] for t in done]
    out.update(
        est_mean=statistics.fmean(est),
        est_median=statistics.median(est),
        act_mean=statistics.fmean(act),
        act_median=statistics.median(act),
        mae=statistics.fmean(abs(e) for e in err),
        bias=statistics.fmean(err),
        within1=sum(1 for e in err if abs(e) <= 1) / len(err),
    )
    delay = Counter()
    for t in done:
        for cause, n in t["causes"].items():
            delay[cause] += n
    positive = sum(n for n in delay.values() if n > 0)
    out["delay_turns"] = dict(delay)
    out["delay_share"] = {c: n / positive for c, n in delay.items() if n > 0 and positive}
    out["correlations"] = correlations(done)
    return out


def correlations(done: list[dict]) -> dict:
    def col(key, conv=float):
        rows = [(t["error"], conv(t[key])) for t in done if t.get(key) is not None]
        return pearson([r[1] for r in rows], [r[0] for r in rows]), len(rows)

    return {
        "route_threat": col("route_threat"),
        "route_threat_near": col("route_threat_near"),
        "path_threat": col("path_threat"),
        "hostiles_near": col("hostiles_near"),
        "escort_first": col("escort_first"),
        "estimate": col("estimate"),
    }


def group_means(done: list[dict], key) -> dict:
    groups = defaultdict(list)
    for t in done:
        k = key(t)
        if k is not None:
            groups[k].append(t["error"])
    return {
        k: (len(v), statistics.fmean(v))
        for k, v in sorted(groups.items(), key=lambda kv: str(kv[0]))
    }


# ---------------------------------------------------------------- report


def offset_maes(done: list[dict]) -> dict:
    """What a slice-2 model could gain: MAE of the estimate alone, with the median error added, and
    with the median error of each route-threat bucket added (in-sample, so an upper bound)."""

    def mae(adjust) -> float:
        return statistics.fmean(abs(t["error"] - adjust(t)) for t in done)

    def bucket(t):
        v = t["route_threat"]
        return None if v is None else (0 if v == 0 else (1 if v < 30 else 2))

    med = statistics.median(t["error"] for t in done)
    by_bucket = {}
    for k in {bucket(t) for t in done}:
        by_bucket[k] = statistics.median(t["error"] for t in done if bucket(t) == k)
    return {
        "estimate alone": mae(lambda t: 0),
        "plus median error": mae(lambda t: med),
        "plus median error per route-threat bucket": mae(lambda t: by_bucket[bucket(t)]),
    }


# ---------------------------------------------------------------- trip model fit (slice 2)

FIT_FORMS = {
    "offset only": ("trip_delay_base",),
    "offset + hot route": ("trip_delay_base", "trip_delay_heat"),
    "offset + hot route + hostiles + path_threat": (
        "trip_delay_base",
        "trip_delay_heat",
        "trip_delay_hostile",
        "trip_delay_path",
    ),
}
FIT_GRID = [v * 0.5 for v in range(0, 41)]  # Each delay term: 0 to 20 turns in half turns.


def fit_rows(trips: list[dict]) -> list[dict]:
    """Founded trips with an estimate and a route threat reading, in a fixed order."""
    rows = [
        t
        for t in trips
        if t["outcome"] == "founded" and t["estimate"] is not None and t["route_threat"] is not None
    ]
    return sorted(rows, key=lambda t: (t["save"], t["first_turn"], t["unit_id"], t["run"]))


def model_turns(t: dict, settings: MovementSettings) -> float:
    return expected_trip_turns(
        t["estimate"],
        t["route_threat"],
        t["hostiles_near"],
        bool(t["path_threat"]),
        settings,
    )


def model_mae(rows: list[dict], settings: MovementSettings) -> float:
    return statistics.fmean(abs(t["elapsed"] - model_turns(t, settings)) for t in rows)


def fit_model(rows: list[dict], terms: tuple[str, ...]) -> MovementSettings:
    """Delay terms that minimise the mean absolute error, by coordinate descent on a half-turn
    grid, starting from the median error as the offset and the other terms 0."""
    start = max(0.0, statistics.median(t["elapsed"] - t["estimate"] for t in rows))
    settings = MovementSettings(
        trip_delay_base=start, trip_delay_heat=0.0, trip_delay_hostile=0.0, trip_delay_path=0.0
    )
    for _ in range(8):
        before = settings
        for term in terms:
            settings = min(
                (replace(settings, **{term: v}) for v in FIT_GRID),
                key=lambda cand, term=term: (model_mae(rows, cand), getattr(cand, term)),
            )
        if settings == before:
            break
    return settings


def fit_report(trips: list[dict]) -> str:
    """Fit on one half, score on the other (both ways), and leave each save out in turn."""
    rows = fit_rows(trips)
    if len(rows) < 8:
        return "Not enough trips with a threat reading to fit."
    saves = sorted({t["save"] for t in rows})
    half_a, half_b = rows[0::2], rows[1::2]
    plain = MovementSettings(trip_delay_base=0.0, trip_delay_heat=0.0)
    counts = ", ".join(f"{s} {sum(1 for t in rows if t['save'] == s)}" for s in saves)
    lines = [
        f"Fit on {len(rows)} founded trips with a threat reading (saves: {counts}). Halves "
        "alternate down the list ordered by save, turn and unit.",
        f"The walk estimate alone: MAE {model_mae(rows, plain):.2f} on all, "
        f"{model_mae(half_a, plain):.2f} on half A, {model_mae(half_b, plain):.2f} on half B.",
        "",
        "| form | fitted on all | in-sample MAE | fit A, score B | fit B, score A | "
        "held-out mean | leave one save out (MAE per save) |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, terms in FIT_FORMS.items():
        full = fit_model(rows, terms)
        a_to_b = model_mae(half_b, fit_model(half_a, terms))
        b_to_a = model_mae(half_a, fit_model(half_b, terms))
        per_save = []
        for save in saves:
            train = [t for t in rows if t["save"] != save]
            test = [t for t in rows if t["save"] == save]
            if train and test:
                per_save.append(f"{save} {model_mae(test, fit_model(train, terms)):.2f}")
        coefs = ", ".join(f"{term[len('trip_delay_') :]} {getattr(full, term):g}" for term in terms)
        lines.append(
            f"| {name} | {coefs} | {model_mae(rows, full):.2f} | {a_to_b:.2f} | {b_to_a:.2f} | "
            f"{(a_to_b + b_to_a) / 2:.2f} | {', '.join(per_save)} |"
        )
    per_save_plain = ", ".join(
        f"{s} {model_mae([t for t in rows if t['save'] == s], plain):.2f}" for s in saves
    )
    shipped = MovementSettings()
    bias = statistics.fmean(t["elapsed"] - model_turns(t, shipped) for t in rows)
    lines += [
        "",
        f"The walk estimate alone, per save (MAE): {per_save_plain}.",
        f"The shipped settings (base {shipped.trip_delay_base:g}, hot route "
        f"{shipped.trip_delay_heat:g} at threat {shipped.trip_heat_at:g}, hostiles "
        f"{shipped.trip_delay_hostile:g}, path_threat {shipped.trip_delay_path:g}): "
        f"MAE {model_mae(rows, shipped):.2f}, bias {bias:+.2f}.",
    ]
    return "\n".join(lines)


def logged_score(trips: list[dict]) -> str | None:
    """Score the `expected_turns` a run logged against the real trips: the live check of the model.
    Only founded trips whose first target candidate carried the field."""
    done = [
        t
        for t in trips
        if t["outcome"] == "founded"
        and t["estimate"] is not None
        and t["expected_logged"] is not None
    ]
    if not done:
        return None

    def mae(rows: list[dict], key: str) -> float:
        return statistics.fmean(abs(t["elapsed"] - t[key]) for t in rows)

    def bias(rows: list[dict], key: str) -> float:
        return statistics.fmean(t["elapsed"] - t[key] for t in rows)

    by_save = []
    for save in sorted({t["save"] for t in done}):
        grp = [t for t in done if t["save"] == save]
        by_save.append(
            f"{save} {mae(grp, 'estimate'):.2f} -> {mae(grp, 'expected_logged'):.2f} (n={len(grp)})"
        )
    return "\n".join(
        [
            f"{len(done)} founded trips with a logged expected_turns:",
            f"- walk estimate: MAE {mae(done, 'estimate'):.2f}, bias {bias(done, 'estimate'):+.2f}",
            f"- expected_turns: MAE {mae(done, 'expected_logged'):.2f}, "
            f"bias {bias(done, 'expected_logged'):+.2f}",
            "- by save (walk MAE -> expected MAE): " + ", ".join(by_save),
        ]
    )


LOSS_BUCKETS = ((0.0, 0.0), (0.001, 29.999), (30.0, 49.999), (50.0, 1e9))  # Route threat.


def loss_rows(trips: list[dict]) -> list[tuple[str, bool, int, int]]:
    """Per route-threat bucket and escort (on any decision of the trip): (bucket, escort, trips
    that ended founded, lost or captured, losses). Censored and disbanded trips and trips with no
    threat reading are left out (issue 453: production's settler survival)."""
    out = []
    for lo, hi in LOSS_BUCKETS:
        for escort in (False, True):
            grp = [
                t
                for t in trips
                if t["route_threat"] is not None
                and lo <= t["route_threat"] <= hi
                and bool(t["escort_any"]) == escort
                and t["outcome"] in ("founded", "lost", "captured")
            ]
            lost = sum(t["outcome"] != "founded" for t in grp)
            label = "0" if hi == 0 else (f"{lo:g}+" if hi >= 1e9 else f"{lo:g}-{hi:.0f}")
            out.append((label, escort, len(grp), lost))
    return out


def loss_table(trips: list[dict]) -> str:
    lines = ["route threat | escort | trips | lost or captured | rate"]
    for label, escort, n, lost in loss_rows(trips):
        rate = "n/a" if n == 0 else f"{lost / n:.1%}"
        lines.append(f"{label} | {'yes' if escort else 'no'} | {n} | {lost} | {rate}")
    return "\n".join(lines)


def fmt(v, spec=".1f") -> str:
    return "-" if v is None else format(v, spec)


def table(trips: list[dict]) -> str:
    saves = sorted({t["save"] for t in trips})
    lines = [
        "| group | trips | est mean/med | actual mean/med | MAE | bias | within 1 |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, group in [
        *((s, [t for t in trips if t["save"] == s]) for s in saves),
        ("ALL", trips),
    ]:
        s = summarise(group)
        if not s["n"]:
            continue
        lines.append(
            f"| {name} | {s['n']} | {s['est_mean']:.1f} / {s['est_median']:.0f} | "
            f"{s['act_mean']:.1f} / {s['act_median']:.0f} | {s['mae']:.2f} | "
            f"{s['bias']:+.2f} | {s['within1']:.0%} |"
        )
    return "\n".join(lines)


def cause_table(trips: list[dict]) -> str:
    saves = sorted({t["save"] for t in trips})
    groups = [*((s, [t for t in trips if t["save"] == s]) for s in saves), ("ALL", trips)]
    sums = {name: summarise(g) for name, g in groups}
    causes = sorted(
        {c for s in sums.values() for c in s.get("delay_share", {})},
        key=lambda c: -sums["ALL"].get("delay_turns", {}).get(c, 0),
    )
    head = "| cause | " + " | ".join(n for n, _ in groups) + " |"
    lines = [head, "|---|" + "---|" * len(groups)]
    for c in causes:
        cells = [f"{sums[n].get('delay_share', {}).get(c, 0):.0%}" for n, _ in groups]
        lines.append(f"| {c} | " + " | ".join(cells) + " |")
    faster = [sums[n].get("delay_turns", {}).get("faster than estimated", 0) for n, _ in groups]
    lines.append(
        "| (turns saved: faster than estimated) | " + " | ".join(str(f) for f in faster) + " |"
    )
    return "\n".join(lines)


def worst(trips: list[dict], n: int = 10) -> str:
    done = [t for t in trips if t["outcome"] == "founded" and t["error"] is not None]
    lines = [
        "| run | unit | first turn | site | estimate | actual | error | retargets | main causes |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for t in sorted(done, key=lambda t: -t["error"])[:n]:
        top = sorted(((c, k) for c, k in t["causes"].items() if k > 0), key=lambda ck: -ck[1])[:3]
        lines.append(
            f"| {t['run']} | {t['unit_id']} | {t['first_turn']} | {t['site']} | {t['estimate']} | "
            f"{t['elapsed']} | {t['error']:+d} | {t['retargets']} | "
            f"{', '.join(f'{c} {k}' for c, k in top)} |"
        )
    return "\n".join(lines)


def report(trips: list[dict], info: dict, fit: bool = False) -> str:
    done = [t for t in trips if t["outcome"] == "founded" and t["estimate"] is not None]
    out = [
        f"Runs read {info['runs']}; settler trips {info['raw']}; "
        f"founded on the spot (no walk) {info['no_walk']}; repeats dropped {info['dup']}; "
        f"distinct walking trips {len(trips)}.",
        f"Outcomes: {dict(Counter(t['outcome'] for t in trips))}",
        "",
        "## Estimate against actual (founded trips)",
        table(trips),
        "",
        "## Share of delay turns by cause",
        cause_table(trips),
        "",
        "## Correlation of error (actual - estimate) with what the planner could see",
    ]
    for k, (r, n) in correlations(done).items():
        out.append(f"- {k}: r = {fmt(r, '+.2f')} (n = {n})")
    for label, key in [
        ("path_threat on the first target", lambda t: t["path_threat"]),
        ("an escort on the first decision", lambda t: t["escort_first"]),
        (
            "hostiles within 6 tiles at the first decision (capped at 3)",
            lambda t: min(t["hostiles_near"], 3),
        ),
        (
            "route threat on the straight route (0 / 1-29 / 30+)",
            lambda t: (
                None
                if t["route_threat"] is None
                else (0 if t["route_threat"] == 0 else (1 if t["route_threat"] < 30 else 2))
            ),
        ),
    ]:
        out.append(
            f"- mean error by {label}: "
            + ", ".join(f"{k}: {m:+.2f} (n={n})" for k, (n, m) in group_means(done, key).items())
        )
    if done:
        out += ["", "## MAE if a constant or threat-bucket offset were added (in-sample)"]
        out += [f"- {k}: {v:.2f}" for k, v in offset_maes(done).items()]
    others = [t for t in trips if t["outcome"] != "founded"]
    out += ["", "## Trips that did not found (reported apart)"]
    for kind in ("censored", "captured", "lost", "disbanded"):
        grp = [t for t in others if t["outcome"] == kind]
        if grp:
            el = [t["elapsed"] for t in grp]
            es = [t["estimate"] for t in grp if t["estimate"] is not None]
            out.append(
                f"- {kind}: {len(grp)}, mean turns walked {statistics.fmean(el):.1f}, "
                f"mean first estimate {fmt(statistics.fmean(es) if es else None)}"
            )
    scored = logged_score(trips)
    if scored:
        out += ["", "## Logged expected_turns against the real trips", scored]
    if fit:
        out += ["", "## Trip model fit (held out)", fit_report(trips)]
    out += ["", "## 10 worst founded trips", worst(trips)]
    out += ["", "## Longest censored trips (still walking at run end)"]
    cens = sorted((t for t in others if t["outcome"] == "censored"), key=lambda t: -t["elapsed"])[
        :5
    ]
    for t in cens:
        out.append(
            f"- {t['run']} unit {t['unit_id']}: from T{t['first_turn']}, {t['elapsed']} turns, "
            f"first estimate {t['estimate']}"
        )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("roots", nargs="*", type=Path, default=[Path("runs")])
    ap.add_argument("--fit", action="store_true", help="fit the trip model and score it held out")
    ap.add_argument("--loss", action="store_true", help="per-trip loss rate by route threat")
    args = ap.parse_args(argv)
    trips, info = collect(args.roots)
    if not trips:
        print("no settle logs found", file=sys.stderr)
        return 1
    if args.loss:
        print(loss_table(trips))
        return 0
    print(report(trips, info, args.fit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
