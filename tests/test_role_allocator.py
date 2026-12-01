"""Tests for the role allocator (issue 448, slice 1): value functions, hysteresis, re-planning, the
camp need from guards, and a replay of PR 445's STD_T1_03 T56-T64 (fixture from its logs)."""

import json
import math
from dataclasses import replace
from pathlib import Path

import role_plan_report as rpr
from civ6_ai.role_allocator import (
    AllocatorSettings,
    AllocState,
    CampIn,
    CityIn,
    GuardIn,
    HostileIn,
    ReconIn,
    SettlerIn,
    UnitIn,
    allocate,
    camp_fight_turns,
    camp_key,
    camp_need,
    city_key,
    defence_value,
    fighter,
    heal_value,
    replan,
    scout_value,
    significance,
)
from civ6_ai.state.reader import hex_distance

S = AllocatorSettings()
FIXTURE = Path(__file__).parent / "fixtures" / "role_allocator_std_t1_03_t56_t64.json"


def archer(uid, x=0, y=0, hp=100):
    return UnitIn(uid, "UNIT_ARCHER", hp, 100, x, y, 2.0, 15, 25)


def warrior(uid, x=0, y=0, hp=100):
    return UnitIn(uid, "UNIT_WARRIOR", hp, 100, x, y, 2.0, 20, 0)


def walks(units, targets):
    """Walk turns by hex distance over moves (a test stand-in for the movement service)."""
    return {
        (u.unit_id, k): float(math.ceil(hex_distance(u.x, u.y, x, y, None) / max(1.0, u.moves)))
        for u in units
        for k, (x, y) in targets.items()
    }


# ----- value functions -----


def test_calm_city_is_worth_only_the_hold_floor():
    calm = CityIn(1, 0, 0, net=0.0)
    assert defence_value(calm, 0, S) == S.hold_floor
    assert defence_value(calm, 1, S) == 0.0


def test_defence_value_follows_net_and_falls_per_defender_given():
    hot = CityIn(1, 0, 0, net=10.0, hostile_turns=1.0)
    first, second, third = (defence_value(hot, k, S) for k in range(3))
    assert first == S.hold_floor + 10.0 * S.threat_weight
    assert second == 10.0 * S.relief and third == 10.0 * S.relief**2
    assert first > second > third


def test_defence_value_discounts_a_far_hostile_and_ignores_one_out_of_reach():
    near = CityIn(1, 0, 0, net=10.0, hostile_turns=1.0)
    far = replace(near, hostile_turns=4.0)
    out = replace(near, hostile_turns=S.reach_turns + 1)
    assert defence_value(far, 0, S) < defence_value(near, 0, S)
    assert defence_value(out, 0, S) == S.hold_floor


def test_defence_value_caps_the_net():
    assert defence_value(CityIn(1, 0, 0, net=500.0), 0, S) == S.hold_floor + S.net_cap


def test_heal_value_only_below_the_threshold_and_grows_with_damage():
    assert heal_value(warrior(1, hp=80), S) is None
    assert heal_value(warrior(1, hp=40), S) > heal_value(warrior(1, hp=60), S) > 0


def test_scout_value_follows_unread_share_and_what_the_area_holds_and_decays():
    need = ReconIn("city:1", 0, 0, 0.5)
    assert scout_value(need, [], warrior(1), S) == S.scout_weight * 0.5
    rich = ReconIn("city:1", 0, 0, 0.5, sites=2, suspects=1, finds=1, unmet=1)
    assert scout_value(rich, [], warrior(1), S) > scout_value(need, [], warrior(1), S)
    read = ReconIn("city:1", 0, 0, 0.1)
    assert (
        scout_value(read, [], warrior(1), S) < S.hold_floor < scout_value(need, [], warrior(1), S)
    )


def test_a_ranged_unit_scouts_worse_alone_and_a_mixed_pair_earns_a_bonus_where_hostiles_roam():
    need = ReconIn("city:1", 0, 0, 0.5, exposure=1.0)
    slinger = UnitIn(9, "UNIT_SLINGER", 100, 100, 0, 0, 2.0, 5, 15)
    assert scout_value(need, [], slinger, S) < scout_value(need, [], warrior(1), S)
    assert scout_value(need, [warrior(1)], slinger, S) > scout_value(need, [slinger], slinger, S)
    calm = replace(need, exposure=0.0)
    assert scout_value(need, [warrior(1)], slinger, S) > scout_value(calm, [warrior(1)], slinger, S)


def test_a_recon_hostile_barely_counts_as_a_threat():
    scout = HostileIn(10.0, recon=True)
    fighter_ = HostileIn(20.0)
    only_scout = CityIn(1, 0, 0, net=17.9, hostile_turns=1.0, hostiles=(scout,))
    real = replace(only_scout, hostiles=(fighter_,))
    assert significance(only_scout, S) == S.recon_weight
    assert significance(real, S) == 1.0
    assert defence_value(only_scout, 0, S) < S.hold_floor + 2.0 < defence_value(real, 0, S)


# ----- the camp's need, once, from its guards -----


def test_camp_need_depends_on_guards_not_on_any_force():
    guards = (GuardIn(25), GuardIn(25))
    need = camp_need(guards, S)
    assert (need.turns, need.melee, need.ranged) == (8, 1, 2)  # PR 445's STD_T1_03 reading.
    assert camp_need(guards, S) == need
    assert camp_need((GuardIn(25),), S).units <= need.units  # Fewer guards, no larger need.


def test_empty_camp_needs_the_minimum_force():
    assert camp_need((), S).units == S.camp_min_units


def test_rounds_model_more_units_clear_faster_and_one_warrior_cannot():
    guards = (GuardIn(25), GuardIn(25))
    one = camp_fight_turns([fighter(warrior(1))], guards, S)
    three = camp_fight_turns([fighter(archer(1)), fighter(archer(2)), fighter(warrior(3))],
                             guards, S)  # fmt: skip
    assert one is None and three is not None and three <= S.camp_max_turns
    assert camp_fight_turns([], guards, S) is None
    assert camp_fight_turns([], (), S) == 0


# ----- assignment -----


def camp_state(units, cities, previous=None, camp=None, turn=1):
    camp = camp or CampIn(10, 0, (GuardIn(25), GuardIn(25)), city_distance=5, barbarians=2)
    targets = {city_key(c): (c.x, c.y) for c in cities} | {camp_key(camp): (camp.x, camp.y)}
    return AllocState(turn, tuple(units), tuple(cities), (camp,), walk=walks(units, targets),
                      previous=previous or {})  # fmt: skip


def test_every_unit_gets_a_job_with_a_runner_up_and_both_values():
    units = [warrior(1, 0, 0), archer(2, 1, 0), archer(3, 2, 0)]
    plan = allocate(camp_state(units, [CityIn(1, 0, 0)]))
    assert {a.unit_id for a in plan.assignments} == {1, 2, 3}
    for a in plan.assignments:
        assert a.job and a.key and a.runner_up
        assert isinstance(a.value, float) and isinstance(a.runner_up_value, float)
    assert plan.extra_reads == 0 and plan.elapsed_ms >= 0.0


def test_a_calm_citys_units_go_to_a_worthwhile_camp_when_nothing_can_reach_it():
    city = CityIn(1, 0, 0)
    units = [warrior(1, 0, 0), archer(2, 0, 0), archer(3, 0, 0)]
    by = allocate(camp_state(units, [city])).by_unit()
    assert by[2].job == by[3].job == "mission"


def test_a_threatened_city_keeps_its_last_defender_whatever_the_camp_is_worth():
    rich = CampIn(10, 0, (GuardIn(25),) * 3, city_distance=1, blocks_expansion=True, barbarians=6)
    city = CityIn(1, 0, 0, net=5.5, hostile_turns=1.0)
    plan = allocate(camp_state([archer(1, 0, 0)], [city], camp=rich))
    assert plan.by_unit()[1].key == city_key(city)


def test_a_net_zero_citys_only_defender_is_released_to_a_worthwhile_camp():
    plan = allocate(camp_state([archer(1, 0, 0), archer(2, 1, 0)], [CityIn(1, 0, 0)]))
    assert [a.job for a in plan.assignments] == ["mission", "mission"]


def test_more_defenders_come_to_a_city_under_pressure_with_diminishing_value():
    city = CityIn(1, 0, 0, net=20.0, hostile_turns=1.0)
    units = [warrior(i, 0, 0) for i in range(1, 5)]
    plan = allocate(camp_state(units, [city]))
    jobs = sorted(a.job for a in plan.assignments)
    assert jobs.count("defend") == 1 and jobs.count("cover") >= 2
    values = sorted((a.value for a in plan.assignments), reverse=True)
    assert values[0] >= values[-1]


def test_a_hurt_unit_heals():
    plan = allocate(camp_state([archer(1, 0, 0, hp=40)], [CityIn(1, 0, 0)]))
    assert plan.by_unit()[1].job == "heal"


def test_a_hurt_unit_adds_nothing_to_the_mission():
    camp = CampIn(3, 0, (GuardIn(25),), city_distance=3)
    state = camp_state([archer(1, 3, 0, hp=55)], [], camp=camp)
    plan = allocate(replace(state, units=(archer(1, 3, 0, hp=72),)))
    # At 72% it is not offered healing; at 55% it adds nothing to the mission.
    assert plan.by_unit()[1].job in {"mission", "spare"}
    low = allocate(state)
    assert low.by_unit()[1].job == "heal"


def test_unreachable_jobs_are_not_offered():
    units = [archer(1, 0, 0)]
    state = camp_state(units, [])
    walk = dict(state.walk)
    walk[(1, "camp:10,0")] = None
    plan = allocate(replace(state, walk=walk))
    assert plan.by_unit()[1].key == "spare"


def test_a_settler_is_escorted_by_one_unit_by_route_threat():
    settler = SettlerIn(9, 1, 0, route_threat=6.0)
    units = [warrior(1, 0, 0), warrior(2, 5, 0)]
    targets = {"settler:9": (1, 0)}
    state = AllocState(1, tuple(units), settlers=(settler,), walk=walks(units, targets))
    plan = allocate(state)
    assert [a.job for a in plan.assignments].count("escort") == 1
    assert plan.by_unit()[1].job == "escort"  # The nearer one: less walking.


def test_scouts_go_to_unread_ground_near_a_city():
    units = [warrior(1, 0, 0)]
    recon = ReconIn("city:1", 3, 0, 0.8)
    state = AllocState(1, tuple(units), recon=(recon,), walk=walks(units, {"recon:city:1": (3, 0)}))
    assert allocate(state).by_unit()[1].job == "scout"


# ----- the opening: STD_T1_03 T9-T11 (PR 449 live, owner's review) -----


def opening(net=0.0, hostiles=(), unread=0.6, turns=1.0):
    """Warrior and Slinger in one city at (59,10) with unread ground around it."""
    city = CityIn(65536, 59, 10, net=net, hostile_turns=turns if hostiles else None,
                  hostiles=tuple(hostiles))  # fmt: skip
    warrior_ = UnitIn(131073, "UNIT_WARRIOR", 100, 100, 59, 10, 2.0, 20, 0)
    slinger = UnitIn(196608, "UNIT_SLINGER", 100, 100, 59, 10, 2.0, 5, 15)
    recon = ReconIn("city:65536", 59, 10, unread, exposure=0.3 if hostiles else 0.0)
    units = (warrior_, slinger)
    walk = walks(units, {city_key(city): (59, 10), "recon:city:65536": (60, 9)})
    return AllocState(10, units, (city,), recon=(recon,), walk=walk), warrior_, slinger


def test_opening_with_no_threat_both_units_explore():
    state, w, sl = opening()
    by = allocate(state).by_unit()
    assert by[w.unit_id].job == "scout" and by[sl.unit_id].job == "scout"  # As a pair.


def test_opening_if_one_must_hold_it_is_the_slinger_never_the_warrior():
    state, w, sl = opening(unread=0.4)  # Little left to explore: one scout is enough.
    by = allocate(state).by_unit()
    assert by[w.unit_id].job == "scout"
    assert by[sl.unit_id].job == "defend"


def test_a_lone_barbarian_scout_in_sight_does_not_flip_both_to_defence():
    # T11: the map read net 17.9 with two hostiles near. Here both are recon units.
    scouts = [HostileIn(10.0, recon=True), HostileIn(10.0, recon=True)]
    state, w, sl = opening(net=17.9, hostiles=scouts)
    plan = allocate(state)
    assert [a.job for a in plan.assignments].count("scout") >= 1
    assert plan.by_unit()[w.unit_id].job == "scout"


def test_a_real_attacker_in_reach_makes_the_sturdier_unit_defend():
    state, w, sl = opening(net=17.9, hostiles=[HostileIn(20.0)])
    by = allocate(state).by_unit()
    assert by[w.unit_id].job == "defend"
    assert by[sl.unit_id].job in {"cover", "defend"}
    assert by[w.unit_id].value >= by[sl.unit_id].value


# ----- hysteresis -----


def test_a_unit_keeps_its_previous_job_unless_the_best_beats_it_by_the_margin():
    city = CityIn(1, 0, 0)
    camp = CampIn(10, 0, (GuardIn(25),), city_distance=5, barbarians=1)
    units = [archer(1, 0, 0)]
    fresh = allocate(camp_state(units, [city], camp=camp))
    best = fresh.by_unit()[1]
    assert best.key == "camp:10,0"
    # The mission leads the hold by `best.value - hold_floor`. Prefer the city by less than that:
    held = allocate(camp_state(units, [city], previous={1: city_key(city)}, camp=camp),
                    replace(S, stick_bonus=(best.value - best.runner_up_value) + 0.1))  # fmt: skip
    assert held.by_unit()[1].key == city_key(city) and held.by_unit()[1].kept
    freed = allocate(camp_state(units, [city], previous={1: city_key(city)}, camp=camp),
                     replace(S, stick_bonus=(best.value - best.runner_up_value) - 0.1))  # fmt: skip
    assert freed.by_unit()[1].key == "camp:10,0" and not freed.by_unit()[1].kept


def test_a_second_run_on_the_same_state_with_its_own_plan_changes_nothing():
    units = [warrior(1, 0, 0), archer(2, 1, 0), archer(3, 2, 0), archer(4, 0, 1)]
    state = camp_state(units, [CityIn(1, 0, 0)])
    first = allocate(state)
    second = allocate(replace(state, previous=first.keys()))
    assert second.keys() == first.keys()


# ----- re-planning inside the turn -----


def test_replan_keeps_acted_units_and_reassigns_only_the_rest():
    city = CityIn(1, 0, 0)
    units = [warrior(1, 0, 0), archer(2, 0, 0), archer(3, 0, 0), archer(4, 0, 0)]
    state = camp_state(units, [city])
    plan = allocate(state)
    acted = {2}
    # A barbarian appears: the city is now under heavy pressure.
    hot = replace(state, cities=(replace(city, net=25.0, hostile_turns=1.0),))
    new = replan(hot, plan, acted, ("barbarian revealed",))
    old, now = plan.by_unit(), new.by_unit()
    assert now[2].key == old[2].key and now[2].kept  # Acted: untouched.
    unacted = [u for u in (1, 3, 4)]
    assert any(now[u].key != old[u].key for u in unacted)  # Others follow the new threat.
    assert any(now[u].key == city_key(city) for u in unacted)
    assert new.replans == 1 and new.changed == ("barbarian revealed",) and new.extra_reads == 0
    assert new.elapsed_ms >= plan.elapsed_ms


def test_replan_counts_acted_units_toward_the_job_they_hold():
    city = CityIn(1, 0, 0, net=10.0, hostile_turns=1.0)
    units = [warrior(1, 0, 0), warrior(2, 0, 0)]
    state = camp_state(units, [city])
    plan = allocate(state)
    new = replan(state, plan, {1})
    # Unit 1 acted as the city's defender; unit 2 is then the cover, not a second defender.
    by = new.by_unit()
    if by[1].key == city_key(city):
        assert by[1].job == "defend" and by[2].job != "defend"


def test_replan_twice_counts_two():
    state = camp_state([warrior(1)], [CityIn(1, 0, 0)])
    plan = allocate(state)
    again = replan(state, replan(state, plan, set()), set())
    assert again.replans == 2


# ----- replay of PR 445's STD_T1_03, T56-T64 -----


def replay():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cx = data["camp"]
    camp = CampIn(cx["x"], cx["y"], tuple(GuardIn(float(g)) for g in cx["guards"]),
                  cx["city_distance"], False, len(cx["guards"]))  # fmt: skip
    previous: dict[int, str] = {}
    for turn in data["turns"]:
        units = tuple(
            UnitIn(u["id"], "UNIT_" + u["type"], u["hp"], 100, u["x"], u["y"], u["mv"] or 2.0,
                   u["cs"], u["rs"]) for u in turn["units"]
        )  # fmt: skip
        cities = tuple(
            CityIn(c["id"], c["x"], c["y"], c["net"], 2.0 if c["net"] > 0 else None)
            for c in turn["cities"]
        )
        targets = {city_key(c): (c.x, c.y) for c in cities} | {camp_key(camp): (camp.x, camp.y)}
        state = AllocState(turn["turn"], units, cities, (camp,), walk=walks(units, targets),
                           previous=previous)  # fmt: skip
        plan = allocate(state)
        previous = plan.keys()
        yield turn, cities, plan


def test_fixture_covers_six_units_and_net_up_to_27_8():
    turns = list(replay())
    assert [t["turn"] for t, _, _ in turns][0] == 56 and turns[-1][0]["turn"] == 64
    assert len(turns[-1][0]["units"]) == 6
    nets = {c.net for _, cities, _ in turns for c in cities}
    assert min(nets) == 0.0 and max(nets) == 27.8 and 4.3 in nets


def test_replay_sends_at_least_two_units_to_the_mission_every_turn():
    for turn, _, plan in replay():
        missions = [a for a in plan.assignments if a.job == "mission"]
        assert len(missions) >= 2, f"T{turn['turn']}: {len(missions)} on the mission"


def test_replay_never_takes_the_last_defender_of_a_city_over_net_5():
    for turn, cities, plan in replay():
        by = plan.by_unit()
        for city in cities:
            if city.net <= 5.0:
                continue
            here = [u for u in turn["units"] if (u["x"], u["y"]) == (city.x, city.y)]
            if not here:
                continue
            staying = [u for u in here if by[u["id"]].key == city_key(city)]
            assert staying, f"T{turn['turn']}: city {city.city_id} (net {city.net}) emptied"


def test_replay_matches_the_need_computed_once_from_the_guards():
    needs = {p.needs["camp:55,7"] for _, _, p in replay()}
    assert len(needs) == 1  # The same each turn: it never depended on the drafted force.


def test_replay_is_fast():
    assert max(p.elapsed_ms for _, _, p in replay()) < 50.0


# ----- the report script -----


def plan_line(turn, units):
    row = {"turn": turn, "phase": "end", "units": units, "ms": 0.4, "replans": 0}
    return f"2026-12-01 10:00:00,000 civ6_ai.role_plan INFO role_plan {json.dumps(row)}"


def roles_line(turn, units):
    row = {"turn": turn, "units": units}
    return f"2026-12-01 10:00:00,000 civ6_ai.unit_roles INFO military_roles {json.dumps(row)}"


def test_report_counts_missions_released_held_and_taken(tmp_path, capsys):
    plan_units = [
        {"u": 1, "job": "mission", "key": "camp:1,1"},
        {"u": 2, "job": "mission", "key": "camp:1,1"},
        {"u": 3, "job": "defend", "key": "city:1"},
        {"u": 4, "job": "mission", "key": "camp:1,1"},
    ]
    role_units = [
        {"u": 1, "role": "camp"},
        {"u": 2, "role": "garrison", "city": {"net": None}},  # Calm: released.
        {"u": 3, "role": "garrison", "city": {"net": 0.0}},  # Held at a calm city.
        {"u": 4, "role": "cover", "city": {"net": 9.0}},  # Taken from a city over 5.
    ]
    log = tmp_path / "run_bot.log"
    log.write_text("\n".join([plan_line(60, plan_units), roles_line(60, role_units)]),
                   encoding="utf-8")  # fmt: skip
    plans, roles = rpr.read_lines(log)
    row = rpr.turn_row(plans[60], roles[60], 5.0)
    assert (row["mission"], row["mission_on_camp"]) == (3, 1)
    assert (row["released"], row["held"], row["taken"]) == (1, 1, 1)
    rpr.report(str(tmp_path / "run"), None, None, 5.0)
    assert "mission >= 2 on 1" in capsys.readouterr().out


def test_report_says_not_measured_without_role_plan_lines(tmp_path, capsys):
    (tmp_path / "old_bot.log").write_text(roles_line(1, []), encoding="utf-8")
    rpr.report(str(tmp_path / "old"), None, None, 5.0)
    assert "not measured" in capsys.readouterr().out


# ----- the adapter's scout inputs, from data the turn already read -----


class _Store:
    def __init__(self, unknown):
        self.unknown = unknown

    def unknown_near(self, x, y, radius):
        return self.unknown


def _scout_policy(unknown=0, fog=None, suspect=None, sightings=None, unmet=None, turn=5):
    from types import SimpleNamespace as NS

    rankings = None
    if unmet is not None:
        rankings = NS(current=lambda t: NS(unmet=unmet))
    tmap = NS(suspected_camp=lambda: suspect)
    return NS(
        settings=NS(map_width=None), _store=lambda: _Store(unknown), threat_map=tmap,
        settling_fog=(lambda: fog or {}), _sightings=sightings or {}, rankings=rankings,
    )  # fmt: skip


def _need(policy):
    from types import SimpleNamespace as NS

    from civ6_ai.role_plan import _recon_needs

    t = NS(turn=5, cities=[NS(city_id=1, x=10, y=10)])
    out = _recon_needs(policy, t, [CityIn(1, 10, 10)], S)
    return out[0] if out else None


def _worth(need):
    return scout_value(need, [], warrior(1), S) if need else 0.0


def test_each_scout_input_moves_the_scout_value():
    from civ6_ai.state.reader import FogCount

    base = _need(_scout_policy(unknown=30))
    assert base is not None and base.sites == base.suspects == base.unmet == 0
    fog = {(12, 10): FogCount(12, 10, 10, 8, 2, 0, 0)}  # 80% of its far side unread, near.
    far = {(40, 10): FogCount(40, 10, 10, 8, 2, 0, 0)}  # Far from the city: not this need.
    read = {(12, 10): FogCount(12, 10, 10, 1, 9, 0, 0)}  # Surveyed: counts for nothing.

    sites = _need(_scout_policy(unknown=30, fog=fog))
    assert sites.sites == 1 and _worth(sites) > _worth(base)
    assert _need(_scout_policy(unknown=30, fog=far)).sites == 0
    assert _need(_scout_policy(unknown=30, fog=read)).sites == 0
    from civ6_ai.threat_map import Suspect

    sus = Suspect(13, 10, 3, 2, 1, (10, 10))
    camp = _need(_scout_policy(unknown=30, suspect=sus))
    assert camp.suspects == 1 and camp.exposure == 1.0 and _worth(camp) > _worth(base)
    seen = _need(_scout_policy(unknown=30, sightings={(12, 12): 4}))
    assert seen.suspects == 1 and _worth(seen) > _worth(base)
    met = _need(_scout_policy(unknown=30, unmet=2))
    assert met.unmet == 2 and _worth(met) > _worth(base)
    assert _need(_scout_policy(unknown=30, unmet=0)).unmet == 0
    more = _need(_scout_policy(unknown=60))
    assert _worth(more) > _worth(base)  # Less read, more to find.
    assert _need(_scout_policy(unknown=0)) is None  # Everything read: nothing to explore.


# ----- T60 and T66 of the PR 449 live run: every unit scouted, none joined the camp -----

LIVE = Path(__file__).parent / "fixtures" / "role_allocator_std_t1_03_t60_t66.json"
STATS = {"WARRIOR": (20, 0), "ARCHER": (15, 25)}


def live_plans(settings=S):
    data = json.loads(LIVE.read_text(encoding="utf-8"))
    c = data["camp"]
    camp = CampIn(c["x"], c["y"], tuple(GuardIn(float(g)) for g in c["guards"]), c["city_distance"],
                  False, len(c["guards"]))  # fmt: skip
    for turn in data["turns"]:
        units = tuple(
            UnitIn(u["id"], "UNIT_" + u["type"], u["hp"], 100, u["x"], u["y"], u["mv"],
                   *STATS[u["type"]]) for u in turn["units"]
        )  # fmt: skip
        cities = tuple(CityIn(x["id"], x["x"], x["y"]) for x in turn["cities"])
        settlers = tuple(
            SettlerIn(x["id"], x["x"], x["y"], x["route_threat"]) for x in turn["settlers"]
        )
        recon = tuple(
            ReconIn(f"city:{x.city_id}", x.x, x.y, 0.4, sites=2, suspects=1, unmet=2, exposure=0.3)
            for x in cities
        )
        targets = (
            {city_key(x): (x.x, x.y) for x in cities}
            | {camp_key(camp): (camp.x, camp.y)}
            | {f"settler:{x.settler_id}": (x.x, x.y) for x in settlers}
            | {f"recon:{r.key}": (r.x, r.y) for r in recon}
        )
        state = AllocState(turn["turn"], units, cities, (camp,), settlers, recon,
                           walks(units, targets))  # fmt: skip
        yield turn["turn"], allocate(state, settings)


def test_live_t60_t66_send_at_least_two_units_to_the_mission():
    for turn, plan in live_plans():
        missions = [a for a in plan.assignments if a.job == "mission"]
        assert len(missions) >= 2, f"T{turn}: {[(a.unit_id, a.key) for a in plan.assignments]}"


def test_live_t60_t66_at_most_one_scout_per_area():
    for turn, plan in live_plans():
        keys = [a.key for a in plan.assignments if a.job == "scout"]
        assert all(keys.count(k) <= 1 for k in keys), f"T{turn}: {keys}"


def test_scouting_fades_with_the_game_turn_and_is_capped():
    need = ReconIn("city:1", 0, 0, 1.0, sites=3, suspects=2, finds=2, unmet=1)
    early, late = (scout_value(need, [], warrior(1), S, t) for t in (10, 90))
    assert early == S.scout_cap and late < early / 2
    assert scout_value(need, [warrior(2)], warrior(1), S, 10) < early
    two = [warrior(2), warrior(3)]
    assert scout_value(need, two, warrior(1), S, 10) < 0.1 * early


# ----- Codex review findings on PR 449 -----


def test_a_units_mission_value_is_refreshed_when_a_complementary_force_joins():
    # Codex 4758836610: three Archers and a Warrior, a city at net 2, a camp of two guards.
    camp = CampIn(5, 0, (GuardIn(30), GuardIn(25)), city_distance=5)
    city = CityIn(1, 0, 0, net=2.0, hostile_turns=1.0)
    units = [archer(1, 2, 0), archer(2, 2, 0), warrior(4, 2, 0)]
    plan = allocate(camp_state(units, [city], camp=camp))
    # Alone the Warrior adds nothing to the camp (it would cover the city); after the Archers
    # join, it completes the force.
    assert sorted(plan.on(camp_key(camp))) == [1, 2, 4]


def test_replan_survives_a_fixed_units_target_being_removed():
    # Codex 4759106353: the camp a unit acted on is gone.
    camp = CampIn(10, 0, (GuardIn(25),), city_distance=5)
    state = camp_state([archer(1, 0, 0), archer(2, 0, 0)], [CityIn(1, 0, 0)], camp=camp)
    plan = allocate(state)
    assert plan.by_unit()[1].key == camp_key(camp)
    new = replan(replace(state, camps=()), plan, {1})
    assert {a.unit_id for a in new.assignments} == {1, 2}
    assert new.by_unit()[1].job == "spare"  # Its job is void; it has acted.


def test_a_dead_fighter_is_not_a_guards_target():
    # Codex 4759595992: two Archers and two 50 HP Warriors against four strength-20 guards.
    force = [fighter(archer(1)), fighter(archer(2)), fighter(warrior(3, hp=50)),
             fighter(warrior(4, hp=50))]  # fmt: skip
    assert camp_fight_turns(force, (GuardIn(20),) * 4, S) == 14


def test_the_live_adapter_keeps_an_unreachable_route_unreachable():
    # Codex 4758836630: the movement service says None; the policy's hex fallback must not hide it.
    from types import SimpleNamespace as NS

    from civ6_ai.role_plan import _walk_turns

    mv = NS(walk_turns=lambda start, goal, moves: None)
    pol = NS(_walk_turns=lambda unit, goal, here: 3)
    unit = NS(max_moves=2.0)
    assert _walk_turns(pol, mv, unit, (5, 5), (0, 0)) is None
    mv2 = NS(walk_turns=lambda start, goal, moves: 4)
    assert _walk_turns(pol, mv2, unit, (5, 5), (0, 0)) == 4.0
    assert _walk_turns(pol, None, unit, (5, 5), (0, 0)) == 3.0  # No terrain: the hex estimate.


def test_a_settler_with_a_reserved_escort_gets_no_escort_job():
    # Codex 4759903590: settling already reserved the escort; the allocator must not add a job.
    from types import SimpleNamespace as NS

    from civ6_ai.role_plan import settlers_needing_escort

    def u(uid, kind, x, y, combat):
        return NS(unit_id=uid, unit_type=kind, x=x, y=y, is_combat=combat)

    settler = u(9, "UNIT_SETTLER", 5, 5, False)
    far = u(10, "UNIT_SETTLER", 40, 5, False)
    escort = u(1, "UNIT_WARRIOR", 5, 5, True)
    scout = u(2, "UNIT_SCOUT", 6, 5, True)
    free = u(3, "UNIT_WARRIOR", 6, 6, True)  # In the pool: not reserved.
    t = NS(units=[settler, far, escort, scout, free], reserved={1, 2})
    assert [x.unit_id for x in settlers_needing_escort(t, None)] == [10]  # Scouts do not escort.
    t2 = NS(units=[settler, escort], reserved=set())
    assert [x.unit_id for x in settlers_needing_escort(t2, None)] == [9]  # Not reserved: needs one.
    one = NS(units=[settler, u(11, "UNIT_SETTLER", 6, 5, False), escort], reserved={1})
    assert len(settlers_needing_escort(one, None)) == 1  # One escort covers one settler.
