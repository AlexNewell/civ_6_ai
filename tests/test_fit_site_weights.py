"""The site-weight fit and replay (issue 432): join, dedup, ridge, mapping and re-scoring."""

import json
import random
from pathlib import Path

import pytest

import fit_site_weights as fit
import replay_site_weights as replay
from civ6_ai.policies.settling import SettlingSettings


def breakdown(food, production=10.0, overlap=0.0, distance=0.0):
    return {
        "food": [food, food * 2],
        "production": [production, production * 2],
        "luxuries": [0.0, 0.0],
        "strategics": [0.0, 0.0],
        "defense": [0.0, 0.0],
        "water": [0.0, 0.0],
        "overlap": [overlap, -0.0],
        "capital_distance": [distance, -0.0],
    }


def write_run(tmp_path: Path, name: str, cities: list[dict], turns: int = 90) -> Path:
    """cities: dicts of turn, x, y, id, food (site food) and per_turn (the city's food yield)."""
    base = tmp_path / name
    decisions, events, rows = [], [], []
    for i, c in enumerate(cities):
        events.append(
            {"kind": "city_gained", "turn": c["turn"], "x": c["x"], "y": c["y"], "city_id": c["id"]}
        )
        cand = {
            "x": c["x"],
            "y": c["y"],
            "breakdown": breakdown(c["food"], overlap=c.get("overlap", 0), distance=4 if i else 0),
            "net_score": 100.0,
            "rejected": None,
        }
        decisions.append({"turn": c["turn"] - 1, "candidates": [cand], "own_cities": [[1, 1]]})
    for t in range(1, turns + 1):
        yields = [
            {"city_id": c["id"], "food": c["per_turn"], "production": 0.0, "gold": 0.0}
            for c in cities
            if t >= c["turn"]
        ]
        rows.append({"turn": t, "city_yields": yields})
    Path(str(base) + "_settle.jsonl").write_text("\n".join(map(json.dumps, decisions)))
    Path(str(base) + "_events.jsonl").write_text("\n".join(map(json.dumps, events)))
    Path(str(base) + ".jsonl").write_text("\n".join(map(json.dumps, rows)))
    return base


CITIES = [
    {"turn": 2, "x": 5, "y": 5, "id": 1, "food": 50, "per_turn": 9.0},
    {"turn": 20, "x": 8, "y": 8, "id": 2, "food": 40, "per_turn": 8.0, "overlap": 9},
    {"turn": 30, "x": 12, "y": 8, "id": 3, "food": 30, "per_turn": 6.0},
]


def test_join_skips_the_capital_and_reads_the_site_features(tmp_path):
    base = write_run(tmp_path, "STD_T1_01_20261201T000000Z", CITIES)
    cities = fit.load_run(base)
    assert [c.turn for c in cities] == [20, 30]
    first = cities[0]
    assert first.raw["food"] == 40 and first.raw["overlap"] == 9
    assert first.raw["capital_gap"] == 2  # Distance 4, ideal 6.
    assert first.total(30) == 30 * 8.0  # The 30 turns after founding, not the founding turn.


def test_total_is_none_when_the_run_ended_too_soon(tmp_path):
    base = write_run(tmp_path, "STD_T1_01_20261201T000000Z", CITIES, turns=55)
    by_turn = {c.turn: c for c in fit.load_run(base)}
    assert by_turn[20].total(30) is not None
    assert by_turn[30].total(30) is None and by_turn[30].total(10) is not None


def test_runs_without_a_breakdown_are_ignored(tmp_path):
    base = write_run(tmp_path, "STD_T1_01_20261201T000000Z", CITIES)
    old = {"turn": 19, "candidates": [{"x": 8, "y": 8, "site_score": 5}]}
    Path(str(base) + "_settle.jsonl").write_text(json.dumps(old))
    assert fit.load_run(base) == []


def test_dedupe_collapses_repeats_and_keeps_the_longest_record(tmp_path):
    short = write_run(tmp_path, "STD_T1_01_20261201T000000Z", CITIES, turns=40)
    long = write_run(tmp_path, "STD_T1_01_20261130T000000Z", CITIES, turns=90)
    other = write_run(tmp_path, "STD_T1_03_20261201T000000Z", CITIES, turns=90)
    raw = [c for b in (short, long, other) for c in fit.load_run(b)]
    assert len(raw) == 6
    kept = fit.dedupe(raw)
    assert len(kept) == 4  # Two founded sites in each of two saves.
    assert {c.run for c in kept if c.save == "STD_T1_01"} == {"STD_T1_01_20261130T000000Z"}


def test_find_runs_finds_nested_bases(tmp_path):
    (tmp_path / "a").mkdir()
    write_run(tmp_path / "a", "STD_T1_01_x", CITIES)
    assert [p.name for p in fit.find_runs([tmp_path])] == ["STD_T1_01_x"]


def test_solve_and_ridge_recover_a_linear_law():
    rng = random.Random(3)
    xs = [[rng.uniform(0, 10), rng.uniform(0, 5)] for _ in range(60)]
    ys = [4.0 + 2.0 * a - 3.0 * b for a, b in xs]
    coef, intercept = fit.ridge(xs, ys, lam=1e-6)
    assert coef == pytest.approx([2.0, -3.0], abs=1e-3)
    assert intercept == pytest.approx(4.0, abs=1e-2)
    shrunk, _ = fit.ridge(xs, ys, lam=1e4)
    assert abs(shrunk[0]) < 1.0  # A strong penalty pulls the coefficient toward 0.
    assert fit.solve([[2.0, 0.0], [0.0, 4.0]], [2.0, 4.0]) == [1.0, 1.0]
    with pytest.raises(ValueError):
        fit.solve([[1.0, 1.0], [1.0, 1.0]], [1.0, 2.0])


def synthetic(n=40, seed=5):
    """Cities whose 30-turn yield is 3 per food, -2 per overlapped tile, plus noise."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        food = rng.uniform(20, 60)
        overlap = float(rng.choice([0, 0, 5, 9, 14]))
        raw = {k: 0.0 for k in fit.FEATURES}
        raw.update(
            food=food,
            production=rng.uniform(5, 25),
            overlap=overlap,
            capital_gap=float(rng.choice([0, 1, 2, 3])),
        )
        city = fit.FoundedCity(f"r{i}", "S", 20 + i, i, i, i, raw)
        total = 3.0 * food - 2.0 * overlap + rng.gauss(0, 5)
        city.series = [{"food": 0.0}] + [{"food": total / 30} for _ in range(30)]
        out.append(city)
    return out


def test_fit_finds_the_signal_and_reports_uncertainty():
    res = fit.fit(synthetic(), 30, "total", lam=1.0, boots=200)
    assert res["n"] == 40
    food, lo, hi = res["coef"]["food"]
    assert food == pytest.approx(3.0, abs=0.5) and lo < food < hi
    overlap, _, ohi = res["coef"]["overlap"]
    assert overlap < -1.0 and ohi < 0  # A real cost shows as sign-stable.
    gap = res["coef"]["capital_gap"]
    assert gap[1] < 0 < gap[2]  # Pure noise: the interval spans 0.
    scale = fit.to_score_scale(res["coef"], res["samples"], res["labels"], food_weight=2.0)
    assert scale["overlap"][0] == pytest.approx(overlap / food * 2.0)
    assert scale["overlap"][0] < -1.0


def test_fit_needs_enough_cities():
    assert fit.fit(synthetic(4), 30, "total", lam=1.0, boots=10) is None


def test_constant_columns_are_dropped_not_fitted():
    res = fit.fit(synthetic(), 30, "total", lam=1.0, boots=20)
    assert "luxuries" not in res["labels"] and "founding_turn" in res["labels"]


def test_replay_reweighs_from_raw_components():
    new, old = SettlingSettings(), SettlingSettings.legacy_site_weights()
    b = breakdown(47.0, 20.0, overlap=9.0, distance=4.0)
    assert replay.weigh(b, old) == 94 + 40
    assert replay.weigh(b, old) - replay.weigh(b, new) == pytest.approx(11.0)
    assert replay.weigh(breakdown(10, 10, overlap=0, distance=0), new) == 40  # No capital known.


def test_replay_lists_a_changed_pick(tmp_path):
    def cand(x, y, food, overlap, distance, net):
        return {
            "x": x,
            "y": y,
            "net_score": net,
            "rejected": None,
            "distance": 0,
            "breakdown": breakdown(food, 0.0, overlap, distance),
        }

    # A scores 3 more than B under the old weights but shares 9 tiles and sits 4 from the capital.
    decision = {
        "turn": 40,
        "target": [1, 1],
        "own_cities": [[0, 0, 3, True]],
        "candidates": [cand(1, 1, 30, 9, 4, 60.0), cand(2, 2, 28, 0, 6, 57.0)],
    }
    base = tmp_path / "STD_T1_04_20261201T000000Z"
    Path(str(base) + "_settle.jsonl").write_text(json.dumps(decision))
    compared, changes = replay.replay_run(
        base, SettlingSettings.legacy_site_weights(), SettlingSettings()
    )
    assert compared == 1 and len(changes) == 1
    assert changes[0].old == (1, 1) and changes[0].new == (2, 2)
    rows = replay.group(changes)
    assert rows[0][1:] == (40, 40, 1)
