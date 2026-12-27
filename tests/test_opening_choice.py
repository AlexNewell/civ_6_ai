"""Issue 459: the opening is a valued choice between an early military unit, a Builder and a
Settler. Numbers are from STD_T1_03 (main 7578eff and PR 455 runs): the capital at T6 (pop 2,
yields 6/5/5/3/1.6/0, one city, one unit), settler 80 in 11 turns, Slinger 35 in 5, Builder 50
in 7, route heat 50.6 (survival 0.83) at T11, camp at (63,8) needing 1 melee and 1 ranged
(strength 33)."""

from dataclasses import replace

import pytest

from civ6_ai.policies.build_value import (
    BuildValueSettings,
    DecisionInputs,
    OptionInput,
    military_terms,
    opening_choice,
    value_option,
)
from civ6_ai.policies.production import (
    ProductionContext,
    ProductionWeights,
    camp_demand_gate,
    rank_production,
)
from civ6_ai.state import ProductionChoice
from civ6_ai.state.reader import build_city
from fixtures import civ_state as fx

S = BuildValueSettings()
SLINGER = OptionInput("UNIT_SLINGER", "UNIT", 35, 5, 13.9)
WARRIOR = OptionInput("UNIT_WARRIOR", "UNIT", 40, 6, 13.8)
SETTLER = OptionInput("UNIT_SETTLER", "UNIT", 80, 11, 9.0)
BUILDER = OptionInput("UNIT_BUILDER", "UNIT", 50, 7, 5.0)
HELD_BUILDER = OptionInput("UNIT_BUILDER", "UNIT", 50, 7, 0.0)  # builder_hold_turns: score 0.


def t6(**changes):
    base = dict(
        turn=6,
        last_turn=330,
        pop=2,
        food_surplus=2.0,
        yields=(6.0, 5.0, 5.0, 3.0, 1.6, 0.0),
        num_cities=1,
        army=1,
        settler_cap=2,
        sites_ok=True,
        garrisoned=True,
        recon=1,
        scouts_built=1,
        spare_jobs=3,
    )
    return DecisionInputs(**{**base, **changes})


# Barbarians known, the camp in reach, Archery open, a hot route (PR 455's T11 trip).
PRESSED = dict(
    camp_in_reach=True,
    camp_wanted=2,
    archery_open=True,
    hostile_seen=True,
    settler_survival=0.829,
    route_heat=50.6,
)


def test_barbarians_near_with_a_camp_in_reach_and_archery_open_the_slinger_wins():
    got = opening_choice([SLINGER, WARRIOR, SETTLER, HELD_BUILDER], t6(**PRESSED))
    assert got.winner == "military" and got.military == "UNIT_SLINGER"
    assert got.values["military"] > got.values["settler"]
    terms = military_terms(SLINGER, t6(**PRESSED), S, ProductionWeights())
    assert set(terms) == {"boost", "camp", "relief"} and all(v > 0 for v in terms.values())


def test_the_slinger_beats_the_warrior_through_the_archery_boost():
    pair = opening_choice([WARRIOR, SLINGER, SETTLER], t6(**PRESSED))
    assert pair.military == "UNIT_SLINGER"
    shut = opening_choice([WARRIOR, SLINGER, SETTLER], t6(**{**PRESSED, "archery_open": False}))
    assert shut.military == "UNIT_WARRIOR" or shut.values["military"] < pair.values["military"]


def test_a_quiet_start_with_good_tiles_builds_the_builder_or_the_settler():
    quiet = t6(settler_survival=1.0)
    good_builder = OptionInput("UNIT_BUILDER", "UNIT", 50, 7, 10.0)  # Scored over the settler.
    # No camp, no hostile, no threat reading: the unit has nothing to earn.
    assert value_option(SLINGER, quiet).value is None
    got = opening_choice([SLINGER, WARRIOR, SETTLER, good_builder], quiet)
    assert got.winner == "builder" and "military" not in got.values
    assert opening_choice([SLINGER, SETTLER, HELD_BUILDER], quiet).winner == "settler"
    # Even with a camp known, no barbarian seen and no boost open, a Builder on three jobs wins.
    camp_only = t6(camp_in_reach=True, camp_wanted=2, settler_survival=1.0)
    assert opening_choice([SLINGER, SETTLER, good_builder], camp_only).winner == "builder"


def test_a_met_camp_need_stops_further_military():
    met = t6(**{**PRESSED, "camp_wanted": 0, "army": 3})
    got = opening_choice([SLINGER, SETTLER, BUILDER], met)
    open_need = opening_choice([SLINGER, SETTLER, BUILDER], t6(**{**PRESSED, "army": 3}))
    assert "camp" not in military_terms(SLINGER, met, S, ProductionWeights())
    # Without the camp the unit has less to earn.
    assert got.values["military"] < open_need.values["military"]


def test_each_unit_already_available_takes_value_off_the_unit_terms():
    one = military_terms(SLINGER, t6(**PRESSED), S, ProductionWeights())
    three = military_terms(SLINGER, t6(**{**PRESSED, "army": 3}), S, ProductionWeights())
    assert three["boost"] == pytest.approx(one["boost"] * S.unit_decay**2)
    assert three["relief"] == pytest.approx(one["relief"] * S.unit_decay**2)
    # The camp's share is by units still wanted, not decayed twice.
    assert three["camp"] == one["camp"]
    one_left = military_terms(SLINGER, t6(**{**PRESSED, "camp_wanted": 1}), S, ProductionWeights())
    assert one_left["camp"] == pytest.approx(one["camp"] * 2)


def test_a_camp_that_blocks_expansion_adds_the_unblocked_city():
    open_ = military_terms(SLINGER, t6(**PRESSED), S, ProductionWeights())
    blocked = military_terms(SLINGER, t6(**PRESSED, camp_blocks=True), S, ProductionWeights())
    assert blocked["camp"] > open_["camp"]


def test_the_settlers_value_carries_its_chance_of_arriving():
    safe = value_option(SETTLER, t6(settler_survival=1.0)).benefit
    hot = value_option(SETTLER, t6(settler_survival=0.5)).benefit
    assert hot < safe  # The exact split (citizen cost kept whole) is tested below.


# ----- the production pick and the replaced gate -----

CITY_X, CITY_Y = 10, 10


def capital():
    info = fx.city_info(
        population=2,
        food=6.0,
        production=5.0,
        gold=5.0,
        science=3.0,
        culture=1.6,
        faith=0.0,
        housing=6.0,
        food_surplus=2.0,
        districts=["DISTRICT_CITY_CENTER@10,10"],
        unimproved_resources=[],
        buildings=["PALACE"],
    )
    return build_city(info, (), set())


def menu():
    return [
        ProductionChoice("UNIT", "UNIT_SLINGER", 35, 5),
        ProductionChoice("UNIT", "UNIT_WARRIOR", 40, 6),
        ProductionChoice("UNIT", "UNIT_SETTLER", 80, 11),
        ProductionChoice("BUILDING", "BUILDING_MONUMENT", 60, 8),
    ]


def pressed_ctx(**changes):
    base = dict(
        turn=6,
        num_cities=1,
        recon=1,
        army=1,
        sites_ok=True,
        camp_units=2,
        camp_wants="any",
        camp_target=(CITY_X + 3, CITY_Y),
        hostile=8.0,
        archery_open=True,
        route_heat=50.6,
        route_turns=8.0,
    )
    return ProductionContext(**{**base, **changes})


def first(ctx, weights=None):
    return rank_production(capital(), menu(), ctx, weights or ProductionWeights())[0].item


def test_the_ranking_puts_the_slinger_first_then_restores_the_settler_when_the_need_is_met():
    ctx = pressed_ctx()
    c = capital()
    assert c.garrison_unit is not None
    assert first(ctx) == "UNIT_SLINGER"
    # The same state without the choice (the settler is held above the camp unit, issue 369).
    assert first(ctx, ProductionWeights(opening_choice=False)) == "UNIT_SETTLER"
    # The camp need met, no hostile, Archery earned: nothing for a unit to earn.
    quiet = pressed_ctx(camp_units=0, camp_target=None, hostile=0.0, archery_open=False)
    assert first(quiet) == "UNIT_SETTLER"


def test_the_opening_gate_is_a_value_in_the_opening_and_the_old_gate_after_it_or_when_asked():
    w = ProductionWeights()
    open_ctx = pressed_ctx(held_settlers=0, sites_ok=True)
    assert camp_demand_gate(open_ctx, w).camp_units == 2  # Valued in the opening.
    assert camp_demand_gate(open_ctx, w, valued=False).camp_units == 0  # Gold keeps 416.
    assert camp_demand_gate(replace(open_ctx, turn=w.opening_turns + 1), w).camp_units == 0
    assert camp_demand_gate(open_ctx, ProductionWeights(opening_choice=False)).camp_units == 0
    kept = ProductionWeights(camp_demand_when_open=True, opening_choice=False)
    assert camp_demand_gate(replace(open_ctx, turn=90), kept).camp_units == 2


def test_the_options_line_and_record_carry_each_value_and_the_winner():
    import json

    from civ6_ai.policies.build_value import decision_record, log_line
    from civ6_ai.policies.production import opening_decision, score

    ctx, c, w = pressed_ctx(), capital(), ProductionWeights()
    ranked = rank_production(c, menu(), ctx, w)
    scores = {id(o): score(o, c, ctx, w) for o in ranked}
    chosen = opening_decision(c, ranked, scores, ctx, w)
    record = json.loads(
        log_line(decision_record(c, menu(), ranked, scores, ctx, w, None, False, chosen))
    )
    assert record["opening"]["winner"] == "military"
    assert set(record["opening"]["values"]) == {"military", "settler"}
    assert record["inputs"]["camp_wanted"] == 2 and record["inputs"]["archery_open"] is True


def test_only_a_slinger_earns_the_archery_boost():
    archer = OptionInput("UNIT_ARCHER", "UNIT", 60, 8, 10.0)
    assert "boost" not in military_terms(archer, t6(**PRESSED), S, ProductionWeights())
    assert "boost" in military_terms(SLINGER, t6(**PRESSED), S, ProductionWeights())


def test_the_valued_military_winner_is_ranked_above_other_military_options():
    from civ6_ai.policies.build_value import OpeningChoice
    from civ6_ai.policies.production import apply_opening

    keep = [
        ProductionChoice("UNIT", "UNIT_SETTLER", 80, 11),
        ProductionChoice("UNIT", "UNIT_SLINGER", 35, 5),
        ProductionChoice("UNIT", "UNIT_WARRIOR", 40, 6),
    ]
    scores = {id(keep[0]): 9.0, id(keep[1]): 10.0, id(keep[2]): 15.0}
    apply_opening(keep, scores, OpeningChoice({}, "military", "UNIT_SLINGER"))
    assert scores[id(keep[1])] > scores[id(keep[2])] > scores[id(keep[0])]


def test_the_camp_credit_goes_only_to_units_that_fill_the_missing_role():
    w = ProductionWeights()
    melee_need = t6(**PRESSED, camp_wants="melee")
    ranged_need = t6(**PRESSED, camp_wants="ranged")
    assert "camp" not in military_terms(SLINGER, melee_need, S, w)  # A ranged unit cannot take it.
    assert "camp" in military_terms(WARRIOR, melee_need, S, w)
    assert "camp" not in military_terms(WARRIOR, ranged_need, S, w)
    assert "camp" in military_terms(SLINGER, ranged_need, S, w)
    assert "camp" in military_terms(WARRIOR, t6(**PRESSED, camp_wants="any"), S, w)
    assert "camp" in military_terms(SLINGER, t6(**PRESSED), S, w)  # Unknown role: credited.


def test_the_settlers_population_cost_does_not_shrink_with_a_risky_route():
    safe = value_option(SETTLER, t6(settler_survival=1.0)).benefit
    dead = value_option(SETTLER, t6(settler_survival=0.0)).benefit
    half = value_option(SETTLER, t6(settler_survival=0.5)).benefit
    assert dead < 0  # The citizen is lost whatever happens on the way.
    gross = safe - dead  # The city's yields before the survival term.
    assert half == pytest.approx(dead + gross * 0.5)


def test_an_unavailable_builder_does_not_decide_the_opening():
    ctx = pressed_ctx(sites_ok=True, builders=0, spare_jobs=3, army=1, num_cities=1)
    options = menu() + [ProductionChoice("UNIT", "UNIT_BUILDER", 50, 7)]
    c, w = capital(), ProductionWeights()
    from civ6_ai.policies.production import apply_opening, opening_decision, score

    scores = {id(o): score(o, c, ctx, w) for o in options}
    gone = frozenset({"UNIT_BUILDER"})
    chosen = opening_decision(c, options, scores, ctx, w, gone)
    assert chosen is None or "builder" not in chosen.values
    scores[id(options[-1])] = 99.0  # Even a builder scored high, once it cannot start.
    chosen = opening_decision(c, options, scores, ctx, w, gone)
    assert chosen is None or "builder" not in chosen.values
    if chosen is not None and chosen.winner:
        apply_opening(options, scores, chosen, gone)
        assert scores[id(options[-1])] == 99.0


def test_the_military_weight_scales_the_unit_and_zero_turns_it_off():
    opts = [SLINGER, SETTLER, HELD_BUILDER]
    base = opening_choice(opts, t6(**PRESSED), weights=ProductionWeights())
    assert base.winner == "military"  # The default weight 1.0 is unchanged.
    off = opening_choice(opts, t6(**PRESSED), weights=ProductionWeights(military=0.0))
    assert off.winner == "settler" and "military" not in off.values
    low = opening_choice(opts, t6(**PRESSED), weights=ProductionWeights(military=0.1))
    assert low.winner == "settler"
    gain = value_option(SLINGER, t6(**PRESSED), weights=ProductionWeights(military=0.5)).benefit
    full = value_option(SLINGER, t6(**PRESSED), weights=ProductionWeights()).benefit
    assert gain == pytest.approx(full * 0.5)


def test_a_builder_valued_from_farm_and_mine_tiles_can_win_the_opening():
    # STD_T1_04: no Builder yet, no resource unimproved, so it was never valued (issue 490).
    quiet = t6(spare_jobs=None, settler_survival=1.0)
    builder = OptionInput("UNIT_BUILDER", "UNIT", 50, 7, 10.0)
    assert opening_choice([SLINGER, SETTLER, builder], quiet).values.get("builder") is None
    got = opening_choice([SLINGER, SETTLER, builder], replace(quiet, farm_mine_tiles=6))
    assert got.winner == "builder" and "builder" in got.values


def test_the_civilian_candidate_is_the_better_valued_of_builder_and_settler():
    # Issue 490 v2 (STD_T1_04 T10): the Settler had the higher policy score (10.8) but the
    # Builder the higher value (3.4 vs -1.5); the Builder must stand for the civilian side.
    inputs = t6(spare_jobs=3)
    settler_first = replace(SETTLER, score=10.8)
    chosen = opening_choice([settler_first, BUILDER, SLINGER], inputs, S)
    builder_v = value_option(BUILDER, inputs, S).value
    settler_v = value_option(settler_first, inputs, S).value
    assert builder_v is not None and settler_v is not None and builder_v > settler_v
    assert chosen.civil == "UNIT_BUILDER"


def test_a_winning_builder_is_ranked_above_a_trader_and_the_settler():
    # Issue 490 v2 (STD_T1_04 T19): the Builder won the opening but the Trader was built.
    from civ6_ai.policies.build_value import OpeningChoice
    from civ6_ai.policies.production import apply_opening

    keep = [
        ProductionChoice("UNIT", "UNIT_TRADER", 40, 6),
        ProductionChoice("UNIT", "UNIT_BUILDER", 50, 7),
        ProductionChoice("UNIT", "UNIT_SETTLER", 80, 11),
        ProductionChoice("UNIT", "UNIT_SCOUT", 30, 4),
    ]
    scores = {id(keep[0]): 7.0, id(keep[1]): 6.7, id(keep[2]): 10.0, id(keep[3]): 12.0}
    apply_opening(keep, scores, OpeningChoice({}, "builder", None, civil="UNIT_BUILDER"))
    assert scores[id(keep[1])] > scores[id(keep[0])]
    assert scores[id(keep[1])] > scores[id(keep[2])]
    assert scores[id(keep[3])] == 12.0  # A scout keeps its own rule.
