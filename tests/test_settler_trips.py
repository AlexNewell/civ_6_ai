"""Trip reconstruction and delay-cause attribution from settle-log fixtures (epic #440, slice 1)."""

import json

import pytest

from civ6_ai.movement import MovementSettings
from settler_trips import (
    build_trips,
    classify_lost,
    collect,
    fit_model,
    fit_report,
    hex_distance,
    hex_line,
    logged_score,
    loss_rows,
    model_mae,
    pearson,
    route_threat,
    row_category,
    summarise,
)

WALK = "heading for the best site"
ESC_GATHER = "route is threatened, so the escort joins first"
ESC_MOVE = "route is threatened, so the escort leads"


def row(
    turn, action, target, est=None, reason=WALK, unit=7, pos=(10, 10), result="MOVING_TO|1,1|", **kw
):
    cand = [
        {
            "x": target[0],
            "y": target[1],
            "turns": est if est is not None else 1,
            "path_threat": kw.pop("pt", False),
        }
    ]
    base = {
        "turn": turn,
        "unit_id": unit,
        "action": action,
        "reason": reason,
        "target": list(target),
        "candidates": cand,
        "x": pos[0],
        "y": pos[1],
        "result": result,
        "threats": kw.pop("threats", []),
    }
    return base


def found(turn, site, unit=7):
    return {
        "turn": turn,
        "unit_id": unit,
        "action": "found",
        "reason": "standing on an acceptable site",
        "target": list(site),
        "candidates": [],
        "x": site[0],
        "y": site[1],
        "result": "FOUNDED|",
        "threats": [],
    }


def test_plain_trip_on_estimate_has_no_error():
    rows = [row(10, "move", (12, 10), est=2), row(11, "move", (12, 10)), found(12, (12, 10))]
    (t,) = build_trips(rows, run_end=90)
    assert (t["outcome"], t["estimate"], t["elapsed"], t["error"]) == ("founded", 2, 2, 0)
    assert t["causes"] == {}
    assert t["site"] == (12, 10)


def test_hold_gather_flee_and_slow_walk_are_attributed():
    rows = [
        row(10, "hold", (12, 10), est=2, reason="the escort could not move"),
        row(11, "escort_gather", (12, 10), reason=ESC_GATHER),
        row(12, "flee", (12, 10), reason="2 hostile unit(s) close, retreating to the nearest city"),
        row(13, "move", (12, 10)),
        row(14, "move", (12, 10)),
        row(15, "move", (12, 10)),
        found(16, (12, 10)),
    ]
    (t,) = build_trips(rows, run_end=90)
    assert t["error"] == 4 and t["elapsed"] == 6
    assert t["causes"] == {
        "hold: escort could not move": 1,
        "escort_gather": 1,
        "flee": 1,
        "slower than estimated": 1,
    }
    assert sum(t["causes"].values()) == t["error"]
    assert t["escort_any"] and not t["escort_first"]


def test_refused_move_and_terrain_step():
    rows = [
        row(10, "move", (12, 10), est=3, reason="move refused, trying again later"),
        row(
            11,
            "move",
            (12, 10),
            reason="the long move was refused, so a terrain step to (11, 10) instead",
        ),
        row(12, "escort_move", (12, 10), reason=ESC_MOVE, result="Error: STACKING_CONFLICT|x"),
        row(13, "move", (12, 10)),
        found(14, (12, 10)),
    ]
    (t,) = build_trips(rows, run_end=90)
    assert t["causes"]["refused move"] == 2
    assert row_category(rows[1]) == "terrain_step"
    assert (
        t["error"] == 1
    )  # elapsed 4, estimate 3: one terrain/walk turn fills the budget, one is extra


def test_retarget_walking_turns_are_a_retarget_cost():
    rows = [
        row(10, "move", (12, 10), est=2),
        row(11, "move", (12, 10)),
        row(12, "move", (8, 10), est=2),
        row(13, "move", (8, 10)),
        found(14, (8, 10)),
    ]
    (t,) = build_trips(rows, run_end=90)
    assert t["retargets"] == 1 and t["first_target"] == (12, 10)
    assert t["causes"] == {"retarget": 2}
    assert t["error"] == 2


def test_censored_trip_is_not_a_founded_trip():
    rows = [row(t, "move", (30, 30), est=4, unit=9) for t in range(86, 91)]
    (t,) = build_trips(rows, run_end=90)
    assert t["outcome"] == "censored" and t["error"] is None and t["elapsed"] == 5


def test_vanished_settler_is_lost_and_disband_is_its_own_outcome():
    lost = [
        row(20, "move", (12, 10), est=2, unit=1),
        row(21, "flee", (12, 10), unit=1, reason="hostile unit close"),
    ]
    gone = [
        row(30, "move", (12, 10), est=2, unit=2),
        {**row(31, "move", (12, 10), unit=2), "action": "disband"},
    ]
    trips = {
        t["unit_id"]: t
        for t in build_trips(lost + gone + [row(60, "move", (5, 5), unit=3)], run_end=90)
    }
    assert trips[1]["outcome"] == "lost" and trips[1]["elapsed"] == 2
    assert trips[2]["outcome"] == "disbanded"


def test_first_decision_without_a_target_is_skipped_and_found_on_the_spot_flagged():
    rows = [
        {
            "turn": 5,
            "unit_id": 4,
            "action": "no_site",
            "reason": "x",
            "target": None,
            "candidates": [],
        },
        row(6, "move", (11, 10), est=1, unit=4),
        found(7, (11, 10), unit=4),
        found(1, (3, 3), unit=5),
    ]
    trips = {t["unit_id"]: t for t in build_trips(rows, run_end=90)}
    assert trips[4]["first_turn"] == 6 and trips[4]["elapsed"] == 1
    assert trips[5]["walk_first"]


def test_hex_line_and_route_threat():
    assert hex_distance((0, 0), (3, 0)) == 3
    line = hex_line((0, 0), (3, 0))
    assert line[0] == (0, 0) and line[-1] == (3, 0) and len(line) == 4
    on, near = route_threat({(1, 0): 20.0, (2, 2): 50.0, (9, 9): 99.0}, (0, 0), (3, 0))
    assert on == 20.0 and near >= 20.0 and near < 99.0


def test_pearson_and_summary_shares():
    assert pearson([1, 2, 3], [2, 4, 6]) == pytest.approx(1.0)
    assert pearson([1, 1, 1], [1, 2, 3]) is None
    rows = [
        row(10, "hold", (12, 10), est=1, reason=ESC_GATHER),
        row(11, "move", (12, 10)),
        found(12, (12, 10)),
    ]
    s = summarise(build_trips(rows, run_end=90))
    assert (
        s["n"] == 1
        and s["mae"] == 1.0
        and s["delay_share"] == {"hold: waiting for an escort to join": 1.0}
    )


def test_collect_dedups_repeat_runs(tmp_path):
    rows = [row(10, "move", (12, 10), est=2), row(11, "move", (12, 10)), found(12, (12, 10))]
    for stamp in ("20261101T000000Z", "20261102T000000Z"):
        base = tmp_path / f"STD_T1_04_{stamp}"
        (tmp_path / f"{base.name}_settle.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows), encoding="utf-8"
        )
    trips, info = collect([tmp_path])
    assert (
        len(trips) == 1
        and info["dup"] == 1
        and trips[0]["copies"] == 2
        and trips[0]["save"] == "STD_T1_04"
    )


def test_oscillating_target_costs_retarget_turns():
    rows = [
        row(10, "move", (12, 10), est=1),
        row(11, "move", (8, 10)),
        row(12, "move", (12, 10)),
        found(13, (12, 10)),
    ]
    (t,) = build_trips(rows, run_end=90)
    assert t["retargets"] == 2
    assert t["causes"] == {"retarget": 2, "slower than estimated": 0} or t["causes"] == {
        "retarget": 2
    }
    assert t["error"] == 2


def test_dedup_keeps_trips_with_different_measurements(tmp_path):
    fast = [row(10, "move", (12, 10), est=1), found(11, (12, 10))]
    slow = [row(20, "move", (12, 10), est=1), row(21, "hold", (12, 10)), found(22, (12, 10))]
    slow_same_start = [
        row(10, "move", (12, 10), est=1),
        row(11, "hold", (12, 10)),
        found(12, (12, 10)),
    ]
    for i, rows in enumerate([fast, slow, slow_same_start]):
        name = f"STD_T1_04_2026110{i}T000000Z_settle.jsonl"
        (tmp_path / name).write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    trips, info = collect([tmp_path])
    assert len(trips) == 3 and info["dup"] == 0


def _capture_log(tmp_path, line):
    log = tmp_path / "run_bot.log"
    log.write_text(line + "\n", encoding="utf-8")
    return log


def test_captured_needs_a_matching_settler_capture_record(tmp_path):
    trip = {"unit_id": 55, "first_turn": 40, "end_turn": 46, "start": (5, 5), "last_pos": (60, 11),
            "last_turn": 45}  # fmt: skip
    good = (
        'x INFO military_capture {"by": "Barbarian", "from": [61, 11], '
        '"lost": 46, "turn": 47, "unit": "UNIT_SETTLER"}'
    )
    assert classify_lost(trip, _capture_log(tmp_path, good)) == "captured"
    unknown = (
        'x INFO military_capture_unknown {"turn": 55, "unit": "UNIT_SETTLER", '
        '"from": [60, 11], "lost": 46}'
    )
    assert classify_lost(trip, _capture_log(tmp_path, unknown)) == "lost"
    other_kind = good.replace("UNIT_SETTLER", "UNIT_BUILDER")
    assert classify_lost(trip, _capture_log(tmp_path, other_kind)) == "lost"
    far = good.replace("[61, 11]", "[20, 20]")
    assert classify_lost(trip, _capture_log(tmp_path, far)) == "lost"
    assert classify_lost(trip, tmp_path / "missing.log") == "lost"


def test_flee_destination_is_not_a_retarget():
    rows = [
        row(10, "move", (12, 10), est=2),
        row(11, "flee", (9, 9), reason="2 hostile unit(s) close, retreating to the nearest city"),
        row(12, "move", (12, 10)),
        row(13, "move", (12, 10)),
        found(14, (12, 10)),
    ]
    (t,) = build_trips(rows, run_end=90)
    assert t["retargets"] == 0
    assert t["causes"] == {"flee": 1, "slower than estimated": 1}
    assert "retarget" not in t["causes"]


def test_first_decision_flee_does_not_start_the_trip():
    rows = [
        row(10, "flee", (9, 9), est=1, reason="hostile unit close, retreating to the nearest city"),
        row(11, "move", (12, 10), est=2),
        found(13, (12, 10)),
    ]
    (t,) = build_trips(rows, run_end=90)
    assert t["first_turn"] == 11 and t["first_target"] == (12, 10)


def test_step_and_found_on_the_first_turn_is_a_walking_trip():
    step = {**found(10, (11, 10)), "x": 10, "y": 10, "result": "FOUNDED|11,10"}
    on_spot = {**found(20, (10, 10), unit=8), "x": 10, "y": 10}
    trips = {t["unit_id"]: t for t in build_trips([step, on_spot], run_end=90)}
    assert not trips[7]["walk_first"] and trips[7]["site"] == (11, 10)
    assert trips[8]["walk_first"]


def test_route_geometry_wraps_across_the_seam():
    assert hex_distance((73, 10), (0, 10)) == 1
    assert set(hex_line((73, 10), (0, 10))) == {(73, 10), (0, 10)}
    on, near = route_threat({(40, 10): 90.0, (0, 10): 7.0}, (73, 10), (0, 10))
    assert on == 7.0 and near == 7.0


def test_founding_at_another_site_is_a_retarget():
    rows = [
        row(10, "move", (12, 10), est=1),
        row(11, "move", (12, 10)),
        {**found(12, (11, 10)), "x": 11, "y": 10},
    ]
    (t,) = build_trips(rows, run_end=90)
    assert t["site"] == (11, 10) and t["retargets"] == 1
    assert t["causes"] == {"retarget": 2, "faster than estimated": -1} and t["elapsed"] == 2


def test_turns_without_a_decision_are_their_own_cause():
    rows = [row(10, "move", (12, 10), est=1), found(13, (12, 10))]
    (t,) = build_trips(rows, run_end=90)
    assert t["elapsed"] == 3 and t["error"] == 2
    assert t["causes"] == {"no decision logged": 2}


def _check_invariants(t):
    """(a) elapsed is found minus first turn; (b) causes sum to the extra turns; (c) each turn is
    charged once; (d) no cause is counted twice."""
    assert t["elapsed"] == t["end_turn"] - t["first_turn"]
    charged = sum(n for n in t["causes"].values() if n > 0)
    credit = -sum(n for n in t["causes"].values() if n < 0)
    walked = t["elapsed"] - charged + credit  # turns spent on the expected walk
    assert 0 <= walked <= (t["estimate"] or 0)
    if t["outcome"] == "founded" and t["estimate"] is not None:
        assert sum(t["causes"].values()) == t["error"]
    else:
        assert charged + walked == t["elapsed"]


def test_invariants_hold_on_gaps_retargets_flees_and_holds():
    rows = [
        row(10, "move", (12, 10), est=3),
        row(12, "hold", (12, 10), reason="the escort could not move"),
        row(13, "flee", (9, 9), reason="hostile unit close, retreating to the nearest city"),
        row(14, "move", (8, 10)),
        row(17, "escort_gather", (8, 10), reason=ESC_GATHER),
        row(18, "move", (8, 10)),
        row(19, "move", (8, 10)),
        row(20, "move", (8, 10)),
        found(23, (8, 10)),
    ]
    (t,) = build_trips(rows, run_end=90)
    _check_invariants(t)
    assert t["elapsed"] == 13
    assert t["retargets"] == 1  # the flee tile is not a target
    assert t["causes"]["no decision logged"] == 1 + 2 + 2
    assert t["causes"]["flee"] == 1 and t["causes"]["hold: escort could not move"] == 1


def test_invariants_hold_for_censored_lost_and_plain_trips():
    cens = [row(t, "move", (30, 30), est=4, unit=9) for t in (86, 88, 90)]
    plain = [row(10, "move", (12, 10), est=2, unit=1), row(11, "move", (12, 10), unit=1)]
    plain.append(found(12, (12, 10), unit=1))
    lost = [row(20, "move", (12, 10), est=2, unit=2), row(21, "flee", (9, 9), unit=2)]
    for t in build_trips(cens + plain + lost, run_end=90):
        _check_invariants(t)


def fake_trip(save, i, est, elapsed, heat, **kw):
    return {
        "save": save,
        "run": "r",
        "unit_id": i,
        "first_turn": i,
        "outcome": "founded",
        "estimate": est,
        "elapsed": elapsed,
        "route_threat": heat,
        "hostiles_near": 0,
        "path_threat": False,
        "expected_logged": None,
        **kw,
    }


def hot_and_cool_trips():
    """Cool routes run 2 turns over the walk, hot ones 9 over."""
    out = []
    for i in range(24):
        hot = i % 3 == 0
        out.append(
            fake_trip("A" if i < 12 else "B", i, 3, 3 + (9 if hot else 2), 40.0 if hot else 0.0)
        )
    return out


def test_fit_recovers_the_offset_and_the_hot_route_delay():
    rows = hot_and_cool_trips()
    fitted = fit_model(rows, ("trip_delay_base", "trip_delay_heat"))
    assert (fitted.trip_delay_base, fitted.trip_delay_heat) == (2.0, 7.0)
    assert model_mae(rows, fitted) == 0.0
    assert model_mae(rows, MovementSettings(trip_delay_base=0.0, trip_delay_heat=0.0)) > 2


def test_fit_report_scores_a_held_out_half_and_each_save():
    text = fit_report(hot_and_cool_trips())
    assert "fit A, score B" in text and "A 0.00" not in text.split("| form")[0]
    assert "offset + hot route" in text and "leave one save out" in text
    assert "Not enough" in fit_report([fake_trip("A", 1, 2, 3, 0.0)])


def test_logged_expected_turns_are_scored_against_the_real_trips():
    trips = [
        fake_trip("A", 1, 2, 9, 0.0, expected_logged=8.0),
        fake_trip("A", 2, 3, 8, 0.0, expected_logged=5.0),
        fake_trip("A", 3, 3, 8, 0.0),  # No logged value: left out.
    ]
    text = logged_score(trips)
    assert "2 founded trips" in text
    assert "walk estimate: MAE 6.00" in text and "expected_turns: MAE 2.00" in text
    assert logged_score([fake_trip("A", 1, 2, 3, 0.0)]) is None


def test_trip_carries_the_logged_expected_turns_and_heat():
    first = row(10, "move", (12, 10), est=2)
    first["candidates"][0].update(expected_turns=7.0, route_heat=41.0)
    (t,) = build_trips([first, row(11, "move", (12, 10)), found(12, (12, 10))], run_end=90)
    assert (t["expected_logged"], t["heat_logged"]) == (7.0, 41.0)


def test_loss_rows_count_losses_by_threat_bucket_and_escort():
    def trip(threat, outcome, escort):
        return {"route_threat": threat, "outcome": outcome, "escort_any": escort}

    trips = [
        trip(0.0, "founded", False),
        trip(55.0, "lost", True),
        trip(60.0, "founded", True),
        trip(70.0, "captured", True),
        trip(10.0, "censored", False),
        trip(None, "lost", False),
    ]
    rows = {(b, e): (n, lost) for b, e, n, lost in loss_rows(trips)}
    assert rows[("0", False)] == (1, 0)
    assert rows[("50+", True)] == (3, 2)
    assert rows[("0.001-30", False)] == (0, 0)  # Censored and unread trips are left out.
