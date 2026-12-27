"""The shared escape rule (issue 476): pure scoring, then the policy paths that use it."""

import asyncio
import dataclasses

from civ6_ai.escape import (
    EscapeSettings,
    EscapeTile,
    choose_escape,
    endangered,
    tile_cost,
)
from civ6_ai.policies.military import MilitaryPolicy
from test_policy_military import MilitaryGame, _land, _store, barbarian, scout, warrior

S = EscapeSettings()


def at(tile, exposure=0, turns=1, in_city=False, friends=0, covers=False):
    return EscapeTile(tile, turns, exposure, in_city, friends, covers)


def test_a_quiet_unit_that_was_not_hit_stays_without_a_reason_to_move():
    choice = choose_escape(S, at((5, 5), turns=0), False, [at((5, 6))])
    assert not choice.leaves and choice.why == "safe here"
    assert not endangered(at((5, 5), turns=0), False)


def test_a_hostile_in_reach_sends_the_unit_to_a_tile_out_of_it():
    choice = choose_escape(S, at((5, 5), 2, 0), False, [at((5, 6), 2), at((4, 5), 0)])
    assert choice.tile == (4, 5)


def test_damage_alone_moves_a_unit_when_no_hostile_is_seen():
    here = at((5, 5), 0, 0)
    # Hit from the fog: staying costs `damage_cost`, so a clean tile wins, a city more so.
    assert choose_escape(S, here, True, [at((5, 6), 0)]).tile == (5, 6)
    assert choose_escape(S, here, True, [at((5, 6), 0), at((6, 5), 0, in_city=True)]).tile == (6, 5)
    assert choose_escape(S, here, False, [at((5, 6), 0)]).tile is None  # Not hit: nothing to do.


def test_it_stays_when_nothing_beats_the_current_tile_by_the_margin():
    here = at((5, 5), 1, 0)
    choice = choose_escape(S, here, False, [at((5, 6), 1)])
    assert choice.tile is None and "stays" in choice.why


def test_a_city_under_attack_can_still_cost_more_than_open_ground():
    # Weighted, not a rule: three hostiles at the city outweigh its bonus.
    city = at((1, 1), 3, in_city=True)
    open_ground = at((2, 2), 0)
    assert tile_cost(S, city) > tile_cost(S, open_ground)
    assert choose_escape(S, at((5, 5), 2, 0), False, [city, open_ground]).tile == (2, 2)


def test_friends_beside_a_tile_lower_its_cost_up_to_the_cap():
    one = tile_cost(S, at((1, 1), friends=1))
    capped = tile_cost(S, at((1, 1), friends=9))
    assert capped < one < tile_cost(S, at((1, 1)))
    assert capped == -S.cover_bonus * S.cover_cap


def test_a_farther_tile_costs_each_extra_turn():
    assert tile_cost(S, at((1, 1), turns=3)) == 2 * S.turn_cost


def test_no_candidates_means_stay_and_say_so():
    choice = choose_escape(S, at((5, 5), 1, 0), True, [])
    assert not choice.leaves and "no tile" in choice.why


# ----- the policy paths -----


def run(policy, game):
    asyncio.run(policy.run(game))


def _policy():
    policy = MilitaryPolicy()
    policy.settings = dataclasses.replace(policy.settings, map_width=74)
    policy.terrain = _store(_land(x_range=range(20, 50), y_range=range(20, 50)))
    return policy


def _moves(game, uid):
    return [a for a in game.orders("move") if a[1] == uid]


def test_a_hurt_unit_resting_in_a_hostiles_reach_moves_instead_of_resting_on():
    # Real log (STD_T1_04 T49-T51): a Warrior "resting_until_healed" kept losing hp where it stood.
    game = MilitaryGame([warrior(x=30, y=30, health=40)], [barbarian(x=32, y=30)])
    policy = _policy()
    policy._resting[1] = (30, 30)
    run(policy, game)
    assert policy.decisions and any(d.action == "escape" for d in policy.decisions)
    assert _moves(game, 1)
    assert not game.orders("heal")


def test_a_hurt_unit_with_no_hostile_in_reach_and_not_hit_rests_where_it_is():
    game = MilitaryGame([warrior(x=40, y=40, health=40)], [barbarian(x=50, y=50)])
    policy = MilitaryPolicy()
    policy._resting[1] = (40, 40)
    run(policy, game)
    assert not any(d.action == "escape" for d in policy.decisions)
    assert not game.orders("move")


def test_a_unit_that_lost_hp_since_last_turn_is_endangered_with_no_hostile_seen():
    game = MilitaryGame([warrior(x=40, y=40, health=40)])
    policy = MilitaryPolicy()
    policy._last_hp[1] = 70  # It had 70 at the end of last turn; a shot from the fog took 30.
    policy._resting[1] = (40, 40)
    run(policy, game)
    assert any(d.action in ("escape", "skip") and "escape" in d.reason for d in policy.decisions)


def test_a_unit_in_a_city_is_left_to_its_garrison_duty():
    game = MilitaryGame([warrior(x=10, y=10, health=40)], [barbarian(x=11, y=10)])
    policy = MilitaryPolicy()
    run(policy, game)
    assert not any(d.action == "escape" for d in policy.decisions)


def test_an_exposed_scout_held_for_settling_steps_out_of_reach():
    # Real log (STD_T1_04 T50-T51): a Scout in the settling reserve was killed without moving.
    game = MilitaryGame([scout(x=30, y=30, health=60), warrior(uid=5)], [barbarian(x=32, y=30)])
    policy = _policy()
    run(policy, game)
    assert _moves(game, 9)
    assert any(d.unit_id == 9 and d.action == "escape" for d in policy.decisions)


def test_an_idle_unit_outside_with_hostiles_near_gets_an_order_when_no_city_is_close():
    # Real log (STD_T1_04 T49-T52): a Slinger "exposed_outside" was given no order.
    game = MilitaryGame([warrior(x=40, y=40)], [barbarian(x=42, y=40)])
    policy = _policy()
    run(policy, game)
    assert _moves(game, 1)


def test_the_weights_are_tunable_settings():
    s = dataclasses.replace(EscapeSettings(), exposure_cost=0.0)
    assert not choose_escape(s, at((5, 5), 3, 0), False, [at((6, 6), 0)]).leaves


def test_military_roles_shows_the_escape_decision_in_why(caplog):
    import json
    import logging

    caplog.set_level(logging.INFO)
    game = MilitaryGame([scout(x=30, y=30, health=60), warrior(uid=5)], [barbarian(x=32, y=30)])
    run(_policy(), game)
    line = next(r.getMessage() for r in caplog.records if "military_roles" in r.getMessage())
    row = next(u for u in json.loads(line.split(" ", 1)[1])["units"] if u["u"] == 9)
    assert row["act"] == "escape" and "escape" in row["why"] and row["to"]


def test_an_escape_into_a_city_counts_as_a_defender_there():
    # Codex P2: an escape onto the city tile updated `placed` but not `at_city`, so the published
    # defender count missed it and production could read a defended city as short.
    game = MilitaryGame([warrior(x=11, y=10, health=40)], [barbarian(x=13, y=10)])
    policy = MilitaryPolicy()
    policy._resting[1] = (11, 10)
    seen = {}
    publish = policy._publish_defence

    def capture(t):
        seen.update(t.at_city)
        publish(t)

    policy._publish_defence = capture
    run(policy, game)
    moved = _moves(game, 1)
    assert moved and moved[-1][2:4] == (10, 10)
    assert seen.get((10, 10)) == 1


# ----- v2: cover value and the avoid set -----


def test_cover_value_keeps_a_unit_beside_a_pressed_city_over_a_step_away():
    # STD_T1_01 T19: units beside the capital left it, its cover fell and the settler waited.
    beside = at((5, 6), 1, covers=True)  # Still in a hostile's reach, but covering the city.
    away = at((9, 9), 0)
    assert choose_escape(S, at((5, 5), 1, 0, covers=True), False, [away]).tile is None
    # Without the city to cover the same unit leaves.
    assert choose_escape(S, at((5, 5), 1, 0), False, [away]).tile == (9, 9)
    # Stepping back to a covering tile out of reach beats both.
    safe_beside = at((4, 5), 0, covers=True)
    assert choose_escape(S, at((7, 7), 2, 0), False, [away, safe_beside, beside]).tile == (4, 5)


def _t19():
    from civ6_ai.state.models import City  # noqa: F401

    policy = _policy()
    # The capital at (10,10) is threatened; the warrior stands beside it with a hostile two off.
    game = MilitaryGame(
        [warrior(uid=1, x=11, y=10), warrior(uid=2, x=10, y=10)],
        [barbarian(x=13, y=10)],
    )
    policy.terrain = _store(_land(x_range=range(2, 30), y_range=range(2, 20)))
    return policy, game


def test_t19_a_unit_beside_the_threatened_capital_does_not_walk_away():
    policy, game = _t19()
    run(policy, game)
    assert not any(d.action == "escape" and d.unit_id == 1 for d in policy.decisions)


def test_kumasi_a_border_refusal_bars_the_tile_for_later_turns():
    # Live: "need suzerainty or Open Borders" on city-state land. The tile is not offered again.
    game = MilitaryGame([warrior(x=30, y=30, health=40)], [barbarian(x=32, y=30)])
    game.replies["move"] = "Error: need suzerainty or Open Borders"
    policy = _policy()
    run(policy, game)
    assert policy._barred  # Remembered with the turn.
    refused = set(policy._barred)
    game.actions.clear()
    game.data["overview"] = __import__("fixtures.civ_state", fromlist=["overview"]).overview(
        turn=21, num_cities=1
    )
    run(policy, game)
    sent = {a[2:] for a in game.orders("move")}
    assert not sent & refused


def test_a_tile_the_game_refused_this_turn_is_not_tried_again_this_turn():
    game = MilitaryGame([warrior(x=30, y=30, health=40)], [barbarian(x=32, y=30)])
    game.replies["move"] = "Error: PATH_BLOCKED"
    run(_policy(), game)
    sent = [a[2:] for a in game.orders("move")]
    assert len(sent) == len(set(sent))


def test_a_barred_tile_is_offered_again_once_one_of_ours_stands_on_it():
    # No fixed backoff: a border bar holds until access is shown to have changed.
    game = MilitaryGame(
        [warrior(x=30, y=30, health=40), warrior(uid=5, x=29, y=30)], [barbarian(x=32, y=30)]
    )
    policy = _policy()
    policy._barred[(29, 30)] = 1
    policy._barred[(28, 28)] = 1
    run(policy, game)
    assert (29, 30) not in policy._barred and (28, 28) in policy._barred


def test_a_refused_idle_escape_ends_the_units_moves():
    # Issue 429 (PR 477 v2, STD_T1_01 T15-16): a refused move stayed queued and the game walked
    # the Scout there at the turn's end. With no other order to give, its moves are ended.
    game = MilitaryGame([warrior(x=40, y=40)], [barbarian(x=42, y=40)])
    game.replies["move"] = "MOVING_TO|BLOCKED (tile appears passable - path may be blocked)"
    skipped = []

    async def skip_unit(index):
        skipped.append(index)
        return "OK"

    game.skip_unit = skip_unit
    policy = _policy()
    run(policy, game)
    refused = [d for d in policy.decisions if d.reason == "escape: move refused"]
    assert refused, [(d.action, d.reason) for d in policy.decisions]
    assert len(skipped) == 1


def test_a_refused_heal_escape_leaves_the_order_to_the_heal():
    game = MilitaryGame([warrior(x=30, y=30, health=40)], [barbarian(x=32, y=30)])
    game.replies["move"] = "MOVING_TO|BLOCKED (tile appears passable - path may be blocked)"
    skipped = []

    async def skip_unit(index):
        skipped.append(index)
        return "OK"

    game.skip_unit = skip_unit
    run(_policy(), game)
    assert skipped == []


def test_an_escape_does_not_aim_at_a_tile_a_foreign_unit_at_peace_holds():
    # Codex on PR 477 v3: only hostile tiles were left out, so the cheapest tile could be one a
    # peaceful neighbour's unit stands on; the game refuses that move.
    first = MilitaryGame([warrior(x=30, y=30, health=40)], [barbarian(x=32, y=30)])
    run(_policy(), first)
    chosen = _moves(first, 1)[-1][2:4]
    neighbour = barbarian(x=chosen[0], y=chosen[1], owner_id=5, owner_name="Sumeria")
    game = MilitaryGame([warrior(x=30, y=30, health=40)], [barbarian(x=32, y=30), neighbour])
    run(_policy(), game)
    assert all(m[2:4] != chosen for m in _moves(game, 1))


def test_a_resting_unit_whose_escape_is_refused_gets_a_fresh_heal_order():
    # Codex on PR 477 v3: the resting mark made the heal path send nothing, so the refused move
    # stayed queued. The mark is dropped and the heal order replaces it.
    game = MilitaryGame([warrior(x=30, y=30, health=40)], [barbarian(x=32, y=30)])
    game.replies["move"] = "MOVING_TO|BLOCKED (tile appears passable - path may be blocked)"
    policy = _policy()
    policy._resting[1] = (30, 30)
    run(policy, game)
    assert game.orders("heal") or game.orders("fortify"), game.actions
