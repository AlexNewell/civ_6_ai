"""The exploration frontier model (issue 462): regions of unread map, valued, best tile chosen."""

from __future__ import annotations

from civ6_ai.frontier import (
    FrontierSettings,
    cluster,
    frontier_tiles,
    ordered_targets,
    rank_regions,
    unexplored_behind,
)
from civ6_ai.movement import turn_field
from civ6_ai.role_allocator import AllocatorSettings
from civ6_ai.scout_targets import ScoutContext, ScoutSettings
from civ6_ai.state.reader import build_tile, hex_distance
from civ6_ai.terrain import TerrainStore, neighbours
from fixtures.civ_state import tile

F, S, A = FrontierSettings(), ScoutSettings(), AllocatorSettings()
W, H = 74, 46


def world(land=(), water=()):
    """A store that has read exactly these tiles; everything else is unread."""
    store = TerrainStore(map_width=W)
    tiles = []
    for tiles_set, terrain in ((land, "TERRAIN_GRASS"), (water, "TERRAIN_COAST")):
        for x, y in tiles_set:
            kw = dict(improvement=None, units=[], is_river=False, is_hills=False, terrain=terrain)
            tiles.append(build_tile(tile(x=x, y=y, **kw)))
    store.learn(tiles)
    return store


def rect(x0, x1, y0, y1):
    return {(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}


def ctx(store, turns, **kw):
    base = dict(
        cities=((20, 15),), store=store, turns=turns, scout=(20, 15), moves=2.0, map_width=W,
        map_height=H, turn=14,
    )  # fmt: skip
    base.update(kw)
    return ScoutContext(**base)


def test_an_unread_region_behind_a_coast_is_reached_by_the_land_beside_it():
    # Land x 4-9 read, then a coast (water x 10-12) and unread sea or land beyond. The revealed tile
    # beside the fog is water, so it is no target; the walkable land near it is.
    land = rect(4, 9, 4, 12)
    store = world(land, rect(10, 12, 4, 12))
    turns = turn_field(store, (6, 8), 2.0)
    tiles = frontier_tiles(store, turns, W, H, F.approach_radius)
    assert tiles and all(store.get(*t) is not None and not store.get(*t).water for t in tiles)
    assert any(t[0] == 9 and 6 <= t[1] <= 10 for t in tiles)  # Beside the coast, 3 from the edge.
    assert (7, 8) not in tiles  # Inland, every neighbour read.


def test_frontier_tiles_are_land_the_scout_can_walk_to():
    land = rect(4, 12, 4, 12)
    store = world(land | {(8, 8)}, set())
    mountain = world(land - {(8, 8)})
    # A mountain is never in the walker's field, so it is never a frontier tile.
    turns = turn_field(mountain, (6, 6), 2.0)
    assert (8, 8) not in frontier_tiles(store, turns, W, H, 3)


def test_clusters_join_nearby_frontier_tiles_and_split_distant_ones():
    groups = cluster([(1, 1), (2, 1), (3, 1), (20, 5), (21, 5)], 2, W)
    assert groups == [[(1, 1), (2, 1), (3, 1)], [(20, 5), (21, 5)]]


def _two_pockets(near_pocket, far_pocket):
    """All of x 0-70, y 0-45 read as land but two unread pockets, well inside it."""
    known = rect(0, 70, 0, 45) - near_pocket - far_pocket
    return world(known)


def _tiles_and_turns(store, near_walk, far_walk, near_pocket, far_pocket):
    """The frontier tiles round the two pockets (the block's own outer edge is left out), with the
    scout's walk to each: `near_walk` turns to the near pocket's, `far_walk` to the far one's."""

    def dist(t, pocket):
        return min(hex_distance(*t, *p, W) for p in pocket)

    edge = frontier_tiles(store, {t: 1 for t in rect(0, 70, 0, 45)}, W, H, 3)
    tiles = [t for t in edge if min(dist(t, near_pocket), dist(t, far_pocket)) <= 1]
    return tiles, {t: near_walk if dist(t, near_pocket) <= 1 else far_walk for t in tiles}


def test_a_large_far_region_beats_a_small_near_one_when_the_walk_allows():
    near, far = rect(30, 32, 20, 22), rect(46, 54, 26, 34)  # 9 unread tiles; 81 unread tiles
    store = _two_pockets(near, far)
    tiles, turns = _tiles_and_turns(store, 1, 4, near, far)
    regions = rank_regions(tiles, ctx(store, turns), F, S, A)
    assert hex_distance(*regions[0].centre, 50, 30, W) <= 8  # The far, large one.
    assert regions[0].unknown > 60 and min(r.unknown for r in regions) < 12
    # The walk still counts: when the large region is far enough, the small near one is worth more.
    tiles, turns = _tiles_and_turns(store, 1, 40, near, far)
    regions = rank_regions(tiles, ctx(store, turns), F, S, A)
    assert hex_distance(*regions[0].centre, 31, 21, W) <= 4


def test_the_scout_holds_its_region_until_it_is_mapped_or_clearly_beaten():
    a_pocket, b_pocket = rect(30, 37, 20, 27), rect(46, 52, 26, 34)  # 64 and 63 unread tiles
    store = _two_pockets(a_pocket, b_pocket)
    tiles, turns = _tiles_and_turns(store, 1, 1, a_pocket, b_pocket)
    free = rank_regions(tiles, ctx(store, turns), F, S, A)
    assert hex_distance(*free[0].centre, 29, 22, W) > F.hold_radius  # Another region leads.
    held = rank_regions(tiles, ctx(store, turns, previous=(29, 22)), F, S, A)
    assert hex_distance(*held[0].centre, 29, 22, W) <= F.hold_radius  # The held one is kept,
    assert held[0].hold > 0 and held[0].total < free[0].total * 1.3  # by a modest margin.
    # A much larger unread region clearly beats the held one.
    c_pocket = rect(40, 60, 0, 20)
    store = _two_pockets(a_pocket, c_pocket)
    tiles, turns = _tiles_and_turns(store, 1, 1, a_pocket, c_pocket)
    beaten = rank_regions(tiles, ctx(store, turns, previous=(29, 22)), F, S, A)
    assert hex_distance(*beaten[0].centre, 50, 10, W) <= 14 and beaten[0].hold == 0.0


def test_a_region_that_is_nearly_mapped_gets_no_hold():
    a_pocket, b_pocket = rect(30, 31, 20, 21), rect(46, 54, 26, 34)  # 4 unread tiles
    store = _two_pockets(a_pocket, b_pocket)
    tiles, turns = _tiles_and_turns(store, 1, 1, a_pocket, b_pocket)
    regions = rank_regions(tiles, ctx(store, turns, previous=(29, 20)), F, S, A)
    near = next(r for r in regions if hex_distance(*r.centre, 30, 20, W) <= 3)
    assert near.unknown < F.hold_min_unknown and near.hold == 0.0


def test_a_frontier_facing_sea_is_worth_less_than_one_facing_land():
    sea_edge, land_edge = rect(30, 33, 10, 20), rect(8, 11, 10, 20)
    # Both pockets are unread and the same size; the read ground around the first is water.
    water = rect(25, 36, 7, 23) - sea_edge
    store = world(rect(0, 70, 0, 45) - sea_edge - land_edge - water, water)
    tiles = [
        t
        for t in frontier_tiles(store, {t: 1 for t in rect(0, 70, 0, 45)}, W, H, 3)
        if min(hex_distance(*t, *p, W) for p in sea_edge | land_edge) <= 1
    ]
    regions = rank_regions(tiles, ctx(store, {t: 1 for t in tiles}), F, S, A)
    on_land = next(r for r in regions if hex_distance(*r.centre, 9, 15, W) <= 8)
    by_sea = next(r for r in regions if hex_distance(*r.centre, 31, 15, W) <= 8)
    assert by_sea.land_share < on_land.land_share and by_sea.area < on_land.area


def test_the_scout_in_std_t1_04_at_t14_is_drawn_north_east_not_west():
    # STD_T1_04 (pr458-v3 and main-539a92b logs): capital (67,22); the scout at (68,14) on T14.
    # West of x=64 is sea (v3 took (63,16) again and again); north and east of the read ground lies
    # unread land where main's scout, going north-east (68,11) T12 to (72,9) T23, found the camp at
    # (73,13). An unsurveyed site at (64,17) is the one near term the west has.
    land = rect(64, 72, 8, 24)
    sea = rect(61, 63, 8, 24)
    store = world(land, sea)
    turns = turn_field(store, (68, 14), 2.0)
    tiles = frontier_tiles(store, turns, W, H, F.approach_radius)
    context = ScoutContext(
        cities=((67, 22),), unsurveyed=((64, 17),), store=store, turns=turns, scout=(68, 14),
        moves=2.0, map_width=W, map_height=H, previous=(64, 16), turn=14,
    )  # fmt: skip
    regions = rank_regions(tiles, context, F, S, A)
    best = regions[0]
    target = best.ranked[0].target
    assert target[1] <= 10 or target[0] >= 70  # North or east of the read ground, not the coast.
    west = [r for r in regions if all(t[0] <= 66 and 12 <= t[1] <= 20 for t in r.tiles)]
    assert west and best.total > max(r.total for r in west)
    assert best.unknown > max(r.unknown for r in west)
    assert ordered_targets(regions, context)[0] == target


def test_unread_count_does_not_depend_on_anchor_order():
    # Codex review: a tile nearer the city than the first anchor to visit it, but nearer a later
    # anchor than the city, must still count for the later anchor.
    store = TerrainStore(map_width=W)
    a, b = (20, 15), (24, 15)
    forward = unexplored_behind(store, [a, b], (18, 15), 10, W, None)
    backward = unexplored_behind(store, [b, a], (18, 15), 10, W, None)
    assert forward == backward


def test_a_tile_a_scout_stood_on_is_no_frontier_so_it_cannot_flip_between_two():
    # Live (issue 462): two adjacent tiles each kept an unread neighbour that standing on them never
    # revealed, so the scout stepped between them every turn. The store never changes here.
    store = world(rect(4, 9, 4, 12))
    turns = turn_field(store, (6, 8), 2.0)
    visited: set = set()
    here = (9, 8)
    for _ in range(80):
        visited.add(here)
        tiles = [t for t in frontier_tiles(store, turns, W, H, 3, visited) if t != here]
        if not tiles:
            break
        here = tiles[0]
    else:
        raise AssertionError("the scout never ran out of frontier tiles to revisit")
    assert frontier_tiles(store, turns, W, H, 3, visited) == []


def _revealed_map(land, water=(), impassable=()):
    from civ6_ai.revealed_map import RevealedMap

    rm = RevealedMap(W, H, set(land) | set(impassable), set(water), set(), set(impassable))
    rm.unrevealed = {
        (x, y)
        for x in range(W)
        for y in range(H)
        if (x, y) not in rm.revealed_land | rm.revealed_water
    }
    return rm


def test_a_ring_of_revealed_mountains_missing_from_the_cache_leaves_no_target():
    # Codex on PR 468: the scout at (10,10) is ringed by revealed mountains the cache never read,
    # so the field would step through them to grass at (13,10) beside fog (14,10).
    store = world({(10, 10)})
    ring = set(neighbours(10, 10, W))
    far = {(13, 10)}
    rm = _revealed_map({(10, 10)} | far, impassable=ring)
    rm.unrevealed.discard((13, 10))
    rm.unrevealed.add((14, 10))
    blocked = rm.revealed_water | rm.impassable
    open_field = turn_field(store, (10, 10), 2.0)
    assert (13, 10) in open_field  # The bug: the uncached ring is passable to the field.
    turns = turn_field(store, (10, 10), 2.0, blocked)
    assert (13, 10) not in turns
    assert frontier_tiles(store, turns, W, H, F.approach_radius, [(10, 10)], rm) == []


def test_revealed_water_missing_from_the_cache_blocks_a_route():
    # A revealed channel (x=12) the cache never read cuts the strip in two.
    store = world(rect(8, 11, 8, 12))
    channel = {(12, y) for y in range(0, H)}
    east = rect(13, 15, 8, 12)
    rm = _revealed_map(rect(8, 11, 8, 12) | east, water=channel)
    rm.unrevealed.add((16, 10))
    turns = turn_field(store, (9, 10), 2.0, rm.revealed_water | rm.impassable)
    assert not any(12 <= t[0] <= 20 for t in turns)
    tiles = frontier_tiles(store, turns, W, H, F.approach_radius, (), rm)
    assert not any(t[0] >= 13 for t in tiles)
