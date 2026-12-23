"""The game's revealed map (issue 466): parsing its read, and the frontier built from it."""

from __future__ import annotations

import asyncio
import re

import pytest

from civ6_ai.frontier import FrontierSettings, frontier_tiles, rank_regions, unexplored_behind
from civ6_ai.movement import turn_field
from civ6_ai.revealed_map import (
    REVEALED_MAP_LUA,
    RevealedMap,
    parse_revealed_map,
    read_revealed_map,
)
from civ6_ai.role_allocator import AllocatorSettings
from civ6_ai.scout_targets import ScoutSettings
from test_frontier import ctx, rect, world

F, S, A = FrontierSettings(), ScoutSettings(), AllocatorSettings()
W, H = 74, 46


def reply(rows: dict[int, str], width=W, height=H, done=True) -> str:
    lines = [f"RMSIZE|{width}|{height}"]
    for y in range(height):
        lines.append(f"RMROW|{y}|" + rows.get(y, f"{width}."))
    return "\n".join(lines + (["RMDONE"] if done else []))


def revealed_map(revealed_land=(), unrevealed=(), revealed_water=()) -> RevealedMap:
    return RevealedMap(W, H, set(revealed_land), set(revealed_water), set(unrevealed))


def test_parse_reads_run_lengths_of_three_classes():
    rm = parse_revealed_map(reply({12: "5R2V67."}))
    assert rm.revealed_land == {(x, 12) for x in range(5)}
    assert rm.revealed_water == {(5, 12), (6, 12)}
    assert (7, 12) in rm.unrevealed and (73, 12) in rm.unrevealed and len(rm.unrevealed) > 67
    assert rm.revealed(4, 12) and rm.revealed(6, 12) and not rm.revealed(7, 12)


def test_fog_of_war_the_lua_never_reads_terrain_of_an_unrevealed_plot():
    # Terrain is asked only inside the IsRevealed branch, and the parser has no class that tells
    # unrevealed land from unrevealed water.
    lua = REVEALED_MAP_LUA
    assert lua.count("IsRevealed") == 1
    branch = lua[lua.index("IsRevealed") :]
    before = lua[: lua.index("IsRevealed")]
    for call in ("IsWater", "IsMountain", "GetTerrainType", "GetPlot", "GetFeatureType"):
        assert call not in before
    # The only terrain call after the test sits in the revealed branch, before the `end`.
    revealed_branch = branch[: branch.index("end")]
    assert revealed_branch.count("IsWater") == 1 and branch.count("IsWater") == 1
    assert branch.count("IsImpassable") == 1  # Also inside the revealed branch.
    assert set(re.findall(r'"([A-Z.])"', lua)) == {"R", "M", "V", "."}


def test_a_partial_or_malformed_read_is_refused():
    with pytest.raises(ValueError):
        parse_revealed_map(reply({}, done=False))
    with pytest.raises(ValueError):
        parse_revealed_map(reply({3: "10R"}))  # A row of the wrong width.
    with pytest.raises(ValueError):
        parse_revealed_map("RMSIZE|74|46" + chr(10) + "RMDONE")  # No rows.


def test_read_returns_the_map_and_its_time():
    class Game:
        async def execute_lua(self, code, realm):
            assert realm == "ingame" and "IsRevealed" in code
            return [reply({0: "74R"})]

    rm, seconds = asyncio.run(read_revealed_map(Game()))
    assert len(rm.revealed_land) == 74 and seconds >= 0


def test_unrevealed_near_stays_inside_the_radius_and_wraps_the_seam():
    rm = revealed_map(unrevealed={(10, 10), (11, 10), (30, 30)})
    assert rm.unrevealed_near(10, 10, 2) == [(10, 10), (11, 10)]
    assert rm.unrevealed_near(73, 10, 3) == []
    assert revealed_map(unrevealed={(0, 10)}).unrevealed_near(73, 10, 2) == [(0, 10)]


def test_a_fully_revealed_island_has_no_frontier_where_the_cache_sees_one():
    land = rect(4, 9, 4, 12)
    store = world(land)
    turns = turn_field(store, (6, 8), 2.0)
    rm = revealed_map(land, revealed_water=rect(0, 14, 0, 16) - land)
    assert frontier_tiles(store, turns, W, H, F.approach_radius, revealed=rm) == []
    assert frontier_tiles(store, turns, W, H, F.approach_radius) != []


def test_frontier_is_walkable_revealed_land_touching_an_unrevealed_plot():
    land = rect(4, 9, 4, 12)
    store = world(land)
    rm = revealed_map(land, unrevealed=rect(4, 9, 3, 3))
    turns = turn_field(store, (6, 8), 2.0)
    game = frontier_tiles(store, turns, W, H, F.approach_radius, revealed=rm)
    assert game and all(t[1] == 4 for t in game)


def test_an_unrevealed_plot_beside_water_pulls_the_nearest_walkable_tile():
    land = rect(4, 9, 4, 12)
    water = rect(10, 11, 4, 12)
    store = world(land, water)
    rm = revealed_map(land, unrevealed=rect(12, 12, 4, 12), revealed_water=water)
    turns = turn_field(store, (6, 8), 2.0)
    tiles = frontier_tiles(store, turns, W, H, F.approach_radius, revealed=rm)
    assert tiles and all(t[0] == 9 for t in tiles)  # Land beside the coast, not the water.


def test_unknown_counts_unrevealed_plots_and_open_ocean_lowers_the_land_share():
    land = rect(4, 20, 4, 20)
    store = world(land)
    pocket = rect(30, 33, 10, 13)  # 16 unrevealed plots, far from the origin.
    anchors = [(28, 11)]
    sea = rect(24, 29, 6, 16)  # Revealed water round the anchor.
    rm = revealed_map(land, unrevealed=pocket, revealed_water=sea)
    unknown, share = unexplored_behind(store, anchors, (5, 5), 10, W, H, rm)
    assert unknown == len(pocket) and share < 0.25
    dry = revealed_map(land | rect(24, 29, 6, 16), unrevealed=pocket)
    assert unexplored_behind(store, anchors, (5, 5), 10, W, H, dry)[1] > 0.9
    blind = revealed_map(unrevealed=pocket)  # Nothing revealed around: no estimate.
    assert unexplored_behind(store, anchors, (5, 5), 10, W, H, blind)[1] == 0.5


def test_the_cache_count_is_kept_beside_the_new_one_for_the_log():
    land = rect(4, 20, 4, 20)
    store = world(land)
    pocket = rect(30, 33, 10, 13)
    tiles = [(28, 11)]
    turns = {t: 1 for t in tiles}
    kw = dict(cities=((5, 5),), scout=(28, 11))
    old = rank_regions(tiles, ctx(store, turns, **kw), F, S, A)[0]
    rm = revealed_map(land, unrevealed=pocket)
    new = rank_regions(tiles, ctx(store, turns, revealed=rm, **kw), F, S, A)[0]
    assert new.unknown == len(pocket) and new.cache_unknown == old.cache_unknown > new.unknown
    assert new.breakdown()["cache_unknown"] == old.cache_unknown


def test_parse_marks_revealed_mountains_impassable_and_still_revealed_land():
    rm = parse_revealed_map(reply({12: "2R1M2V69."}))
    assert rm.impassable == {(2, 12)} and (2, 12) in rm.revealed_land
    assert rm.revealed(2, 12) and len(rm.revealed_land) == 3


def test_an_uncached_revealed_mountain_is_not_a_frontier_target():
    # Cached grass (10,10), uncached revealed mountain (11,10), fog (12,10): the terrain cache
    # prices the unread mountain as walkable, so only the game's own class keeps it out.
    store = world({(10, 10)})
    rm = revealed_map({(10, 10), (11, 10)}, unrevealed={(12, 10)})
    rm.impassable.add((11, 10))
    turns = turn_field(store, (10, 10), 2.0)
    assert (11, 10) in turns  # The failure: the field walks onto the unread tile.
    tiles = frontier_tiles(store, turns, W, H, F.approach_radius, revealed=rm)
    assert (11, 10) not in tiles and tiles == [(10, 10)]


def test_lua_uses_lua_keywords_not_python():
    # A Python `elif` in the Lua is a syntax error in game: the read fails every turn and the
    # frontier silently falls back to the terrain cache (a 3-save live run matched main exactly).
    words = set(re.findall(r"[A-Za-z_]+", REVEALED_MAP_LUA))
    assert not words & {"elif", "None", "True", "False", "def", "len", "pass"}
