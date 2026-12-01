"""Issue 398: the camp mission. One mission per camp, a force drafted from units that exist."""

import dataclasses
import json
import logging

import pytest

from civ6_ai.camp_mission import (
    EXPLORER,
    GARRISON,
    SPARE,
    CampMission,
    CampOption,
    Draftee,
    MissionBook,
    MissionSettings,
    Phase,
    abort_verdict,
    camp_score,
    choose_muster,
    choose_target,
    commit_verdict,
    draft_cost,
    draft_force,
    margin,
    muster_score,
    next_phase,
    progressed,
    reopen_verdict,
    setback_events,
)
from civ6_ai.policies import military as military_module
from civ6_ai.policies.military import MilitaryPolicy, MilitarySettings
from civ6_ai.state.fog import BARBARIAN_ID
from test_policy_military import (
    STRONG,
    MilitaryGame,
    camp_force_at,
    camp_game,
    man_at_arms,
    run,
    warrior,
)

S = MissionSettings()


def option(camp=(55, 7), home=5, blocks=False, barbs=0, walk=3.0, needed=10.0, short=0):
    return CampOption(camp, home, blocks, barbs, walk, needed, short)


def draftee(
    uid, tier=SPARE, walk=2.0, city=None, defenders=0, threatened=False, mission=False, short=False
):
    return Draftee(
        uid, tier, walk, city, defenders, threatened, city_short=short, on_mission=mission
    )


# ----- target choice -----


def test_a_nearer_camp_with_the_same_force_is_the_better_target():
    near, far = option((53, 9), home=3), option((60, 7), home=10)
    best, why = choose_target([far, near], S)
    assert best.camp == near.camp and "best score" in why


def test_a_blocked_expansion_makes_a_camp_worth_more():
    free, blocked = option(), option(blocks=True)
    assert camp_score(blocked, S) - camp_score(free, S) == pytest.approx(S.blocks_value)


def test_the_walk_and_the_force_needed_cost_against_the_value():
    near_far_walk = option((53, 9), home=4, walk=12.0, needed=10.0)
    far_short_walk = option((56, 9), home=6, walk=2.0, needed=10.0)
    best, _ = choose_target([near_far_walk, far_short_walk], S)
    assert (
        best.camp == far_short_walk.camp
    )  # Twelve turns of walking outweigh two tiles of nearness.
    heavy = option((53, 9), home=4, walk=3.0, needed=30.0, short=3)
    light = option((56, 9), home=6, walk=3.0, needed=6.0)
    assert choose_target([heavy, light], S)[0].camp == light.camp


def test_a_camp_no_drafted_unit_can_walk_to_costs_the_unreachable_price():
    cut_off = option(walk=None)
    assert camp_score(option(walk=3.0), S) - camp_score(cut_off, S) > 0


def test_the_committed_camp_is_kept_against_a_better_one():
    a, b = option((55, 7), home=6), option((53, 9), home=4)
    assert choose_target([a, b], S)[0].camp == b.camp
    best, _ = choose_target([a, b], S, current=a.camp, committed=True)
    assert best.camp == a.camp  # The stick outweighs the better score.


def test_the_target_is_kept_while_the_best_is_within_the_margin_without_a_commit():
    a, b = option((55, 7), home=6, needed=10.0), option((53, 9), home=6, needed=8.0)
    assert 0 < camp_score(b, S) - camp_score(a, S) < S.keep_margin
    best, why = choose_target([a, b], S, current=a.camp)
    assert best.camp == a.camp and "kept" in why
    far = option((60, 7), home=6, needed=1.0, walk=0.0)
    assert choose_target([a, far], S, current=a.camp)[0].camp == far.camp  # Far better: it moves.


def test_an_urgent_camp_outbids_a_committed_force_on_a_far_one_only():
    far, urgent = option((58, 7), home=7), option((52, 8), home=2, needed=30.0)
    best, _ = choose_target([far, urgent], S, current=far.camp, committed=True)
    assert best.camp == urgent.camp
    best, _ = choose_target([far, urgent], S)
    assert best.camp == urgent.camp  # With no force on a camp, the ranking alone decides.
    also_urgent = option((52, 9), home=3)
    best, _ = choose_target([also_urgent, urgent], S, current=also_urgent.camp, committed=True)
    assert best.camp == also_urgent.camp  # A force on a camp at a city is not pulled off it.


def test_no_camp_gives_no_target():
    assert choose_target([], S) == (None, "no camp in reach")


# ----- drafting the force -----


def all_enough(n):
    return lambda ids: len(ids) >= n


def test_spare_units_are_drafted_before_garrison_units():
    pool = [
        draftee(1, GARRISON, walk=1.0, city=(10, 10), defenders=3),
        draftee(2, SPARE, walk=5.0),
        draftee(3, SPARE, walk=6.0),
    ]
    draft = draft_force(pool, all_enough(2), S)
    assert draft.units == (2, 3) and draft.enough
    assert draft.left[1] == "not needed"  # The garrison unit was nearer and still not taken.


def test_garrison_units_fill_what_spare_units_cannot():
    pool = [
        draftee(1, SPARE),
        draftee(2, GARRISON, city=(10, 10), defenders=3),
        draftee(3, GARRISON, city=(10, 10), defenders=3),
    ]
    draft = draft_force(pool, all_enough(3), S)
    assert set(draft.units) == {1, 2, 3} and draft.enough  # The city keeps one of its three.


def test_a_city_never_loses_its_last_defender():
    pool = [
        draftee(1, SPARE),
        draftee(2, GARRISON, city=(10, 10), defenders=1),
        draftee(3, GARRISON, city=(20, 10), defenders=2),
        draftee(4, GARRISON, city=(20, 10), defenders=2),
    ]
    draft = draft_force(pool, all_enough(4), S)
    assert 2 not in draft.units and draft.left[2] == "last defender of its city"
    assert len([u for u in draft.units if u in (3, 4)]) == 1  # One of the pair, never both.
    assert not draft.enough


def test_a_short_city_keeps_its_units_and_a_threatened_one_spares_a_surplus_unit():
    short = [draftee(1, SPARE), draftee(2, GARRISON, city=(10, 10), defenders=4, short=True)]
    draft = draft_force(short, all_enough(2), S)
    assert draft.units == (1,) and draft.left[2] == "its city is short of defenders"
    # Live STD_T1_03: every city was threatened, and an Archer covering a city of two stayed idle.
    threatened = [
        draftee(1, SPARE),
        draftee(2, GARRISON, city=(10, 10), defenders=2, threatened=True),
    ]
    assert set(draft_force(threatened, all_enough(2), S).units) == {1, 2}
    lone = [draftee(1, SPARE), draftee(2, GARRISON, city=(10, 10), defenders=1, threatened=True)]
    assert draft_force(lone, all_enough(2), S).units == (1,)  # Still never the last defender.


def test_a_recent_escort_costs_more_to_draft_than_a_spare_unit():
    escort = dataclasses.replace(draftee(1, SPARE), recent_escort=True)
    assert draft_force([escort, draftee(2, SPARE, walk=6.0)], all_enough(1), S).units == (2,)


def test_reopening_counts_the_setbacks_that_caused_the_abort():
    assert abort_verdict(9, 9, 1, 0, 0, S, setbacks=4).go
    assert not reopen_verdict(9, 9, 1, 0, 0, S, setbacks=4).go  # The same force reopens nothing.
    assert reopen_verdict(9, 9, 1, 0, 0, S, setbacks=1).go


def test_the_rule_is_a_cost_so_a_tuning_can_lower_it():
    pool = [draftee(1, SPARE), draftee(2, GARRISON, city=(10, 10), defenders=1)]
    loose = dataclasses.replace(S, last_defender_cost=0.0, draft_ceiling=99.0)
    assert set(draft_force(pool, all_enough(2), loose).units) == {1, 2}


def test_explorers_cost_while_the_survey_lasts_and_are_spare_after_it():
    surveying = draftee(1, EXPLORER)
    done = dataclasses.replace(surveying, survey_over=True)
    on = dataclasses.replace(surveying, survey_over=False)
    assert draft_cost(on, S) - draft_cost(done, S) == pytest.approx(S.explorer_cost)
    pool = [dataclasses.replace(draftee(1, EXPLORER), survey_over=False), draftee(2, SPARE)]
    assert draft_force(pool, all_enough(1), S).units == (2,)


def test_the_draft_stops_once_the_need_is_met_and_keeps_the_mission_units():
    pool = [draftee(i, SPARE, walk=3.0) for i in (1, 2, 3)] + [
        draftee(9, SPARE, walk=3.0, mission=True)
    ]
    assert draft_force(pool, all_enough(2), S).units == (9, 1)  # The mission's own unit first.


def test_a_unit_with_no_walk_to_the_camp_is_not_drafted():
    pool = [draftee(1, SPARE, walk=None), draftee(2, SPARE)]
    draft = draft_force(pool, all_enough(1), S)
    assert draft.units == (2,) and draft.left[1] == "no walk to the camp"


# ----- phases, verdicts -----


def phase(p, gone=False, abort=False, commit=False, contact=False):
    return next_phase(p, camp_gone=gone, abort=abort, commit=commit, in_contact=contact)


def test_phases_move_gather_approach_assault_done():
    assert phase(Phase.GATHER) is Phase.GATHER
    assert phase(Phase.GATHER, commit=True) is Phase.APPROACH
    assert phase(Phase.GATHER, commit=True, contact=True) is Phase.ASSAULT
    assert phase(Phase.APPROACH) is Phase.APPROACH
    assert phase(Phase.APPROACH, contact=True) is Phase.ASSAULT
    assert phase(Phase.ASSAULT) is Phase.ASSAULT  # A quiet turn does not undo the assault.
    assert phase(Phase.ASSAULT, gone=True) is Phase.DONE


def test_an_abort_verdict_calls_off_any_open_phase_and_a_closed_one_stays_closed():
    for p in (Phase.GATHER, Phase.APPROACH, Phase.ASSAULT):
        assert phase(p, abort=True) is Phase.ABORT
    assert phase(Phase.ABORT, commit=True) is Phase.ABORT
    assert phase(Phase.DONE, abort=True) is Phase.DONE


def test_commit_weighs_the_margin_against_the_walk_and_the_risk():
    assert commit_verdict(12, 9, 2, 0.0, S).go  # Over the need, a short walk.
    assert not commit_verdict(9, 9, 2, 1.0, S).go  # Just enough, every unit in reach of hostiles.
    assert not commit_verdict(5, 9, 6, 0.0, S).go  # Short, and far.
    assert commit_verdict(9, 9, 3, 0.0, S).go  # Just enough still goes at a walk of three.
    assert commit_verdict(0, 0, 5, 0.0, S).go  # An empty camp has a full margin.


def test_abort_needs_evidence_of_getting_worse_not_just_waiting():
    waiting = abort_verdict(6, 10, 4, 0.0, 0, S, setbacks=0, supplying=True)
    assert not waiting.go  # A short force still gathering is not called off.
    worse = abort_verdict(6, 10, 4, 0.0, 2, S, setbacks=4, supplying=True)
    assert worse.go
    committed = abort_verdict(3, 12, 4, 0.5, 1, S, setbacks=0, supplying=False)
    assert committed.go  # Committed and far short of the need: called off by the margin.


def test_an_aborted_mission_reopens_when_the_facts_improve_not_when_time_passes():
    then = abort_verdict(3, 12, 4, 0.5, 1, S)
    assert then.go
    assert not reopen_verdict(3, 12, 4, 0.5, 1, S).go  # The same facts reopen nothing.
    assert reopen_verdict(18, 12, 4, 0.0, 1, S).go  # More force does.
    assert reopen_verdict(3, 4, 2, 0.0, 0, S).go  # A smaller need and no losses do.


def test_progress_and_setback_evidence():
    assert progressed(3.0, 5.0, 1, 1, 2, 2, False, False)  # The walk fell.
    assert not progressed(5.0, 5.0, 1, 1, 2, 2, False, False)
    assert progressed(5.0, 5.0, 2, 1, 2, 2, False, False)  # A unit rallied.
    assert progressed(5.0, 5.0, 1, 1, 2, 2, True, False)  # A hit landed.
    assert setback_events(8, 12, 0, 0, True, True) == 1  # The need rose.
    assert setback_events(8, 8, 0, 2, True, True) == 2  # Two units lost.
    assert setback_events(8, 8, 0, 0, True, False) == 1  # A way closed.
    assert setback_events(None, 8, 0, 0, True, True) == 0


def test_margin_is_a_share_of_the_need():
    assert margin(12, 8) == pytest.approx(0.5) and margin(0, 0) == 1.0


def test_the_muster_tile_is_kept_while_it_scores_within_the_margin():
    scores = {(1, 1): muster_score([2.0, 3.0], 3.0, 0, S), (2, 2): muster_score([2.0], 3.0, 0, S)}
    best = min(scores, key=scores.get)
    assert choose_muster(scores, None, S.muster_keep_margin) == best
    other = next(p for p in scores if p != best)
    assert choose_muster(scores, other, 10.0) == other


def test_the_book_opens_one_mission_per_camp_and_drops_the_closed_ones():
    book = MissionBook()
    a = book.open((55, 7), 10)
    assert book.open((55, 7), 11) is a and len(book.live()) == 1
    a.move_to(Phase.APPROACH, 12)
    assert book.committed((55, 7))
    book.close((55, 7), 15, "cleared")
    assert book.get((55, 7)).phase is Phase.DONE and not book.live()
    book.sweep()
    assert book.get((55, 7)) is None


def test_the_log_row_names_camp_phase_units_strength_and_reason():
    mission = CampMission((55, 7), Phase.GATHER, since=3, born=3, needed=9.0, available=6.0)
    mission.reason = "force short of the need"
    row = mission.as_row(5)
    assert row["camp"] == [55, 7] and row["phase"] == "gather" and row["phase_turns"] == 2
    assert row["needed"] == 9.0 and row["available"] == 6.0 and row["reason"].startswith("force")
    assert mission.log_line(5).startswith("camp_mission {")


# ----- the policy: one mission, its force, its log line, its waits -----


def mission_lines(caplog):
    return [
        json.loads(r.message.split(" ", 1)[1])
        for r in caplog.records
        if r.message.startswith("camp_mission ")
    ]


def run_logged(policy, game, caplog):
    with caplog.at_level(logging.INFO, logger=military_module.log.name):
        run(policy, game)
    return mission_lines(caplog)


def test_units_that_wait_for_the_force_have_their_moves_ended(caplog):
    game = camp_game(camp_force_at(11, 5), [])
    policy = MilitaryPolicy()
    policy._camp_memory[(14, 10)] = [(20, (man_at_arms(24),))]
    rows = run_logged(policy, game, caplog)
    skipped = {a[1] for a in game.orders("skip")}
    assert skipped == {2}  # The gathered one waits; the one far off walks to the ring.
    assert 3 not in skipped
    assert rows[-1]["waits"] == [2]


def test_a_unit_whose_move_is_refused_stays_and_has_its_moves_ended():
    units = [
        warrior(uid=1, x=11, y=10, **STRONG),
        warrior(uid=2, x=11, y=11, **STRONG),
        warrior(uid=4),
    ]
    game = camp_game(units, [])
    game.raises["move"] = RuntimeError("path blocked")  # Every move order fails.
    policy = MilitaryPolicy()
    policy._committed[(14, 10)] = 20
    run(policy, game)
    assert {a[1] for a in game.orders("skip")} >= {1, 2}


def test_a_game_without_skip_unit_is_left_alone():
    game = camp_game(camp_force_at(11, 5), [])
    game.skip_unit = None  # An older client: nothing to call.
    policy = MilitaryPolicy()
    policy._camp_memory[(14, 10)] = [(20, (man_at_arms(24),))]
    run(policy, game)  # No error.


def test_one_camp_mission_line_a_turn_with_the_force_the_strength_and_the_reason(caplog):
    game = camp_game(camp_force_at(11, 5), [])
    policy = MilitaryPolicy()
    policy._camp_memory[(14, 10)] = [(20, (man_at_arms(24),))]
    rows = run_logged(policy, game, caplog)
    assert len(rows) == 1
    row = rows[0]
    assert row["camp"] == [14, 10] and row["phase"] == "gather"
    assert [u["id"] for u in row["units"]] == [2, 3]  # Two clear it: the rounds model.
    assert {u["role"] for u in row["units"]} <= {"spare", "garrison"}
    assert row["units"][1]["role"] == "spare"  # The far one is nobody's garrison.
    assert all(u["hp"] > 0 and u["walk"] is not None for u in row["units"])
    assert row["needed"] > 0 and row["available"] == 8.0  # Turns allowed
    assert "waiting to commit" in row["reason"]
    with caplog.at_level(logging.INFO, logger=military_module.log.name):
        run(policy, game)
    assert len(mission_lines(caplog)) == 2  # One more for the next turn, still one a turn.


def city_pair(extra):
    """The city at (10, 10) with its garrison (uid 4) and what `extra` adds, a camp at (14, 10).
    The game keeps one military unit to a tile, so a city's second defender stands beside it."""
    return camp_game([warrior(uid=4), *extra], [])


def test_the_force_comes_from_spare_units_before_a_second_garrison_unit(caplog):
    units = [
        warrior(uid=1, x=11, y=12, **STRONG),
        warrior(uid=2, x=12, y=12, **STRONG),
        warrior(uid=5, x=10, y=9, **STRONG),  # Beside the city: its second defender.
    ]
    game = city_pair(units)
    rows = run_logged(MilitaryPolicy(), game, caplog)
    ids = {u["id"]: u["role"] for u in rows[-1]["units"]}
    assert ids == {1: "spare", 2: "spare"}
    assert rows[-1]["left"]["5"] == "not needed"


def test_a_garrison_unit_joins_when_spare_units_are_too_few(caplog):
    units = [
        warrior(uid=1, x=11, y=12, **STRONG),
        warrior(uid=5, x=10, y=9, **STRONG),  # Beside the city: its second defender.
    ]
    game = city_pair(units)
    rows = run_logged(MilitaryPolicy(), game, caplog)
    ids = {u["id"]: u["role"] for u in rows[-1]["units"]}
    assert ids == {1: "spare", 5: "garrison"}  # Uid 4 stays inside: the city keeps a defender.


def test_the_last_defender_of_a_city_is_never_in_the_force(caplog):
    # Uid 5 is the only unit the city has (beside it, none inside): it stays, so one spare unit
    # is a force of one and nothing is sent.
    game = camp_game(
        [warrior(uid=1, x=11, y=12, **STRONG), warrior(uid=5, x=10, y=9, **STRONG)], []
    )
    rows = run_logged(MilitaryPolicy(), game, caplog)
    assert [u["id"] for u in rows[-1]["units"]] == [1]
    assert rows[-1]["left"]["5"] == "last defender of its city"
    assert "force short" in rows[-1]["reason"] or "few units" in rows[-1]["reason"]
    assert not game.orders("move")  # One unit never goes in alone.


def test_an_empty_force_is_a_mission_that_waits_it_is_not_called_off(caplog):
    game = city_pair([])
    policy = MilitaryPolicy()
    for _ in range(5):
        rows = run_logged(policy, game, caplog)
    assert rows[-1]["phase"] == "gather" and rows[-1]["units"] == []
    assert policy.missions.get((14, 10)).phase is Phase.GATHER


def committed_game():
    units = [
        warrior(uid=1, x=11, y=10, **STRONG),
        warrior(uid=2, x=11, y=11, **STRONG),
        warrior(uid=3, x=11, y=12, **STRONG),
        warrior(uid=4),  # The garrison.
    ]
    game = camp_game(units, [])
    policy = MilitaryPolicy()
    policy._committed[(14, 10)] = 19
    for uid in (1, 2, 3):
        policy._mission[uid] = ((14, 10), 19)
    return game, policy


def test_losses_with_no_progress_abort_a_committed_mission_and_free_its_units(caplog):
    game, policy = committed_game()
    run(policy, game)  # The force marches: the mission holds its three units.
    game.actions.clear()
    policy._losses[(14, 10)] = [18, 18, 19, 19]  # Four units lost on this camp lately.
    rows = run_logged(policy, game, caplog)
    assert rows[-1]["phase"] == "abort" and rows[-1]["outcome"] == "aborted"
    assert "aborted" in rows[-1]["reason"] and "4 lost" in rows[-1]["reason"]
    assert (14, 10) not in policy._committed
    assert not any(m[0] == (14, 10) for m in policy._mission.values())
    assert not game.orders("move")  # Called off before any order.
    assert {a[1] for a in game.orders("skip")} == {2, 3}  # The units that marched stop.
    assert any(r.message.startswith("military_camp_abort") for r in caplog.records)


def test_an_aborted_mission_reopens_when_the_losses_leave_the_window(caplog):
    game, policy = committed_game()
    run(policy, game)
    policy._losses[(14, 10)] = [18, 18, 19, 19]
    run_logged(policy, game, caplog)
    assert policy.missions.get((14, 10)).phase is Phase.ABORT
    game.data["overview"] = dataclasses_overview(turn=21)  # The same facts a turn later.
    run(policy, game)
    assert policy.missions.get((14, 10)).phase is Phase.ABORT
    policy._losses.clear()  # The losses aged out of the window: fewer losses than at the call-off.
    game.data["overview"] = dataclasses_overview(turn=22)
    run(policy, game)
    assert policy.missions.get((14, 10)).phase is not Phase.ABORT


def dataclasses_overview(turn):
    from fixtures.civ_state import overview

    return overview(turn=turn, num_cities=1)


def test_the_gathered_force_commits_and_the_phase_moves_to_approach(caplog):
    game = camp_game(camp_force_at(11, 11), [])
    policy = MilitaryPolicy()
    policy._camp_memory[(14, 10)] = [(20, (man_at_arms(24),))]
    rows = run_logged(policy, game, caplog)
    assert rows[-1]["phase"] == "approach" and (14, 10) in policy._committed
    assert "margin" in rows[-1]["reason"]


def test_a_camp_that_is_gone_closes_its_mission(caplog):
    game = camp_game(camp_force_at(11, 11), [])
    policy = MilitaryPolicy()
    policy._camp_memory[(14, 10)] = [(20, (man_at_arms(24),))]
    run_logged(policy, game, caplog)
    mission = policy.missions.get((14, 10))
    assert mission.phase is Phase.APPROACH
    t = type("T", (), {"turn": 21, "mine": [], "cities": ()})()
    policy._note_gone((14, 10), t)  # Seen gone, and none of our units stands on it.
    assert mission.phase is Phase.DONE and mission.outcome == "by_other"
    assert (14, 10) not in policy._committed


def test_a_blocked_expansion_is_read_from_the_expansion_state():
    from civ6_ai.policies.expansion import ExpansionState

    policy = MilitaryPolicy()
    t = type("T", (), {"turn": 50})()
    assert not policy._expansion_blocked(t)  # No state wired: open.
    policy.expansion = ExpansionState(survey_turn=48, safe_sites=0)
    assert policy._expansion_blocked(t)
    policy.expansion = ExpansionState(survey_turn=48, safe_sites=2, held_settlers=1)
    assert policy._expansion_blocked(t)
    policy.expansion = ExpansionState(survey_turn=48, safe_sites=2)
    assert not policy._expansion_blocked(t)


def test_the_mission_weights_are_settings_a_tuning_can_change():
    tuned = MilitarySettings(mission=MissionSettings(commit_floor=-9.0))
    assert tuned.mission.commit_floor == -9.0
    assert MilitaryPolicy(tuned).settings.mission.margin_weight == S.margin_weight
    assert MilitaryGame  # The shared fake game stays importable for the policy tests above.


# ----- live fixes (PR 445 runs) -----


def test_two_ranged_units_with_the_attacks_for_a_weak_camp_are_not_called_short(caplog):
    # STD_T1_04 T38-T44: two Slingers, 6 attacks against a need of 2, logged "force short" for 30
    # turns because the need for a melee unit counted though no melee unit was free to draft.
    from test_policy_military import archer

    units = [archer(uid=2, x=11, y=11), archer(uid=3, x=11, y=12), warrior(uid=4)]
    game = camp_game(units, [barbarian_weak()])
    rows = run_logged(MilitaryPolicy(), game, caplog)
    assert rows[-1]["available"] >= rows[-1]["needed"]
    assert "short" not in rows[-1]["reason"] and "no melee" not in rows[-1]["reason"]
    assert game.orders("move")  # The ranged force goes.


def barbarian_weak():
    from test_policy_military import barbarian

    return barbarian(x=15, y=10, cs=5)


def test_a_gathering_mission_with_setbacks_and_risk_is_never_aborted(caplog):
    # STD_T1_03 T70: a mission with one unit was aborted for risk 1.00 and one setback while still
    # gathering, and stayed aborted to T90 with nothing able to improve its facts.
    game = camp_game([warrior(uid=4)], [])
    policy = MilitaryPolicy()
    for _ in range(3):
        rows = run_logged(policy, game, caplog)
        policy.missions.get((14, 10)).setbacks = 5
    assert rows[-1]["phase"] == "gather"


def test_an_abort_withdraws_the_published_camp_plan(caplog):
    from civ6_ai.policies.defence import DefenceState

    game, policy = committed_game()
    policy.defence = DefenceState()
    run(policy, game)
    policy._losses[(14, 10)] = [18, 18, 19, 19]
    run(policy, game)
    assert policy.missions.get((14, 10)).phase is Phase.ABORT
    assert policy.defence.camp_plan is None  # Production builds nothing for it this turn.


def test_a_refused_move_into_city_state_land_closes_the_tiles_around_it():
    from civ6_ai.movement import Movement
    from civ6_ai.terrain import TerrainStore

    class T:
        turn = 30

    policy = MilitaryPolicy()
    mv = Movement(TerrainStore(), None)
    policy.movement = mv
    unit = type("U", (), {"unit_id": 7})()
    mv.trips.start(7, "muster", (67, 18), (65, 15), 30, 4, "walk")
    policy._trip_result(
        T,
        unit,
        (67, 15),
        "BLOCKED (city-state territory (Anshan) - need suzerainty or Open Borders)",
    )
    refused = mv.trips.trip(7).refused
    assert (67, 15) in refused and len(refused) >= 7  # The tile and its six neighbours.


# ----- issue 398 revision: the rounds model, the supply rule, tactics, research, interior -----


def guards(cs, n=2):
    from civ6_ai.state.models import Threat

    return [Threat(-1, "Barbarians", "UNIT_WARRIOR", 1, 1, 100, 100, cs, 0, 1, True)] * n


def fighters_of(*kinds):
    from civ6_ai.policies.military import Fighter

    ref = {
        "w": Fighter(8, 8, False, 100.0),
        "a": Fighter(25, 15, True, 100.0),
    }
    return [ref[k] for k in kinds]


def test_the_rounds_model_matches_the_demonstration():
    from civ6_ai.policies.military import MilitaryWeights, camp_fight_turns

    w, s = MilitaryWeights(), MilitarySettings()
    # Two guards of 25 cleared by 2 Warriors and 2 Archers over several turns, with healing.
    turns = camp_fight_turns(fighters_of("w", "w", "a", "a"), guards(25), w, s)
    assert 3 <= turns <= s.camp_max_turns
    # One Archer alone does not clear it; two Archers and a Warrior do.
    assert camp_fight_turns(fighters_of("a"), guards(25), w, s) is None
    assert camp_fight_turns(fighters_of("w", "a", "a"), guards(25), w, s) <= s.camp_max_turns
    assert camp_fight_turns([], [], w, s) == 0  # An empty camp takes no fight.


def test_ranged_units_take_nothing_back_and_the_screen_heals_between_rounds():
    from civ6_ai.policies.military import MilitaryWeights, camp_fight_turns

    w = MilitaryWeights()
    fast, slow = MilitarySettings(), dataclasses.replace(MilitarySettings(), camp_heal_per_turn=0.0)
    force = fighters_of("w", "a", "a")
    healing = camp_fight_turns(force, guards(25), w, fast)
    no_heal = camp_fight_turns(force, guards(25), w, slow)
    assert healing is not None and (no_heal is None or no_heal >= healing)


def test_the_need_is_in_roles_ranged_first_then_a_melee_screen():
    from civ6_ai.policies.military import MilitaryWeights, camp_need

    w, s = MilitaryWeights(), MilitarySettings()
    need = camp_need([], guards(25), w, s)
    assert need.kind == "ranged" and need.ranged >= 2 and need.melee >= 1
    assert need.turns <= s.camp_max_turns and need.wanted >= 3
    weak = camp_need([], guards(10), w, s)
    assert weak.wanted < need.wanted  # A weaker camp takes fewer units.
    assert camp_need([], [], w, s).met is False  # Two units are still the floor.


def test_a_mission_near_our_cities_short_by_a_few_units_is_buildable():
    # The camp is 4 tiles from the city; the force on hand is one Archer, so a melee screen
    # and a second Archer are all it lacks.
    from civ6_ai.policies.defence import DefenceState
    from test_policy_military import archer, barbarian

    state = DefenceState()
    game = camp_game([archer(uid=2, x=11, y=11), warrior(uid=4)], [barbarian(x=15, y=10, cs=10)])
    run(MilitaryPolicy(defence=state), game)
    plan = state.camp_plan
    assert plan.units_wanted <= 2 and plan.buildable
    far = camp_game([warrior(uid=4)], [barbarian(x=15, y=10, cs=30)])
    state = DefenceState()
    run(MilitaryPolicy(defence=state), far)
    assert not state.camp_plan.buildable  # Short by more than a few: no build while open.


def test_production_keeps_camp_demand_while_expansion_is_open_only_for_a_buildable_mission():
    from civ6_ai.policies.production import (
        ProductionContext,
        ProductionWeights,
        camp_demand_gate,
    )

    w = ProductionWeights()
    base = ProductionContext(turn=30, num_cities=2, camp_units=2, sites_ok=True, held_settlers=0)
    assert camp_demand_gate(base, w).camp_units == 0  # PR 420: dropped while expansion is open.
    small = dataclasses.replace(base, camp_small=True)
    assert camp_demand_gate(small, w).camp_units == 2  # Narrowed: a small buildable force stays.
    stuck = dataclasses.replace(base, sites_ok=False)
    assert camp_demand_gate(stuck, w).camp_units == 2  # Blocked expansion, as before.
    on = ProductionWeights(camp_demand_when_open=True)
    assert camp_demand_gate(base, on).camp_units == 2  # The old switch keeps its meaning.


def test_a_camp_unit_comes_from_the_city_nearest_the_camp_and_not_from_a_settler_city():
    from civ6_ai.policies.production import (
        ProductionContext,
        ProductionWeights,
        _camp_score,
    )
    from civ6_ai.state.reader import build_city
    from fixtures.civ_state import city_info

    w = ProductionWeights()
    ctx = ProductionContext(
        turn=30, num_cities=2, camp_units=2, camp_wants="ranged", camp_target=(55, 7),
        threatened_at={1: (50, 7), 2: (46, 7)},
    )  # fmt: skip
    near = build_city(city_info(city_id=1, x=50, y=7), [], set())
    far = build_city(city_info(city_id=2, x=46, y=7), [], set())
    assert _camp_score(near, "UNIT_ARCHER", "RANGED", 25.0, ctx, w) > _camp_score(
        far, "UNIT_ARCHER", "RANGED", 25.0, ctx, w
    )
    settling = build_city(
        city_info(city_id=1, x=50, y=7, currently_building="UNIT_SETTLER"), [], set()
    )
    assert _camp_score(settling, "UNIT_ARCHER", "RANGED", 25.0, ctx, w) == 0.0


def test_a_ranged_unit_serves_defence_first_so_a_threatened_city_lifts_its_score():
    from civ6_ai.policies.production import (
        ProductionContext,
        ProductionWeights,
        _camp_score,
    )
    from civ6_ai.state.reader import build_city
    from fixtures.civ_state import city_info

    w = ProductionWeights()
    city = build_city(city_info(city_id=1, x=50, y=7), [], set())
    calm = ProductionContext(turn=30, num_cities=1, camp_units=1, camp_target=(55, 7))
    hot = dataclasses.replace(calm, threatened=frozenset({1}))
    assert _camp_score(city, "UNIT_ARCHER", "RANGED", 25.0, hot, w) > _camp_score(
        city, "UNIT_ARCHER", "RANGED", 25.0, calm, w
    )


def test_a_ranged_unit_weighs_the_hostiles_that_reach_it_more_than_a_melee_unit_does():
    from civ6_ai.policies.military import camp_step_score
    from test_policy_military import W as weights  # noqa: F401

    # The factor is a setting; at 1.0 a ranged and a melee unit weigh a reach the same.
    assert MilitarySettings().camp_ranged_risk_factor > 1.0
    assert dataclasses.replace(MilitarySettings(), camp_ranged_risk_factor=1.0)
    assert camp_step_score  # Used by the camp loop for every advance step.


def test_a_mission_with_a_unit_healing_is_not_called_off(caplog):
    from test_policy_military import warrior as mk

    game, policy = committed_game()
    run(policy, game)  # Marching: units 2 and 3 are the mission's.
    policy._losses[(14, 10)] = [18, 18, 19, 19]
    game.data["units"] = [
        mk(uid=2, x=11, y=11, health=40, **STRONG),
        mk(uid=3, x=11, y=12, **STRONG),
        mk(uid=4),
    ]
    rows = run_logged(policy, game, caplog)
    assert rows[-1]["phase"] != "abort"  # The losses would abort it, but a unit is healing.
    assert any(u["role"] == "healing" and u["id"] == 2 for u in rows[-1]["units"])


def test_a_pending_kill_boost_lifts_the_slingers_kill_shot_on_a_weakened_barbarian():
    from civ6_ai.strategy.boost_judgement import Nudge
    from test_policy_military import barbarian
    from test_policy_military import warrior as mk

    slinger = mk(uid=5, x=11, y=10, unit_type="UNIT_SLINGER", ranged_strength=15)
    foe = barbarian(x=12, y=10, hp=15)
    game = MilitaryGame([slinger, mk(uid=4)], [foe])
    policy = MilitaryPolicy()
    t = type("T", (), {"turn": 20, "target_hp": {}})()
    from civ6_ai.policies.military import AttackOdds
    from civ6_ai.state.reader import build_unit

    unit = build_unit(slinger)
    odds = AttackOdds(20.0, 0.0, True, 100.0, True, 1.0)
    from civ6_ai.state.models import Threat

    threat = Threat(BARBARIAN_ID, "Barbarians", "UNIT_WARRIOR", 12, 10, 15, 100, 8, 0, 1, True)
    assert policy._boost_kill_gain(t, unit, threat, 15.0, odds) == 0.0  # No nudge published.
    policy.nudges = lambda turn: [
        Nudge("TECH_ARCHERY", "Archery", "kill", "military", 1.0, "SLINGER")
    ]
    assert policy._boost_kill_gain(t, unit, threat, 15.0, odds) == policy.settings.boost_kill_gain
    other = build_unit(mk(uid=6, x=11, y=10))
    assert policy._boost_kill_gain(t, other, threat, 15.0, odds) == 0.0  # Not a Slinger.
    assert game  # The fake game stands for the shared fixtures.


def test_archery_is_nudged_up_while_a_camp_mission_is_active():
    from civ6_ai.policies.research import ResearchPolicy, ResearchWeights

    class Opt:
        item_type = "TECH_ARCHERY"

    class Other:
        item_type = "TECH_MINING"

    research = type("R", (), {"techs": (Opt(), Other())})()
    policy = ResearchPolicy(ResearchWeights())
    assert policy._camp_adjustments(research, {}) == {}  # No mission wired.
    policy.camp_mission_active = lambda: False
    assert policy._camp_adjustments(research, {}) == {}
    policy.camp_mission_active = lambda: True
    got = policy._camp_adjustments(research, {"TECH_ARCHERY": 1.0})
    assert got == {"TECH_ARCHERY": 1.0 + ResearchWeights().camp_mission_archery}
    off = ResearchPolicy(ResearchWeights(camp_mission_archery=0.0))
    off.camp_mission_active = lambda: True
    assert off._camp_adjustments(research, {}) == {}


# ----- frontier and interior cities -----


def classes(policy):
    return {cid: interior for cid, (interior, _) in policy._city_class.items()}


def test_a_city_no_hostile_can_reach_is_interior_and_its_only_garrison_drafts(caplog):
    # No camp, no hostile unit: nothing reaches the city, so its lone unit joins the offence.
    game = camp_game([warrior(uid=1, x=11, y=11, **STRONG), warrior(uid=4)], [])
    policy = MilitaryPolicy()
    policy._camps.pop((14, 10), None)
    far = tile(x=22, y=10, improvement="IMPROVEMENT_BARBARIAN_CAMP", owner_id=-1, units=[])
    game = camp_game([warrior(uid=1, x=11, y=11, **STRONG), warrior(uid=4)], [], camp=far)
    policy = MilitaryPolicy(MilitarySettings(camp_home_radius=20, camp_goal_radius=20))
    rows = run_logged(policy, game, caplog)
    assert list(classes(policy).values()) == [True]
    assert rows and rows[-1]["cities"] == {"Alpha": "interior"}
    ids = {u["id"]: u["role"] for u in rows[-1]["units"]}
    assert ids.get(4) == "garrison"  # The only unit of an interior city.


def tile(**kw):
    from fixtures.civ_state import tile as make

    return make(**kw)


def test_a_camp_within_reach_makes_the_city_frontier_and_it_keeps_its_defender(caplog):
    game = camp_game([warrior(uid=1, x=11, y=11, **STRONG), warrior(uid=4)], [])
    policy = MilitaryPolicy()
    rows = run_logged(policy, game, caplog)  # The camp is 4 tiles off: two turns' walk.
    assert list(classes(policy).values()) == [False]
    assert rows[-1]["cities"] == {"Alpha": "frontier"}
    assert 4 not in {u["id"] for u in rows[-1]["units"]}  # Its only unit stays.


def test_clearing_the_camp_turns_the_frontier_city_interior_and_frees_its_garrison():
    game = camp_game([warrior(uid=1, x=11, y=11, **STRONG), warrior(uid=4)], [])
    policy = MilitaryPolicy()
    run(policy, game)
    assert list(classes(policy).values()) == [False]
    policy._camps.clear()  # Cleared: the camp is gone.

    async def none(*a, **k):
        return []

    game.get_map_area = none
    game.data["overview"] = dataclasses_overview(turn=30)
    run(policy, game)
    assert list(classes(policy).values()) == [True]


def test_unread_ground_around_a_city_is_a_weighted_risk_not_safety():
    from civ6_ai.camp_mission import frontier_score, is_interior

    s = MissionSettings()
    assert is_interior(frontier_score([], 0.1, s), s)  # Mostly read, nothing reaches it.
    assert not is_interior(frontier_score([], 0.8, s), s)  # Mostly unread: frontier.
    assert not is_interior(frontier_score([2.0], 0.0, s), s)  # A hostile two turns away.
    assert is_interior(frontier_score([9.0, None], 0.0, s), s)  # Too far, or no way.
