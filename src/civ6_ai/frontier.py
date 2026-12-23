"""Exploration frontier model (issue 462): choose where the scout looks next by region value.

PR 458 tried three scout-target scores (nearest land, what a target reveals near our cities, a
broad survey term) and each was flat on STD_T1_04: all of them ranked the same 7 candidates
(`frontier_points`, the revealed tile on each fog ray from our cities), so the candidate set, not
the weights, decided where the scout could go, and the camp at (73,13) that main's scout found by
T24 stayed unknown. This module builds the candidate set from the revealed map:

1. frontier tiles: revealed land the scout can walk to (the movement service's turn field) that
   touch a tile never read, plus the nearest walkable land to a revealed water or mountain tile
   that touches one (a coast hides the sea or land behind it: it is approached by land);
2. regions: frontier tiles within `region_radius` of each other, joined into one region;
3. a value per region, then the best tile of the best region (the tile score is PR 458's).

    region = area + site + camp + sighting + look + hold - walk - exposure

`area` is the estimated unexplored land behind the region: unread tiles on its side of it (nearer
the region than our nearest city, inside the map bounds) times the land share of the read ground
around it, so a frontier on open sea is worth little. Everything comes from the terrain store the
bot already keeps; no new game read. Every weight is a tunable cost: nothing is ruled out here.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from civ6_ai.revealed_map import RevealedMap
from civ6_ai.role_allocator import AllocatorSettings
from civ6_ai.scout_targets import (
    ScoutContext,
    ScoutScore,
    ScoutSettings,
    camp_bonus,
    rank_scout_targets,
    sighting_bonus,
    walk_turns_to,
)
from civ6_ai.state.reader import hex_distance
from civ6_ai.terrain import neighbours

Tile = tuple[int, int]


@dataclass(frozen=True)
class FrontierSettings:
    """Tunables of the frontier model. Values from STD_T1_04 (PR 458 v1-v3, scout at (68,14) on
    T14 with the capital at (67,22); main's scout went north-east and found the camp at (73,13)
    by T24, v3 went west to (63,16) and never did)."""

    enabled: bool = True  # False: the old fog-ray candidates (`frontier_points`), for A/B.
    # Issue 466: unknown and frontier tiles from the game's revealed map (one Lua call a turn).
    # False, or a failed read, keeps the terrain-cache counts of issue 462 (the cache is written
    # only around cities, sources and scouts, so unread was not unrevealed).
    use_revealed_map: bool = True
    region_radius: int = 4  # Frontier tiles within this of a region's first tile join it.
    approach_radius: int = 3  # A water edge is approached by land within this many tiles.
    # Unexplored area behind a region: unread tiles within `area_radius` of up to `area_anchors`
    # of its tiles, on its side of it. Radius 10 reaches the unread ground one or two scout trips
    # out, which is what the choice is about; further out nothing is known to pull.
    area_radius: int = 10
    area_anchors: int = 8
    # Worth of 100 unread land tiles. Set so a far region with a few hundred unread tiles behind
    # it (STD_T1_04: the north-east, 150+) outweighs a small near pocket (the west coast, about
    # 40) by more than the walk difference (walk_weight 0.4 a turn), yet stays below a suspected
    # camp near a city (ScoutSettings.camp_weight, 6) so a known threat still leads.
    area_weight: float = 6.0
    land_floor: float = 0.15  # Land share assumed behind a frontier that sees only sea.
    site_weight: float = 1.5  # Per unsurveyed settle site near the region (up to `site_cap`).
    site_reach: int = 8
    site_cap: int = 3
    look_weight: float = 1.5  # The region holds the tile chosen to look at a site or camp.
    walk_weight: float = 0.4  # Per walk turn to the nearest tile of the region.
    exposure_weight: float = 1.5  # Per hostile unit weight near the region's safest tile.
    # Hysteresis: the region the scout was heading to (one with a tile within `hold_radius` of its
    # last target) gets this share of its gain on top, until fewer than `hold_min_unknown` unread
    # tiles are left behind it (mapped); another region must beat it by the margin.
    hold_ratio: float = 0.3
    hold_radius: int = 4
    hold_min_unknown: int = 8
    ranked_regions: int = 3  # Regions whose tiles are scored; the rest follow, nearest first.


@dataclass
class Region:
    tiles: tuple[Tile, ...]
    centre: Tile
    unknown: int = 0  # Unrevealed land behind the region (unread tiles without a revealed map).
    cache_unknown: int = 0  # The terrain cache's unread count, for the log (issue 466).
    land_share: float = 0.0
    area: float = 0.0
    site: float = 0.0
    camp: float = 0.0
    sighting: float = 0.0
    look: float = 0.0
    hold: float = 0.0
    walk: float = 0.0
    exposure: float = 0.0
    ranked: list[ScoutScore] = field(default_factory=list, repr=False)

    @property
    def total(self) -> float:
        gain = self.area + self.site + self.camp + self.sighting + self.look + self.hold
        return gain - self.walk - self.exposure

    def breakdown(self) -> dict:
        d = {
            k: round(getattr(self, k), 2)
            for k in (
                "area", "site", "camp", "sighting", "look", "hold", "walk", "exposure",
                "land_share",
            )
        }  # fmt: skip
        d.update(total=round(self.total, 2), centre=list(self.centre), tiles=len(self.tiles))
        d["unknown"] = self.unknown
        d["cache_unknown"] = self.cache_unknown
        return d


def _window(x: int, y: int, radius: int, w: int | None, h: int | None) -> Iterable[Tile]:
    """Tiles within `radius` of (x, y), inside the map's rows, columns wrapped."""
    for ty in range(max(0, y - radius), (y + radius + 1) if h is None else min(h, y + radius + 1)):
        for tx in range(x - radius - 1, x + radius + 2):
            if hex_distance(x, y, tx, ty, w) <= radius:
                yield (tx % w if w else tx), ty


def _revealed_frontier(
    revealed: RevealedMap, turns: dict[Tile, int], w: int | None, h: int | None, radius: int
) -> set[Tile]:
    """Frontier from the game's revealed map (issue 466): a tile the scout can walk to that touches
    an unrevealed plot. An unrevealed plot with no walkable neighbour (beyond a mountain or a coast)
    that borders a revealed tile pulls the nearest walkable tile within `radius` in as well."""
    walk = {
        t for t in turns if t in revealed.revealed_land and t not in revealed.impassable
    }  # The field also guesses at unread tiles, mountains among them.
    found = {t for t in walk if revealed.touches_unrevealed(*t)}
    for u in revealed.unrevealed:
        ns = [n for n in neighbours(*u, w) if h is None or n[1] < h]
        if any(n in walk for n in ns) or not any(revealed.revealed(*n) for n in ns):
            continue
        near = [
            (hex_distance(*u, *n, w), turns[n], n) for n in _window(*u, radius, w, h) if n in walk
        ]
        if near:
            found.add(min(near)[2])
    return found


def frontier_tiles(
    store,
    turns: dict[Tile, int],
    w: int | None,
    h: int | None,
    approach_radius: int,
    visited: Iterable[Tile] = (),
    revealed: RevealedMap | None = None,
) -> list[Tile]:
    """Revealed, walkable, reachable land next to a tile never read, in a fixed order. `turns` is
    the movement service's field from the scout (water, mountains and refused tiles are absent).
    A revealed tile the walker cannot enter (water, mountain) that touches an unread tile pulls
    the nearest read tile of the field within `approach_radius` in as well."""

    def unread_neighbour(t: Tile) -> bool:
        return any(store.get(*n) is None for n in neighbours(*t, w) if h is None or n[1] < h)

    if revealed is not None:
        return sorted(_revealed_frontier(revealed, turns, w, h, approach_radius) - set(visited))
    found: set[Tile] = {t for t in turns if store.get(*t) is not None and unread_neighbour(t)}
    for t in store.known_tiles():
        if t in turns or not unread_neighbour(t):
            continue
        near = [
            (hex_distance(*t, *n, w), turns[n], n)
            for n in _window(*t, approach_radius, w, h)
            if n in turns and store.get(*n) is not None
        ]
        if near:
            found.add(min(near)[2])
    return sorted(found - set(visited))


def cluster(tiles: Iterable[Tile], radius: int, w: int | None) -> list[list[Tile]]:
    """Regions by radius merge: in tile order each tile joins the first region whose seed (its
    first tile) is within `radius`, else seeds a new one. A long coast is so several regions of
    about `2 * radius` across, not one whose far ends differ (connected components would join a
    whole shoreline at a corner). Each region is sorted; regions are in seed order."""
    seeds: list[Tile] = []
    groups: list[list[Tile]] = []
    for t in sorted(set(tiles)):
        for i, seed in enumerate(seeds):
            if hex_distance(*t, *seed, w) <= radius:
                groups[i].append(t)
                break
        else:
            seeds.append(t)
            groups.append([t])
    return groups


def unexplored_behind(
    store,
    anchors: list[Tile],
    origin: Tile,
    radius: int,
    w: int | None,
    h: int | None,
    revealed: RevealedMap | None = None,
) -> tuple[int, float]:
    """(unread tiles behind the anchors, land share of the read tiles around them). An unread tile
    is behind when it is nearer an anchor than the origin (our nearest city). The land share is
    0.5 when nothing around is read. With the game's revealed map (issue 466) the count is of
    unrevealed plots behind the anchors (fog of war: land and water under it are not told apart) and
    the share is the land share of the REVEALED tiles around the anchors, as the cache path does
    for read tiles, so open ocean seen around a region lowers its worth."""
    if revealed is not None:
        behind_r: set[Tile] = set()
        for a in anchors:
            behind_r.update(
                t
                for t in revealed.unrevealed_near(*a, radius)
                if hex_distance(*t, *a, w) < hex_distance(*t, *origin, w)
            )
        around = {t for a in anchors for t in _window(*a, radius, w, h)}
        land = len(around & revealed.revealed_land)
        water = len(around & revealed.revealed_water)
        return len(behind_r), (land / (land + water) if land + water else 0.5)
    seen: set[Tile] = set()  # Read tiles counted; an unread tile is counted once in `behind`.
    behind = set()
    unknown = known = land = 0
    for a in anchors:
        for t in _window(*a, radius, w, h):
            ground = store.get(*t)
            if ground is None:
                # Not marked seen on a miss: a later anchor may be the one it is behind.
                if t not in behind and hex_distance(*t, *a, w) < hex_distance(*t, *origin, w):
                    behind.add(t)
                    unknown += 1
            elif t not in seen:
                seen.add(t)
                known += 1
                land += 0 if ground.water else 1
    return unknown, (land / known if known else 0.5)


def _sample(tiles: list[Tile], count: int) -> list[Tile]:
    if len(tiles) <= count:
        return tiles
    step = len(tiles) / count
    return [tiles[int(i * step)] for i in range(count)]


def rank_regions(
    tiles: Iterable[Tile],
    ctx: ScoutContext,
    f: FrontierSettings,
    s: ScoutSettings,
    a: AllocatorSettings,
) -> list[Region]:
    """Cluster `tiles` into regions, value them, best first (ties: nearer, then by tile). The
    tiles of the best `ranked_regions` regions are scored and ordered; the others follow."""
    w, h = ctx.map_width, ctx.map_height
    regions: list[Region] = []
    for group in cluster(tiles, f.region_radius, w):
        mx = sum(t[0] for t in group) / len(group)
        my = sum(t[1] for t in group) / len(group)
        centre = min(group, key=lambda t: ((t[0] - mx) ** 2 + (t[1] - my) ** 2, t))
        region = Region(tuple(group), centre)
        origin = min(ctx.cities or (ctx.scout,), key=lambda c: (hex_distance(*centre, *c, w), c))
        anchors = _sample(group, f.area_anchors)
        if ctx.store is not None:
            region.cache_unknown, region.land_share = unexplored_behind(
                ctx.store, anchors, origin, f.area_radius, w, h
            )
            region.unknown = region.cache_unknown
        if ctx.revealed is not None:
            region.unknown, region.land_share = unexplored_behind(
                ctx.store, anchors, origin, f.area_radius, w, h, ctx.revealed
            )
        share = max(f.land_floor, region.land_share)
        region.area = f.area_weight * region.unknown * share / 100.0
        near_sites = sum(
            1 for p in ctx.unsurveyed if min(hex_distance(*t, *p, w) for t in group) <= f.site_reach
        )
        region.site = f.site_weight * min(near_sites, f.site_cap)
        region.camp = max(camp_bonus(t, ctx, s, a) for t in group)
        region.sighting = max(sighting_bonus(t, ctx, s, a) for t in group)
        region.look = f.look_weight if ctx.look in group else 0.0
        region.walk = f.walk_weight * min(walk_turns_to(t, ctx) for t in group)
        region.exposure = f.exposure_weight * min(ctx.exposure(t) for t in group)
        held = ctx.previous is not None and any(
            hex_distance(*t, *ctx.previous, w) <= f.hold_radius for t in group
        )
        if held and region.unknown >= f.hold_min_unknown:
            region.hold = f.hold_ratio * (
                region.area + region.site + region.camp + region.sighting + region.look
            )
        regions.append(region)
    regions.sort(key=lambda r: (-r.total, r.walk, r.centre))
    for i, region in enumerate(regions):
        if i < f.ranked_regions:
            region.ranked = rank_scout_targets(region.tiles, ctx, s, a)
    return regions


def ordered_targets(regions: list[Region], ctx: ScoutContext) -> list[Tile]:
    """Tiles to try, best region first and its best tile first. Regions past the scored ones
    follow, nearest tile first."""
    out: list[Tile] = []
    for region in regions:
        if region.ranked:
            out.extend(sc.target for sc in region.ranked)
        else:
            out.extend(sorted(region.tiles, key=lambda t: (walk_turns_to(t, ctx), t)))
    return out
