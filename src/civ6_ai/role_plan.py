"""The role allocator's wiring into the military policy (issue 448).

Builds the allocator's inputs from what the military policy already holds each turn (its units,
cities, threats, camps and the movement service) and logs what it assigned, beside what the
handlers did. It reads no game state of its own and orders nothing. Slice 2: the handlers follow
the plan (`job_of`); a failure while planning is logged and swallowed and leaves no plan, and the
handlers then act as they did before the allocator.

`role_plan` lines carry, per unit: the allocator's job (`job`, its target `key`), its value `v`,
the runner-up `ru` and its value `ruv`, whether the previous job was kept, and what the handlers
did (`role`, `act`, from the `military_roles` rows, and `did`, every action ordered for it).
A line is logged at the turn's end and at each
re-plan. `take_stats` hands the orchestrator the turn's timing for the turn record.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, replace
from typing import Any

from civ6_ai.role_allocator import (
    AllocatorSettings,
    AllocState,
    Assignment,
    CampIn,
    CityIn,
    GuardIn,
    HostileIn,
    Plan,
    ReconIn,
    SettlerIn,
    UnitIn,
    allocate,
    camp_key,
    city_cover,
    city_key,
    recon_key,
    replan,
    settler_key,
)
from civ6_ai.state.reader import hex_distance

log = logging.getLogger(__name__)

# Settler words in a unit type (the policy's own `_CIVILIAN_WORDS` covers more kinds).
_SETTLER = "SETTLER"


@dataclass
class RolePlanStats:
    """The turn's allocator cost, for the turn record next to `handler_calls`."""

    plans: int = 0
    replans: int = 0
    allocator_ms: float = 0.0  # Inside `allocate` and `replan`: the pure assignment.
    build_ms: float = 0.0  # Building the inputs from the policy (walks come from the service).
    extra_reads: int = 0  # Game reads the handlers made to re-plan after an event (slice 2).

    def fields(self) -> dict[str, Any]:
        return {
            "plans": self.plans,
            "replans": self.replans,
            "allocator_ms": round(self.allocator_ms, 2),
            "build_ms": round(self.build_ms, 2),
            "extra_reads": self.extra_reads,
        }


_STATS = RolePlanStats()


def note_reads(count: int) -> None:
    """The handlers re-read the game to re-plan after an event: count the calls (slice 2)."""
    _STATS.extra_reads += count


def settings_for(policy: Any) -> AllocatorSettings:
    """The allocator's weights, with the ones that must agree with the handlers taken from the
    policy: a unit heals below the same health in both."""
    return replace(AllocatorSettings(), heal_below=policy.settings.weights.heal_below)


def job_of(policy: Any, unit_id: int) -> Assignment | None:
    """The unit's job in the turn's current plan, or None with no plan (the allocator failed or
    has not run): the handlers then act as they did before the allocator."""
    plan = getattr(policy, "_role_plan", None)
    if plan is None:
        return None
    cached = getattr(policy, "_job_cache", None)
    if cached is None or cached[0] is not plan:  # One map per plan: the handlers ask often.
        cached = (plan, plan.by_unit())
        policy._job_cache = cached
    return cached[1].get(unit_id)


def take_stats() -> dict[str, Any] | None:
    """The stats since the last call as a dict for the turn record, and reset; None when the
    allocator did not run (no land military unit)."""
    global _STATS
    stats, _STATS = _STATS, RolePlanStats()
    return stats.fields() if stats.plans else None


def _walk_turns(policy: Any, mv: Any, unit: Any, goal: tuple[int, int], here: tuple[int, int]):
    """Walk turns of the unit to the goal. With terrain known the movement service's answer is
    kept, None (no route) included; the policy's hex estimate stands in only with no terrain."""
    if mv is None:
        return float(policy._walk_turns(unit, goal, here))
    got = mv.walk_turns(here, goal, max(1.0, unit.max_moves))
    return None if got is None else float(got)


def settlers_needing_escort(t: Any, map_width: int | None) -> list[Any]:
    """Settlers with no escort yet. Settling reserves each settler's escort before any military
    stage runs (`t.reserved`), and those units are not in the allocator's pool, so a settler that
    has one already needs no escort job (Codex, PR 449). Each reserved combat unit that is not a
    scout covers the nearest settler within settling's escort search radius, one each."""
    radius = 5  # SettlingSettings.escort_search_radius.
    free = [
        u for u in t.units
        if u.unit_id in t.reserved and u.is_combat and "SCOUT" not in u.unit_type
    ]  # fmt: skip
    need = []
    for u in sorted((u for u in t.units if _SETTLER in u.unit_type and not u.is_combat),
                    key=lambda x: x.unit_id):  # fmt: skip
        near = [(hex_distance(e.x, e.y, u.x, u.y, map_width), e.unit_id, e) for e in free]
        near = [n for n in near if n[0] <= radius]
        if near:
            free.remove(min(near)[2])  # Taken by this settler.
        else:
            need.append(u)
    return need


def build_state(policy: Any, t: Any, previous: dict[int, str]) -> AllocState:
    """The allocator's inputs from the policy and the turn's `_Turn`. Reads memory only."""
    s = policy.settings
    w = s.map_width
    mv = policy._mv()
    # A unit whose expected damage took its last hit points is dead for the plan, and the health it
    # has now is what this turn's attacks left it (the read at the turn's start is stale).
    mine = [u for u in t.mine if t.hp.get(u.unit_id, u.hp) > 0]
    units = tuple(
        UnitIn(
            u.unit_id, u.unit_type, float(t.hp.get(u.unit_id, u.hp)), float(u.max_hp),
            *policy._pos(t, u),
            float(max(1.0, u.max_moves)), float(u.combat_strength), float(u.ranged_strength),
        )
        for u in mine
    )  # fmt: skip
    hostile = [h for h in t.threats if h.hostile and (h.x, h.y) not in t.dead]  # Alive now.

    def reach(src: tuple[int, int], goal: tuple[int, int]) -> float | None:
        """Walk turns of a hostile to a tile (the service; a hex estimate with no terrain)."""
        if mv is None:  # No terrain: the hex distance over its moves stands in.
            far = hex_distance(*src, *goal, w)
            return float(-(-far // max(1, int(s.camp_hostile_moves))))
        got = mv.walk_turns(src, goal, s.camp_hostile_moves)
        return None if got is None else float(got)

    cfg = settings_for(policy)
    defence = policy.defence
    cities = []
    for c in t.cities:
        found = defence.cities.get(c.city_id) if defence is not None else None
        reading = getattr(found, "reading", None)
        near = [
            (r, h) for h in hostile if (r := reach((h.x, h.y), (c.x, c.y))) is not None
            and r <= cfg.reach_turns
        ]  # fmt: skip
        if reading is not None:
            net = float(reading.net)
        elif policy.threat_map is None:
            # No threat map at all (`--no-threat-map`): the head count of what can reach the city.
            # With a map a city it has no reading for is calm, as before: counting every hostile
            # within six turns took the Warrior off the camp mission (STD_T1_03 live, PR 452
            # cc8671b, T20: the third unit defended instead of scouting, no camp by T40).
            net = cfg.headcount_net * sum(1 for _, h in near if "SCOUT" not in h.unit_type)
        else:
            net = 0.0
        hostiles = tuple(
            HostileIn(float(max(h.combat_strength, h.ranged_strength)), "SCOUT" in h.unit_type)
            for _, h in near
        )
        cities.append(
            CityIn(c.city_id, c.x, c.y, net, min((r for r, _ in near), default=None), hostiles)
        )
    camps = []
    aside = getattr(policy, "_camp_aside", {})
    for x, y in sorted(policy._known_camps()):
        if aside.get((x, y), -1) >= t.turn:
            continue  # Set aside (failing, or out of reach for now): no unit is sent at it.
        if min((hex_distance(x, y, c.x, c.y, w) for c in t.cities), default=0) > (
            s.camp_home_radius
        ):
            continue  # The mission stage leaves it alone, so no unit may be given it.
        guards = policy._known_defenders(t, (x, y))
        camps.append(
            CampIn(
                x,
                y,
                tuple(GuardIn(float(g.combat_strength), float(g.hp)) for g in guards),
                min((hex_distance(x, y, c.x, c.y, w) for c in t.cities), default=None),
                False,
                len(guards),
            )  # fmt: skip
        )
    settlers = []
    for u in settlers_needing_escort(t, w):
        near = [
            r for h in hostile if (r := reach((h.x, h.y), (u.x, u.y))) is not None
            and r <= cfg.route_reach_turns
        ]  # fmt: skip
        settlers.append(SettlerIn(u.unit_id, u.x, u.y, cfg.route_hostile_weight * len(near)))
    recon = _recon_needs(policy, t, cities, cfg)
    targets = {
        **{city_key(c): (c.x, c.y) for c in cities},
        **{camp_key(c): (c.x, c.y) for c in camps},
        **{settler_key(x): (x.x, x.y) for x in settlers},
        **{recon_key(r): (r.x, r.y) for r in recon},
    }
    # Units already sent at a camp (a mission within its window) start on that camp, so the plan
    # treats them as holding it rather than free.
    previous = dict(previous)
    for uid, (where, sent) in getattr(policy, "_mission", {}).items():
        if t.turn - sent <= s.camp_mission_turns and camp_key(CampIn(*where)) in targets:
            previous.setdefault(uid, camp_key(CampIn(*where)))
    walk: dict[tuple[int, str], float | None] = {}
    by_id = {u.unit_id: u for u in t.mine}
    # The walks do not change between the plan and its re-plans unless a unit moved: keep them for
    # the turn, by unit, tile and goal (the replans of PR 452's live run rebuilt all of them).
    cache = getattr(policy, "_walk_cache", None)
    if cache is None or cache[0] != t.turn:
        cache = (t.turn, {})
        policy._walk_cache = cache
    for au in units:
        for key, goal in targets.items():
            ck = (au.unit_id, au.x, au.y, goal)
            if ck not in cache[1]:
                cache[1][ck] = _walk_turns(policy, mv, by_id[au.unit_id], goal, (au.x, au.y))
            walk[(au.unit_id, key)] = cache[1][ck]
    return AllocState(t.turn, units, tuple(cities), tuple(camps), tuple(settlers), tuple(recon),
                      walk, previous)  # fmt: skip


def _recon_needs(
    policy: Any, t: Any, cities: list[CityIn], cfg: AllocatorSettings
) -> list[ReconIn]:
    """One exploration need per city, from data the turn has already read: the unread share of
    the terrain store, the settling survey's fog by site (`settling._fog`), the threat map's
    suspected camp and the barbarian sightings, and the world rankings' count of unmet civs.
    Finds (goody huts, natural wonders) have no read yet and stay 0."""
    s = policy.settings
    w = s.map_width
    store = policy._store()
    radius = 6  # A few walk turns of a scout.
    total = 3 * radius * (radius + 1) + 1  # Tiles within `radius` of a city.
    fog_of = getattr(policy, "settling_fog", None)
    fog = (fog_of() if callable(fog_of) else None) or {}
    suspect = None
    tmap = policy.threat_map
    if tmap is not None and hasattr(tmap, "suspected_camp"):
        suspect = tmap.suspected_camp()
    rankings = getattr(policy, "rankings", None)
    current = rankings.current(t.turn) if rankings is not None else None
    unmet = int(current.unmet) if current is not None else 0
    hostile_by_city = {c.city_id: bool(c.hostiles) for c in cities}
    out = []
    for c in t.cities:
        share = store.unknown_near(c.x, c.y, radius) / total if store is not None else 0.0
        sites = sum(
            1
            for (x, y), f in fog.items()
            if f.total > 0
            and f.unrevealed / f.total >= cfg.unsurveyed_share
            and hex_distance(x, y, c.x, c.y, w) <= cfg.survey_radius
        )
        suspects = int(
            suspect is not None
            and hex_distance(suspect.x, suspect.y, c.x, c.y, w) <= cfg.survey_radius
        ) + int(
            any(
                hex_distance(x, y, c.x, c.y, w) <= cfg.survey_radius
                for x, y in getattr(policy, "_sightings", {})
            )
        )
        if share <= 0 and not sites and not suspects:
            continue
        exposure = 1.0 if hostile_by_city.get(c.city_id) or suspects else 0.0
        out.append(
            ReconIn(
                f"city:{c.city_id}", c.x, c.y, min(1.0, share), sites=sites, suspects=suspects,
                unmet=unmet if share > 0 else 0, exposure=exposure,
            )
        )  # fmt: skip
    return out


def _publish_cover(policy: Any, state: AllocState, plan: Plan) -> None:
    """Hand production the plan's defence per city (issue 453). Production runs after the
    military policy in the turn, so it reads this turn's plan from the shared threat state."""
    defence = getattr(policy, "defence", None)
    if defence is not None:
        defence.cover = city_cover(state, plan, settings_for(policy))
        # Free units (spare, or a second defender at a city) could walk with a settler.
        free = {a.unit_id for a in plan.assignments if a.job in ("spare", "cover")}
        defence.map_width = policy.settings.map_width
        defence.escort_tiles = tuple((u.x, u.y) for u in state.units if u.unit_id in free)


def start_plan(policy: Any, t: Any) -> None:
    """Plan the turn before any handler acts. Never raises; stores the plan on the policy."""
    try:
        started = time.perf_counter()
        state = build_state(policy, t, getattr(policy, "_role_prev", {}))
        built = (time.perf_counter() - started) * 1000.0
        plan = allocate(state, settings_for(policy))
        _STATS.plans += 1
        _STATS.build_ms += built
        _STATS.allocator_ms += plan.elapsed_ms
        policy._role_plan = plan
        policy._role_start = plan
        _publish_cover(policy, state, plan)
    except Exception:
        policy._role_plan = None
        log.warning("role_plan failed", exc_info=True)


def replan_after_reread(policy: Any, t: Any, changed: str) -> None:
    """Re-plan the units that have not acted, after a re-read the turn already made (a stack
    split moved units). `t.acted` are the units that acted. Never raises."""
    try:
        plan = getattr(policy, "_role_plan", None)
        if plan is None:
            return
        started = time.perf_counter()
        state = build_state(policy, t, plan.keys())
        built = (time.perf_counter() - started) * 1000.0
        acted = set(t.acted) | set(t.placed)  # A unit that moved has acted.
        new = replan(state, plan, acted, (changed,), settings_for(policy))
        _STATS.replans += 1
        _STATS.build_ms += built
        _STATS.allocator_ms += new.elapsed_ms - plan.elapsed_ms
        policy._role_plan = new
        _publish_cover(policy, state, new)
        _emit(new, "replan", {})
    except Exception:
        log.warning("role_plan replan failed", exc_info=True)


def log_plan(policy: Any, t: Any, rows: list[dict[str, Any]]) -> None:
    """Log the turn's end line: the plan with what the handlers did. Never raises."""
    try:
        plan = getattr(policy, "_role_plan", None)
        if plan is None:
            return
        done = {r["u"]: r for r in rows if "u" in r}
        _emit(plan, "end", done, getattr(t, "did", {}))
        policy._role_prev = plan.keys()
        policy._role_plan = None
    except Exception:
        log.warning("role_plan line failed", exc_info=True)


def _emit(
    plan: Plan,
    phase: str,
    done: dict[int, dict[str, Any]],
    did: dict[int, list[str]] | None = None,
) -> None:
    units = []
    for a in plan.assignments:
        row: dict[str, Any] = {
            "u": a.unit_id, "job": a.job, "key": a.key, "v": a.value, "ru": a.runner_up,
            "ruv": a.runner_up_value, "kept": a.kept,
        }  # fmt: skip
        if a.unit_id in done:
            row["role"] = done[a.unit_id].get("role")
            row["act"] = done[a.unit_id].get("act")
        if did and a.unit_id in did:
            row["did"] = did[a.unit_id]  # Every action the handlers ordered for it, in order.
        units.append(row)
    line = {
        "turn": plan.turn,
        "phase": phase,
        "units": units,
        "needs": {k: asdict(v) for k, v in plan.needs.items()},
        "ms": round(plan.elapsed_ms, 2),
        "replans": plan.replans,
        "changed": list(plan.changed),
        "extra_reads": plan.extra_reads,
    }
    log.info("role_plan %s", json.dumps(line, sort_keys=True, separators=(",", ":")))
