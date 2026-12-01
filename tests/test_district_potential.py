"""District potential of a site (issue 433): fixture maps, no game."""

import asyncio
from dataclasses import replace

from civ6_ai.district_potential import best_placements, loggable, potential_total
from civ6_ai.policies.settling import (
    CandidateLog,
    SettlingPolicy,
    SettlingSettings,
    score_site_breakdown,
)
from civ6_ai.state.models import Exploration, SettleSite, Tile

W = None  # No wrap: the fixtures are small and away from the edge.
SITE = (10, 10)


def tile(x, y, terrain="TERRAIN_GRASS", **kw):
    base = dict(
        visible=True,
        feature=None,
        resource=None,
        resource_class=None,
        hills=False,
        river=False,
        coastal=False,
    )
    base.update(kw)
    return Tile(x=x, y=y, terrain=terrain, **base)


def grid(**overrides):
    """Flat grassland radius 4 around SITE; `overrides` maps (x, y) to Tile replacements."""
    tiles = {}
    for x in range(4, 17):
        for y in range(4, 17):
            tiles[(x, y)] = tile(x, y)
    for xy, t in overrides.items():
        tiles[xy] = t
    return list(tiles.values())


def test_flat_land_has_no_adjacency_except_harbor_none():
    best = best_placements(SITE, grid(), (), W)
    assert best["CAMPUS"][0] == 0
    assert best["HARBOR"] is None  # No water: no valid harbor tile.


def test_campus_ringed_by_mountains():
    # Mountains on the 6 neighbours of (12, 10) except the site side: Campus there gets 5.
    from civ6_ai.terrain import neighbours

    ring = [p for p in neighbours(12, 10, W) if p != (11, 10)]
    over = {p: tile(*p, terrain="TERRAIN_GRASS_MOUNTAIN") for p in ring}
    best = best_placements(SITE, grid_with(over), (), W)
    assert best["CAMPUS"] == (5, (12, 10))
    assert best["HOLY_SITE"][0] == 5
    assert potential_total(best, 3) == 5 + 5  # Campus, Holy Site; nothing else above 0.


def grid_with(over):
    tiles = {(t.x, t.y): t for t in grid()}
    tiles.update(over)
    return list(tiles.values())


def test_commercial_hub_on_river():
    best = best_placements(SITE, grid_with({(11, 12): tile(11, 12, river=True)}), (), W)
    assert best["COMMERCIAL_HUB"] == (2, (11, 12))
    assert loggable(best)["COMMERCIAL_HUB"] == [2, 11, 12]


def test_harbor_on_coast_next_to_centre():
    water = {
        (11, 10): tile(11, 10, terrain="TERRAIN_COAST"),
        (12, 10): tile(12, 10, terrain="TERRAIN_COAST"),
    }
    best = best_placements(SITE, grid_with(water), (), W)
    # (11, 10) touches the centre (+2); (12, 10) is too far from it.
    assert best["HARBOR"] == (2, (11, 10))


def test_tile_owned_by_another_own_city_is_excluded():
    over = {(13, 10): tile(13, 10, terrain="TERRAIN_GRASS_MOUNTAIN")}
    over.update({p: tile(*p, terrain="TERRAIN_GRASS_MOUNTAIN") for p in [(14, 11), (14, 9)]})
    tiles = grid_with(over)
    alone = best_placements(SITE, tiles, (), W)
    shared = best_placements(SITE, tiles, [(14, 10)], W)  # Another city of ours at (14, 10).
    assert alone["CAMPUS"][0] > 0
    assert shared["CAMPUS"][0] < alone["CAMPUS"][0]
    assert shared["CAMPUS"][1] != (13, 10)  # (13, 10) is within 3 of the other city.


def test_weight_zero_keeps_total_and_component_is_logged():
    site = SettleSite(10, 10, 5, 5, "fresh", (), 1, 0, 0)
    s = SettlingSettings()
    plain = score_site_breakdown(site, s)
    with_it = score_site_breakdown(site, s, district_potential=6.0)
    assert with_it["district_potential"] == (6.0, 0.0)
    assert "district_potential" not in plain  # Unread: absent, not 0.
    assert sum(w for _, w in plain.values()) == sum(w for _, w in with_it.values())
    weighted = score_site_breakdown(
        site, replace(s, district_potential_weight=1.5), district_potential=6.0
    )
    assert weighted["district_potential"] == (6.0, 9.0)


class _BadGame:
    async def get_map_area(self, *a, **k):
        raise RuntimeError("no map")


def _cand(x, y, net, quality):
    return CandidateLog(x, y, net, 3, 3, net, None, False, quality_score=quality)


def _expl(*xy):
    return Exploration((), (), tuple(SettleSite(x, y, 5, 5, "fresh", (), 1, 0, 0) for x, y in xy))


def test_failed_read_leaves_no_potential():
    policy = SettlingPolicy()
    out = asyncio.run(
        policy._attach_potential(_BadGame(), _expl((10, 10)), [_cand(10, 10, 5, 5)], 5)
    )
    assert out[0].district_potential is None
    assert "district_potential" not in out[0].breakdown


def test_chosen_site_gets_potential_even_when_not_in_raw_top(monkeypatch):
    from civ6_ai.policies import settling

    async def fake_read(game, x, y, radius):
        return grid()

    monkeypatch.setattr(settling, "read_area", fake_read)
    # Five sites: the chosen one (net top) has the lowest raw quality.
    sites = [(10, 10), (20, 10), (30, 10), (40, 10), (50, 10)]
    cands = [
        _cand(x, 10, net, q)
        for (x, _), net, q in zip(sites, (90, 50, 40, 30, 20), (10, 80, 70, 60, 50), strict=True)
    ]
    policy = SettlingPolicy(settings=replace(SettlingSettings(), district_potential_sites=4))
    game = type("G", (), {"get_map_area": lambda self, *a: None})()
    out = asyncio.run(policy._attach_potential(game, _expl(*sites), cands, 7))
    got = {(c.x, c.y) for c in out if c.district_potential is not None}
    assert (10, 10) in got and len(got) == 4
    assert all("district_potential" in c.breakdown for c in out if (c.x, c.y) in got)
    # A second call the same turn reads nothing again.
    monkeypatch.setattr(settling, "read_area", None)
    again = asyncio.run(policy._attach_potential(game, _expl(*sites), cands, 7))
    assert {(c.x, c.y) for c in again if c.district_potential is not None} == got


def test_a_previous_turns_potential_is_not_logged_as_current(caplog, monkeypatch):
    # Codex P2 on PR 438: `_candidates` used last turn's cache; a failed read must log null.
    import json

    from civ6_ai.policies import settling
    from test_policy_settling import make_game, run, settler
    from test_policy_settling import site as settle_site

    async def failing_read(*a, **k):
        raise RuntimeError("no map")

    monkeypatch.setattr(settling, "read_area", failing_read)
    policy = SettlingPolicy()
    policy._potential = {(14, 10): best_placements((14, 10), grid(), (), W)}
    policy._potential_turn = 1  # Read on turn 1; the decision below is turn 2.
    caplog.set_level("INFO")
    run(policy, make_game([settler()], sites=[settle_site(14, 10)], turn=2))
    line = next(r.getMessage() for r in caplog.records if "settle_decision" in r.getMessage())
    candidate = json.loads(line.split("settle_decision ", 1)[1])["candidates"][0]
    assert candidate["district_potential"] is None
    assert "district_potential" not in candidate["breakdown"]


def test_visible_luxury_and_strategic_tiles_are_not_placements():
    # Codex P2 on PR 438: a revealed iron tile beside mountains is not a valid Campus tile.
    from civ6_ai.terrain import neighbours

    ring = [p for p in neighbours(12, 10, W) if p != (11, 10)][:4]
    over = {p: tile(*p, terrain="TERRAIN_GRASS_MOUNTAIN") for p in ring}
    plain = best_placements(SITE, grid_with(over), (), W)
    assert plain["CAMPUS"] == (4, (12, 10))
    for cls, name in (("strategic", "IRON"), ("luxury", "WINE")):
        res = tile(12, 10, resource=name, resource_class=cls)
        got = best_placements(SITE, grid_with({**over, (12, 10): res}), (), W)
        assert got["CAMPUS"][1] != (12, 10)
    bonus = tile(12, 10, resource="WHEAT", resource_class="bonus")
    assert best_placements(SITE, grid_with({**over, (12, 10): bonus}), (), W)["CAMPUS"][0] == 4


def test_foreign_owned_tiles_are_not_placements_but_still_neighbours():
    # Codex P2 on PR 438: a visible foreign-owned tile beside mountains is not a site for us.
    from civ6_ai.terrain import neighbours

    ring = [p for p in neighbours(12, 10, W) if p != (11, 10)][:4]
    over = {p: tile(*p, terrain="TERRAIN_GRASS_MOUNTAIN", owner_id=3) for p in ring}
    over[(12, 10)] = tile(12, 10, owner_id=3)  # A rival's grassland ringed by their mountains.
    tiles = grid_with(over)
    assert best_placements(SITE, tiles, (), W)["CAMPUS"] == (4, (12, 10))  # Owner unknown.
    got = best_placements(SITE, tiles, (), W, own_owner=0)
    assert got["CAMPUS"][1] != (12, 10)
    # Unowned (-1) and our own tiles still count, and the rival's mountains still give adjacency.
    mine = {**over, (12, 10): tile(12, 10, owner_id=0)}
    assert best_placements(SITE, grid_with(mine), (), W, own_owner=0)["CAMPUS"] == (4, (12, 10))
    free = {**over, (12, 10): tile(12, 10, owner_id=-1)}
    assert best_placements(SITE, grid_with(free), (), W, own_owner=0)["CAMPUS"] == (4, (12, 10))


def test_ice_covered_tiles_are_not_placements():
    # Codex P2 on PR 438: an ice-covered coast tile beside land is no Harbor site; ice also
    # blocks land districts (it is impassable), though it still counts as a neighbour.
    ice_coast = {(11, 10): tile(11, 10, terrain="TERRAIN_COAST", feature="FEATURE_ICE")}
    got = best_placements(SITE, grid_with(ice_coast), (), W)
    assert got["HARBOR"] is None
    clear = {(11, 10): tile(11, 10, terrain="TERRAIN_COAST")}
    assert best_placements(SITE, grid_with(clear), (), W)["HARBOR"] == (2, (11, 10))
    ice_land = {(11, 10): tile(11, 10, terrain="TERRAIN_TUNDRA", feature="FEATURE_ICE")}
    for kind, best in best_placements(SITE, grid_with(ice_land), (), W).items():
        assert best is None or best[1] != (11, 10), kind


def test_other_features_that_can_hold_a_district():
    # Floodplains, forest, jungle, marsh and oasis are cleared or built over; they stay valid.
    for feature in ("FEATURE_FLOODPLAINS", "FEATURE_FOREST", "FEATURE_JUNGLE", "FEATURE_MARSH"):
        over = {(11, 10): tile(11, 10, feature=feature, river=True)}
        got = best_placements(SITE, grid_with(over), (), W)
        assert got["COMMERCIAL_HUB"] == (2, (11, 10)), feature
    volcano = {(11, 10): tile(11, 10, feature="FEATURE_VOLCANO", river=True)}
    assert best_placements(SITE, grid_with(volcano), (), W)["COMMERCIAL_HUB"][1] != (11, 10)


def test_an_ordinary_volcano_is_a_mountain_not_a_natural_wonder():
    # Codex P2 on PR 438: a single volcanic mountain gave +3 (mountain +1, "wonder" +2), not +1.
    from civ6_ai.terrain import neighbours

    near = [p for p in neighbours(12, 10, W) if p != (11, 10)][0]
    for terrain in ("TERRAIN_GRASS_MOUNTAIN", "TERRAIN_GRASS"):  # Either way the read names it.
        over = {near: tile(*near, terrain=terrain, feature="FEATURE_VOLCANO")}
        best = best_placements(SITE, grid_with(over), (), W)
        assert best["CAMPUS"][0] == 1, terrain
        assert best["HOLY_SITE"][0] == 1, terrain
        assert best["CAMPUS"][1] != near  # The volcano itself holds no district.


def test_oasis_is_not_a_placement_but_still_a_neighbour():
    # Codex P2 on PR 438: an oasis on a river beside mountains was the reported best tile.
    from civ6_ai.terrain import neighbours

    ring = [p for p in neighbours(12, 10, W) if p != (11, 10)][:4]
    over = {p: tile(*p, terrain="TERRAIN_GRASS_MOUNTAIN") for p in ring}
    over[(12, 10)] = tile(12, 10, feature="FEATURE_OASIS", river=True)
    best = best_placements(SITE, grid_with(over), (), W)
    assert best["CAMPUS"][1] != (12, 10)
    assert best["COMMERCIAL_HUB"][1] != (12, 10)


def test_every_blocking_feature_holds_no_district_of_any_type():
    from civ6_ai.district_potential import BLOCKING_FEATURES

    assert {"FEATURE_OASIS", "FEATURE_GEOTHERMAL_FISSURE", "FEATURE_REEF", "FEATURE_ICE"} <= set(
        BLOCKING_FEATURES
    )
    for feature in (*BLOCKING_FEATURES, "FEATURE_SOME_NATURAL_WONDER"):
        water = tile(11, 10, terrain="TERRAIN_COAST", feature=feature, river=True)
        land = tile(11, 10, feature=feature, river=True)
        for t in (water, land):
            best = best_placements(SITE, grid_with({(11, 10): t}), (), W)
            for kind, got in best.items():
                assert got is None or got[1] != (11, 10), (feature, kind)
    # Geothermal fissures and reefs still give their neighbours Campus adjacency.
    fissure = {(12, 10): tile(12, 10, feature="FEATURE_GEOTHERMAL_FISSURE")}
    assert best_placements(SITE, grid_with(fissure), (), W)["CAMPUS"][0] == 2


def test_the_prospective_centre_is_cleared_before_adjacency():
    # Codex P2 on PR 438: rainforest on the site and at (12, 10) made a +1 Campus at (11, 10),
    # but founding the city clears the site's rainforest, so the Campus gets +0 (jungle // 2).
    over = {
        (10, 10): tile(10, 10, feature="FEATURE_JUNGLE", improvement="IMPROVEMENT_MINE"),
        (12, 10): tile(12, 10, feature="FEATURE_JUNGLE"),
    }
    assert best_placements(SITE, grid_with(over), (), W)["CAMPUS"][0] == 0
    # Neighbouring jungle outside the centre still counts: two of them give +1.
    two = {**over, (11, 11): tile(11, 11, feature="FEATURE_JUNGLE")}
    assert best_placements(SITE, grid_with(two), (), W)["CAMPUS"][0] == 1
    # A mine under the centre is no Industrial Zone adjacency; the centre's Harbor bonus stays.
    mine = {(10, 10): tile(10, 10, improvement="IMPROVEMENT_MINE")}
    assert best_placements(SITE, grid_with(mine), (), W)["INDUSTRIAL_ZONE"][0] == 0
    water = {(11, 10): tile(11, 10, terrain="TERRAIN_COAST")}
    assert best_placements(SITE, grid_with({**mine, **water}), (), W)["HARBOR"] == (2, (11, 10))
