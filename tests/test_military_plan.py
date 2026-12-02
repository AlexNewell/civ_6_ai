"""The military handlers follow the role allocator (issue 448, slice 2).

The handlers' tests are run with a hand-made plan where the point is that a handler obeys the plan
(`with_plan`), and with the real allocator where the point is the re-planning inside the turn.
"""

import dataclasses
import json
import logging

import pytest

from civ6_ai.camp_exec import (
    ExecSettings,
    ShotOption,
    choose_shot,
    commit_verdict,
    mission_phase,
    strike_order,
    team_verdict,
)
from civ6_ai.policies import military as military_module
from civ6_ai.policies.military import MilitaryPolicy, MilitarySettings, MilitaryWeights
from civ6_ai.role_allocator import Assignment, Plan
from civ6_ai.role_plan import take_stats
from civ6_ai.state.reader import build_unit
from fixtures.civ_state import city_info, tile
from test_policy_military import (
    RANGED_KILL,
    STRONG,
    MilitaryGame,
    _land,
    _store,
    archer,
    barbarian,
    camp_game,
    run,
    target,
    warrior,
)

pytestmark = pytest.mark.planned

# The old duel rule on the doorstep (`defend_damage_ratio` 1.0), so that the trade is judged on
# its ratio and the support, not on survival alone.
DUEL = MilitarySettings(map_width=74, weights=MilitaryWeights(defend_damage_ratio=1.0))
CITY = "city:65536"
CAMP_KEY = "camp:14,10"


@pytest.fixture
def with_plan(monkeypatch):
    """Make the turn's plan by hand: `jobs` maps a unit id to (job, key)."""

    def install(jobs):
        def start(policy, t):
            policy._role_plan = Plan(
                t.turn,
                tuple(Assignment(u, j, k, 1.0, "", 0.0, False) for u, (j, k) in jobs.items()),
            )

        monkeypatch.setattr(military_module, "start_plan", start)

    return install


def decisions(policy, unit_id, action=None):
    return [d for d in policy.decisions if d.unit_id == unit_id and action in (None, d.action)]


def policy_with_camp(**changes):
    policy = MilitaryPolicy()
    if changes:
        policy.settings = dataclasses.replace(policy.settings, **changes)
    policy._camps[(14, 10)] = 0  # Seen on an earlier turn: known when the plan is made.
    return policy


# ----- execution follows the plan -----


def test_a_unit_the_plan_gave_a_camp_is_not_called_to_a_threatened_city(with_plan):
    # The demand-driven garrison would walk unit 1 into the empty, threatened city.
    with_plan({1: ("mission", CAMP_KEY), 2: ("spare", "spare")})
    game = MilitaryGame(
        [warrior(uid=1, x=12, y=10), warrior(uid=2, x=13, y=11)],
        [barbarian(x=11, y=10), barbarian(x=11, y=11), barbarian(x=10, y=11)],
    )
    policy = MilitaryPolicy()
    run(policy, game)
    assert not [m for m in game.orders("move") if m[1] == 1 and m[2:] == (10, 10)]
    assert not decisions(policy, 1, "garrison")


def test_a_defender_the_plan_names_walks_into_the_city(with_plan):
    with_plan({1: ("defend", CITY)})
    game = MilitaryGame([warrior(uid=1, x=12, y=10)])
    run(MilitaryPolicy(), game)
    assert game.orders("move") == [("move", 1, 10, 10)]


def test_a_cover_unit_the_plan_names_steps_beside_the_city(with_plan):
    with_plan({1: ("defend", CITY), 2: ("cover", CITY)})
    game = MilitaryGame([warrior(uid=1, x=10, y=10), warrior(uid=2, x=14, y=10)])
    run(MilitaryPolicy(), game)
    moved = game.orders("move")
    assert len(moved) == 1 and moved[0][1] == 2
    assert moved[0][2:] in {(11, 10), (11, 9), (11, 11), (10, 9), (10, 11), (9, 10), (9, 9)}


def test_a_unit_holding_a_calm_city_always_gets_an_order(with_plan):
    with_plan({1: ("defend", CITY)})
    game = MilitaryGame([warrior(uid=1, x=10, y=10)])
    policy = MilitaryPolicy()
    run(policy, game)
    assert game.orders("fortify") == [("fortify", 1)]  # Fortified: an order, no longer none.
    assert [d.action for d in decisions(policy, 1)] == ["fortify"]
    again = MilitaryGame([warrior(uid=1, x=10, y=10)])
    run(policy, again)
    assert not again.orders("fortify")  # Already holding: a logged hold, no call.
    assert decisions(policy, 1)[-1].action == "skip"
    assert "already holding" in decisions(policy, 1)[-1].reason


def test_a_unit_in_a_city_without_a_defend_job_still_has_a_logged_hold(with_plan):
    with_plan({1: ("scout", "recon:city:65536")})  # Told to scout, but exploring is not possible.
    game = MilitaryGame([warrior(uid=1, x=10, y=10)])
    policy = MilitaryPolicy()
    policy.settings = dataclasses.replace(policy.settings, spare_explorers=0)
    run(policy, game)
    assert decisions(policy, 1)  # Never none.


def test_a_cover_unit_beside_the_city_holds_with_a_fortify(with_plan):
    with_plan({1: ("defend", CITY), 2: ("cover", CITY)})
    game = MilitaryGame([warrior(uid=1, x=10, y=10), warrior(uid=2, x=11, y=10)])
    run(MilitaryPolicy(), game)
    assert not game.orders("move")
    assert sorted(game.orders("fortify")) == [("fortify", 1), ("fortify", 2)]


def test_the_plan_gives_each_units_actions_to_the_role_plan_line(with_plan, caplog):
    with_plan({1: ("defend", CITY)})
    game = MilitaryGame([warrior(uid=1, x=10, y=10)])
    with caplog.at_level(logging.INFO):
        run(MilitaryPolicy(), game)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("role_plan ")]
    end = json.loads(lines[-1].removeprefix("role_plan "))
    assert end["phase"] == "end"
    assert end["units"][0]["did"] == ["fortify"]


def test_without_a_plan_the_handlers_act_as_before(monkeypatch):
    monkeypatch.setattr(
        military_module, "start_plan", lambda policy, t: setattr(policy, "_role_plan", None)
    )
    game = MilitaryGame([warrior(uid=1, x=10, y=10)])
    run(MilitaryPolicy(), game)
    assert not game.orders("fortify")  # A calm city, no demand: no order, as it was.


# ----- re-planning inside the turn -----


def _terrain_policy():
    policy = MilitaryPolicy()
    policy.settings = dataclasses.replace(policy.settings, map_width=74)
    policy.terrain = _store(_land(x_range=range(6, 15), y_range=range(6, 15)))
    return policy


def test_a_reveal_replans_the_units_that_have_not_acted_and_keeps_the_ones_that_did(caplog):
    take_stats()
    units = [
        warrior(uid=1, x=11, y=10),
        archer(uid=2, x=9, y=10),
    ]
    game = MilitaryGame(units, [])
    revealed = []

    async def explore(unit_index):
        # The explorer's move shows a barbarian beside the city.
        game.data["threats"].append(barbarian(x=11, y=11, cs=20))
        revealed.append(unit_index)
        return game.did("explore", unit_index, default="EXPLORING")

    game.automate_explore = explore
    policy = _terrain_policy()
    with caplog.at_level(logging.INFO):
        run(policy, game)
    stats = take_stats()
    lines = [
        json.loads(r.getMessage().removeprefix("role_plan "))
        for r in caplog.records
        if r.getMessage().startswith("role_plan ")
    ]
    replans = [ln for ln in lines if ln["phase"] == "replan"]
    assert revealed, "the plan sent nobody exploring on this fixture"
    assert replans and "explore" in replans[0]["changed"]
    assert stats["extra_reads"] >= 2  # The units and the threats were read again.
    after = {u["u"]: u for u in replans[0]["units"]}
    explorer = revealed[0]
    # The unit that explored acted: the re-plan leaves it where it was.
    assert after[explorer]["kept"] is True
    assert game.calls.count("get_threat_scan") >= 2  # Once at the start, once for the re-plan.


def test_an_event_without_a_game_read_still_replans(with_plan, caplog):
    with_plan({1: ("defend", CITY)})
    game = MilitaryGame([warrior(uid=1, x=10, y=10)])
    policy = MilitaryPolicy()
    take_stats()

    async def go():
        t = await _turn(policy, game)
        policy._event(t, "refused move", read=False)
        calls = len(game.calls)
        await policy._refresh(game, t)
        return calls, len(game.calls), t

    import asyncio

    before, after, t = asyncio.run(go())
    assert before == after  # No read for a refusal.
    assert not t.events


async def _turn(policy, game):
    from civ6_ai.state import read_cities, read_threats, read_units

    units = await read_units(game)
    cities = await read_cities(game)
    threats = await read_threats(game)
    t = military_module._Turn(20, tuple(units), cities, threats, list(units), frozenset())
    policy._count_defenders(t)
    military_module.start_plan(policy, t)
    return t


def test_reads_for_replanning_are_capped_per_turn(with_plan):
    with_plan({1: ("defend", CITY)})
    game = MilitaryGame([warrior(uid=1, x=10, y=10)])
    policy = MilitaryPolicy()
    policy.settings = dataclasses.replace(policy.settings, execution=ExecSettings(replan_reads=1))

    async def go():
        t = await _turn(policy, game)
        for _ in range(3):
            policy._event(t, "attack")
            await policy._refresh(game, t)
        return t

    import asyncio

    t = asyncio.run(go())
    assert t.reads == 1  # The first event read; the later two re-planned from what was known.


# ----- the camp mission -----


def test_a_short_force_advances_to_the_muster(with_plan, caplog):
    far = tile(x=22, y=10, improvement="IMPROVEMENT_BARBARIAN_CAMP", owner_id=-1, units=[])
    with_plan({1: ("mission", "camp:22,10")})
    game = camp_game([warrior(uid=1, x=11, y=10, **STRONG)], [barbarian(x=24, y=10)], camp=far)
    policy = MilitaryPolicy()
    policy._camps[(22, 10)] = 0
    with caplog.at_level(logging.INFO):
        run(policy, game)
    moved = game.orders("move")
    assert moved and moved[0][1] == 1 and moved[0][2] > 11  # One unit, no waiting for more.
    line = next(
        json.loads(r.getMessage().removeprefix("camp_mission "))
        for r in caplog.records
        if r.getMessage().startswith("camp_mission ")
    )
    assert line["phase"] == "gather" and line["camp"] == [22, 10]
    assert line["units"][0]["u"] == 1 and line["units"][0]["did"]
    assert "reason" in line and "need" in line and "muster" in line


def test_a_short_force_at_the_muster_goes_in_with_what_it_has(with_plan):
    with_plan({1: ("mission", CAMP_KEY)})
    game = camp_game([warrior(uid=1, x=12, y=10, **STRONG)], [barbarian(x=15, y=10, cs=5)])
    policy = MilitaryPolicy()
    policy._camps[(14, 10)] = 0
    run(policy, game)
    assert (14, 10) in policy._committed  # Everyone assigned has rallied: it commits.
    assert policy._mission[1][0] == (14, 10)


def test_an_empty_camp_is_taken_by_the_melee_unit_not_the_shooter(with_plan):
    with_plan({1: ("mission", CAMP_KEY), 2: ("mission", CAMP_KEY)})
    units = [
        archer(uid=2, x=13, y=11),
        warrior(uid=1, x=13, y=10, **STRONG),
    ]
    game = camp_game(units, [])
    policy = MilitaryPolicy()
    policy._camps[(14, 10)] = 0
    run(policy, game)
    assert game.orders("move") == [("move", 1, 14, 10)]


def test_ranged_shoots_first_and_the_melee_unit_finishes(with_plan):
    with_plan({1: ("mission", CAMP_KEY), 2: ("mission", CAMP_KEY)})
    units = [
        warrior(uid=1, x=11, y=10, targets=[target(x=12, y=10, hp=45)]),
        archer(uid=2, x=10, y=10, targets=[target(x=12, y=10, hp=45)]),
    ]
    game = MilitaryGame(units, [barbarian(x=12, y=10, hp=45)])
    run(MilitaryPolicy(), game)
    # The warrior has the lower id, but the archer shoots first, and the warrior then kills.
    assert [a[1] for a in game.orders("attack")] == [2, 1]


def test_a_ranged_unit_steps_to_a_tile_and_shoots_a_guard(with_plan):
    with_plan({2: ("mission", CAMP_KEY)})
    game = camp_game(
        [archer(uid=2, x=11, y=10)],
        [barbarian(x=14, y=10, hp=30, cs=8)],
        cities=[city_info(x=8, y=10)],
    )
    game.replies["attack"] = RANGED_KILL
    policy = policy_with_camp()
    run(policy, game)
    names = [a[0] for a in game.actions if a[0] in ("move", "attack")]
    assert names[:2] == ["move", "attack"]  # Stepped, then shot, in the same turn.
    assert game.orders("attack")[0][2:] == (14, 10)


def test_a_hurt_melee_unit_of_the_mission_pulls_back_beside_the_city(with_plan):
    with_plan({1: ("heal", "heal"), 3: ("defend", CITY)})
    game = MilitaryGame(
        [warrior(uid=1, x=13, y=10, health=40), warrior(uid=3, x=10, y=10)],
        [],
    )
    run(MilitaryPolicy(), game)
    moved = game.orders("move")
    assert moved and moved[0][1] == 1  # Toward the city: the tile is held, so a tile beside it.
    assert game.orders("heal") or game.orders("fortify")


def test_the_campaign_clock_stands_still_while_a_unit_heals(with_plan):
    def aside(healing):
        with_plan({1: ("mission", CAMP_KEY), 4: ("heal", "heal")})
        units = [warrior(uid=1, x=11, y=10, **STRONG)]
        if healing:
            units.append(warrior(uid=4, x=10, y=10, health=40))
        game = camp_game(units, [barbarian(x=15, y=10, cs=5)])
        policy = policy_with_camp()
        policy._camp_turns[(14, 10), True] = (policy.settings.max_camp_turns, 20)
        policy._camp_turns[(14, 10), False] = (policy.settings.camp_travel_turns, 20)
        policy._mission[4] = ((14, 10), 19)
        run(policy, game)
        return (14, 10) in policy._camp_aside

    assert aside(healing=False)  # Out of turns: set aside.
    assert not aside(healing=True)  # A unit is healing: the clock waits for it.


# ----- the attack counts the force behind it (issue 450) -----


def _attack_game(with_plan, near_home, archer_step):
    with_plan({1: ("mission", CAMP_KEY), 2: ("mission", CAMP_KEY)})
    x = 12 if near_home else 40
    units = [warrior(uid=1, x=x, y=10, targets=[target(x=x + 1, y=10)])]
    if archer_step:
        units.append(archer(uid=2, x=x - 2, y=10))  # Three from the target, range two.
    game = MilitaryGame(units, [barbarian(x=x + 1, y=10)], cities=[city_info(x=10, y=10)])
    policy = MilitaryPolicy(DUEL)
    policy._committed[(14, 10)] = 1  # The mission is going in: its archer will shoot.
    run(policy, game)
    return game


def test_an_even_trade_next_to_our_city_with_ranged_support_is_taken(with_plan):
    game = _attack_game(with_plan, near_home=True, archer_step=True)
    assert [a[1] for a in game.orders("attack")] == [1]


def test_the_same_trade_far_from_home_with_no_follow_up_is_not(with_plan):
    game = _attack_game(with_plan, near_home=False, archer_step=False)
    assert not game.orders("attack")


def test_the_same_trade_next_to_our_city_without_support_is_not(with_plan):
    game = _attack_game(with_plan, near_home=True, archer_step=False)
    assert not game.orders("attack")


def test_a_unit_on_no_job_of_the_plan_judges_its_attack_alone(with_plan):
    with_plan({1: ("spare", "spare"), 2: ("mission", CAMP_KEY)})
    x = 12
    units = [
        warrior(uid=1, x=x, y=10, targets=[target(x=x + 1, y=10)]),
        archer(uid=2, x=x - 2, y=10),
    ]
    game = MilitaryGame(units, [barbarian(x=x + 1, y=10)], cities=[city_info(x=10, y=10)])
    run(MilitaryPolicy(DUEL), game)
    assert not game.orders("attack")


# ----- the pure decisions -----

S = ExecSettings()


def verdict(**kw):
    base = dict(
        dealt=18.9, taken=30.5, hp_after=60, floor_hp=40, target_hp=100, followup=0.0,
        near_home=False, ratio=1.0, variance=0.2, s=S,
    )  # fmt: skip
    return team_verdict(**{**base, **kw})[0]


def test_team_verdict_refuses_the_even_trade_alone():
    assert not verdict()


def test_team_verdict_takes_it_beside_our_city_with_support_and_not_without():
    assert verdict(near_home=True, followup=30)
    assert not verdict(near_home=True, followup=0)
    assert not verdict(near_home=False, followup=30)


def test_team_verdict_takes_a_kill_the_follow_up_makes_anywhere():
    assert verdict(target_hp=35, followup=40)


def test_team_verdict_never_leaves_the_unit_under_its_floor():
    assert not verdict(near_home=True, followup=500, hp_after=30)


def test_strike_order_is_ranged_first_then_the_strongest_melee():
    units = [
        build_unit(u) for u in (warrior(uid=1), archer(uid=2), warrior(uid=3, combat_strength=12))
    ]
    assert [u.unit_id for u in strike_order(units)] == [2, 3, 1]


def test_choose_shot_prefers_the_tile_the_guards_cannot_reach():
    safe = ShotOption((12, 10), (14, 10), 0.4, False, 0.0, 0, True)
    exposed = ShotOption((13, 10), (14, 10), 0.4, False, 0.3, 0, True)
    best, nets = choose_shot([exposed, safe], 4.0, 2.0, 0.5, S)
    assert best is safe and len(nets) == 2


def test_choose_shot_declines_when_the_risk_outweighs_the_hit():
    exposed = ShotOption((13, 10), (14, 10), 0.2, False, 0.6, 0, True)
    assert choose_shot([exposed], 4.0, 2.0, 0.5, S)[0] is None


def test_choose_shot_counts_a_screen_beside_the_tile():
    bare = ShotOption((13, 10), (14, 10), 0.2, False, 0.05, 0, True)
    screened = dataclasses.replace(bare, screens=1)
    assert choose_shot([bare], 4.0, 2.0, 0.5, S)[0] is None
    assert choose_shot([screened], 4.0, 2.0, 0.5, S)[0] is not None


def test_commit_verdict_goes_in_when_everyone_assigned_has_rallied():
    assert commit_verdict(3, 3, False)[0]
    assert commit_verdict(3, 1, True)[0]
    assert not commit_verdict(3, 1, False)[0]
    assert not commit_verdict(2, 0, True)[0]


def test_mission_phase_names_gather_approach_and_assault():
    assert mission_phase(False, False, 0) == "gather"
    assert mission_phase(True, False, 2) == "approach"
    assert mission_phase(True, True, 2) == "assault"


# ----- review of PR 452 -----


def test_production_demand_counts_the_units_assigned_to_the_camp(with_plan):
    # Codex P2: a mission unit outside a city was left out of the camp plan, so production kept
    # asking for more units than the force needed (live STD_T1_03 T22: 3 on the mission, 0 counted).
    with_plan({1: ("mission", CAMP_KEY), 2: ("mission", CAMP_KEY)})
    game = camp_game(
        [warrior(uid=1, x=12, y=10, **STRONG), warrior(uid=2, x=12, y=11, **STRONG)],
        [barbarian(x=15, y=10, cs=5)],
    )
    policy = policy_with_camp()

    from civ6_ai.policies.defence import DefenceState

    policy.defence = DefenceState()
    run(policy, game)
    assert policy.defence.camp_plan.units_available == 2


def test_a_camp_the_mission_stage_skips_is_not_offered_to_the_allocator():
    # Codex P2: a camp beyond `camp_home_radius` was offered, assigned, and then never executed.
    from civ6_ai.role_plan import build_state

    policy = MilitaryPolicy()
    policy._camps[(30, 10)] = 0  # 20 tiles from the city at (10, 10); the radius is 13.
    policy._camps[(14, 10)] = 0
    game = MilitaryGame([warrior(uid=1, x=12, y=10)])

    async def go():
        t = await _turn(policy, game)
        return build_state(policy, t, {})

    import asyncio

    state = asyncio.run(go())
    assert [(c.x, c.y) for c in state.camps] == [(14, 10)]


# ----- review of PR 452, second round -----


def _shoot_game(store=None, **settings):
    policy = policy_with_camp(**settings)
    if store is not None:
        policy.settings = dataclasses.replace(policy.settings, map_width=74)
        policy.terrain = store
    game = camp_game(
        [archer(uid=2, x=11, y=10)],
        [barbarian(x=14, y=10, hp=30, cs=8)],
        cities=[city_info(x=8, y=10)],
    )
    game.replies["attack"] = RANGED_KILL
    return policy, game


def test_a_firing_tile_that_uses_the_last_movement_is_not_chosen(with_plan):
    # Codex P2: an Archer with two moves entering a two-cost hill cannot shoot afterwards.
    with_plan({2: ("mission", CAMP_KEY)})
    store = _store(_land())
    from civ6_ai.state.reader import build_tile

    store.learn(
        [
            build_tile(tile(x=x, y=y, improvement=None, units=[], is_river=False, is_hills=True))
            for x, y in [(12, 9), (12, 10), (12, 11), (12, 12), (12, 8)]
        ]
    )
    policy, game = _shoot_game(store)
    run(policy, game)
    assert not game.orders("attack") or game.orders("move")[0][2:] not in {
        (12, 9),
        (12, 10),
        (12, 11),
    }


def test_move_then_shoot_needs_room_for_two_orders(with_plan):
    with_plan({2: ("mission", CAMP_KEY)})
    policy, game = _shoot_game(max_actions=1)
    run(policy, game)
    # No half a maneuver: a move to shoot with no order left for the shot.
    assert not [
        d for d in policy.decisions if "steps to a tile" in d.reason or "stepped to" in d.reason
    ]


# ----- review of PR 452, third round: nothing computed at the turn's start may go stale -----


def test_a_reveal_brings_the_threat_state_up_to_the_reread():
    from civ6_ai.policies.defence import DefenceState

    policy = MilitaryPolicy()
    policy.defence = DefenceState()  # Calm at the turn's start: no city in it.
    game = MilitaryGame([warrior(uid=1, x=10, y=10)], [])

    async def go():
        t = await _turn(policy, game)
        game.data["threats"].append(barbarian(x=11, y=11, cs=20))  # The explorer saw it.
        await policy._reread(game, t)
        return t

    import asyncio

    asyncio.run(go())
    assert 65536 in policy.defence.cities  # The city is threatened now, so the plan values it.


def test_a_reveal_feeds_the_threat_map_and_forgets_the_units_we_killed():
    from civ6_ai.threat_map import ThreatMap

    policy = MilitaryPolicy()
    policy.threat_map = ThreatMap()
    game = MilitaryGame([warrior(uid=1, x=10, y=10)], [])

    async def go():
        t = await _turn(policy, game)
        game.data["threats"].append(barbarian(x=11, y=11, cs=20))
        await policy._reread(game, t)

    import asyncio

    asyncio.run(go())
    assert any((src.x, src.y) == (11, 11) for src in policy.threat_map.sources)


def test_a_unit_whose_expected_damage_killed_it_is_not_planned():
    from civ6_ai.role_plan import build_state

    policy = MilitaryPolicy()
    game = MilitaryGame(
        [warrior(uid=1, x=10, y=10), warrior(uid=2, x=11, y=10)], [barbarian(x=12, y=10)]
    )

    async def go():
        t = await _turn(policy, game)
        t.hp[2] = 0.0  # This turn's attacks took its last hit points.
        t.hp[1] = 35.0
        t.dead.add((12, 10))  # And the barbarian is killed.
        return build_state(policy, t, {})

    import asyncio

    state = asyncio.run(go())
    assert [u.unit_id for u in state.units] == [1]
    assert state.units[0].hp == 35.0  # What the attacks left it, not the start-of-turn read.
    assert state.cities[0].hostiles == ()  # The dead barbarian no longer presses the city.


def test_a_reread_replaces_the_estimated_health_with_the_games():
    policy = MilitaryPolicy()
    game = MilitaryGame([warrior(uid=1, x=10, y=10, health=80)], [])

    async def go():
        t = await _turn(policy, game)
        t.hp[1] = 20.0
        await policy._reread(game, t)
        return t

    import asyncio

    assert asyncio.run(go()).hp[1] == 80.0


def _follow_game(committed, foe_x=14, actions=0):
    with_units = [
        warrior(uid=1, x=12, y=10, targets=[target(x=foe_x, y=10)]),
        archer(uid=2, x=10, y=10),
    ]
    policy = MilitaryPolicy(MilitarySettings(map_width=74))
    game = MilitaryGame(with_units, [barbarian(x=foe_x, y=10)], cities=[city_info(x=9, y=9)])
    if committed:
        policy._committed[(14, 10)] = 1

    async def go():
        t = await _turn(policy, game)
        t.actions = actions
        foe = t.threats[0]
        return policy._reach_followup(t, t.mine[0], foe)

    import asyncio

    return asyncio.run(go())


@pytest.fixture
def mission_plan(with_plan):
    with_plan({1: ("mission", CAMP_KEY), 2: ("mission", CAMP_KEY)})


def test_follow_up_is_credited_only_when_the_mission_will_shoot(mission_plan):
    # Archer at (10,10) is a step from range of a guard at (12,10)? Put the guard two tiles on.
    assert _follow_game(committed=True, foe_x=13) > 0
    assert _follow_game(committed=False, foe_x=13) == 0  # Still gathering: it will not shoot.


def test_follow_up_is_not_credited_for_a_foe_that_is_no_guard_of_its_camp(mission_plan):
    assert _follow_game(committed=True, foe_x=13) > 0
    assert _follow_game(committed=True, foe_x=20) == 0


def test_follow_up_needs_room_in_the_order_budget(mission_plan):
    assert _follow_game(committed=True, foe_x=13, actions=0) > 0
    assert _follow_game(committed=True, foe_x=13, actions=MilitarySettings().max_actions - 2) == 0


# ----- review of PR 452, fourth round -----


def test_without_a_threat_map_hostiles_at_the_gate_still_press_the_city():
    from civ6_ai.policies.defence import DefenceState
    from civ6_ai.role_plan import build_state

    policy = MilitaryPolicy()
    policy.defence = DefenceState()  # No threat map: a city's reading stays None.
    game = MilitaryGame(
        [warrior(uid=1, x=10, y=10), warrior(uid=2, x=12, y=12)],
        [barbarian(x=11, y=11), barbarian(x=11, y=10)],
    )

    async def go():
        t = await _turn(policy, game)
        policy.defence.reassess(t.cities, t.units, t.threats, 74)
        return build_state(policy, t, {})

    import asyncio

    city = asyncio.run(go()).cities[0]
    assert city.net > 0 and len(city.hostiles) == 2  # A head count, not a calm city.


def test_a_calm_city_with_no_map_has_no_pressure():
    from civ6_ai.role_plan import build_state

    policy = MilitaryPolicy()
    game = MilitaryGame([warrior(uid=1, x=10, y=10)], [])

    async def go():
        return build_state(policy, await _turn(policy, game), {})

    import asyncio

    assert asyncio.run(go()).cities[0].net == 0.0


def test_an_escort_the_plan_names_walks_to_its_settler(with_plan):
    with_plan({1: ("escort", "settler:8")})
    from test_policy_military import settler

    game = MilitaryGame([warrior(uid=1, x=10, y=10), settler(uid=8, x=15, y=10)], [])
    policy = MilitaryPolicy()
    run(policy, game)
    assert game.orders("move") == [("move", 1, 15, 10)]
    assert not game.orders("explore")  # Not treated as spare.
    assert [d.action for d in decisions(policy, 1)] == ["escort"]


@pytest.mark.parametrize("job,key", [
    ("escort", "settler:99"),  # The settler is gone: the unit still holds, it is not exploring.
    ("defend", CITY),
    ("cover", CITY),
    ("mission", "camp:40,40"),  # A camp the stage does not execute.
    ("heal", "heal"),
])  # fmt: skip
def test_no_job_of_the_plan_falls_through_to_the_spare_handlers(with_plan, job, key):
    with_plan({1: (job, key)})
    hp = 40 if job == "heal" else 100
    game = MilitaryGame([warrior(uid=1, x=12, y=10, health=hp)], [])
    policy = MilitaryPolicy()
    run(policy, game)
    assert not game.orders("explore")
    assert not [d for d in decisions(policy, 1) if d.reason.startswith("spare")]


# ----- the PR 452 gate regression on cc8671b -----


def test_with_a_threat_map_a_city_it_has_no_reading_for_stays_calm():
    # Live: the head count applied with a map too, put a hostile camp's units six turns off on every
    # city's pressure and took the mission's third unit home, so no camp fell by T40.
    from civ6_ai.role_plan import build_state
    from civ6_ai.threat_map import ThreatMap

    policy = MilitaryPolicy()
    policy.threat_map = ThreatMap()
    game = MilitaryGame(
        [warrior(uid=1, x=10, y=10)], [barbarian(x=13, y=10), barbarian(x=13, y=11)]
    )

    async def go():
        return build_state(policy, await _turn(policy, game), {})

    import asyncio

    assert asyncio.run(go()).cities[0].net == 0.0


def test_the_campaign_clock_starts_again_after_a_long_idle_spell(with_plan):
    with_plan({1: ("mission", CAMP_KEY)})
    game = camp_game([warrior(uid=1, x=11, y=10, **STRONG)], [barbarian(x=15, y=10, cs=5)])
    policy = policy_with_camp()
    # Two committed turns long ago, then nothing: they are not part of this campaign.
    policy._camp_turns[(14, 10), True] = (policy.settings.max_camp_turns, 20 - 12)
    run(policy, game)
    assert (14, 10) not in policy._camp_aside


def test_an_escort_whose_job_changed_in_the_refresh_does_not_move(with_plan):
    from test_policy_military import settler

    with_plan({1: ("escort", "settler:8")})
    game = MilitaryGame([warrior(uid=1, x=10, y=10), settler(uid=8, x=15, y=10)], [])
    policy = MilitaryPolicy()
    original = policy._refresh

    async def changed(game_, t):
        await original(game_, t)
        policy._role_plan = Plan(t.turn, (Assignment(1, "defend", CITY, 1.0, "", 0.0, False),))

    policy._refresh = changed
    run(policy, game)
    assert not [m for m in game.orders("move") if m[2:] == (15, 10)]


def test_a_healing_melee_unit_is_no_follow_up(mission_plan):
    def follow(melee_health, job):
        policy = MilitaryPolicy(MilitarySettings(map_width=74))
        game = MilitaryGame(
            [
                warrior(uid=1, x=11, y=10, targets=[target(x=12, y=10)]),
                warrior(uid=3, x=11, y=11, health=melee_health, targets=[target(x=12, y=10)]),
            ],
            [barbarian(x=12, y=10)],
        )

        async def go():
            t = await _turn(policy, game)
            policy._role_plan = Plan(
                t.turn,
                (
                    Assignment(1, "mission", CAMP_KEY, 1.0, "", 0.0, False),
                    Assignment(
                        3, job, CAMP_KEY if job == "mission" else "heal", 1.0, "", 0.0, False
                    ),
                ),
            )
            return policy._followup_damage(t, t.mine[0], t.threats[0])

        import asyncio

        return asyncio.run(go())

    assert follow(100, "mission") > 0  # A healthy melee unit beside it adds its blow.
    assert follow(40, "mission") == 0  # Hurt: it heals, so no follow-up.
    assert follow(100, "heal") == 0  # The plan sends it to heal.


# ----- review of PR 452, fifth round -----


def test_the_cover_unit_leaves_the_city_tile_before_its_replacement_walks_in(with_plan):
    # Codex P2: the defender went first, found the tile held, and the cover unit then left: an
    # empty city with neither unit able to enter it this turn.
    with_plan({1: ("defend", CITY), 2: ("cover", CITY)})
    game = MilitaryGame([warrior(uid=1, x=11, y=10), warrior(uid=2, x=10, y=10)])
    run(MilitaryPolicy(), game)
    moves = game.orders("move")
    assert [m[1] for m in moves][:2] == [2, 1]  # The holder steps out, then the defender enters.
    assert moves[1][2:] == (10, 10)


def test_city_units_do_not_count_toward_the_production_camp_force(with_plan):
    # Codex P2: a cover unit beside a calm city was counted as available for the camp.
    from civ6_ai.policies.defence import DefenceState

    with_plan({1: ("defend", CITY), 2: ("cover", CITY)})
    game = camp_game(
        [warrior(uid=1, x=10, y=10), warrior(uid=2, x=11, y=10)], [barbarian(x=15, y=10, cs=5)]
    )
    policy = policy_with_camp()
    policy.defence = DefenceState()
    run(policy, game)
    assert policy.defence.camp_plan.units_available == 0


def test_a_unit_lost_during_a_replan_is_not_ordered(with_plan):
    with_plan({1: ("mission", CAMP_KEY), 2: ("mission", CAMP_KEY)})
    game = camp_game(
        [warrior(uid=1, x=11, y=10, **STRONG), warrior(uid=2, x=11, y=11, **STRONG)],
        [barbarian(x=15, y=10, cs=5)],
    )
    policy = policy_with_camp()
    original = policy._refresh

    async def lose(game_, t):
        await original(game_, t)
        t.mine = [u for u in t.mine if u.unit_id != 2]  # Unit 2 died to a counter-attack.

    policy._refresh = lose
    run(policy, game)
    assert not [a for a in game.actions if len(a) > 1 and a[1] == 2 and a[0] in ("move", "attack")]


def test_a_swap_does_not_displace_the_defender_the_plan_chose(with_plan):
    from civ6_ai.policies.defence import CityThreat, DefenceState

    with_plan({1: ("defend", CITY), 2: ("cover", CITY)})
    game = MilitaryGame(
        [warrior(uid=1, x=10, y=10), warrior(uid=2, x=11, y=10, combat_strength=30)], []
    )
    policy = MilitaryPolicy()
    policy.defence = DefenceState()
    policy.defence.cities = {
        65536: CityThreat(65536, "Alpha", 10, 10, ("barbarians",), 3, defenders_in=1)
    }
    run(policy, game)
    assert not [m for m in game.orders("move") if m[1] == 1]  # The chosen holder stays.


# ----- review of PR 452, sixth round, and the live cost of re-reading -----


def test_a_reread_refreshes_the_threat_maps_friendly_units():
    from civ6_ai.threat_map import ThreatMap

    policy = MilitaryPolicy()
    policy.threat_map = ThreatMap()
    game = MilitaryGame([warrior(uid=1, x=10, y=10)], [])

    async def go():
        t = await _turn(policy, game)
        policy.threat_map.see_own(t.turn, t.units, t.cities)
        assert any((a.x, a.y) == (10, 10) for a in policy.threat_map.allies if a.kind == "unit")
        game.data["units"][0] = warrior(uid=1, x=13, y=10)  # The scout left the city.
        await policy._reread(game, t)

    import asyncio

    asyncio.run(go())
    units = [(a.x, a.y) for a in policy.threat_map.allies if a.kind == "unit"]
    assert (10, 10) not in units and (13, 10) in units


def test_a_supporting_blow_that_breaks_the_health_floor_is_no_follow_up():
    def follow(foe_cs):
        policy = MilitaryPolicy(MilitarySettings(map_width=74))
        game = MilitaryGame(
            [
                warrior(uid=1, x=40, y=10, combat_strength=20, targets=[target(x=41, y=10, hp=15)]),
                warrior(uid=2, x=40, y=11, combat_strength=8, targets=[target(x=41, y=10, hp=15)]),
            ],
            [barbarian(x=41, y=10, hp=15, cs=foe_cs)],
            cities=[city_info(x=10, y=10)],
        )

        async def go():
            t = await _turn(policy, game)
            return policy._followup_damage(t, t.mine[0], t.threats[0])

        import asyncio

        return asyncio.run(go())

    assert follow(8) > 0  # A weak foe: the supporter survives its blow, so it is credited.
    assert follow(30) == 0  # A strength-30 foe: the weak supporter would be left under the floor.


def _threat_reads(reply):
    """Threat scans in a turn where an archer shoots (reply "hit" or "kill"), or does not (None)."""
    shot = reply is not None
    hp = 30 if reply == "kill" else 100
    game = MilitaryGame(
        [archer(uid=2, x=10, y=10, targets=[target(x=11, y=10, hp=hp)] if shot else [])],
        [barbarian(x=11, y=10, hp=hp)],
    )
    if reply == "kill":
        game.replies["attack"] = RANGED_KILL
    run(MilitaryPolicy(), game)
    return game.calls.count("get_threat_scan")


def test_a_blow_that_kills_nothing_makes_no_extra_read(with_plan):
    with_plan({2: ("defend", CITY)})
    assert _threat_reads("hit") == _threat_reads(None)


def test_a_kill_makes_one_extra_read_and_no_more(with_plan):
    with_plan({2: ("defend", CITY)})
    assert _threat_reads("kill") == _threat_reads(None) + 1


def test_replan_reads_default_to_one_a_turn():
    assert ExecSettings().replan_reads == 1


def test_a_hurt_unit_beside_the_city_moves_to_a_tile_out_of_the_hostiles_reach(with_plan):
    # Live: a Warrior at 31 hp "healed where it stood" beside the city, in reach of two barbarians,
    # and was killed (PR 452 bcc4a8f, T26-T28).
    with_plan({1: ("heal", "heal"), 3: ("defend", CITY)})
    game = MilitaryGame(
        [warrior(uid=1, x=11, y=10, health=40), warrior(uid=3, x=10, y=10)],
        [barbarian(x=14, y=10)],
    )
    run(MilitaryPolicy(), game)
    moved = [m for m in game.orders("move") if m[1] == 1]
    assert moved and hex_far(moved[0][2:], (14, 10)) > 3  # A tile the barbarian cannot reach.


def hex_far(a, b):
    from civ6_ai.state.reader import hex_distance

    return hex_distance(*a, *b, 74)
