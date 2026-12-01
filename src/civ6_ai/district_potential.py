"""District potential of a city site (issue 433): the best adjacency per district type.

Pure functions. For a candidate site, the best tile within radius 3 for each district type and the
adjacency yield it would get there, from the tiles of a map-area read of radius 4 (the ring beyond
the work radius is needed for the neighbours of the outermost tiles). Tiles another of our cities
already covers (within radius 3 of it) are not counted, so two cities do not claim one Campus tile.

Where the rules come from: the adjacency rules are NOT read from `GameInfo.District_Adjacencies`
here. They are the table the district advisor's own check uses (`placement._ADJACENCY_LUA`, which
is tested against the game's valid tiles), restricted to what a map read shows for a site that
does not exist yet: terrain, features, rivers, coast, and districts already standing. Improvements
a city would build later (mines, farms) and wonders are not counted, so Industrial Zone and
Theater Square read low for a fresh site; that is a known undercount, the same for every site.
Reading `District_Adjacencies` and `Adjacency_YieldChanges` once per game, as `replacements.py`
does, is the follow-up if the weight is ever turned on and this table proves wrong.

Rules used (yield per district, rounded down where a share is given):
  Campus          +1 per adjacent mountain, +1 per 2 jungle, +2 per geothermal fissure or reef,
                  +2 per natural wonder
  Holy Site       +1 per adjacent mountain, +1 per 2 forest, +2 per natural wonder
  Commercial Hub  +2 on a river, +2 per adjacent Harbor
  Industrial Zone +1 per adjacent mine or quarry (standing only), +2 per adjacent Aqueduct
  Theater Square  +2 per adjacent Entertainment Complex (wonders are not on the map read)
  Harbor          +2 next to the city centre, +1 per adjacent sea resource
  Placement       `BLOCKING_FEATURES` (ice, volcano, oasis, geothermal fissure, reef) and natural
                  wonders hold no district: a conservative stand-in until the rules are read
                  from GameInfo (Features, District_ValidFeatures). They still give adjacency.
"""

from collections.abc import Iterable, Mapping
from dataclasses import replace

from civ6_ai.state.models import Tile
from civ6_ai.state.reader import STANDARD_MAP_WIDTH, hex_distance
from civ6_ai.terrain import WATER_TERRAINS, neighbours

SITE_RADIUS = 3  # A city works and places districts up to three tiles away.
DISTRICT_TYPES = (
    "CAMPUS",
    "HOLY_SITE",
    "COMMERCIAL_HUB",
    "INDUSTRIAL_ZONE",
    "HARBOR",
    "THEATER",
)

# Features that are not natural wonders. Any other feature on a tile counts as one (the game's
# natural wonders are many and vary by expansion, so the short list is the safer one to keep).
_PLAIN_FEATURES = frozenset(
    {
        "FEATURE_FOREST",
        "FEATURE_JUNGLE",
        "FEATURE_MARSH",
        "FEATURE_FLOODPLAINS",
        "FEATURE_FLOODPLAINS_GRASSLAND",
        "FEATURE_FLOODPLAINS_PLAINS",
        "FEATURE_OASIS",
        "FEATURE_ICE",
        "FEATURE_REEF",
        "FEATURE_GEOTHERMAL_FISSURE",
        "FEATURE_VOLCANIC_SOIL",
        "FEATURE_VOLCANO",  # An ordinary volcano is a mountain (no NaturalWonder flag).
    }
)
# Features that hold no district, for any district type (land or Harbor). A conservative stand-in
# until the rules are read from GameInfo (the Features and District_ValidFeatures tables): it
# errs on the side of too few placements. Ice is impassable; an ordinary volcano is a mountain
# whichever terrain name the read gives it; oasis, geothermal fissure and reef cannot be built
# over or cleared. Natural wonders block too (`_is_natural_wonder`). Blocked tiles still count as
# neighbours for adjacency where they give it (fissure and reef give a Campus +2).
BLOCKING_FEATURES = (
    "FEATURE_ICE",
    "FEATURE_VOLCANO",
    "FEATURE_OASIS",
    "FEATURE_GEOTHERMAL_FISSURE",
    "FEATURE_REEF",
)
_WATER_DISTRICT_TERRAINS = ("TERRAIN_COAST", "TERRAIN_LAKE")


def _is_water(tile: Tile) -> bool:
    return tile.terrain in WATER_TERRAINS


def _is_mountain(tile: Tile) -> bool:
    return tile.terrain.endswith("_MOUNTAIN") or tile.feature == "FEATURE_VOLCANO"


def _is_natural_wonder(tile: Tile) -> bool:
    return tile.feature is not None and tile.feature not in _PLAIN_FEATURES


def adjacency(
    kind: str,
    tile: Tile,
    tiles: Mapping[tuple[int, int], Tile],
    centre: tuple[int, int],
    map_width: int | None,
) -> int:
    """The adjacency yield of a `kind` district placed on `tile`. Unread neighbours add nothing."""
    around = [tiles[p] for p in neighbours(tile.x, tile.y, map_width) if p in tiles]
    count = lambda pred: sum(1 for t in around if pred(t))  # noqa: E731
    district = lambda name: count(lambda t: (t.district or "").endswith(name))  # noqa: E731
    if kind == "CAMPUS":
        return (
            count(_is_mountain)
            + count(lambda t: t.feature == "FEATURE_JUNGLE") // 2
            + 2 * count(lambda t: t.feature in ("FEATURE_GEOTHERMAL_FISSURE", "FEATURE_REEF"))
            + 2 * count(_is_natural_wonder)
        )
    if kind == "HOLY_SITE":
        return (
            count(_is_mountain)
            + count(lambda t: t.feature == "FEATURE_FOREST") // 2
            + 2 * count(_is_natural_wonder)
        )
    if kind == "COMMERCIAL_HUB":
        return (2 if tile.river else 0) + 2 * district("HARBOR")
    if kind == "INDUSTRIAL_ZONE":
        return count(lambda t: t.improvement in ("IMPROVEMENT_MINE", "IMPROVEMENT_QUARRY")) + (
            2 * district("AQUEDUCT")
        )
    if kind == "THEATER":
        return 2 * district("ENTERTAINMENT_COMPLEX")
    if kind == "HARBOR":
        near_centre = centre in {(t.x, t.y) for t in around}
        return (2 if near_centre else 0) + count(lambda t: bool(t.resource) and _is_water(t))
    return 0


def _valid(
    kind: str, tile: Tile, tiles: Mapping[tuple[int, int], Tile], map_width: int | None
) -> bool:
    """Could a `kind` district stand on this tile (terrain, coast and what is on it)."""
    # `BLOCKING_FEATURES` and natural wonders hold no district, on land or water. Floodplains,
    # forest, jungle and marsh are cleared or built over, so they stay valid.
    if tile.district or _is_natural_wonder(tile) or tile.feature in BLOCKING_FEATURES:
        return False
    # A visible luxury or strategic resource cannot be cleared for a district (as in
    # `placement.py`); a bonus resource can. Fogged tiles show none, so they pass.
    if tile.resource_class in ("luxury", "strategic"):
        return False
    if kind == "HARBOR":
        if tile.terrain not in _WATER_DISTRICT_TERRAINS:
            return False
        return any(
            p in tiles and not _is_water(tiles[p]) for p in neighbours(tile.x, tile.y, map_width)
        )
    return not _is_water(tile) and not _is_mountain(tile)


def _cleared_centre(tile: Tile) -> Tile:
    """The site as it will be once the city stands: founding clears woods, jungle, marsh and any
    improvement, and the tile becomes the city centre. Terrain, river and coast stay (the centre
    still gives a Harbor its +2); a resource stays under it but gives no adjacency here."""
    return replace(tile, feature=None, improvement=None, district=None)


def best_placements(
    site: tuple[int, int],
    tiles: Iterable[Tile],
    own_cities: Iterable[tuple[int, int]] = (),
    map_width: int | None = STANDARD_MAP_WIDTH,
    own_owner: int | None = None,
) -> dict[str, tuple[int, tuple[int, int]] | None]:
    """Per district type, `(best adjacency, (x, y))` at any valid tile one to three from `site`,
    or None when no tile is valid. Ties go to the lowest (x, y), so the answer is repeatable.

    A tile within `SITE_RADIUS` of another of `own_cities` is that city's, and is skipped. With
    `own_owner` (our player id) known, a visible tile owned by anyone else cannot be built on and
    is skipped too, though it still gives adjacency to its neighbours. Unowned is owner -1.
    """
    by_xy = {(t.x, t.y): t for t in tiles}
    if site in by_xy:
        by_xy[site] = _cleared_centre(by_xy[site])
    others = [c for c in own_cities if c != site]
    best: dict[str, tuple[int, tuple[int, int]] | None] = dict.fromkeys(DISTRICT_TYPES)
    for xy in sorted(by_xy):
        tile = by_xy[xy]
        if not 1 <= hex_distance(*site, *xy, map_width) <= SITE_RADIUS:
            continue
        if any(hex_distance(*xy, *c, map_width) <= SITE_RADIUS for c in others):
            continue
        if own_owner is not None and tile.owner_id not in (None, -1, own_owner):
            continue
        for kind in DISTRICT_TYPES:
            if not _valid(kind, tile, by_xy, map_width):
                continue
            gain = adjacency(kind, tile, by_xy, site, map_width)
            if best[kind] is None or gain > best[kind][0]:
                best[kind] = (gain, xy)
    return best


def potential_total(best: Mapping[str, tuple[int, tuple[int, int]] | None], top_n: int) -> int:
    """The component's raw value: the `top_n` largest per-type adjacencies, summed."""
    gains = sorted((v[0] for v in best.values() if v is not None), reverse=True)
    return sum(gains[:top_n])


def loggable(best: Mapping[str, tuple[int, tuple[int, int]] | None]) -> dict[str, list | None]:
    """Per type `[adjacency, x, y]` for the settle log; None for a type with no valid tile."""
    return {k: None if v is None else [v[0], *v[1]] for k, v in best.items()}
