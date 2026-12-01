"""The camp mission (issue 398): one planned mission per barbarian camp, carried across turns.

Ten PRs fixed one failure each of the camp work and none was gated on a camp being cleared; the
parked mission PR (411) cleared exactly one camp on STD_T1_03 in four live versions and lost more
units each time. This module is the second try on current main. It holds the state those fixes
lacked and the rules that move it. Everything here is a pure function or plain data; the military
policy feeds it facts (walk turns from the movement service, strengths from the game's combat
numbers) and carries out what it decides.

    GATHER -> APPROACH -> ASSAULT -> DONE            (ABORT from any open phase)

- Target: the camp with the best value (near our cities, blocking expansion, a Historic Moment)
  less its cost (the walk of the force, the attacks it needs, the units still to be built).
- Force: drafted from units that already exist, cheapest first: spare, then explorers once the
  survey window is over, then garrison units of a city that is not threatened and keeps a
  defender. Production and gold build nothing for a camp while expansion is open (PR 420).
- Commit and abort: weighted on the strength margin against the walk still ahead, the risk to the
  rallied units and the units lost. Waiting is not a setback; evidence of getting worse is.
- Reopen: an aborted mission reopens when its facts improve, never on a timer.

Every threshold is a weight in `MissionSettings`, not a filter. Ported from PR 411 (`camp_mission`
branch): the phases, the commit/abort/reopen scores, progress and setback evidence, the muster
tile scoring and the mission log line. New here: target value, force drafting by tier, and the
rule that every unit that waits has its moves ended.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

Tile = tuple[int, int]


class Phase(StrEnum):
    GATHER = "gather"
    APPROACH = "approach"
    ASSAULT = "assault"
    DONE = "done"
    ABORT = "abort"


COMMITTED = (Phase.APPROACH, Phase.ASSAULT)
OPEN = (Phase.GATHER, Phase.APPROACH, Phase.ASSAULT)


@dataclass(frozen=True)
class MissionSettings:
    """Weights of the mission's decisions. A score is gain less cost; a decision is taken when it
    reaches its floor, so a big margin can outweigh a long walk and the reverse."""

    # ----- commit and abort (ported from PR 411) -----
    # Commit: margin of the rallied force over the need (0 = just enough, capped at +/-1) times
    # this, less the walk still ahead (turns of the slowest unit to the camp) and the risk to the
    # rallied units (the share of them a hostile that is not a camp guard can reach).
    margin_weight: float = 4.0
    walk_weight: float = 0.4  # Per turn of walking still to do.
    risk_weight: float = 3.0  # Per unit of risk, 0 to 1.
    loss_weight: float = 1.5  # Per unit lost on this camp (abort score only).
    # Per setback: evidence the mission got worse (the need rose, a unit was lost, a unit's way
    # to the camp closed). Waiting is none: PR 411 live, 20-turn cutoffs ended [55,7] at T72
    # (need 9, available 9) and [62,17] at T47 (need 8, available 12), forces that were not worse
    # off, only slow. Progress (the mean walk fell, a unit rallied or joined, a hit landed)
    # clears the count. At 1.0 three setbacks call off a force with no margin.
    setback_weight: float = 1.0
    # Commit when the score is at least this. Below zero, so a force just big enough that is a
    # turn or two from the camp may go in; a thin margin with a long walk or hostiles about may not.
    commit_floor: float = -1.5
    abort_floor: float = -3.0  # Called off when the abort score is below this.
    reopen_gain: float = 1.0  # An aborted mission reopens this far above the abort floor.
    # ----- target value (new) -----
    # A cleared outpost is a Historic Moment, worth 2 to 3 era points (the owner's reading of the
    # human games): the base of every camp's value, on the scale of the weights below.
    moment_value: float = 2.5
    # Per tile a camp is nearer than `goal_radius` to our nearest city (ongoing cost: its raiders
    # reach the city, and the land around it is closed to settling).
    near_weight: float = 0.6
    # A camp this close to a city is an urgent threat. While a force is committed to a camp that is
    # not itself urgent, an urgent camp outbids it by `urgent_value`, even one with a stronger
    # guard (issue 295: a flat switch rule, `camp_urgent_radius` 3, did this). Without a
    # committed force the ranking alone decides, as it did. It must exceed `commit_stick` plus the
    # need cost of a strong guard, or a committed force is never redirected.
    urgent_radius: int = 3
    urgent_value: float = 30.0
    # The camp blocks expansion: a settler is held, or no site is safe (production's `camp_blocks`).
    # The owner (PR 420) builds nothing for a camp while expansion is open, so this is the reason
    # to pay for one; for a mission from existing units it still decides between two camps.
    blocks_value: float = 3.0
    barbarian_weight: float = 0.5  # Per barbarian unit about the camp.
    # Cost: per turn of walking of the force's slowest drafted unit, per attack the camp needs,
    # per unit still to be built (production fills it only when the camp blocks expansion), and a
    # flat cost where no drafted unit can walk to the camp at all.
    target_walk_weight: float = 0.5
    need_weight: float = 0.3  # Per turn the rounds model says the force takes (issue 398).
    # Turns beyond this add no cost: such a camp is out of reach of any force this empire could
    # draft (production adds at most `camp_max_build` units), and a guard seen on one turn and not
    # the next must not swing the target with it.
    need_cap: float = 15.0  # Turns: the model's horizon is 14.
    shortfall_weight: float = 1.0
    unreachable_cost: float = 10.0
    # The camp the force is on stays the target while its score is within this of the best
    # (hysteresis: PR 411 live, a flipping target sent units both ways).
    keep_margin: float = 1.5
    # The camp a committed force is on is worth this more (PR 411 era: the rule "kept: force is on
    # it"). It stays unless another camp beats it by more: an urgent camp does (`urgent_value`),
    # a guard seen at one camp and not the other, from one turn to the next, does not: that swings
    # each camp's cost by at most `need_weight` x `need_cap` + `shortfall_weight` x 4 units
    # (8.5), so 17 outlasts the swing of the pair.
    commit_stick: float = 17.0
    # ----- force drafting (new) -----
    # Cost of drafting a unit, by where it comes from: a spare unit is free (idle military was
    # 30-70% of unit-turns T30-T60 on the 90-turn baselines, half of it marked spare), an explorer
    # costs while the survey window lasts, a garrison unit always.
    spare_cost: float = 0.0
    explorer_cost: float = 1.5
    garrison_cost: float = 4.0
    draft_walk_weight: float = 0.3  # Per turn of walking to the camp.
    # A unit of the mission is kept over a fresh one so the force does not churn.
    stick_bonus: float = 1.0
    # The last defender of a city, and any unit of a threatened city, cost this: far above
    # `draft_ceiling`, so they are never drafted at the defaults, but a tuning can lower it.
    # Live STD_T1_03 (PR 445, T57-T69): every city was marked threatened by the camp's own raiders,
    # a 100 cost left 0 units drafted for 13 turns while an Archer covered a city holding two
    # units. A threatened city that is not short can spare a unit at a modest cost (under
    # `draft_ceiling`); a short city's units cost 100, so a short city is never stripped.
    last_defender_cost: float = 100.0
    short_city_cost: float = 100.0
    threatened_city_cost: float = 3.0
    # A unit settling reserved as an escort last turn: settling takes it back when a settler walks
    # (live STD_T1_04: a Warrior walked off at T32 was the settler's escort by T38, and the third
    # city came two turns later than on main).
    escort_cost: float = 4.0
    keep_defenders: int = 1  # Units a city keeps (inside and beside it) when one is drafted.
    # A unit costing more than this is not drafted: garrison 4.0 plus about 10 turns of walking.
    draft_ceiling: float = 8.0
    # ----- frontier and interior cities (issue 398, the owner's peninsula) -----
    # A city is interior when no known hostile unit or camp can walk to it within this many turns
    # (the movement service's walk) and the ground around it is read. Clearing the eastern camp
    # left Antioch with no threat that could reach it, and its garrison joined the offence.
    interior_walk_turns: float = 4.0
    # Unread ground around a city counts as risk, not as safe: this times the unread share of the
    # tiles within `interior_fog_radius`, against `frontier_threshold` (half unread is frontier).
    fog_risk_weight: float = 2.0
    interior_fog_radius: int = 4
    frontier_threshold: float = 1.0
    # An interior city's garrison costs this to draft (a frontier one `garrison_cost`), and the
    # keep-a-defender rule does not apply to it.
    interior_garrison_cost: float = 1.0
    # ----- muster tile (ported from PR 411; lower scores better) -----
    muster_walk_weight: float = 1.0
    muster_near_weight: float = 0.6
    muster_exposure_weight: float = 2.0
    muster_capacity_weight: float = 1.5  # PR 411 live: a one-tile corridor took one unit.
    muster_keep_margin: float = 0.75
    muster_slack: float = 2.0  # Walking cost past the muster walk a muster tile may lie.


# ----- verdicts (ported) -----


def clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def margin(have: float, need: float) -> float:
    """How far the force is over (positive) or under (negative) what the camp needs, as a share
    of the need. No need (an empty camp) is a full margin."""
    if need <= 0:
        return 1.0
    return have / need - 1.0


@dataclass(frozen=True)
class Verdict:
    go: bool
    score: float
    reason: str


def commit_verdict(
    have: float, need: float, walk_turns: float, risk: float, s: MissionSettings
) -> Verdict:
    """Commit the force to the assault? `have` and `need` are on one scale (attacks in the strike
    window); `walk_turns` is what the slowest unit still walks to the camp; `risk` is 0 to 1."""
    m = margin(have, need)
    score = s.margin_weight * clamp(m) - s.walk_weight * walk_turns - s.risk_weight * risk
    go = score >= s.commit_floor
    why = (
        f"margin {m:+.2f}, walk {walk_turns:g} turns, risk {risk:.2f}: "
        f"score {score:.1f} {'meets' if go else 'is under'} {s.commit_floor:g}"
    )
    return Verdict(go, score, why)


def abort_score(
    have: float,
    need: float,
    walk_turns: float,
    risk: float,
    losses: int,
    s: MissionSettings,
    setbacks: int = 0,
    supplying: bool = False,
) -> float:
    """`setbacks` counts evidence of getting worse. `supplying` is a force still gathering whose
    shortfall production is building: a short margin is then no reason to call it off (floor 0),
    only a setback is."""
    m = clamp(margin(have, need))
    if supplying:
        m = max(m, 0.0)
    return (
        s.margin_weight * m
        - s.walk_weight * walk_turns
        - s.risk_weight * risk
        - s.loss_weight * losses
        - s.setback_weight * setbacks
    )


def abort_verdict(
    have: float,
    need: float,
    walk_turns: float,
    risk: float,
    losses: int,
    s: MissionSettings,
    setbacks: int = 0,
    supplying: bool = False,
) -> Verdict:
    """Call off the force? `go` is True to abort."""
    score = abort_score(have, need, walk_turns, risk, losses, s, setbacks, supplying)
    stop = score < s.abort_floor
    why = (
        f"margin {margin(have, need):+.2f}, walk {walk_turns:g} turns, risk {risk:.2f}, "
        f"{losses} lost, {setbacks} setbacks: score {score:.1f} "
        f"{'is under' if stop else 'holds above'} {s.abort_floor:g}"
    )
    return Verdict(stop, score, why)


def reopen_verdict(
    have: float,
    need: float,
    walk_turns: float,
    risk: float,
    losses: int,
    s: MissionSettings,
    setbacks: int = 0,
) -> Verdict:
    """An aborted mission reopens once its abort score has recovered by `reopen_gain` over the
    floor: more force, a smaller need, fewer losses. A change of the facts, not a timer. The
    setbacks that caused the abort still count (PR 445 review): the same force reopens nothing."""
    score = abort_score(have, need, walk_turns, risk, losses, s, setbacks)
    go = score >= s.abort_floor + s.reopen_gain
    return Verdict(go, score, f"score {score:.1f}, reopens at {s.abort_floor + s.reopen_gain:g}")


def progressed(
    mean_cost: float,
    last_cost: float | None,
    rallied: int,
    last_rallied: int,
    units: int,
    last_units: int,
    hit: bool,
    phase_changed: bool,
    eps: float = 0.5,
) -> bool:
    """Did the force get anywhere since the last check? Its mean walk to the camp fell, more
    units are rallied or have joined, a hit landed on the camp, or the phase just changed."""
    return (
        last_cost is None
        or mean_cost < last_cost - eps
        or rallied > last_rallied
        or units > last_units
        or hit
        or phase_changed
    )


def setback_events(
    last_need: float | None,
    need: float,
    last_losses: int,
    losses: int,
    last_open: bool,
    ways_open: bool,
    eps: float = 0.5,
) -> int:
    """Evidence the mission got worse since the last check: the need rose (a defender joined the
    camp or was seen), a unit was lost on it, or a unit's way to the camp closed."""
    return (
        (1 if last_need is not None and need > last_need + eps else 0)
        + max(0, losses - last_losses)
        + (1 if last_open and not ways_open else 0)
    )


def next_phase(
    phase: Phase,
    *,
    camp_gone: bool,
    abort: bool,
    commit: bool,
    in_contact: bool,
) -> Phase:
    """The phase after this turn's facts. A camp gone ends the mission; an abort verdict calls
    off any open phase; the commit verdict moves GATHER to APPROACH; a unit beside the camp (or
    a fight with its guards) moves APPROACH to ASSAULT. An ASSAULT does not go back to APPROACH
    on a quiet turn: the force that has begun is finished or called off."""
    if camp_gone:
        return Phase.DONE
    if phase in (Phase.DONE, Phase.ABORT):
        return phase
    if abort:
        return Phase.ABORT
    if phase is Phase.GATHER:
        if not commit:
            return Phase.GATHER
        return Phase.ASSAULT if in_contact else Phase.APPROACH
    if phase is Phase.APPROACH and in_contact:
        return Phase.ASSAULT
    return phase


# ----- target choice (new) -----


@dataclass(frozen=True)
class CampOption:
    """A camp as a target, with what it would take. `walk_turns` is the slowest drafted unit's
    walk to the camp by the movement service (None: no drafted unit can walk there)."""

    camp: Tile
    home_distance: int  # Tiles from the camp to our nearest city.
    blocks_expansion: bool
    barbarians_about: int
    walk_turns: float | None
    needed: float  # Attacks the camp's defenders take, with the margin.
    shortfall: int = 0  # Units the force still lacks.
    goal_radius: int = 8  # `MilitarySettings.camp_goal_radius`: a camp beyond it is no goal.


def camp_value(o: CampOption, s: MissionSettings) -> float:
    """What clearing the camp is worth: a Historic Moment, nearness to a city (an urgent one
    most), a closed expansion, and the barbarians it keeps sending."""
    value = s.moment_value
    value += s.near_weight * max(0, o.goal_radius + 1 - o.home_distance)
    if o.blocks_expansion:
        value += s.blocks_value
    return value + s.barbarian_weight * o.barbarians_about


def camp_cost(o: CampOption, s: MissionSettings) -> float:
    """What clearing the camp takes: the walk, the attacks, the units still to be built."""
    walk = s.unreachable_cost if o.walk_turns is None else s.target_walk_weight * o.walk_turns
    return walk + s.need_weight * min(o.needed, s.need_cap) + s.shortfall_weight * o.shortfall


def camp_score(o: CampOption, s: MissionSettings) -> float:
    return camp_value(o, s) - camp_cost(o, s)


def _bonus(
    o: CampOption, s: MissionSettings, current: Tile | None, committed: bool, urgent_now: bool
) -> float:
    """The stick of the camp a committed force is on, or the urgency of another camp that
    threatens a city while the force is committed to one that does not."""
    if o.camp == current and (committed or urgent_now):
        return s.commit_stick  # A camp at a city is kept whether or not the force is committed.
    if not committed:
        return 0.0
    if o.home_distance <= s.urgent_radius and not urgent_now:
        return s.urgent_value
    return 0.0


def choose_target(
    options: Iterable[CampOption],
    s: MissionSettings,
    current: Tile | None = None,
    committed: bool = False,
) -> tuple[CampOption | None, str]:
    """The camp to clear and why: the best score (ties to the nearer camp, then coordinates). The
    camp the force is already on is kept while its score is within `keep_margin` of the best, and
    scores `commit_stick` more while the force is committed to it."""
    opts = list(options)
    on = next((o for o in opts if o.camp == current), None)
    urgent_now = on is not None and on.home_distance <= s.urgent_radius
    scored = sorted(
        ((camp_score(o, s) + _bonus(o, s, current, committed, urgent_now), o) for o in opts),
        key=lambda so: (-so[0], so[1].home_distance, so[1].camp),
    )
    if not scored:
        return None, "no camp in reach"
    best_score, best = scored[0]
    kept = next((so for so in scored if so[1].camp == current), None)
    if kept is not None and kept[1].camp != best.camp and kept[0] >= best_score - s.keep_margin:
        return kept[1], f"kept: score {kept[0]:.1f} within {s.keep_margin:g} of {best_score:.1f}"
    why = "only camp" if len(scored) == 1 else f"best score {best_score:.1f} of {len(scored)} camps"
    return best, why


# ----- force drafting (new) -----

SPARE, EXPLORER, GARRISON = "spare", "explorer", "garrison"


@dataclass(frozen=True)
class Draftee:
    """A unit that could join a camp force, and where it comes from. `city` is the tile of the
    city it garrisons (inside or beside it), `defenders` the units that city holds in all."""

    unit_id: int
    tier: str  # SPARE, EXPLORER or GARRISON.
    walk_turns: float | None  # To the camp; None when it cannot walk there.
    city: Tile | None = None
    defenders: int = 0
    city_threatened: bool = False
    city_short: bool = False
    interior: bool = False  # Its city is interior: no hostile or camp reaches it (issue 398).
    recent_escort: bool = False  # Settling reserved it as an escort last turn.
    on_mission: bool = False  # Already in this camp's force.
    survey_over: bool = True  # An explorer's survey window has closed.


@dataclass(frozen=True)
class Draft:
    units: tuple[int, ...]
    enough: bool  # The drafted units meet the need.
    left: Mapping[int, str]  # Candidates not drafted, with why.


def draft_cost(
    d: Draftee, s: MissionSettings, taken_from_city: Mapping[Tile, int] | None = None
) -> float:
    """What drafting the unit costs: its tier, its walk, a threatened city, the last defender of
    its city; less the bonus for a unit already in the force."""
    if d.tier == GARRISON and d.interior:
        return (
            s.interior_garrison_cost
            + s.draft_walk_weight
            * (s.unreachable_cost * 10 if d.walk_turns is None else d.walk_turns)
            - (s.stick_bonus if d.on_mission else 0.0)
            + (s.escort_cost if d.recent_escort else 0.0)
        )
    if d.tier == GARRISON:
        cost = s.garrison_cost
    elif d.tier == EXPLORER:
        cost = s.explorer_cost if not d.survey_over else s.spare_cost
    else:
        cost = s.spare_cost
    walk = s.unreachable_cost * 10 if d.walk_turns is None else d.walk_turns
    cost += s.draft_walk_weight * walk
    if d.recent_escort:
        cost += s.escort_cost
    if d.city is not None:
        if d.city_short:
            cost += s.short_city_cost
        if d.city_threatened:
            cost += s.threatened_city_cost
        left = d.defenders - (taken_from_city or {}).get(d.city, 0)
        if left <= s.keep_defenders:
            cost += s.last_defender_cost
    if d.on_mission:
        cost -= s.stick_bonus
    return cost


def draft_force(
    candidates: Iterable[Draftee],
    enough: Callable[[list[int]], bool],
    s: MissionSettings,
) -> Draft:
    """Draw the force for a camp from the units that already exist, the cheapest first: spare,
    then explorers past their survey window, then garrison units whose city is not threatened and
    keeps `keep_defenders`. Stops as soon as `enough` says the drafted units meet the need, so
    units a camp does not need stay free. A unit costing over `draft_ceiling` is not drafted.

    One role per unit: the caller passes only units no other role has this turn.
    """
    pool = list(candidates)
    taken: dict[Tile, int] = {}
    drafted: list[int] = []
    left: dict[int, str] = {}
    while pool:
        ranked = sorted(pool, key=lambda d: (draft_cost(d, s, taken), d.unit_id))
        best = ranked[0]
        cost = draft_cost(best, s, taken)
        if cost > s.draft_ceiling:
            break
        pool.remove(best)
        drafted.append(best.unit_id)
        if best.city is not None:
            taken[best.city] = taken.get(best.city, 0) + 1
        if enough(drafted):
            break
    done = enough(drafted) if drafted else False
    for d in pool:
        cost = draft_cost(d, s, taken)
        if d.walk_turns is None:
            left[d.unit_id] = "no walk to the camp"
        elif d.city is not None and d.city_short:
            left[d.unit_id] = "its city is short of defenders"
        elif d.city is not None and d.city_threatened and cost > s.draft_ceiling:
            left[d.unit_id] = "its city is threatened"
        elif d.city is not None and d.defenders - taken.get(d.city, 0) <= s.keep_defenders:
            left[d.unit_id] = "last defender of its city"
        elif cost > s.draft_ceiling:
            left[d.unit_id] = f"costs {cost:.1f}, over {s.draft_ceiling:g}"
        else:
            left[d.unit_id] = "not needed"
    return Draft(tuple(drafted), done, left)


# ----- frontier or interior (new) -----


def frontier_score(walks: Iterable[float | None], unread_share: float, s: MissionSettings) -> float:
    """How exposed a city is: each known hostile unit or camp that walks to it within
    `interior_walk_turns` counts one (a walk of None, no way, counts none), and the unread share of
    the ground around it counts `fog_risk_weight` times: unexplored approaches are a risk."""
    near = sum(1 for w in walks if w is not None and w <= s.interior_walk_turns)
    return near + s.fog_risk_weight * unread_share


def is_interior(score: float, s: MissionSettings) -> bool:
    return score < s.frontier_threshold


# ----- the muster tile (ported) -----


def muster_score(
    walks: Iterable[float], camp_cost: float, exposed: int, s: MissionSettings, no_room: int = 0
) -> float:
    """What a muster tile costs, lower being better: the mean turns the force takes to reach it,
    its walking cost on to the camp, the hostile units that can strike it next turn, and the
    units of the force that have no room to stand rallied there."""
    turns = list(walks)
    mean = sum(turns) / len(turns) if turns else 0.0
    return (
        s.muster_walk_weight * mean
        + s.muster_near_weight * camp_cost
        + s.muster_exposure_weight * exposed
        + s.muster_capacity_weight * no_room
    )


def choose_muster(
    scores: Mapping[Tile, float], previous: Tile | None, keep_margin: float
) -> Tile | None:
    """The lowest scoring tile (ties to the lowest coordinates), but the previous tile while it
    scores within `keep_margin` of it, so the force does not chase a tile that moves each turn."""
    if not scores:
        return None
    best = min(scores, key=lambda p: (scores[p], p))
    if previous in scores and scores[previous] <= scores[best] + keep_margin:
        return previous
    return best


def muster_candidates(
    route: Iterable[Tile],
    camp_cost_to: Mapping[Tile, float],
    walk: float,
    slack: float,
    usable: Callable[[Tile], bool],
) -> list[Tile]:
    """Tiles of the walking route inside the muster walk of the camp: the route to a camp is where
    the force really passes, so a shore across a bay is never a candidate."""
    return [
        p for p in route if p in camp_cost_to and 0 < camp_cost_to[p] <= walk + slack and usable(p)
    ]


# ----- the object -----


@dataclass
class UnitRow:
    """One unit of the mission, as the log line shows it."""

    unit_id: int
    role: str  # SPARE, EXPLORER or GARRISON: where it was drafted from.
    hp: int
    walk_turns: float | None


@dataclass
class CampMission:
    camp: Tile
    phase: Phase = Phase.GATHER
    since: int = 0  # Turn the phase began.
    born: int = 0
    units: list[UnitRow] = field(default_factory=list)
    muster: Tile | None = None
    walk_turns: float = 0.0  # The slowest drafted unit's walk to the camp.
    needed: float = 0.0
    available: float = 0.0
    shortfall: int = 0  # Units asked of production.
    reason: str = ""
    score: float | None = None
    outcome: str = ""  # cleared / by_other / aborted, once closed.
    aborted_at: tuple[float, float] | None = None  # (have, need) when it was called off.
    losses: int = 0
    # Progress evidence: the force's mean walk to the camp at the last check, how many were
    # rallied and in the force, and the setbacks counted since any progress.
    last_cost: float | None = None
    last_rallied: int = 0
    last_units: int = 0
    setbacks: int = 0
    last_need: float | None = None
    last_losses: int = 0
    last_open: bool = True
    released: dict[int, str] = field(default_factory=dict)  # Candidates left out, with why.
    waits: list[int] = field(default_factory=list)  # Units whose moves were ended this turn.
    # A committed force that fell short of the need and is gathering again: still the camp the
    # force is on, so the target keeps its stick (alternating guards must not flip it).
    cities: dict[str, str] = field(default_factory=dict)  # City name to frontier or interior.
    regrouping: bool = False
    aborted_setbacks: int = 0  # The setbacks that ended it, kept against a reopening.

    def move_to(self, phase: Phase, turn: int, reason: str = "") -> bool:
        """Change phase. True if it changed. The reason is kept for the log line."""
        changed = phase != self.phase
        if changed:
            self.phase = phase
            self.since = turn
        if reason:
            self.reason = reason
        return changed

    @property
    def committed(self) -> bool:
        return self.phase in COMMITTED

    def unit_ids(self) -> set[int]:
        return {u.unit_id for u in self.units}

    def as_row(self, turn: int) -> dict:
        return {
            "turn": turn,
            "camp": list(self.camp),
            "phase": self.phase.value,
            "phase_turns": turn - self.since,
            "units": [
                {
                    "id": u.unit_id,
                    "role": u.role,
                    "hp": u.hp,
                    "walk": None if u.walk_turns is None else round(u.walk_turns, 1),
                }
                for u in sorted(self.units, key=lambda u: u.unit_id)
            ],
            "muster": None if self.muster is None else list(self.muster),
            "walk_turns": round(self.walk_turns, 1),
            "needed": round(self.needed, 1),
            "available": round(self.available, 1),
            "shortfall": self.shortfall,
            "score": None if self.score is None else round(self.score, 2),
            "setbacks": self.setbacks,
            "losses": self.losses,
            "waits": sorted(self.waits),
            "cities": dict(sorted(self.cities.items())),
            "left": {str(k): v for k, v in sorted(self.released.items())},
            "outcome": self.outcome,
            "reason": self.reason,
        }

    def log_line(self, turn: int) -> str:
        return "camp_mission " + json.dumps(self.as_row(turn), sort_keys=True)


@dataclass
class MissionBook:
    """Every mission, by camp tile. A closed mission is dropped after its last line."""

    missions: dict[Tile, CampMission] = field(default_factory=dict)

    def open(self, camp: Tile, turn: int) -> CampMission:
        found = self.missions.get(camp)
        if found is None:
            found = CampMission(camp, Phase.GATHER, since=turn, born=turn)
            self.missions[camp] = found
        return found

    def get(self, camp: Tile) -> CampMission | None:
        return self.missions.get(camp)

    def live(self) -> list[CampMission]:
        return [m for m in self.missions.values() if m.phase in OPEN]

    def aborted(self) -> list[CampMission]:
        return [m for m in self.missions.values() if m.phase is Phase.ABORT]

    def committed(self, camp: Tile) -> bool:
        m = self.missions.get(camp)
        return m is not None and m.committed

    def close(self, camp: Tile, turn: int, outcome: str, reason: str = "") -> CampMission | None:
        mission = self.missions.get(camp)
        if mission is None or mission.phase is Phase.DONE:
            return mission
        mission.outcome = outcome
        mission.move_to(Phase.DONE, turn, reason or outcome)
        return mission

    def sweep(self) -> None:
        """Drop DONE missions (the line for the turn they closed is already written)."""
        self.missions = {c: m for c, m in self.missions.items() if m.phase is not Phase.DONE}


def held_units(book: MissionBook) -> Collection[int]:
    """The ids of every unit an open mission holds."""
    return {u for m in book.live() for u in m.unit_ids()}
