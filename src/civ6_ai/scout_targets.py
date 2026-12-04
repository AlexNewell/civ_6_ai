"""Where a scout should look first (issue 457): a pure score for each candidate target.

PR 458 sent the scout to the nearest reachable land and games got worse: the threats east of the
capital on STD_T1_03 (barbarians near (62,11), the camp cleared at T27 on main) were found late,
because main's scout happened to bump into that coast early. A target is now worth what it
reveals for us, less what it costs to reach:

    total = reveal + home + broad + site + camp + sighting + look + persist - walk - exposure

`broad` is the unread share within a wider radius, with no tie to our cities, so ground further
out (where camps and sites the home read has not found lie) keeps pulling until it is mapped.
`reveal` is the unread share of the ground around the target (the role allocator's unread input,
`unread_share`), `home` the same weighted by how near our cities and unsurveyed settle sites it
lies, `site` a target beside an unsurveyed site (the allocator's sites input), `camp` a bonus that
decays with the target's distance from a suspected camp near one of our cities, `sighting` the
same for recently seen barbarian units. Walk turns come from the movement service. Every weight is
a tunable cost: nothing is ruled out here except by the land filter and foreign borders, which
the caller applies before scoring.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from civ6_ai.role_allocator import AllocatorSettings, scout_fade, unread_share
from civ6_ai.state.reader import hex_distance

Tile = tuple[int, int]


@dataclass(frozen=True)
class ScoutSettings:
    """Weights of the scout's target score. The unread, site and suspect weights, the survey
    radius and the fade come from the allocator's `AllocatorSettings`, so a scout is worth the same
    to both."""

    reveal_radius: int = 3  # Ground within this many tiles of a target is what it reveals.
    home_weight: float = 2.0  # Unread ground that is also near our cities or unsurveyed sites.
    # Where a suspected camp near our cities pulls the scout from. STD_T1_03 (#457): the camp at
    # about (62,11) east of the capital was found late by the nearest-land order, and the settler
    # held T27-T40. Worth more than any frontier's unread ground (the allocator's cap is 3), so a
    # camp near a city outranks a nearer empty edge; it decays to nothing `camp_reach` tiles out.
    camp_weight: float = 6.0
    camp_reach: int = 10
    # Broad survey (#457, STD_T1_04 live): v2 kept to the home and site terms, its scout went west
    # past a known camp and never looked north-east, so the camp at (73,13) that main's scout
    # found by T24 stayed unknown and no mission formed. Unread share within `broad_radius`, not
    # tied to a city; it falls only as that region is read (no turn fade), so a half-mapped far
    # side still beats a mapped home area; a half-read far side is worth about as much as a
    # suspected camp near a city (`camp_weight`).
    broad_weight: float = 10.0
    broad_radius: int = 8
    sighting_weight: float = 2.0  # Recently seen hostile units (they came from somewhere).
    # Barbarians walk in from their camp: a sighting also pulls toward the point this many tiles
    # beyond it, away from our nearest city, where the camp probably is.
    sighting_lead: int = 6
    look_weight: float = 1.5  # A tile chosen to look at a fogged site (or the camp itself).
    persist_bonus: float = 0.3  # Keeping the heading already taken, over a near tie.
    walk_weight: float = 0.4  # Per walk turn (movement service; hex distance without terrain).
    exposure_weight: float = 1.5  # Per hostile unit weight near the target (`count_near`).


@dataclass(frozen=True)
class ScoutContext:
    """What the turn knows, gathered by the caller."""

    cities: tuple[Tile, ...] = ()
    unsurveyed: tuple[Tile, ...] = ()  # Settle sites whose far side is unread.
    suspect: Tile | None = None  # The threat map's suspected camp.
    sightings: tuple[Tile, ...] = ()  # Where hostile land units were last seen.
    store: object | None = None  # The terrain store (`unknown_near`).
    revealed: Any = None  # The game's revealed map (issue 466), or None: the cache is used.
    turns: Mapping[Tile, int] | None = None  # Walk turns by tile from the scout.
    scout: Tile = (0, 0)
    moves: float = 2.0
    map_width: int | None = None
    map_height: int | None = 46  # Rows past it are off the map (the standard map's height).
    previous: Tile | None = None
    look: Tile | None = None
    turn: int = 0
    exposure: Callable[[Tile], float] = lambda _t: 0.0


@dataclass(frozen=True)
class ScoutScore:
    target: Tile
    reveal: float
    home: float
    broad: float
    site: float
    camp: float
    sighting: float
    look: float
    persist: float
    walk: float
    exposure: float

    @property
    def total(self) -> float:
        gain = (
            self.reveal + self.home + self.broad + self.site + self.camp + self.sighting + self.look
            + self.persist
        )  # fmt: skip
        return gain - self.walk - self.exposure

    def breakdown(self) -> dict:
        d = {k: round(v, 2) for k, v in asdict(self).items() if k != "target"}
        d["total"] = round(self.total, 2)
        return d


def _decay(distance: int, reach: int) -> float:
    """1 at the point, falling linearly to 0 at `reach` tiles."""
    return max(0.0, 1.0 - distance / max(1, reach))


def _beyond(city: Tile, seen: Tile, lead: int) -> Tile:
    """The tile `lead` tiles past `seen`, on the line from `city` through it (planar; the map's
    seam is ignored, a sighting near our cities is never across it)."""
    dx, dy = seen[0] - city[0], seen[1] - city[1]
    length = max(1.0, (dx * dx + dy * dy) ** 0.5)
    return round(seen[0] + dx / length * lead), round(seen[1] + dy / length * lead)


def camp_bonus(target: Tile, ctx: ScoutContext, s: ScoutSettings, a: AllocatorSettings) -> float:
    """A suspected camp near one of our cities pulls with `camp_weight`, fading with distance."""
    w = ctx.map_width
    if ctx.suspect is not None and any(
        hex_distance(*ctx.suspect, *c, w) <= a.survey_radius for c in ctx.cities
    ):
        return s.camp_weight * _decay(hex_distance(*target, *ctx.suspect, w), s.camp_reach)
    return 0.0


def sighting_bonus(
    target: Tile, ctx: ScoutContext, s: ScoutSettings, a: AllocatorSettings
) -> float:
    """Recently seen hostile units near our cities pull toward where they stand and beyond."""
    w = ctx.map_width
    sighting = 0.0
    for p in ctx.sightings:
        city = min(ctx.cities, key=lambda c: hex_distance(*p, *c, w), default=None)
        if city is None or hex_distance(*p, *city, w) > a.survey_radius:
            continue
        origin = _beyond(city, p, s.sighting_lead)
        reach = max(
            _decay(hex_distance(*target, *p, w), s.camp_reach),
            _decay(hex_distance(*target, *origin, w), s.camp_reach),
        )
        sighting = max(sighting, s.sighting_weight * reach)
    return sighting


def walk_turns_to(target: Tile, ctx: ScoutContext) -> int:
    """Turns for the scout to reach `target`: the movement service's field, else hex distance."""
    if ctx.turns is not None and target in ctx.turns:
        return ctx.turns[target]
    return -(-hex_distance(*ctx.scout, *target, ctx.map_width) // max(1, int(ctx.moves)))


def score_scout_target(
    target: Tile, ctx: ScoutContext, s: ScoutSettings, a: AllocatorSettings
) -> ScoutScore:
    w = ctx.map_width
    share = unread_share(ctx.store, target[0], target[1], s.reveal_radius)
    fade = scout_fade(ctx.turn, a)
    reveal = a.scout_weight * share * fade
    broad = s.broad_weight * unread_share(ctx.store, target[0], target[1], s.broad_radius)
    anchors = [*ctx.cities, *ctx.unsurveyed]
    near = min((hex_distance(*target, *p, w) for p in anchors), default=None)
    home = s.home_weight * share * fade * _decay(near, a.survey_radius) if near is not None else 0
    site = (
        a.site_weight
        if any(hex_distance(*target, *p, w) <= s.reveal_radius + 1 for p in ctx.unsurveyed)
        else 0.0
    )
    camp = camp_bonus(target, ctx, s, a)
    sighting = sighting_bonus(target, ctx, s, a)
    walk_turns = walk_turns_to(target, ctx)
    return ScoutScore(
        target,
        reveal,
        home,
        broad,
        site,
        camp,
        sighting,
        s.look_weight if target == ctx.look else 0.0,
        s.persist_bonus if target == ctx.previous else 0.0,
        s.walk_weight * walk_turns,
        s.exposure_weight * ctx.exposure(target),
    )


def rank_scout_targets(
    targets: Iterable[Tile], ctx: ScoutContext, s: ScoutSettings, a: AllocatorSettings
) -> list[ScoutScore]:
    """Best first; ties by distance from the scout, then by tile (deterministic)."""
    scored = [score_scout_target(t, ctx, s, a) for t in dict.fromkeys(targets)]
    scored.sort(
        key=lambda sc: (-sc.total, hex_distance(*ctx.scout, *sc.target, ctx.map_width), sc.target)
    )
    return scored
