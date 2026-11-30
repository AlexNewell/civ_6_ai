"""District potential of a site (issue 433): fixture maps, no game."""

import asyncio
from dataclasses import replace

from civ6_ai.district_potential import best_placements, loggable, potential_total
from civ6_ai.policies.settling import SettlingPolicy, SettlingSettings, score_site_breakdown
from civ6_ai.state.models import SettleSite, Tile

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


def test_failed_read_leaves_no_potential():
    from civ6_ai.state.models import Exploration

    policy = SettlingPolicy()
    expl = Exploration((), (), (SettleSite(10, 10, 5, 5, "fresh", (), 1, 0, 0),))
    asyncio.run(policy._read_potential(_BadGame(), expl, 5))
    assert policy._potential == {}
