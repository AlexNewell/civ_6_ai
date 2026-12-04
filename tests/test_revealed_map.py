"""The game's revealed map (issue 466): parsing its read, and the frontier built from it."""

from __future__ import annotations

import asyncio

import pytest

from civ6_ai.frontier import FrontierSettings, frontier_tiles, rank_regions, unexplored_behind
from civ6_ai.movement import turn_field
from civ6_ai.revealed_map import RevealedMap, parse_revealed_map, read_revealed_map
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


def revealed_map(revealed_land=(), unrevealed_land=(), revealed_water=()) -> RevealedMap:
    return RevealedMap(W, H, set(revealed_land), set(revealed_water), set(unrevealed_land))


def test_parse_reads_run_lengths_of_four_classes():
    rm = parse_revealed_map(reply({12: "3U5R2V64."}))
    assert rm.unrevealed_land == {(0, 12), (1, 12), (2, 12)}
    assert rm.revealed_land == {(x, 12) for x in range(3, 8)}
    assert rm.revealed_water == {(8, 12), (9, 12)}
    assert rm.revealed(5, 12) and rm.revealed(9, 12) and not rm.revealed(1, 12)
    assert rm.counts() == (5, 3)


def test_a_partial_or_malformed_read_is_refused():
    with pytest.raises(ValueError):
        parse_revealed_map(reply({}, done=False))
    with pytest.raises(ValueError):
        parse_revealed_map(reply({3: "10R"}))  # A row of the wrong width.
    with pytest.raises(ValueError):
        parse_revealed_map("RMSIZE|74|46\nRMDONE")  # No rows.


def test_read_returns_the_map_and_its_time():
    class Game:
        async def execute_lua(self, code, realm):
            assert realm == "ingame" and "IsRevealed" in code
            return [reply({0: "74R"})]

    rm, seconds = asyncio.run(read_revealed_map(Game()))
    assert len(rm.revealed_land) == 74 and seconds >= 0


def test_unrevealed_land_near_counts_land_only_inside_the_radius():
    rm = revealed_map(unrevealed_land={(10, 10), (11, 10), (30, 30)})
    assert rm.unrevealed_land_near(10, 10, 2) == [(10, 10), (11, 10)]
    assert rm.unrevealed_land_near(73, 10, 3) == []
    assert revealed_map(unrevealed_land={(0, 10)}).unrevealed_land_near(73, 10, 2) == [(0, 10)]


def test_open_ocean_is_not_a_frontier_and_unrevealed_land_is():
    # Land x 4-9 read and revealed; a coast beyond it. The cache sees unread tiles all round the
    # block; the game says only the north edge touches unrevealed land.
    land = rect(4, 9, 4, 12)
    store = world(land)
    rm = revealed_map(land, unrevealed_land=rect(4, 9, 3, 3))
    turns = turn_field(store, (6, 8), 2.0)
    cache = frontier_tiles(store, turns, W, H, F.approach_radius)
    game = frontier_tiles(store, turns, W, H, F.approach_radius, revealed=rm)
    assert set(game) < set(cache)
    assert game and all(t[1] == 4 for t in game)


def test_unrevealed_land_behind_a_mountain_pulls_the_nearest_walkable_tile():
    land = rect(4, 9, 4, 12)
    store = world(land - {(8, 8)})  # (8,8) is a mountain-like gap: not in the walker's field.
    rm = revealed_map(land, unrevealed_land={(8, 8)} | rect(8, 9, 3, 3))
    turns = turn_field(store, (6, 8), 2.0)
    # (8,8) is unrevealed in this fixture, with walkable revealed neighbours: a direct frontier.
    tiles = frontier_tiles(store, turns, W, H, F.approach_radius, revealed=rm)
    assert any(abs(t[0] - 8) <= 1 and abs(t[1] - 8) <= 1 for t in tiles)


def test_a_scout_does_not_chase_unread_ocean_the_cache_counts():
    land = rect(4, 9, 4, 12)
    store = world(land)
    rm = revealed_map(land)  # Everything on the island is revealed; the rest is water.
    turns = turn_field(store, (6, 8), 2.0)
    assert frontier_tiles(store, turns, W, H, F.approach_radius, revealed=rm) == []
    assert frontier_tiles(store, turns, W, H, F.approach_radius) != []


def test_unknown_behind_counts_unrevealed_land_and_the_cache_count_is_kept_for_the_log():
    land = rect(4, 20, 4, 20)
    store = world(land)
    pocket = rect(30, 33, 10, 13)  # 16 unrevealed land tiles, far from the origin.
    rm = revealed_map(land, unrevealed_land=pocket)
    anchors = [(28, 11)]
    unknown, share = unexplored_behind(store, anchors, (5, 5), 10, W, H, rm)
    assert unknown == len(pocket) and share == 1.0
    cache, _ = unexplored_behind(store, anchors, (5, 5), 10, W, H)
    assert cache > unknown  # The cache calls every unread tile unknown, sea included.
    tiles = [(28, 11)]
    turns = {t: 1 for t in tiles}
    base = ctx(store, turns, cities=((5, 5),), scout=(28, 11))
    regions = rank_regions(tiles, base, F, S, A)
    assert regions[0].cache_unknown == cache
    with_map = rank_regions(
        tiles, ctx(store, turns, cities=((5, 5),), scout=(28, 11), revealed=rm), F, S, A
    )
    assert with_map[0].unknown == unknown and with_map[0].cache_unknown == cache
    assert with_map[0].breakdown()["cache_unknown"] == cache
