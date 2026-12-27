"""Value a production option in yield-turns (issue 400, slice 2).

Production scores each build with its own hand-tuned constant (a Monument 12, a settler 14 or 19, a
Scout 15, a camp unit 17 plus strength), so two kinds of build cannot be compared except by tuning
one against the other. This module values every option in the unit `valuation.py` already uses for
gold and faith: a yield-turn, one weighted yield for one turn. It is pure (no game calls) and is
not used by the live picks yet: `scripts/replay_builds.py` re-ranks logged decisions with it.

    value = (yields added per turn x discounted turns of benefit) - production the build costs

- The yields are weighted by `ProductionWeights` (science counts more than faith, as the bot's
  priorities say), the same weights `valuation.py` and `yield_report.py` use.
- The benefit starts when the build finishes (`option.turns` away) and runs for at most
  `horizon_cap` turns, fewer as the game's last turn nears, each turn discounted by `discount`
  (both are `valuation.py`'s own constants, so the two cannot drift).
- The cost is the production the build takes, one weighted production point each (production is a
  yield too). It is the opportunity cost: those hammers could have gone to anything else.
- The figure that ranks options (`BuildValue.value`) is the net per build turn. A city has a fixed
  production per turn, so it is the rate of return on its time that decides, not the total: a
  Monument worth 20 net in 4 turns beats a Library worth 30 in 10. `per_build_turn=False` ranks by
  the net total instead.

Where no value can be computed from what production has, `value_option` returns a `BuildValue`
whose `value` is None and whose `reason` says why. It never makes up a number. Left unvalued:
wonders (no yield table and the race estimator's inputs are not logged), walls (the wall hit points
do not exist before the walls are built), military units in a city with no threat-map reading
(the risk of an attack is not measured), camp units (their worth is the camp mission's, PR 411),
exploration beyond unblocking settlers, projects and every building with no yield table.

Settings carry the assumptions. Each has a comment naming the measurement or the rule behind it;
those that are neither are marked "assumption" and are the first to tune.
"""

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from typing import Any

from civ6_ai.policies.expansion import settler_cap
from civ6_ai.policies.game_data import WONDERS
from civ6_ai.policies.growth import CityGrowth, GrowthWeights, Stance, food_multiplier
from civ6_ai.policies.production import (
    _BUILDING_YIELDS,
    _CAMP_CITY_REACH,
    _DEFENSIVE_BUILDINGS,
    _DISTRICT_YIELDS,
    _EARLY_TURNS,
    _MAX_EARLY_SCOUTS,
    _SETTLER_MIN_POP,
    COMBAT_UNITS,
    ProductionWeights,
    _base_district,
    _short,
    _yield_value,
    canonical,
    defence_strength,
    hostiles_near,
    is_pressed,
    pressed_settler_factor,
    settler_survival,
    under_threat,
)
from civ6_ai.policies.valuation import _EXTRA_BUILDINGS, DISCOUNT, HORIZON_CAP
from civ6_ai.state.reader import STANDARD_MAP_WIDTH, hex_distance
from civ6_ai.terrain import SLOW_FEATURES, neighbours

_YIELD_NAMES = ("food", "production", "gold", "science", "culture", "faith")
# What the production policy's `food` profile stands for in these items: citizens' room, not food.
_HOUSING_ITEMS = frozenset({"AQUEDUCT", "SEWER", "NEIGHBORHOOD"})
_PRODUCTION_PROFILE = 1  # Index of production in a yield profile.


@dataclass(frozen=True)
class BuildValueSettings:
    """Knobs for `value_option`. Each default says where it comes from."""

    # From `valuation.py` (PR 219): the same horizon and discount as gold and faith spending.
    horizon_cap: int = HORIZON_CAP
    discount: float = DISCOUNT
    # One production point spent costs this many yield-turns. 1.0: production is a yield, valued at
    # its `ProductionWeights.production`, so a build that returns less than it cost is a loss.
    cost_per_production: float = 1.0
    # Rank by net value per build turn (see the module doc). False: by the net total.
    per_build_turn: bool = True
    # Housing items (Aqueduct, Sewer, Neighbourhood): citizens of room one item adds. Assumption:
    # the base game's Aqueduct gives 2; the others differ. The growth plan's `housing_gap` (how
    # many citizens the cap costs toward the target) bounds the benefit from above.
    housing_per_item: int = 2
    # Turns for the city to fill the room once it exists. Assumption (a new citizen takes 10 to 25
    # turns at a surplus of 2 to 3 in the logged runs' growth lines).
    housing_fill_turns: int = 15
    # Builders: improvement charges per Builder (a game rule: 3 at standard), the yield one
    # improvement adds (assumption, a lower bound: a Farm's +1 food or a Mine's +1 production),
    # and turns before the first one is worked (assumption: walk and build).
    builder_charges: int = 3
    improvement_yield: float = 1.0
    builder_setup_turns: int = 5
    # Before the first Builder exists the game gives no job list, so the jobs are estimated from
    # the farm and mine tiles within this many rings of the city (the first work radius). STD_T1_04:
    # the owner's first Builder came on T6 and the bot's on T28 (pop 14 against 9 at T60) because
    # the bot valued it at nothing while no resource was unimproved and the army floor won.
    job_rings: int = 2
    # Traders: the yield of one running route (assumption: about +1 food and +1 production for a
    # short domestic route in the base game; international gold is not counted) and the turns
    # before it runs (assumption: build, walk, set up).
    route_yield: float = 2.0
    trader_setup_turns: int = 8
    # Settlers: the expected city, measured from per-city yields (STD_T1_04, STD_T1_03, STD_T1_01,
    # turns 1 to 60, 7 non-capital cities). Weighted yield of a non-capital city as a share of the
    # capital's at the same turn: 0.28 at ages 0 to 4 (sd 0.07, 34 city-turns), 0.35 at 5 to 9,
    # 0.45 at 10 to 19 (sd 0.10), 0.51 at 20 to 29 (sd 0.19, 5 cities), 0.54 at 30 and over
    # (sd 0.20, 3 cities). A city is not worth nothing at founding (its centre tile gives about
    # 10.7 yield-turns a turn). The curve is linear from `new_city_start_share` to
    # `new_city_mature_share` over `new_city_ramp_turns` (0.45 at age 15 falls on the line) and is
    # flat after. Past age 25 the data is 3 cities with a wide spread, so no figure is claimed
    # there. The shares are of the building city's yield; they were measured against the capital,
    # so they hold for a capital-built settler and are an assumption for any other city.
    new_city_start_share: float = 0.28
    new_city_mature_share: float = 0.5
    new_city_ramp_turns: int = 20
    # Turns from the build to the city working (assumption: walk and found).
    settler_travel_turns: int = 8
    # The settler also costs a citizen, regrown over this many turns (assumption).
    settler_pop_regrow_turns: int = 10
    min_settler_pop: int = _SETTLER_MIN_POP  # Production's own floor.
    # Defence: the threat map's pressure is net hit points lost a turn plus the unseen threat, a
    # city under `full_pressure` of it counts as certain to fall without more cover. All three are
    # production's own Walls settings (issue 388), so the two read the map the same way.
    full_pressure: float = ProductionWeights.walls_full_pressure
    fog_weight: float = ProductionWeights.walls_fog_weight
    # Share of the city's future yield a fall loses. 1.0: a city that falls is gone, and a retaken
    # one is not counted.
    fall_loss_share: float = 1.0
    # Scouts: those production allows (issue 301), the early turns they matter in, and the share
    # of a settler's expected city a Scout is worth while no safe site is known (assumption: a
    # scout is one of several ways to find one, so far under the settler it unblocks).
    max_scouts: int = _MAX_EARLY_SCOUTS
    scout_turns: int = _EARLY_TURNS
    scout_unblock_share: float = 0.25
    # Districts: when the adjacency is read (a Holy Site's, today), the faith it adds counts one
    # per point, on top of this share of the production table's rate for the district's building
    # slots and Great Person points (assumption: the table's figure mixes both and is not split).
    district_unlock_share: float = 0.5
    # Issue 459, an early military unit (Slinger, Warrior, Archer) valued on the same scale. Each
    # figure is an assumption unless a source is named, and the first to tune.
    # Each unit beyond one a city already holds takes this share off the threat, boost and
    # settler-relief terms (diminishing returns; the owner: a Slinger to pair with the Warrior, not
    # a third and fourth).
    unit_decay: float = 0.5
    # Archery's boost (a Slinger kill) saves 40% of the tech (`boost_judgement`), about 20 of
    # Archery's 50 science at standard speed, and the unit has this chance of the kill when a
    # camp or a hostile is in reach (assumption).
    boost_science: float = 20.0
    boost_kill_chance: float = 0.5
    # Era points a cleared camp earns (the role allocator's `moment_value`, a Historic Moment) and
    # what one era point is worth in yield-turns (assumption: the dark/golden thresholds are about
    # 12 points apart in the first era and a golden age is worth about 60 yield-turns).
    camp_era_points: float = 2.5
    era_point_value: float = 5.0
    # Share of a settler's expected city a camp that blocks expansion unblocks (assumption).
    camp_unblock_share: float = 0.5
    # Chance the force finishes the camp, and turns after the build to walk and fight (the
    # allocator's `camp_max_turns` 8 plus a walk; STD_T1_03 demonstration: Slinger T20, camp
    # cleared T27).
    camp_success: float = 0.7
    camp_mission_turns: int = 9
    # Issue 461, a defender in a threatened city, valued by the threat it meets (`threat_term`).
    # The plan's leftover threat (`CityCover.residual`) over `unmet_residual` is the share of the
    # threat the assigned defence leaves unmet; production's own `pressed_cover_residual`, where
    # the plan itself calls a city short, so the two read coverage the same way.
    unmet_residual: float = ProductionWeights.pressed_cover_residual
    # Chance the city falls over the horizon when the whole threat is unmet and at full pressure
    # (nothing assigned, net at `full_pressure`). Assumption, from the loss record
    # (`docs/research/cities-lost.md`): all 11 war captures were weak defence, none a garrisoned
    # city held by the plan; so high for an uncovered city and, with `threat_unmet_power`, small
    # for a covered one. Scaled by the unmet share to that power: the plan's defenders each halve
    # the pressure (allocator `relief` 0.5), so the chance falls faster than the residual does.
    # On STD_T1_03 T11-T36 (assigned 2 to 3, residual 1.7 to 4.6 of 8) the capital was never lost.
    threat_fall_chance: float = 0.8
    threat_unmet_power: float = 3.0

    @property
    def threat_scale(self) -> float:
        """Residual that counts as the whole threat unmet (see `unmet_residual`)."""
        return max(self.unmet_residual, 1e-9)

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, bool):
                continue
            if value < 0 or not math.isfinite(value):
                raise ValueError(f"Setting {item.name} must be a finite number of at least 0")


def settings_for(weights: ProductionWeights) -> BuildValueSettings:
    """Default valuation settings that read the map and coverage on the active weights' scale.

    The defaults copy production's class defaults; a caller with customised weights (an A/B or a
    playbook) must value defence on the same thresholds `covered_cities` and the Walls rule use.
    """
    return BuildValueSettings(
        full_pressure=weights.walls_full_pressure,
        fog_weight=weights.walls_fog_weight,
        unmet_residual=weights.pressed_cover_residual,
    )


# The settings that are assumptions, not measurements or game rules: `replay_builds.py` lists them
# and shows a changed pick's value at half and double each.
ASSUMED_SETTINGS = (
    "new_city_start_share",
    "new_city_mature_share",
    "new_city_ramp_turns",
    "settler_travel_turns",
    "settler_pop_regrow_turns",
    "improvement_yield",
    "builder_setup_turns",
    "route_yield",
    "trader_setup_turns",
    "housing_per_item",
    "housing_fill_turns",
    "scout_unblock_share",
    "district_unlock_share",
    "unit_decay",
    "boost_science",
    "boost_kill_chance",
    "era_point_value",
    "camp_unblock_share",
    "camp_success",
    "camp_mission_turns",
    "threat_fall_chance",
    "threat_unmet_power",
)


def scaled(settings: BuildValueSettings, name: str, factor: float) -> BuildValueSettings:
    """The settings with one assumed setting multiplied (a whole-number setting stays whole)."""
    value = getattr(settings, name)
    new = max(1, round(value * factor)) if isinstance(value, int) else value * factor
    return replace(settings, **{name: new})


@dataclass(frozen=True)
class BuildValue:
    """One option's value. `value` is None when it cannot be computed; `reason` says why or how."""

    value: float | None
    reason: str
    net: float | None = None  # Benefit less cost, in yield-turns, before the per-turn division.
    benefit: float = 0.0
    cost: float = 0.0


@dataclass(frozen=True)
class OptionInput:
    """One offered option as logged: its place, price and the current score."""

    item: str
    category: str
    cost: float
    turns: int
    score: float | None  # None: the option was dropped before scoring (dominated or filtered).
    is_repair: bool = False


@dataclass(frozen=True)
class DecisionInputs:
    """What `value_option` reads about the city and the empire, all of it logged per decision."""

    turn: int = 0
    last_turn: int | None = None
    pop: int = 1
    housing: float = 0.0
    food_surplus: float = 0.0
    yields: tuple[float, ...] = (0.0,) * 6  # food, production, gold, science, culture, faith.
    has_walls: bool = False
    garrisoned: bool = True
    unimproved: int = 0  # Unimproved resources around the city (builder jobs seen).
    # Farm and mine tiles near the city, estimated from read terrain. Set only while no Builder has
    # ever existed and the game's job list is unknown; None otherwise (today's rule applies).
    farm_mine_tiles: int | None = None
    num_cities: int = 1
    builders: int = 0
    settlers: int = 0
    recon: int = 0
    scouts_built: int = 0
    army: int = 0
    traders: int = 0
    trade_capacity: int = 0
    trade_safe: bool = True
    sites_ok: bool = True
    held_settlers: int = 0
    idle_builders: int = 0
    spare_jobs: int | None = None
    settler_cap: int = 0  # Production's own cap on cities plus settlers in flight.
    hostiles_near: int = 0
    under_threat: bool = False
    pressed: bool = False
    # Issue 453: the role plan's defence for the city: defenders assigned, the threat pressure one
    # more would still relieve (the reachable threat net of them), and the settler's share kept.
    assigned_defence: int | None = None
    reachable_residual: float | None = None
    settler_factor: float | None = None
    settler_survival: float | None = None  # Chance to reach the best site (threat map route).
    route_heat: float | None = None
    holy_site_adjacency: int = 0  # 0: not read, or none fits.
    camp_in_reach: bool = False  # A camp force is short and this city is in reach of the camp.
    # Issue 459: combat units the camp force still needs (0: met or no camp), whether the camp
    # holds a settler back, whether Archery's boost is still open, and whether a hostile land
    # unit is known near us (the threat map's or a camp's defender).
    camp_wanted: int = 0
    camp_blocks: bool = False
    camp_wants: str = ""  # The role the force lacks: "melee", "ranged", "any" or "" (unknown).
    archery_open: bool = False
    hostile_seen: bool = False
    growth: dict[str, Any] | None = None  # stance, housing_gap, food_gap, gap.
    reading: dict[str, Any] | None = None  # Threat map: threat, fog, cover, damage, net, turns.

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for item in fields(self):
            value = getattr(self, item.name)
            out[item.name] = list(value) if isinstance(value, tuple) else value
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DecisionInputs":
        known = {item.name for item in fields(cls)}
        picked = {k: v for k, v in data.items() if k in known}
        if "yields" in picked:
            picked["yields"] = tuple(float(v) for v in picked["yields"])
        return cls(**picked)


def discounted_turns(delay: float, last_turn_left: float | None, s: BuildValueSettings) -> float:
    """Discounted turns of benefit that start `delay` turns from now.

    `last_turn_left` is the turns to the game's last turn from now (None: not known, only the cap
    applies). The delay itself is discounted: a yield later is worth less.
    """
    left = s.horizon_cap if last_turn_left is None else last_turn_left - delay
    n = int(max(0.0, min(left, s.horizon_cap)))
    if n <= 0:
        return 0.0
    keep = 1.0 - s.discount
    if s.discount <= 0:
        return float(n)
    return keep**delay * (1.0 - keep**n) / s.discount


def city_yield(inputs: DecisionInputs, w: ProductionWeights) -> float:
    """The city's measured weighted yield per turn over all six yields."""
    return _yield_value(tuple(inputs.yields), w)


def _left(inputs: DecisionInputs) -> float | None:
    return None if inputs.last_turn is None else float(inputs.last_turn - inputs.turn)


def _plan(inputs: DecisionInputs) -> CityGrowth | None:
    g = inputs.growth
    if g is None:
        return None
    return CityGrowth(
        city_id=0,
        name="",
        pop=inputs.pop,
        target=inputs.pop + int(g.get("gap", 0)),
        desire=0,
        stance=Stance(g.get("stance", "hold")),
        housing_limit=0,
        food_limit=0,
        tile_limit=0,
        housing_gap=int(g.get("housing_gap", 0)),
        food_gap=int(g.get("food_gap", 0)),
    )


def _result(
    benefit: float, option: OptionInput, reason: str, s: BuildValueSettings, w: ProductionWeights
) -> BuildValue:
    """Net the benefit against the production the build costs and form the ranking value."""
    cost = option.cost * s.cost_per_production * w.production
    net = benefit - cost
    value = net / max(option.turns, 1) if s.per_build_turn else net
    return BuildValue(value, reason, net, benefit, cost)


def _unvalued(reason: str) -> BuildValue:
    return BuildValue(None, reason)


def _profile_rate(
    profile: tuple[float, ...], inputs: DecisionInputs, w: ProductionWeights
) -> tuple[float, str]:
    """Weighted yield per turn of a table profile. The food part follows the growth plan."""
    plan = _plan(inputs)
    rate = _yield_value(profile, w)
    note = "table"
    if plan is not None and profile[0] > 0:
        factor = food_multiplier(plan, GrowthWeights())
        rate += (factor - 1.0) * profile[0] * w.food
        note = f"table, food x{factor:.2f} by the growth plan"
    return max(rate, 0.0), note


def _housing_value(
    option: OptionInput,
    inputs: DecisionInputs,
    s: BuildValueSettings,
    w: ProductionWeights,
) -> BuildValue:
    """Room for citizens: the citizens the cap costs, at the city's measured yield per citizen."""
    plan = _plan(inputs)
    if plan is None:
        return _unvalued("housing item with no growth plan: the cap's cost is unknown")
    citizens = min(plan.housing_gap, s.housing_per_item)
    per_citizen = city_yield(inputs, w) / max(inputs.pop, 1)
    delay = option.turns + s.housing_fill_turns / 2.0
    benefit = citizens * per_citizen * discounted_turns(delay, _left(inputs), s)
    reason = (
        f"housing: {citizens} citizens (gap {plan.housing_gap}, item adds {s.housing_per_item}) "
        f"x {per_citizen:.1f} yield each"
    )
    return _result(benefit, option, reason, s, w)


def _building_value(
    option: OptionInput, inputs: DecisionInputs, s: BuildValueSettings, w: ProductionWeights
) -> BuildValue:
    name = _short(option.item)
    if name in _DEFENSIVE_BUILDINGS:
        return _unvalued("walls: the hit points they add are not known before they exist")
    if name in _HOUSING_ITEMS:
        return _housing_value(option, inputs, s, w)
    profile = _BUILDING_YIELDS.get(name) or _EXTRA_BUILDINGS.get(name)
    if profile is None:
        return _unvalued(f"{name}: no yield profile")
    rate, note = _profile_rate(profile, inputs, w)
    benefit = rate * discounted_turns(option.turns, _left(inputs), s)
    return _result(benefit, option, f"{note}: {rate:.2f} a turn", s, w)


def _district_value(
    option: OptionInput, inputs: DecisionInputs, s: BuildValueSettings, w: ProductionWeights
) -> BuildValue:
    name = _base_district(option.item)
    if name in _HOUSING_ITEMS:
        return _housing_value(option, inputs, s, w)
    profile = _DISTRICT_YIELDS.get(name)
    if profile is None or not any(profile):
        return _unvalued(f"{name}: no yield profile")
    rate, note = _profile_rate(profile, inputs, w)
    if name == "HOLY_SITE" and inputs.holy_site_adjacency > 0:
        rate = rate * s.district_unlock_share + inputs.holy_site_adjacency * w.faith
        note = f"table x{s.district_unlock_share:g} plus adjacency {inputs.holy_site_adjacency}"
    benefit = rate * discounted_turns(option.turns, _left(inputs), s)
    return _result(benefit, option, f"{note}: {rate:.2f} a turn", s, w)


def _settler_value(
    option: OptionInput,
    inputs: DecisionInputs,
    s: BuildValueSettings,
    w: ProductionWeights,
    gross: bool = False,
) -> BuildValue:
    """The expected city, from this city's measured yields (see `BuildValueSettings`).

    `gross` leaves the citizen the settler costs out: that cost is paid whether or not the settler
    arrives, so a term that values the settler getting out (relief, a camp that blocks it) takes
    the city's yields alone (PR 460's review)."""
    gate = ""
    if not inputs.sites_ok:
        gate = "no safe site known"
    elif inputs.held_settlers > 0:
        gate = "a settler already waits with nowhere to go"
    elif inputs.num_cities + inputs.settlers >= inputs.settler_cap:
        gate = f"cities plus settlers reach the cap {inputs.settler_cap}"
    elif inputs.pop < s.min_settler_pop:
        gate = f"city size {inputs.pop} is below {s.min_settler_pop}"
    elif inputs.pressed:
        gate = "the city is pressed"
    if gate:
        return _result(0.0, option, f"settler adds no city: {gate}", s, w)
    base = city_yield(inputs, w)
    start = option.turns + s.settler_travel_turns
    ramp = max(s.new_city_ramp_turns, 1)
    left = _left(inputs)
    n = s.horizon_cap if left is None else int(max(0.0, min(left - start, s.horizon_cap)))
    keep = 1.0 - s.discount
    span = s.new_city_mature_share - s.new_city_start_share
    benefit = sum(
        base * (s.new_city_start_share + span * min(1.0, k / ramp)) * keep ** (start + k)
        for k in range(n)
    )
    if inputs.settler_survival is not None:
        # Issue 459 (PR 455's model): the city only exists if the settler reaches its site, so
        # the survival share applies to the city's yields and not to the citizen the build costs.
        benefit *= min(max(inputs.settler_survival, 0.0), 1.0)
    # The settler also takes a citizen, regrown over `settler_pop_regrow_turns`.
    per_citizen = city_yield(inputs, w) / max(inputs.pop, 1)
    if not gross:
        benefit -= per_citizen * s.settler_pop_regrow_turns
    reason = (
        f"expected city {s.new_city_start_share:g} to {s.new_city_mature_share:g} of this city's "
        f"{base:.1f} over {ramp} turns, minus a citizen"
    )
    return _result(benefit, option, reason, s, w)


def estimate_builder_jobs(
    city_xy: tuple[int, int],
    terrain: Any,
    map_width: int | None = STANDARD_MAP_WIDTH,
    rings: int = 2,
) -> int:
    """Farm and mine tiles within `rings` of a city (not its centre), from the terrain read so far.

    Before any Builder exists no tile is improved, so each such tile is a real job. A tile never
    read counts for nothing. `terrain` is a `TerrainStore` (anything with `get(x, y)`).
    """
    seen = {city_xy}
    edge = [city_xy]
    count = 0
    for _ in range(rings):
        step = []
        for x, y in edge:
            for tile in neighbours(x, y, map_width):
                if tile in seen:
                    continue
                seen.add(tile)
                step.append(tile)
                ground = terrain.get(*tile)
                if ground is None or ground.water or ground.mountain:
                    continue
                if ground.hills:
                    count += 1  # Hills that are not mountains: a Mine.
                elif ground.feature not in SLOW_FEATURES and (
                    # Flat grassland or plains, or a floodplain (desert river): a Farm.
                    ground.terrain.startswith(("TERRAIN_GRASS", "TERRAIN_PLAINS"))
                    or (ground.feature or "").startswith("FEATURE_FLOODPLAINS")
                ):
                    count += 1
        edge = step
    return count


def _builder_value(
    option: OptionInput, inputs: DecisionInputs, s: BuildValueSettings, w: ProductionWeights
) -> BuildValue:
    if inputs.idle_builders > 0:
        return _result(0.0, option, "a builder already has nothing to do", s, w)
    if inputs.builders >= max(1, inputs.num_cities):
        return _result(0.0, option, "one builder for each city already exists", s, w)
    if inputs.spare_jobs is not None:
        jobs, seen = inputs.spare_jobs, f"{inputs.spare_jobs} unclaimed jobs"
    elif inputs.unimproved > 0 or inputs.farm_mine_tiles:
        tiles = inputs.farm_mine_tiles or 0
        jobs, seen = inputs.unimproved, f"{inputs.unimproved} unimproved resources (lower bound)"
        if tiles > jobs:
            jobs = tiles
            seen = f"{tiles} farm/mine tiles near the city (no builder yet)"
    else:
        return _unvalued("builder: the number of jobs is unknown and no resource is unimproved")
    charges = min(s.builder_charges, jobs)
    rate = charges * s.improvement_yield * w.production
    delay = option.turns + s.builder_setup_turns
    benefit = rate * discounted_turns(delay, _left(inputs), s)
    return _result(benefit, option, f"{charges} improvements from {seen}", s, w)


def _trader_value(
    option: OptionInput, inputs: DecisionInputs, s: BuildValueSettings, w: ProductionWeights
) -> BuildValue:
    free = inputs.trade_capacity - inputs.traders
    if free <= 0 or not inputs.trade_safe:
        why = "no free route slot" if free <= 0 else "every route is too dangerous"
        return _result(0.0, option, f"trader adds no route: {why}", s, w)
    rate = s.route_yield * w.production
    delay = option.turns + s.trader_setup_turns
    benefit = rate * discounted_turns(delay, _left(inputs), s)
    return _result(benefit, option, f"one route of {s.route_yield:g} a turn", s, w)


def _scout_value(
    option: OptionInput, inputs: DecisionInputs, s: BuildValueSettings, w: ProductionWeights
) -> BuildValue:
    if inputs.recon > 0 or inputs.scouts_built >= s.max_scouts or inputs.turn > s.scout_turns:
        return _result(0.0, option, "enough scouts, or past the early turns", s, w)
    if inputs.sites_ok:
        return _unvalued("scout: sites are known and exploration has no yield measure")
    city = _settler_value(option, replace_sites(inputs), s, w)
    unblocked = (city.benefit if city.value is not None else 0.0) * s.scout_unblock_share
    return _result(
        unblocked, option, f"unblocks settlers: {s.scout_unblock_share:g} of a settler's city", s, w
    )


def replace_sites(inputs: DecisionInputs) -> DecisionInputs:
    """The inputs as if a safe site were known, to value what a scout would unblock."""
    data = inputs.to_dict()
    data["sites_ok"] = True
    # The gates that stop another settler being trained are not what a scout unblocks: a settler
    # already waiting for a site, or the city-plus-settler cap, is the very case it would free.
    data["held_settlers"] = 0
    data["settlers"] = 0
    data["settler_cap"] = max(inputs.settler_cap, inputs.num_cities + 1)
    return DecisionInputs.from_dict(data)


def _expected_city(option: OptionInput, inputs: DecisionInputs, s, w) -> float:
    """Gross benefit of the settler's city before its chance of arriving and before the citizen it
    costs (0 with no yields), for the terms that depend on a settler getting out (a camp that
    blocks it, a safer route)."""
    data = replace_sites(inputs).to_dict()
    data.update(pressed=False, settler_survival=None, pop=max(inputs.pop, s.min_settler_pop))
    data["settler_cap"] = max(data["settler_cap"], inputs.num_cities + 1)
    settler = OptionInput("UNIT_SETTLER", "UNIT", option.cost, option.turns, None)
    return _settler_value(settler, DecisionInputs.from_dict(data), s, w, gross=True).benefit


def unmet_share(inputs: DecisionInputs, s: BuildValueSettings) -> float:
    """Share of the threat the role plan's assigned defence leaves unmet, 0 to 1 (issue 461).

    Nothing assigned, or no plan to say: all of it. Otherwise the plan's leftover pressure
    (`reachable_residual`) over `unmet_residual`."""
    if inputs.assigned_defence is None or inputs.assigned_defence <= 0:
        return 1.0
    residual = inputs.reachable_residual
    if residual is None:
        return 1.0
    return min(1.0, max(0.0, residual / s.threat_scale))


def threat_term(
    option: OptionInput, inputs: DecisionInputs, s: BuildValueSettings, w: ProductionWeights
) -> float | None:
    """What a defender earns in a threatened city by the threat it meets (issue 461), in
    yield-turns; None with no threat-map reading (the risk is not measured).

        value = chance the unmet threat takes the city x the unit's share of the strength the
                unmet part needs x the city's future yield

    - Chance: `threat_fall_chance` x risk (the map's pressure over `full_pressure`, the reach is
      the map's own) x the unmet share (`unmet_share`: the plan's assigned defence taken off)
      to `threat_unmet_power`. Falls to nothing once the assigned defence meets the need.
    - Share: the unit's defence strength over the strength the unmet threat needs (the threat
      and the unseen part, times the unmet share), at most 1.
    - Not time-gated by the walls' arrival: the map counts only the units already there, and the
      plan's defenders hold the city until this one is built. A city with nothing assigned is
      valued whole, so a really short city's defender is a large value, not a rule.
    """
    reading = inputs.reading
    strength = defence_strength(option.item)
    if reading is None or strength <= 0:
        return None
    pressure = float(reading.get("net", 0.0)) + s.fog_weight * float(reading.get("fog", 0.0))
    risk = min(1.0, pressure / s.full_pressure) if s.full_pressure > 0 else 1.0
    unmet = unmet_share(inputs, s)
    need = (
        float(reading.get("threat", 0.0)) + s.fog_weight * float(reading.get("fog", 0.0))
    ) * unmet
    share = 0.0 if need <= 0 else min(1.0, strength / need)
    chance = min(1.0, s.threat_fall_chance * risk * unmet**s.threat_unmet_power)
    city_value = city_yield(inputs, w) * discounted_turns(option.turns, _left(inputs), s)
    return chance * share * s.fall_loss_share * city_value


def military_terms(
    option: OptionInput, inputs: DecisionInputs, s: BuildValueSettings, w: ProductionWeights
) -> dict[str, float]:
    """What an early military unit earns, term by term, in yield-turns (issue 459).

    - threat: the share of the city's future yield a fall loses, by the threat map (production's
      own walls reading), the unit's share of cover, as the old defender value. In a threatened
      city (issue 461) it is `threat_term` instead: the threat the unit meets net of the defence
      the plan assigned.
    - boost: Archery's boost when a ranged unit can get the kill (a camp or a hostile in reach).
    - camp: the camp's era moment and the expansion it unblocks, this unit's share of the force
      (1 / units still wanted), so a met need (`camp_wanted` 0) adds nothing.
    - relief: the unit lowers a settler's loss chance (`escort_protection`) on a hot route.
    Threat, boost and relief decay by `unit_decay` for each unit beyond one per city.
    """
    keep = 1.0 - s.discount
    decay = s.unit_decay ** max(0, inputs.army - inputs.num_cities)
    terms: dict[str, float] = {}
    reading = inputs.reading
    strength = defence_strength(option.item)
    if inputs.under_threat or inputs.pressed:
        threat = threat_term(option, inputs, s, w)
        if threat is not None:
            terms["threat"] = threat  # No army decay: the assigned defence is already taken off.
    elif reading is not None and strength > 0:
        pressure = float(reading.get("net", 0.0)) + s.fog_weight * float(reading.get("fog", 0.0))
        risk = min(1.0, pressure / s.full_pressure) if s.full_pressure > 0 else 1.0
        cover = max(float(reading.get("cover", 0.0)), 0.0)
        share = strength / (strength + cover)
        city_value = city_yield(inputs, w) * discounted_turns(option.turns, _left(inputs), s)
        turns = reading.get("turns")
        # With walls `turns` is when the walls break, not when the city falls, so it is no deadline.
        late = turns is not None and not inputs.has_walls and float(turns) < option.turns
        terms["threat"] = 0.0 if late else risk * share * s.fall_loss_share * city_value * decay
    # Archery's Eureka asks for a Slinger kill: an Archer's kill does not earn it.
    slinger = canonical(option.item) == "UNIT_SLINGER"
    in_reach = inputs.camp_in_reach and inputs.camp_wanted > 0
    stats = COMBAT_UNITS.get(option.item)
    ranged = stats is not None and stats[4] == "RANGED"
    # Only a unit of the missing role fills the force: a melee unit takes the tile, a ranged one
    # softens a strong defender (the allocator's need; production's `_camp_score` the same).
    fills = not (
        (inputs.camp_wants == "melee" and ranged) or (inputs.camp_wants == "ranged" and not ranged)
    )
    camp_open = in_reach and fills
    if inputs.archery_open and slinger and (in_reach or inputs.hostile_seen):
        terms["boost"] = (
            s.boost_science * w.science * s.boost_kill_chance * keep**option.turns * decay
        )
    city = _expected_city(option, inputs, s, w)
    if camp_open:
        prize = s.camp_era_points * s.era_point_value
        if inputs.camp_blocks:
            prize += city * s.camp_unblock_share
        delay = option.turns + s.camp_mission_turns
        terms["camp"] = prize * s.camp_success * keep**delay / inputs.camp_wanted
    if inputs.settler_survival is not None and (in_reach or inputs.hostile_seen):
        terms["relief"] = city * w.escort_protection * (1.0 - inputs.settler_survival) * decay
    return terms


def _defender_value(
    option: OptionInput, inputs: DecisionInputs, s: BuildValueSettings, w: ProductionWeights
) -> BuildValue:
    """An early military unit: the sum of `military_terms`, net of its production."""
    if defence_strength(option.item) <= 0:
        return _unvalued("unit holds no city")
    if inputs.reading is None and not (
        inputs.camp_in_reach or inputs.archery_open or inputs.hostile_seen
    ):
        return _unvalued("military unit: no threat-map reading, so the risk is not measured")
    terms = military_terms(option, inputs, s, w)
    reason = (
        ", ".join(
            f"{k} {v:.0f}"
            + (" (no risk, or arrives after the city falls)" if k == "threat" and v <= 0 else "")
            for k, v in terms.items()
        )
        or "no term applies"
    )
    # The policy's military weight scales what the unit earns (1.0 by default, 0 turns it off).
    return _result(sum(terms.values()) * w.military, option, reason, s, w)


def value_option(
    option: OptionInput,
    inputs: DecisionInputs,
    settings: BuildValueSettings | None = None,
    weights: ProductionWeights | None = None,
) -> BuildValue:
    """What the option is worth to this city in yield-turns, or no value and the reason."""
    w = weights or ProductionWeights()
    s = settings or settings_for(w)
    item = option.item
    if item in WONDERS:
        return _unvalued("wonder: no yield table; the race estimator's inputs are not logged")
    if option.category == "PROJECT":
        return _unvalued("project: no yield profile")
    if option.category == "UNIT":
        kind = canonical(item)
        if kind == "UNIT_SETTLER":
            return _settler_value(option, inputs, s, w)
        if kind == "UNIT_BUILDER":
            return _builder_value(option, inputs, s, w)
        if kind == "UNIT_TRADER":
            return _trader_value(option, inputs, s, w)
        if kind == "UNIT_SCOUT":
            return _scout_value(option, inputs, s, w)
        if defence_strength(item) > 0:
            return _defender_value(option, inputs, s, w)
        return _unvalued("unit: no value model")
    if option.category == "DISTRICT":
        return _district_value(option, inputs, s, w)
    return _building_value(option, inputs, s, w)


def is_defence_option(option: OptionInput) -> bool:
    """A unit that holds a city, or walls (the picks a threatened city must not lose)."""
    if option.category == "UNIT":
        return defence_strength(option.item) > 0
    return option.category == "BUILDING" and _short(option.item) in _DEFENSIVE_BUILDINGS


@dataclass(frozen=True)
class OpeningChoice:
    """The opening's valued options (issues 459, 461): value per candidate item and the winner.

    `winner` is "military", "builder", "settler" or None (no civilian option could be valued).
    `values` holds the value of the best military unit and of the policy's civilian pick;
    `options` the value of every candidate valued (each military unit, the Builder, the Settler);
    `terms` the best military unit's terms; `threatened` is true when the city is under threat
    and the defender was valued by the threat it meets.
    """

    values: dict[str, float]
    winner: str | None
    military: str | None = None  # The best-valued military item, when one is a candidate.
    civil: str | None = None  # The civilian candidate's item (issue 490), when one was valued.
    options: dict[str, float] = field(default_factory=dict)
    terms: dict[str, float] = field(default_factory=dict)
    threatened: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "winner": self.winner,
            "values": {k: round(v, 3) for k, v in self.values.items()},
        }
        if self.options:
            out["options"] = {k: round(v, 3) for k, v in self.options.items()}
        if self.terms:
            out["terms"] = {k: round(v, 3) for k, v in self.terms.items()}
        if self.threatened:
            out["threatened"] = True
        return out


def opening_choice(
    options: Iterable[OptionInput],
    inputs: DecisionInputs,
    settings: BuildValueSettings | None = None,
    weights: ProductionWeights | None = None,
) -> OpeningChoice:
    """Value an early military unit against the policy's own Builder or Settler pick (issue 459).

    The civilian side is the option the policy ranks highest among Builders and Settlers (its own
    gates decide which can be built: a held builder, no site and a pressed city score 0 and are
    not candidates), valued on the same scale. The military side is the best-valued combat unit.
    The unit wins when its value is higher; the model's own horizon values every build below its
    cost early on (#400), so the sign is not a gate, the comparison is. With no valued civilian
    option there is no decision (winner None) and the policy's order stands.

    In a threatened city (issue 461) the defender is valued by the threat it meets (`threat_term`),
    on this same scale; a city with nothing assigned against a real threat has no civilian
    candidate (the settler and builder score 0 there), so its defender stands first in the policy's
    order, and the valued figure is logged.
    """
    w = weights or ProductionWeights()
    s = settings or settings_for(w)
    options = list(options)
    military: tuple[float, str] | None = None
    civil: tuple[float, float, str, str] | None = None  # score, value, kind, item
    every: dict[str, float] = {}
    for o in options:
        if o.category != "UNIT":
            continue
        kind = canonical(o.item)
        if kind in ("UNIT_SETTLER", "UNIT_BUILDER"):
            if o.score is None or o.score <= 0:
                continue
            v = value_option(o, inputs, s, w).value
            if v is not None:
                every[o.item] = v
            # Issue 490 v2: the better-valued of Builder and Settler is the civilian candidate
            # (the policy's score breaks ties). v1 took the higher policy score, so the Settler
            # (10.8) stood in for a Builder valued above it (3.4 vs -1.5, STD_T1_04 T10).
            if v is not None and (civil is None or (v, o.score) > (civil[1], civil[0])):
                civil = (o.score, v, "settler" if kind == "UNIT_SETTLER" else "builder", o.item)
        elif defence_strength(o.item) > 0 and o.item in COMBAT_UNITS and w.military > 0:
            v = value_option(o, inputs, s, w).value
            if v is not None:
                every[o.item] = v
            if v is not None and (military is None or v > military[0]):
                military = (v, o.item)
    values: dict[str, float] = {}
    if military is not None:
        values["military"] = military[0]
    if civil is not None:
        values[civil[2]] = civil[1]
    name = military[1] if military is not None else None
    terms: dict[str, float] = {}
    if name is not None:
        best = next(o for o in options if o.item == name)
        terms = military_terms(best, inputs, s, w)
    threatened = inputs.under_threat or inputs.pressed
    extra = {
        "options": every,
        "terms": terms,
        "threatened": threatened,
        "civil": civil[3] if civil is not None else None,
    }
    if civil is None:
        return OpeningChoice(values, None, name, **extra)
    if military is not None and military[0] > civil[1]:
        return OpeningChoice(values, "military", name, **extra)
    return OpeningChoice(values, civil[2], name, **extra)


@dataclass(frozen=True)
class Reranked:
    """The old and new pick of one logged decision."""

    old: OptionInput | None
    new: OptionInput | None
    old_value: BuildValue | None
    new_value: BuildValue | None
    values: dict[str, BuildValue] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return self.old is not None and self.new is not None and self.old.item != self.new.item


def rerank(
    options: list[OptionInput],
    inputs: DecisionInputs,
    settings: BuildValueSettings | None = None,
    weights: ProductionWeights | None = None,
    defence_only: bool = False,
) -> Reranked:
    """Old pick (the first the policy ranked) against the best valued option.

    An old pick with no value is never replaced: nothing is comparable to it. A new pick must have
    a higher value than the old one, so the change is a gain under this model by construction.
    Options are in the policy's ranked order; dropped ones (no score) are not candidates.
    """
    live = [o for o in options if o.score is not None]
    if defence_only:
        # The live guard: a defence-only call changes nothing unless the best option is a defence
        # option that scores above zero.
        if not live or not is_defence_option(live[0]) or live[0].score <= 0:
            return Reranked(None, None, None, None)
        live = [o for o in live if is_defence_option(o)]
    if not live:
        return Reranked(None, None, None, None)
    values = {o.item + ("#r" if o.is_repair else ""): value_option(o, inputs, settings, weights)
              for o in live}  # fmt: skip
    old = live[0]
    old_value = values[old.item + ("#r" if old.is_repair else "")]
    if old_value.value is None:
        return Reranked(old, old, old_value, old_value, values)
    best, best_value = old, old_value
    for o in live[1:]:
        v = values[o.item + ("#r" if o.is_repair else "")]
        if v.value is not None and v.value > (best_value.value or 0.0) + 1e-9:
            best, best_value = o, v
    return Reranked(old, best, old_value, best_value, values)


# The log line production writes once per decision, and the version of its fields.
LOG_TAG = "production_options"
LOG_VERSION = 1


def decision_record(
    city: Any,
    offered: Iterable[Any],
    ranked: Iterable[Any],
    scores: dict[int, float],
    ctx: Any,
    weights: ProductionWeights,
    last_turn: int | None,
    defence_only: bool = False,
    opening: OpeningChoice | None = None,
) -> dict[str, Any]:
    """Everything `rerank` needs for one decision, from what production already holds.

    `ranked` is the policy's order (best first) and `scores[id(option)]` the score it used.
    `offered` is every option the game offered: those absent from `ranked` were dropped before
    scoring and are logged with a null score. Options are compact arrays: item, category, cost,
    turns, score, repair flag. No game call is made.
    """
    ranked = list(ranked)
    kept = {id(o) for o in ranked}
    rows = [
        [o.item, o.category, o.cost, o.turns, round(scores[id(o)], 3), int(o.is_repair)]
        for o in ranked
    ]
    rows += [
        [o.item, o.category, o.cost, o.turns, None, int(o.is_repair)]
        for o in offered
        if id(o) not in kept
    ]
    inputs = decision_inputs(city, ctx, weights, last_turn)
    record = {
        "v": LOG_VERSION,
        "turn": ctx.turn,
        "city": city.name,
        "city_id": city.city_id,
        "defence_only": defence_only,
        "inputs": inputs.to_dict(),
        "options": rows,
    }
    if opening is not None:
        record["opening"] = opening.to_dict()
    return record


def decision_inputs(
    city: Any, ctx: Any, weights: ProductionWeights, last_turn: int | None
) -> DecisionInputs:
    """The `DecisionInputs` for one city's decision, from what production already holds."""
    plan = ctx.growth.get(city.city_id)
    reading = ctx.readings.get(city.city_id)
    cover = ctx.cover.get(city.city_id)
    turns_left = getattr(reading, "turns", None)
    farm_mine = None
    if ctx.spare_jobs is None and not ctx.builder_built and ctx.terrain is not None:
        farm_mine = estimate_builder_jobs(
            (city.x, city.y), ctx.terrain, ctx.map_width, BuildValueSettings().job_rings
        )
    return DecisionInputs(
        turn=ctx.turn,
        last_turn=last_turn,
        pop=city.pop,
        housing=city.housing,
        food_surplus=round(city.food_surplus, 2),
        yields=tuple(
            round(float(v), 2)
            for v in (city.food, city.production, city.gold, city.science, city.culture, city.faith)
        ),
        has_walls=city.has_walls,
        garrisoned=city.garrison_unit is not None,
        unimproved=len(city.unimproved_resources),
        farm_mine_tiles=farm_mine,
        num_cities=ctx.num_cities,
        builders=ctx.builders,
        settlers=ctx.settlers,
        recon=ctx.recon,
        scouts_built=ctx.scouts_built,
        army=ctx.army,
        traders=ctx.traders,
        trade_capacity=ctx.trade_capacity,
        trade_safe=ctx.trade_safe,
        sites_ok=ctx.sites_ok,
        held_settlers=ctx.held_settlers,
        idle_builders=ctx.idle_builders,
        spare_jobs=ctx.spare_jobs,
        settler_cap=settler_cap(ctx.turn, ctx.num_cities, ctx.sites_ok, weights.target_cities),
        hostiles_near=hostiles_near(city, ctx),
        under_threat=under_threat(city, ctx),
        pressed=is_pressed(city, ctx),
        assigned_defence=None if cover is None else cover.assigned,
        reachable_residual=None if cover is None else cover.residual,
        settler_factor=round(pressed_settler_factor(city, ctx, weights), 3),
        settler_survival=round(settler_survival(ctx, weights, city), 3),
        route_heat=ctx.route_heat,
        holy_site_adjacency=ctx.holy_site_adjacency,
        camp_in_reach=ctx.camp_units > 0
        and (
            ctx.camp_target is None
            or hex_distance(city.x, city.y, *ctx.camp_target) <= _CAMP_CITY_REACH
        ),
        camp_wanted=ctx.camp_units,
        camp_blocks=ctx.camp_blocks,
        camp_wants=ctx.camp_wants,
        archery_open=ctx.archery_open,
        hostile_seen=ctx.hostile > 0 or ctx.hostile_ranged > 0,
        growth=None
        if plan is None
        else {
            "stance": str(plan.stance),
            "housing_gap": plan.housing_gap,
            "food_gap": plan.food_gap,
            "gap": plan.gap,
        },
        reading=None
        if reading is None
        else {
            "threat": round(reading.threat, 2),
            "fog": round(reading.fog, 2),
            "cover": round(reading.cover, 2),
            "damage": round(reading.damage, 2),
            "net": round(reading.net, 2),
            "turns": None if turns_left is None or math.isinf(turns_left) else round(turns_left, 1),
        },
    )


def log_line(record: dict[str, Any]) -> str:
    """The record as one compact JSON line (no spaces)."""
    return json.dumps(record, separators=(",", ":"))


def options_from_record(record: dict[str, Any]) -> list[OptionInput]:
    """The logged options, in the order production ranked them."""
    return [
        OptionInput(item, category, float(cost), int(turns), score, bool(repair))
        for item, category, cost, turns, score, repair in record["options"]
    ]
