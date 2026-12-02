"""The military role allocator (issue 448, slice 1: log only).

One decision per turn that gives each land military unit its best job on one value scale:

- `defend` / `cover` a city: the first unit in or beside a city defends it, later ones cover it.
  Valued by the threat that can really reach the city (the threat map's `net` and how soon a
  hostile can walk there), less the defenders already given to it. A city nothing can reach is
  worth only a small hold floor (the owner's demonstration on STD_T1_03 and issue 446: the camp
  was cleared by units that left cities with no threat in reach).
- `escort` a settler: by the route's threat.
- `mission`: join the force on a known camp. Valued by the camp (a Historic Moment, the threat
  it projects on our cities, expansion it blocks) times the unit's marginal contribution to the
  camp's need, less the walk. The need is computed ONCE from the camp's guards with reference
  units (never from the units drafted, which made it grow whenever defence took one away:
  issue 448 root cause 3). The contribution is the unit's share of the need plus its gain in the
  rounds model of a camp fight (`camp_fight_turns`, ported from PR 445, issue 398).
- `scout`: unexplored ground near our cities and suspected camps.
- `heal`: a unit below `heal_below` of its health.
- `spare`: nothing better (value `spare_value`).

Assignment is greedy by marginal value (lazy: a job's marginals only fall as units join it), with
hysteresis: a unit's previous job counts `stick_bonus` more, so it is kept unless the best other
beats it by that margin. Each unit comes back with its job, its runner-up and both values.

Everything here is pure: the caller feeds facts it already has (walk turns from the movement
service, strengths, threat-map nets) and no game or terrain is read. `replan` re-runs the
assignment for the units that have not acted this turn; the caller decides when the inputs have
changed. Every number is a weight in `AllocatorSettings`, not a filter: no job is forbidden, only
costly.
"""

from __future__ import annotations

import heapq
import math
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

Tile = tuple[int, int]

DEFEND, COVER, ESCORT, MISSION, SCOUT, HEAL, SPARE = (
    "defend", "cover", "escort", "mission", "scout", "heal", "spare",
)  # fmt: skip


@dataclass(frozen=True)
class AllocatorSettings:
    """Weights of the allocator. Values are on one scale: a point is about what one unit-turn of
    a city's real threat is worth (the threat map's `net`, hit points a turn)."""

    # ----- the damage rule (the same two numbers as `policies/military.py`) -----
    base_damage: float = 24.0
    damage_per_strength: float = 0.04
    assumed_defender_bonus: float = 6.0  # Terrain and fortification at a camp we can't see.

    # ----- defence -----
    # What holding a city is worth with nothing able to reach it (its first defender only). Low on
    # purpose: STD_T1_03 (PR 445 head 28e07d1, T56-T64) held 28 of 29 garrison and cover
    # unit-turns at cities with net threat <= 5, most at 0.0, while a known camp stood unattacked
    # (issue 448). A mission worth more than this takes the unit. Below what exploring is worth
    # in the opening: STD_T1_03 live (PR 449, T9-T11) the allocator held the Warrior in the city
    # at 1.0 while the Slinger's scouting was valued under 0, and the owner wanted both exploring.
    hold_floor: float = 0.5
    # Value of one hit point a turn of net threat, capped at `net_cap`. At 1.0 a city with net 5
    # holds its only defender against any mission the defaults value (the slice 1 gate).
    threat_weight: float = 1.0
    net_cap: float = 30.0
    # Each defender already given to a city takes this share off the pressure the next one
    # relieves (net of defenders already assigned).
    relief: float = 0.5
    # A hostile that needs `t` walk turns to reach the city counts 1 / (1 + reach_decay * (t - 1)):
    # at 1 turn in full, at 4 turns about 0.4.
    reach_decay: float = 0.4
    # Walk turns beyond which a hostile no longer counts as reaching the city at all.
    reach_turns: float = 6.0
    # With no threat-map reading for a city (`--no-threat-map`, or a city the map did not assess)
    # each hostile that can reach it counts this much net threat, a head count in place of the
    # map's damage estimate (the handlers' old fallback, `garrison_required`). About one blow of a
    # Warrior on a defender: a city with two hostiles at its gate holds its defender against any
    # mission the defaults value.
    headcount_net: float = 6.0

    # ----- escort -----
    escort_base: float = 3.0  # A settler walking is worth an escort (PR 445 live STD_T1_04).
    escort_threat_weight: float = 1.0  # Per unit of route threat (same scale as net).
    # Route threat the caller reads for a settler: this per hostile that can walk to it within
    # `route_reach_turns` (movement service). Used by the adapter in `role_plan.py`.
    route_hostile_weight: float = 3.0
    route_reach_turns: float = 2.0

    # ----- mission (camp) -----
    # A cleared outpost is a Historic Moment, worth 2 to 3 era points (the owner's reading of the
    # human games, PR 445 `moment_value`).
    moment_value: float = 2.5
    # Per tile a camp is nearer than `goal_radius` to our nearest city: its raiders reach the city
    # and the land around it is closed to settling (PR 445 `near_weight`).
    near_weight: float = 0.6
    goal_radius: int = 8
    blocks_value: float = 3.0  # The camp blocks expansion (PR 445 `blocks_value`).
    barbarian_weight: float = 0.5  # Per barbarian unit about the camp.
    # Units a full force counts as: scales the camp's value to one unit's share of it. A unit that
    # fills `1 / mission_force` of the need earns that share of the camp's value times this.
    mission_scale: float = 2.0
    # No single unit's mission value exceeds this: it is the most one unit-turn of a camp is
    # worth, on the scale of a city's net threat. With `hold_floor` 0.5 and `threat_weight` 1.0 a
    # city with a reachable net above 5 (floor plus net over 5.5) never loses its last defender to
    # a mission, however big the camp's value (the slice 1 gate: STD_T1_03 held cities at net
    # <= 5 and the gate wants none taken above it).
    mission_cap: float = 5.5
    # Share of a unit's contribution that is its strength against the need's strength, against
    # its gain in the rounds model. The share alone is smooth; the rounds model alone is zero for
    # the first units of a force that cannot yet win.
    share_blend: float = 0.8
    walk_weight: float = 0.25  # Per turn of walking, for any job away from the unit's tile.
    default_walk: float = 3.0  # Walk turns assumed where the caller gave none.
    # The rounds model of a camp fight (issue 398, calibrated on the owner's demonstration on
    # STD_T1_03: two guards cleared by 2 to 4 units over several turns, the ranged units never hit,
    # the melee screen healing between fights).
    camp_max_turns: int = 8  # A force clears the camp when the model says it takes this or fewer.
    camp_horizon: int = 14  # Rounds simulated before a camp is called out of reach of the force.
    camp_retreat_hp: float = 0.5  # A unit under this share of its health steps back to heal.
    camp_min_hp: float = 0.8  # A unit under this share rejoins only after healing.
    camp_heal_per_turn: float = 15.0
    camp_guard_sortie: float = 0.5  # The share of a guard's blow that lands: guards often stay.
    camp_melee_attack_ratio: float = 0.5  # A melee unit attacks when the blow back is under this.
    camp_ref_ranged: float = 25.0  # A ranged unit still to be built (an Archer's attack).
    camp_ref_ranged_defence: float = 15.0
    camp_ref_melee: float = 8.0  # A melee screen (a Warrior).
    camp_min_units: int = 2
    camp_max_units: int = 6  # Units the reference force may grow to.
    # A unit under this share of its health adds nothing to a mission (it is below `camp_min_hp`
    # in the rounds model anyway); between, its contribution is scaled by its health share.
    mission_min_hp: float = 0.5

    # ----- scout -----
    # What exploring is worth: the unread share (0 to 1) of the ground within a few walk turns of
    # a city, so it decays as the area becomes known, plus what the area is known to hold. In the
    # opening a half-read area beats the hold floor (the owner, STD_T1_03 T9-T11: both units
    # should be exploring).
    scout_weight: float = 4.0
    site_weight: float = 1.0  # Per settle site near the ground not yet surveyed (capped).
    site_cap: int = 3
    survey_radius: int = 8  # Tiles from a city that sites and suspects count for its need.
    unsurveyed_share: float = 0.3  # A site with this share of its far side unread is unsurveyed.
    suspect_weight: float = 1.5  # Per suspected camp near it: to look at before it raids.
    find_weight: float = 1.0  # Per natural wonder or goody hut known there (era score).
    find_cap: int = 2
    meet_weight: float = 1.0  # A civ or city-state not yet met is likely on the unread ground.
    # No area is worth more than this to exploration, however many reasons stack: STD_T1_03 live
    # (PR 449, T60-T66) sites, suspects, unmet and unread summed to 7 to 11 and all six units
    # scouted, none joined the camp mission.
    scout_cap: float = 3.0
    # Cost of sending a unit out to explore at all (it leaves its post and risks a long walk),
    # taken off every scout value: a second unit on read ground is worth less than the cost.
    scout_trip_cost: float = 0.4
    # The k-th unit on one area is worth this share of the first: a second (the pair, early) a
    # fraction, a third next to nothing. The second's share falls from `scout_second_share` to
    # `scout_second_late` as the game ages (below).
    scout_second_share: float = 0.6
    scout_second_late: float = 0.1
    scout_third_share: float = 0.05
    # Exploring fades once the home area is read: full until `scout_fade_start`, then divided by
    # 1 + (turn - start) / `scout_fade_turns` (half at T60, a third at T90).
    scout_fade_start: int = 30
    scout_fade_turns: int = 30
    # A fragile ranged unit exploring alone is worth this share of a melee unit doing so (it dies
    # to what a Warrior survives and heals worse); beside a melee partner it is not discounted.
    ranged_solo_fit: float = 0.6
    # A ranged and a melee unit exploring or escorting together are worth this more when hostiles
    # may be met (times the area's `exposure`, 0 to 1).
    pair_bonus: float = 1.5
    # A recon unit (a barbarian Scout) counts this share of an attacker: it cannot take or hurt a
    # city (STD_T1_03 live: a lone barbarian Scout in sight put the city's net at 17.9 at T11 and
    # the allocator held both units).
    recon_weight: float = 0.05
    # A defender's value scales by this per unit of its defence strength over `defence_ref`, so
    # the sturdier unit holds a threatened city and the fragile one stays free to explore.
    defender_fit: float = 0.15
    defence_ref: float = 20.0  # A Warrior's combat strength.

    # ----- heal -----
    heal_below: float = 0.7  # A unit under this goes to heal (`MilitaryWeights.heal_below`).
    heal_weight: float = 12.0  # Times the share of health missing: above any one job's value.

    # ----- the rest -----
    spare_value: float = 0.0
    # The unit's previous job counts this much more when jobs are compared, so a unit keeps its
    # job unless a clearly better one appears (PR 411 live: a flipping target sent units both
    # ways). Re-plans inside a turn use the same margin against the plan they start from.
    stick_bonus: float = 0.75


# ----- inputs -----


@dataclass(frozen=True)
class UnitIn:
    unit_id: int
    unit_type: str
    hp: float
    max_hp: float
    x: int
    y: int
    moves: float
    strength: float  # Combat strength (a defender's).
    ranged: float = 0.0  # Ranged strength; above 0 makes it a ranged unit.


@dataclass(frozen=True)
class CityIn:
    city_id: int
    x: int
    y: int
    # The threat map's net damage a turn on the city from hostiles that can reach it, net of its
    # present defenders; 0.0 when nothing is read (a calm city).
    net: float = 0.0
    # Walk turns of the nearest hostile unit or camp to the city by the movement service, or None
    # when none can reach it within the caller's horizon (or the walk is unknown).
    hostile_turns: float | None = None
    # The hostiles that can reach the city: what they can do is weighed by their strength, not a
    # count, and a recon unit barely counts. Empty: unknown, the net is taken as it stands.
    hostiles: tuple[HostileIn, ...] = ()


@dataclass(frozen=True)
class HostileIn:
    strength: float  # The larger of its combat and ranged strength.
    recon: bool = False  # A Scout or other unit that cannot take a city.


@dataclass(frozen=True)
class GuardIn:
    strength: float
    hp: float = 100.0


@dataclass(frozen=True)
class CampIn:
    x: int
    y: int
    guards: tuple[GuardIn, ...] = ()
    city_distance: int | None = None  # Tiles from our nearest city.
    blocks_expansion: bool = False
    barbarians: int = 0  # Barbarian units about the camp (sight).


@dataclass(frozen=True)
class SettlerIn:
    settler_id: int
    x: int
    y: int
    route_threat: float = 0.0


@dataclass(frozen=True)
class ReconIn:
    key: str  # A name for the log: "city:65536" or "suspect:55,7".
    x: int
    y: int
    unread: float  # Share of the ground near it still unread, 0 to 1.
    sites: int = 0  # Settle sites near it not yet surveyed.
    suspects: int = 0  # Suspected camps near it.
    finds: int = 0  # Natural wonders and goody huts known near it.
    unmet: int = 0  # Civs or city-states not yet met that may be near.
    exposure: float = 0.0  # 0 to 1: how likely hostiles are met there (for the pair bonus).


def city_key(c: CityIn) -> str:
    return f"city:{c.city_id}"


def camp_key(c: CampIn) -> str:
    return f"camp:{c.x},{c.y}"


def settler_key(s: SettlerIn) -> str:
    return f"settler:{s.settler_id}"


def recon_key(r: ReconIn) -> str:
    return f"recon:{r.key}"


@dataclass(frozen=True)
class AllocState:
    turn: int
    units: tuple[UnitIn, ...]
    cities: tuple[CityIn, ...] = ()
    camps: tuple[CampIn, ...] = ()
    settlers: tuple[SettlerIn, ...] = ()
    recon: tuple[ReconIn, ...] = ()
    # Walk turns of each unit to each job target, from the movement service: (unit_id, job key) ->
    # turns, 0 where it stands there, None where it cannot walk there. Absent: `default_walk`.
    walk: Mapping[tuple[int, str], float | None] = field(default_factory=dict)
    # The previous turn's (or plan's) job of each unit: its job key, or a kind for a unit job.
    previous: Mapping[int, str] = field(default_factory=dict)


# ----- the camp fight (ported from PR 445, `policies/military.py`) -----


@dataclass(frozen=True)
class Fighter:
    strength: float  # What it attacks with (ranged strength for a ranged unit).
    defence: float  # Its combat strength: what a guard's blow is weighed against.
    ranged: bool
    hp: float
    max_hp: float = 100.0


def fighter(u: UnitIn) -> Fighter:
    ranged = u.ranged > 0
    return Fighter(float(u.ranged if ranged else u.strength), float(u.strength), ranged,
                   float(u.hp), float(u.max_hp))  # fmt: skip


def reference_fighter(kind: str, s: AllocatorSettings) -> Fighter:
    """A unit of the reference force: a ranged unit (an Archer) or a melee screen (a Warrior)."""
    if kind == "ranged":
        return Fighter(s.camp_ref_ranged, s.camp_ref_ranged_defence, True, 100.0)
    return Fighter(s.camp_ref_melee, s.camp_ref_melee, False, 100.0)


def expected_damage(attack: float, defence: float, s: AllocatorSettings) -> float:
    return s.base_damage * math.exp(s.damage_per_strength * (attack - defence))


def camp_fight_turns(
    force: Iterable[Fighter], guards: Iterable[GuardIn], s: AllocatorSettings
) -> int | None:
    """Turns the force takes to kill every guard of a camp, fought in rounds over several turns
    (issue 398). Each turn: ranged units shoot the strongest guard and take nothing back; a melee
    unit attacks when the blow it takes back is under `camp_melee_attack_ratio` of its health,
    and otherwise stands as the screen; each live guard then strikes (`camp_guard_sortie` of the
    expected blow), at the melee screen while one is up, else a ranged unit; a unit under
    `camp_retreat_hp` steps back and heals `camp_heal_per_turn` a turn, and rejoins at
    `camp_min_hp`; a unit at 0 is dead. None when the guards live past `camp_horizon` or no unit
    is left."""
    state = [
        [g.strength + s.assumed_defender_bonus, float(g.hp), float(g.strength)] for g in guards
    ]
    if not state:
        return 0
    units = [[f, f.hp, False] for f in force]  # fighter, hp, stepped back
    for turn in range(1, s.camp_horizon + 1):
        for u in units:
            f, hp, away = u
            live = [g for g in state if g[1] > 0]
            if hp <= 0 or away or not live:
                continue
            g = max(live, key=lambda x: x[0])
            dealt = expected_damage(f.strength, g[0], s)
            if f.ranged:
                g[1] -= dealt
                continue
            back = expected_damage(g[2], f.defence, s)
            if back < s.camp_melee_attack_ratio * hp:
                g[1] -= dealt
                if g[1] > 0:
                    u[1] -= back
        live = [g for g in state if g[1] > 0]
        if not live:
            return turn
        standing = [u for u in units if u[1] > 0 and not u[2]]
        for g in live:
            # Each guard picks among the fighters still standing after the blows before it: the
            # melee screen while one is up, else a ranged unit (Codex, PR 449: a dead screen unit
            # drew every later blow).
            standing = [u for u in standing if u[1] > 0]
            screen = [u for u in standing if not u[0].ranged] or standing
            if not screen:
                break
            tgt = min(screen, key=lambda u: u[1])
            tgt[1] -= s.camp_guard_sortie * expected_damage(g[2], tgt[0].defence, s)
        for u in units:
            f, hp, away = u
            if hp <= 0:
                continue
            if away:
                u[1] = min(f.max_hp, hp + s.camp_heal_per_turn)
                u[2] = u[1] < s.camp_min_hp * f.max_hp
            elif hp < s.camp_retreat_hp * f.max_hp:
                u[2] = True
        if not any(u[1] > 0 for u in units):
            return None
    return None


@dataclass(frozen=True)
class CampNeed:
    """What a camp asks of units, from its guards alone (issue 448: once per camp)."""

    turns: int  # Turns the reference force takes (`camp_horizon` + 1 when it never does).
    melee: int
    ranged: int
    strength: float  # Total attack strength of the reference force.

    @property
    def units(self) -> int:
        return self.melee + self.ranged


def camp_need(guards: Iterable[GuardIn], s: AllocatorSettings) -> CampNeed:
    """Reference units (ranged first, then a melee screen, then a second ranged, then alternately,
    as PR 445's `camp_need`) added to an empty force until the camp falls within `camp_max_turns`
    with at least `camp_min_units`, up to `camp_max_units`. No guard: the minimum force."""
    guards = list(guards)
    fleet: list[Fighter] = []
    turns: int | None = 0
    while len(fleet) < s.camp_max_units:
        nr, nm = sum(f.ranged for f in fleet), sum(not f.ranged for f in fleet)
        kind = "ranged" if nr < 1 else "melee" if nm < 1 else "ranged" if nr < 2 else (
            "melee" if nm <= nr else "ranged"
        )  # fmt: skip
        fleet.append(reference_fighter(kind, s))
        turns = camp_fight_turns(fleet, guards, s)
        if turns is not None and turns <= s.camp_max_turns and len(fleet) >= s.camp_min_units:
            break
    shown = s.camp_horizon + 1 if turns is None else turns
    nr, nm = sum(f.ranged for f in fleet), sum(not f.ranged for f in fleet)
    return CampNeed(shown, nm, nr, sum(f.strength for f in fleet))


# ----- values -----


def hp_share(u: UnitIn) -> float:
    return max(0.0, min(1.0, u.hp / u.max_hp)) if u.max_hp > 0 else 0.0


def significance(city: CityIn, s: AllocatorSettings) -> float:
    """The share of the city's net that comes from units that can take or hurt it: each hostile
    counts by its strength, a recon unit by `recon_weight` of it. 1.0 with no list."""
    weights = [(max(h.strength, 1.0), s.recon_weight if h.recon else 1.0) for h in city.hostiles]
    total = sum(w for w, _ in weights)
    return sum(w * k for w, k in weights) / total if total > 0 else 1.0


def defence_value(city: CityIn, given: int, s: AllocatorSettings) -> float:
    """Value of one more defender at the city when `given` are already assigned to it. The hold
    floor is for the first only; the threat pressure (net, discounted by how soon a hostile can
    walk there) falls by `relief` for each defender given."""
    net = max(0.0, min(city.net, s.net_cap)) * significance(city, s)
    reach = 1.0
    if city.hostile_turns is not None:
        if city.hostile_turns > s.reach_turns:
            reach = 0.0
        else:
            reach = 1.0 / (1.0 + s.reach_decay * max(0.0, city.hostile_turns - 1.0))
    pressure = s.threat_weight * net * reach * (s.relief**given)
    return (s.hold_floor if given == 0 else 0.0) + pressure


@dataclass(frozen=True)
class CityCover:
    """What the plan gave one city, for production (issue 453): the defenders assigned to it
    (defend and cover jobs), the threat pressure one more would still relieve after them
    (`defence_value` without the hold floor), and the reading it came from."""

    assigned: int
    residual: float
    net: float = 0.0
    hostile_turns: float | None = None


def city_cover(state: AllocState, plan: Plan, s: AllocatorSettings) -> dict[int, CityCover]:
    """Per city id, the plan's defence for the city. Pure: reads the state and the plan only."""
    arrive = {c.city_id: c.hostile_turns for c in state.cities}
    by_key = {city_key(c): c.city_id for c in state.cities}
    given: dict[str, int] = {}
    for a in plan.assignments:
        # A defender counts when it is there before the hostiles are (walk turns, from the
        # movement service); one that cannot arrive in time covers nothing yet.
        city_id = by_key.get(a.key)
        walk = state.walk.get((a.unit_id, a.key), 0)
        late = (
            city_id is not None
            and arrive[city_id] is not None
            and (walk is None or walk > arrive[city_id])
        )
        if not late:
            given[a.key] = given.get(a.key, 0) + 1
    out = {}
    for c in state.cities:
        n = given.get(city_key(c), 0)
        # The hold floor belongs to the first defender only; what is left is threat pressure.
        residual = defence_value(c, max(n, 1), s)
        out[c.city_id] = CityCover(n, round(residual, 3), round(c.net, 3), c.hostile_turns)
    return out


def escort_value(settler: SettlerIn, given: int, s: AllocatorSettings) -> float:
    if given:
        return 0.0
    return s.escort_base + s.escort_threat_weight * max(0.0, settler.route_threat)


def camp_value(camp: CampIn, s: AllocatorSettings) -> float:
    near = 0.0
    if camp.city_distance is not None:
        near = s.near_weight * max(0, s.goal_radius - camp.city_distance)
    return (
        s.moment_value
        + near
        + (s.blocks_value if camp.blocks_expansion else 0.0)
        + s.barbarian_weight * max(camp.barbarians, len(camp.guards))
    )


def unread_share(store: Any, x: int, y: int, radius: int) -> float:
    """Share (0 to 1) of the tiles within `radius` of (x, y) the terrain store has never read; 0
    with no store. The allocator's unread input, shared with settling's scout targets."""
    if store is None:
        return 0.0
    total = 3 * radius * (radius + 1) + 1
    return min(1.0, store.unknown_near(x, y, radius) / total)


def unsurveyed_sites(
    fog: Mapping[tuple[int, int], Any], s: AllocatorSettings
) -> list[tuple[int, int]]:
    """Settle sites whose far side is unread by at least `unsurveyed_share` (the allocator's
    sites input), from the settling survey's fog counts (`total`, `unrevealed`)."""
    return [
        xy for xy, f in fog.items() if f.total > 0 and f.unrevealed / f.total >= s.unsurveyed_share
    ]


def scout_fade(turn: int, s: AllocatorSettings) -> float:
    """1.0 through `scout_fade_start`, then falling: the land around our cities gets read."""
    return 1.0 / (1.0 + max(0, turn - s.scout_fade_start) / max(1, s.scout_fade_turns))


def scout_value(
    need: ReconIn, others: list[UnitIn], unit: UnitIn, s: AllocatorSettings, turn: int = 0
) -> float:
    """Value of the unit exploring the area when `others` already do. The area's worth (unread
    ground, unsurveyed sites, suspected camps, finds, unmet players) is capped at `scout_cap` and
    fades with the game turn once the home area is read. A ranged unit alone is discounted; with
    a melee partner it is not, and a pair earns a bonus where hostiles may be met. The second unit
    is worth part of the first (`scout_second_share`, falling to `scout_second_late`), the third
    and later next to nothing."""
    fade = scout_fade(turn, s)
    base = min(
        s.scout_cap,
        s.scout_weight * max(0.0, min(1.0, need.unread))
        + s.site_weight * min(need.sites, s.site_cap)
        + s.suspect_weight * need.suspects
        + s.find_weight * min(need.finds, s.find_cap)
        + (s.meet_weight if need.unmet else 0.0),
    )
    base *= fade
    ranged = unit.ranged > 0
    if not others:
        return base * (s.ranged_solo_fit if ranged else 1.0)
    if len(others) >= 2:
        return base * s.scout_third_share
    second = s.scout_second_late + (s.scout_second_share - s.scout_second_late) * fade
    paired = any((o.ranged > 0) != ranged for o in others)
    return base * second + (s.pair_bonus * need.exposure * fade if paired else 0.0)


def heal_value(u: UnitIn, s: AllocatorSettings) -> float | None:
    """Value of healing, or None when the unit is not hurt enough to be offered it."""
    if u.hp >= s.heal_below * u.max_hp:
        return None
    return s.heal_weight * (1.0 - hp_share(u))


def _round_score(turns: int | None, s: AllocatorSettings) -> float:
    """0 when the camp is out of reach of the force, 1 at `camp_max_turns` or fewer."""
    t = s.camp_horizon + 1 if turns is None else turns
    span = s.camp_horizon + 1 - s.camp_max_turns
    return max(0.0, min(1.0, (s.camp_horizon + 1 - t) / span)) if span > 0 else float(t <= 0)


@dataclass
class _Rounds:
    """Memo of `camp_fight_turns` for one camp (the same force is asked about many times)."""

    guards: tuple[GuardIn, ...]
    s: AllocatorSettings
    seen: dict[tuple[Fighter, ...], int | None] = field(default_factory=dict)

    def score(self, force: Iterable[Fighter]) -> float:
        key = tuple(sorted(force, key=lambda f: (f.strength, f.defence, f.ranged, f.hp)))
        if key not in self.seen:
            self.seen[key] = camp_fight_turns(key, self.guards, self.s)
        return _round_score(self.seen[key], self.s)


def mission_value(
    camp: CampIn,
    need: CampNeed,
    rounds: _Rounds,
    assigned: Iterable[UnitIn],
    unit: UnitIn,
    walk: float,
    s: AllocatorSettings,
) -> float:
    """Value of the unit joining the camp's force: the camp's value times the unit's marginal
    contribution (its share of the need's strength and its gain in the rounds model), less the
    walk. A unit hurt below `mission_min_hp` adds nothing."""
    assigned = list(assigned)
    if hp_share(unit) < s.mission_min_hp:
        return -s.walk_weight * walk
    f = fighter(unit)
    have = sum(fighter(a).strength * hp_share(a) for a in assigned)
    total = need.strength if need.strength > 0 else max(1.0, f.strength)
    share = min(f.strength * hp_share(unit), max(0.0, need.strength - have)) / total
    gain = rounds.score([fighter(a) for a in assigned] + [f]) - rounds.score(
        [fighter(a) for a in assigned]
    )
    contribution = s.share_blend * share + (1.0 - s.share_blend) * max(0.0, gain)
    worth = min(s.mission_cap, camp_value(camp, s) * contribution * s.mission_scale)
    return worth - s.walk_weight * walk


# ----- the plan -----


@dataclass(frozen=True)
class Assignment:
    unit_id: int
    job: str  # A kind: defend, cover, escort, mission, scout, heal, spare.
    key: str  # The job's target: "city:65536", "camp:55,7", "settler:9", "recon:...", "heal:u".
    value: float  # Value on the final assignment (the unit's marginal with the others given).
    runner_up: str  # The best other job's key, "" when none.
    runner_up_value: float
    kept: bool  # The unit's previous job was kept (hysteresis), or it was fixed by a re-plan.


@dataclass(frozen=True)
class Plan:
    turn: int
    assignments: tuple[Assignment, ...]
    elapsed_ms: float = 0.0
    replans: int = 0
    changed: tuple[str, ...] = ()  # What the caller said changed, for the re-plan's log line.
    extra_reads: int = 0  # Game reads the allocator caused: always 0, it reads nothing.
    needs: Mapping[str, CampNeed] = field(default_factory=dict)

    def by_unit(self) -> dict[int, Assignment]:
        return {a.unit_id: a for a in self.assignments}

    def keys(self) -> dict[int, str]:
        """Each unit's job key: what the next turn's `previous` is."""
        return {a.unit_id: a.key for a in self.assignments}

    def on(self, key: str) -> list[int]:
        return [a.unit_id for a in self.assignments if a.key == key]


def _walk(state: AllocState, u: UnitIn, key: str, tile: Tile, s: AllocatorSettings) -> float | None:
    """Walk turns of the unit to the job, or None where it cannot."""
    if (u.unit_id, key) in state.walk:
        return state.walk[(u.unit_id, key)]
    if (u.x, u.y) == tile:
        return 0.0
    return s.default_walk


def allocate(
    state: AllocState,
    settings: AllocatorSettings | None = None,
    *,
    fixed: Mapping[int, str] | None = None,
    replans: int = 0,
    changed: tuple[str, ...] = (),
) -> Plan:
    """Assign every unit of `state` a job. `fixed` units (ones that already acted this turn) keep
    the job key given and count toward its slots; the rest are assigned greedily by marginal
    value with `previous` hysteresis."""
    started = time.perf_counter()
    s = settings or AllocatorSettings()
    units = {u.unit_id: u for u in state.units}
    cities = {city_key(c): c for c in state.cities}
    camps = {camp_key(c): c for c in state.camps}
    settlers = {settler_key(x): x for x in state.settlers}
    recon = {recon_key(r): r for r in state.recon}
    targets: dict[str, Tile] = {
        **{k: (c.x, c.y) for k, c in cities.items()},
        **{k: (c.x, c.y) for k, c in camps.items()},
        **{k: (x.x, x.y) for k, x in settlers.items()},
        **{k: (r.x, r.y) for k, r in recon.items()},
    }
    needs = {k: camp_need(c.guards, s) for k, c in camps.items()}  # Once per camp.
    rounds = {k: _Rounds(c.guards, s) for k, c in camps.items()}
    members: dict[str, list[UnitIn]] = {k: [] for k in targets}
    chosen: dict[int, str] = {}

    def kind_of(key: str, given: int) -> str:
        if key in cities:
            return DEFEND if given == 0 else COVER
        return {"camp": MISSION, "settler": ESCORT, "recon": SCOUT, "heal": HEAL}.get(
            key.partition(":")[0], SPARE
        )

    def value(u: UnitIn, key: str, others: list[UnitIn]) -> float | None:
        """Marginal value of the unit on the job with `others` already on it, or None."""
        if key == "spare":
            return s.spare_value
        if key == "heal":
            return heal_value(u, s)
        if key not in targets:
            return None  # The target is gone (a camp cleared, a city lost, a settler founded).
        walk = _walk(state, u, key, targets[key], s)
        if walk is None:
            return None
        cost = s.walk_weight * walk
        if key in cities:
            fit = 1.0 + s.defender_fit * (min(u.strength, 2 * s.defence_ref) / s.defence_ref - 1.0)
            return defence_value(cities[key], len(others), s) * fit - cost
        if key in settlers:
            return escort_value(settlers[key], len(others), s) - cost
        if key in recon:
            return scout_value(recon[key], others, u, s, state.turn) - s.scout_trip_cost - cost
        return mission_value(camps[key], needs[key], rounds[key], others, u, walk, s)

    job_keys = [*cities, *camps, *settlers, *recon]

    def pairs(u: UnitIn) -> list[str]:
        return [*job_keys, "heal", "spare"]

    fixed = dict(fixed or {})
    for uid, key in fixed.items():
        if uid in units:
            if key not in targets and key not in ("heal", "spare"):
                key = "spare"  # Its target is gone: the unit acted, its job is void.
            chosen[uid] = key
            if key in members:
                members[key].append(units[uid])

    # Lazy greedy: a job's marginals only fall as it fills, so a stale heap entry is re-valued.
    version: dict[str, int] = {k: 0 for k in targets}
    heap: list[tuple[float, int, str, int]] = []

    def push(u: UnitIn, key: str) -> None:
        v = value(u, key, members.get(key, []))
        if v is None:
            return
        eff = v + (s.stick_bonus if state.previous.get(u.unit_id) == key else 0.0)
        heapq.heappush(heap, (-eff, u.unit_id, key, version.get(key, 0)))

    for u in sorted(state.units, key=lambda x: x.unit_id):
        if u.unit_id not in chosen:
            for key in pairs(u):
                push(u, key)
    while heap and len(chosen) < len(units):
        _, uid, key, ver = heapq.heappop(heap)
        if uid in chosen:
            continue
        if ver != version.get(key, 0):
            push(units[uid], key)
            continue
        chosen[uid] = key
        if key in members:
            members[key].append(units[uid])
            version[key] += 1
            # A job's marginals can rise as it fills (the rounds model rewards complementary
            # units), so a stale entry is no upper bound: value every waiting unit afresh.
            for other in state.units:
                if other.unit_id not in chosen:
                    push(other, key)

    out = []
    for u in sorted(state.units, key=lambda x: x.unit_id):
        key = chosen.get(u.unit_id, "spare")
        job_members = members.get(key, [])
        others = [m for m in job_members if m.unit_id != u.unit_id]
        v = value(u, key, others)
        alt: list[tuple[float, str]] = []
        for k in pairs(u):
            if k == key:
                continue
            av = value(u, k, members.get(k, []))
            if av is not None:
                alt.append((av, k))
        best = max(alt, key=lambda a: (a[0], a[1])) if alt else (0.0, "")
        given = (
            [m.unit_id for m in job_members].index(u.unit_id)
            if key in cities and u in job_members
            else 0
        )
        out.append(
            Assignment(
                u.unit_id,
                kind_of(key, given),
                key,
                round(v if v is not None else 0.0, 3),
                best[1],
                round(best[0], 3) if best[1] else 0.0,
                u.unit_id in fixed or state.previous.get(u.unit_id) == key,
            )
        )
    elapsed = (time.perf_counter() - started) * 1000.0
    return Plan(state.turn, tuple(out), elapsed, replans, changed, 0, needs)


def replan(
    state: AllocState,
    plan: Plan,
    acted: Collection[int],
    changed: Iterable[str] = (),
    settings: AllocatorSettings | None = None,
) -> Plan:
    """Re-run the assignment inside the turn for the units that have not acted: acted units keep
    the job `plan` gave them and count toward it, and the rest start from `plan`'s jobs as their
    previous (hysteresis) so a re-run does not make them flip. The caller decides when the inputs
    changed and passes the new `state`; this reads nothing."""
    started = time.perf_counter()
    keys = plan.keys()
    fixed = {uid: keys[uid] for uid in acted if uid in keys}
    new = allocate(
        replace(state, previous=keys),
        settings,
        fixed=fixed,
        replans=plan.replans + 1,
        changed=tuple(changed),
    )
    total = plan.elapsed_ms + (time.perf_counter() - started) * 1000.0
    return replace(new, elapsed_ms=total)
