"""One rule for a unit that must not stay where it is hit (issue 476).

Units died standing still under attack: a hurt Warrior "resting until healed" lost hp every turn,
a Scout held in the settling reserve was killed in place, a Slinger given no order was shot and
then "healed where it stands". The heal, reserve and idle paths each had their own reason to
leave a unit alone. This module is the shared answer, as pure functions:

* the unit is endangered when it lost hp since last turn or a visible hostile can attack its tile
  next turn (the reach comes from the movement service, `Movement.threat_reach`; this module
  never measures a distance);
* each tile the unit can reach this turn, and the tile it stands on, get a cost: hostiles that can
  attack it, minus a bonus for a city and for friendly units beside it, plus a cost per extra
  walking turn;
* the unit leaves only when the best tile beats staying by `margin`. All of it is weighted cost,
  not a never or always rule: a city under siege can still cost more than open ground.

The caller (`policies/military.py`) gathers the candidates from what it can see and logs the
choice in `military_roles` (`why`).
"""

from dataclasses import dataclass

Tile = tuple[int, int]


@dataclass(frozen=True)
class EscapeSettings:
    """Weights of the escape rule. A tile's cost is what we expect to lose by ending there."""

    # Each hostile that can attack the tile next turn. Large next to the others: a unit in a
    # hostile's reach is the loss this rule exists to stop (3 units lost in one 60-turn run).
    exposure_cost: float = 10.0
    # Added to the cost of staying only, when the unit lost hp since last turn. A hostile may be
    # out of sight (a ranged shot from fog), so damage alone is a reason to doubt this tile.
    damage_cost: float = 6.0
    # A city tile: walls, a garrison and the fastest healing. Taken off the tile's cost.
    city_bonus: float = 5.0
    # A tile in or beside one of our cities that faces a threat: a unit there is counted as that
    # city's cover by the defence model (`_beside`, the threat map's residual). STD_T1_01 T19:
    # units escaping from beside the capital cut its counted cover, the city read pressed, the
    # settler waited 7 turns and production went to military (10 vs 5 units). Less than
    # `exposure_cost`, so a unit still leaves when two hostiles reach it and a clean tile is near.
    cover_value: float = 8.0
    # Turns a tile the game refused for border reasons (city-state territory, foreign borders)
    # is kept out of the candidates: borders change slowly, a one-turn memory would retry them.
    barred_turns: int = 20
    # Each friendly combat unit on a tile beside the candidate, up to `cover_cap`: a hostile has
    # to get past it. Smaller than a city; a friend can be hurt too.
    cover_bonus: float = 2.0
    cover_cap: int = 2
    # Each turn of walking past the first: the unit is exposed on the road. Kept so that a far
    # safe tile does not beat a near one by a hair; candidates are limited to `max_turns` anyway.
    turn_cost: float = 3.0
    max_turns: int = 1  # Tiles reachable within this many turns are candidates.
    # Leaving must beat staying by this much. A unit that moves does not heal this turn, and a
    # flip between two similar tiles each turn would lose more than it saves.
    margin: float = 3.0


@dataclass(frozen=True)
class EscapeTile:
    """What the caller knows of one tile: where, turns to walk there (0 = where it stands),
    hostiles that can attack it next turn, whether it is one of our cities, and friendly combat
    units on the tiles beside it."""

    tile: Tile
    turns: int
    exposure: int
    in_city: bool = False
    friends: int = 0
    covers: bool = False  # In or beside one of our cities that faces a threat.


@dataclass(frozen=True)
class EscapeChoice:
    """The decision. `tile` is where to go, None to stay. `why` is a short line for the log."""

    tile: Tile | None
    stay_cost: float
    best_cost: float
    why: str

    @property
    def leaves(self) -> bool:
        return self.tile is not None


def endangered(here: EscapeTile, took_damage: bool) -> bool:
    """The trigger: hit since last turn, or a visible hostile can attack the tile next turn."""
    return took_damage or here.exposure > 0


def tile_cost(s: EscapeSettings, c: EscapeTile, damaged: bool = False) -> float:
    """What ending the turn on this tile is expected to cost; `damaged` only for the tile the
    unit stands on."""
    cost = s.exposure_cost * c.exposure
    cost -= s.city_bonus if c.in_city else 0.0
    cost -= s.cover_value if c.covers else 0.0
    cost -= s.cover_bonus * min(c.friends, s.cover_cap)
    cost += s.turn_cost * max(0, c.turns - 1)
    if damaged:
        cost += s.damage_cost
    return cost


def choose_escape(
    s: EscapeSettings, here: EscapeTile, took_damage: bool, candidates: list[EscapeTile]
) -> EscapeChoice:
    """Stay or go. Ties break on fewer hostiles in reach, then fewer turns, then the tile."""
    stay = tile_cost(s, here, took_damage)
    note = f"{'hit, ' if took_damage else ''}{here.exposure} foe reach"
    if not endangered(here, took_damage):
        return EscapeChoice(None, stay, stay, "safe here")
    if not candidates:
        return EscapeChoice(None, stay, stay, f"{note}; no tile to go to")
    best = min(candidates, key=lambda c: (tile_cost(s, c), c.exposure, c.turns, c.tile))
    cost = tile_cost(s, best)
    if cost + s.margin < stay:
        return EscapeChoice(
            best.tile, stay, cost, f"escape: {note}; to {best.tile} {cost:.0f}<{stay:.0f}"
        )
    return EscapeChoice(None, stay, cost, f"{note}; stays {stay:.0f}, best {cost:.0f}")
