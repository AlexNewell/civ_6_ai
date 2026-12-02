"""The scout's target score (issue 457): what a target reveals for us, less the walk."""

from __future__ import annotations

import asyncio

from civ_mcp import lua as lq

from civ6_ai.policies.settling import SettlingPolicy
from civ6_ai.role_allocator import AllocatorSettings
from civ6_ai.scout_targets import ScoutContext, ScoutSettings, rank_scout_targets
from civ6_ai.state.reader import build_exploration
from test_policy_settling import SCOUT, _NoDanger, alpha, make_game, unit_info


class _Store:
    """Every tile unread: each target reveals the same, so only the other terms differ."""

    def unknown_near(self, x, y, radius):
        return 10


S, A = ScoutSettings(), AllocatorSettings()
CITY = (10, 10)


def ctx(**kw):
    base = dict(cities=(CITY,), store=_Store(), scout=CITY, moves=2.0, map_width=74, turn=10)
    base.update(kw)
    return ScoutContext(**base)


def test_a_suspected_camp_near_a_city_outranks_a_nearer_empty_frontier():
    near_empty, toward_camp = (12, 10), (16, 10)
    ranked = rank_scout_targets([near_empty, toward_camp], ctx(suspect=(18, 10)), S, A)
    assert ranked[0].target == toward_camp
    assert ranked[0].camp > 0 and ranked[1].camp < ranked[0].camp


def test_a_suspected_camp_far_from_our_cities_does_not():
    near_empty, toward_camp = (12, 10), (30, 10)
    ranked = rank_scout_targets([near_empty, toward_camp], ctx(suspect=(34, 10)), S, A)
    assert ranked[0].target == near_empty
    assert all(sc.camp == 0 for sc in ranked)


def test_the_camp_bonus_decays_with_distance_from_the_camp():
    ranked = {
        sc.target: sc
        for sc in rank_scout_targets([(14, 10), (20, 10)], ctx(suspect=(18, 10)), S, A)
    }
    assert ranked[(14, 10)].camp < S.camp_weight
    assert ranked[(20, 10)].camp < S.camp_weight
    far = rank_scout_targets([(18, 10), (18, 4)], ctx(suspect=(18, 10)), S, A)
    assert far[0].target == (18, 10)


def test_the_breakdown_names_every_term():
    (sc,) = rank_scout_targets([(12, 10)], ctx(), S, A)
    names = "reveal home site camp sighting look persist walk exposure total"
    assert set(sc.breakdown()) == set(names.split())


FOG = lq.StrategicMapData([lq.FogBoundary("Alpha", 10, 10, [-1, 5, -1, 4, -1, -1])], [])


def test_a_scout_does_not_target_a_foreign_border_tile():
    scout = unit_info(unit_id=3, unit_index=3, x=10, y=12, **SCOUT)
    policy = SettlingPolicy()
    policy._player_id = 0
    policy._border_memory = {(10, 13): 5}  # The nearest frontier is a rival's tile.
    game = make_game([scout], cities=[alpha()], strategic=FOG)
    asyncio.run(policy._explore(game, scout, build_exploration(FOG, []), _NoDanger(), 5, None))
    assert game.actions and game.actions[0] == ("move", 3, 14, 6)


def test_our_own_border_tile_is_still_a_target():
    scout = unit_info(unit_id=3, unit_index=3, x=10, y=12, **SCOUT)
    policy = SettlingPolicy()
    policy._player_id = 0
    policy._border_memory = {(10, 13): 0}
    game = make_game([scout], cities=[alpha()], strategic=FOG)
    asyncio.run(policy._explore(game, scout, build_exploration(FOG, []), _NoDanger(), 5, None))
    assert game.actions[0] == ("move", 3, 10, 13)
