"""Issue 461: in a threatened city a defender is valued by the threat it meets, net of the defence
the role plan assigned, on the settler's and the Builder's scale; and the two open findings of
PR 460 (gross yields for settler relief, the opening recomputed when its winner is refused).

The fixture is STD_T1_03 Constantinople T11 to T36 (PR 463's exploring run): army 2 to 6, hostiles
near 1 to 3, a settler about 6 after its survival share (0.54 to 0.85), and the hand-set military
scores won every turn."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from civ6_ai.policies.build_value import (
    BuildValueSettings,
    DecisionInputs,
    OptionInput,
    military_terms,
    opening_choice,
    options_from_record,
    settings_for,
    threat_term,
    unmet_share,
    value_option,
)
from civ6_ai.policies.production import (
    ProductionContext,
    ProductionWeights,
    choose_for_city,
    opening_decision,
    rank_production,
    score,
)
from civ6_ai.state import ProductionChoice
from civ6_ai.state.reader import build_city
from fixtures import civ_state as fx

S = BuildValueSettings()
W = ProductionWeights()
RECORDS = json.loads(
    (Path(__file__).parent / "fixtures" / "threat_choice_std_t1_03.json").read_text("utf-8")
)
BY_TURN = {r["turn"]: r for r in RECORDS}
WARRIOR = OptionInput("UNIT_WARRIOR", "UNIT", 40, 5, 12.0)
SLINGER = OptionInput("UNIT_SLINGER", "UNIT", 35, 5, 11.5)
SETTLER = OptionInput("UNIT_SETTLER", "UNIT", 80, 11, 6.0)


def choice(turn: int, **changes):
    record = BY_TURN[turn]
    inputs = replace(DecisionInputs.from_dict(record["inputs"]), **changes)
    return opening_choice(options_from_record(record), inputs, S, W)


# ----- the fixture: Constantinople T11-T36 -----


def test_the_settler_wins_once_the_assigned_defence_covers_the_threat():
    winners = {t: choice(t).winner for t in BY_TURN}
    # T16: three defenders assigned, 2.7 of 8 left over: the settler (value -2.1) beats the
    # defender (-3.1); main's hand-set scores put a Warrior at 12.9 over the settler's 6.6.
    assert winners[16] == "settler"
    assert winners[16] == "settler" and min(t for t, w in winners.items() if w == "settler") <= 24
    assert winners[27] == "settler" and winners[31] == "settler" and winners[36] == "settler"


def test_a_threat_the_assigned_defence_does_not_meet_still_wins_the_defender():
    # T11 (2 assigned, 4.6 of 8 left, net 80) and T24 (3 hostiles, 4.3 left): the defender's value
    # is above the settler's, and is the larger the more is left unmet.
    assert choice(11).winner == "military" and choice(24).winner == "military"
    covered = choice(16)
    assert covered.values["military"] < choice(11).values["military"]


def test_a_city_with_nothing_assigned_values_its_defender_whole():
    base = DecisionInputs.from_dict(BY_TURN[16]["inputs"])
    met = threat_term(WARRIOR, base, S, W)
    short = threat_term(WARRIOR, replace(base, assigned_defence=0), S, W)
    assert unmet_share(replace(base, assigned_defence=0), S) == 1.0
    assert short > 10 * met  # An order of magnitude more, as a value, not a rule.
    # With the settler available and no cover, the defender wins by value.
    pair = opening_choice(
        [WARRIOR, SLINGER, SETTLER],
        replace(base, assigned_defence=0, reachable_residual=None),
        S,
        W,
    )
    assert pair.winner == "military" and pair.threatened


def test_diminishing_returns_the_defender_value_falls_to_nothing_as_the_need_is_met():
    base = DecisionInputs.from_dict(BY_TURN[24]["inputs"])
    values = [
        threat_term(WARRIOR, replace(base, reachable_residual=r), S, W)
        for r in (7.0, 4.0, 2.0, 0.0)
    ]
    assert values == sorted(values, reverse=True) and values[-1] == 0.0
    assert values[0] > values[1] > values[2] > 0


def test_a_bigger_unit_meets_more_of_the_need_but_never_more_than_all_of_it():
    base = DecisionInputs.from_dict(BY_TURN[24]["inputs"])
    spear = OptionInput("UNIT_SPEARMAN", "UNIT", 65, 5, 5.0)
    assert threat_term(spear, base, S, W) > threat_term(WARRIOR, base, S, W)
    tiny = replace(base, reading={**base.reading, "threat": 5.0})
    # The need is smaller than either unit: both meet all of it, so strength adds nothing.
    only = replace(tiny, reachable_residual=1.0)
    assert threat_term(spear, only, S, W) == pytest.approx(threat_term(WARRIOR, only, S, W))


def test_no_reading_leaves_a_threatened_defender_unvalued_by_threat():
    base = DecisionInputs.from_dict(BY_TURN[24]["inputs"])
    bare = replace(base, reading=None)
    assert threat_term(WARRIOR, bare, S, W) is None
    assert "threat" not in military_terms(WARRIOR, bare, S, W)


def test_a_pressed_city_logs_its_defender_value_and_keeps_defence_first():
    base = DecisionInputs.from_dict(BY_TURN[24]["inputs"])
    pressed = replace(base, pressed=True, assigned_defence=0, reachable_residual=None)
    got = opening_choice(
        [WARRIOR, SLINGER, OptionInput("UNIT_SETTLER", "UNIT", 80, 11, 0.0)], pressed, S, W
    )
    assert (
        got.winner is None
    )  # No civilian option can be built: the policy's order (defence) stands.
    assert got.values["military"] > 0 and got.threatened  # A large value, logged.


def test_the_record_carries_every_option_value_and_the_winner():
    got = choice(16).to_dict()
    assert got["winner"] == "settler" and got["threatened"] is True
    assert {"UNIT_WARRIOR", "UNIT_SLINGER", "UNIT_SETTLER"} <= set(got["options"])
    assert "threat" in got["terms"]


# ----- PR 460's findings -----


def test_settler_relief_uses_the_gross_city_not_the_city_net_of_a_citizen():
    inputs = DecisionInputs.from_dict(
        {
            **BY_TURN[16]["inputs"],
            "under_threat": False,
            "pressed": False,
            "reading": None,
            "camp_in_reach": False,
            "hostile_seen": True,
        }
    )
    slow = OptionInput("UNIT_WARRIOR", "UNIT", 40, 40, 12.0)  # A slow build: the old net went < 0.
    net_city = value_option(OptionInput("UNIT_SETTLER", "UNIT", 80, 11, 6.0), inputs).benefit
    relief = military_terms(slow, inputs, S, W)["relief"]
    decay = S.unit_decay ** max(0, inputs.army - inputs.num_cities)
    gross_city = relief / (W.escort_protection * (1.0 - inputs.settler_survival) * decay)
    assert gross_city > net_city  # The citizen debit is not in it.
    assert relief > 0


# ----- production: the ranking, the A/B setting and the refusal -----

CITY = (10, 10)


def capital():
    info = fx.city_info(
        population=4, food=12.0, production=7.0, gold=5.0, science=4.0, culture=2.2, faith=0.0,
        housing=6.0, food_surplus=2.0, districts=["DISTRICT_CITY_CENTER@10,10"],
        unimproved_resources=[], buildings=["PALACE"],
    )  # fmt: skip
    return build_city(info, (), set())


def menu():
    return [
        ProductionChoice("UNIT", "UNIT_WARRIOR", 40, 5),
        ProductionChoice("UNIT", "UNIT_SLINGER", 35, 5),
        ProductionChoice("UNIT", "UNIT_SETTLER", 80, 11),
        ProductionChoice("BUILDING", "BUILDING_MONUMENT", 60, 8),
    ]


def threatened_ctx(assigned=3, residual=2.7, **changes):
    from civ6_ai.role_allocator import CityCover
    from civ6_ai.threat_map import CityReading

    cid = capital().city_id
    reading = CityReading(
        threat=38.12, fog=0.0, cover=72.24, damage=86.97, net=66.97, turns=3.0, horizon=8.0
    )
    base = dict(
        turn=16, num_cities=1, recon=1, army=3, sites_ok=True, reach_aware=True,
        threatened=frozenset({cid}), near={cid: 1}, mapped=frozenset({cid}),
        readings={cid: reading}, cover={cid: CityCover(assigned, residual, 66.97, 3.0)},
        covered=frozenset({cid}) if assigned >= 1 and residual < W.pressed_cover_residual
        else frozenset(),
        route_heat=45.0, route_turns=8.0,
    )  # fmt: skip
    return ProductionContext(**{**base, **changes})


def first(ctx, weights=W, options=None):
    return rank_production(capital(), options or menu(), ctx, weights)[0].item


def test_a_covered_threatened_city_ranks_the_settler_first_and_the_old_scores_the_unit():
    # A camp force is short (the live case: camp_wanted 2 to 3), so the old scores lift the unit.
    ctx = threatened_ctx(
        army=1, camp_units=2, camp_wants="any", camp_target=(CITY[0] + 3, CITY[1]), hostile=8.0
    )
    assert capital().garrison_unit is not None
    assert first(ctx) == "UNIT_SETTLER"
    assert first(ctx, ProductionWeights(threat_choice=False)) in ("UNIT_WARRIOR", "UNIT_SLINGER")


def test_a_city_the_plan_leaves_short_still_builds_its_defender_first():
    ctx = threatened_ctx(assigned=0, residual=30.0)
    assert first(ctx) in ("UNIT_WARRIOR", "UNIT_SLINGER")


def test_the_options_record_in_a_threatened_city_has_the_values_and_winner():
    from civ6_ai.policies.build_value import decision_record, log_line

    c, ctx = capital(), threatened_ctx()
    ranked = rank_production(c, menu(), ctx, W)
    scores = {id(o): score(o, c, ctx, W) for o in ranked}
    chosen = opening_decision(c, ranked, scores, ctx, W)
    assert chosen is not None and chosen.threatened
    record = json.loads(
        log_line(decision_record(c, menu(), ranked, scores, ctx, W, 330, False, chosen))
    )
    assert record["opening"]["winner"] == "settler" and record["opening"]["threatened"] is True
    assert "UNIT_WARRIOR" in record["opening"]["options"]
    assert opening_decision(c, ranked, scores, ctx, ProductionWeights(threat_choice=False)) is None


class _Game:
    """Starts what it is offered, but refuses the items in `refuse` (a game's refusal code)."""

    def __init__(self, refuse):
        self.refuse, self.tried = set(refuse), []

    async def set_city_production(
        self, city_id, item_type, item_name, target_x=None, target_y=None
    ):
        self.tried.append(item_name)
        refused = item_name in self.refuse
        return "Error: CANNOT_START|x" if refused else f"PRODUCING|{item_name}|5"


def t20_menu():
    return [
        ProductionChoice(c, i, int(cost), int(turns))
        for i, c, cost, turns, *_ in BY_TURN[20]["options"]
    ]


def t20_ctx():
    from civ6_ai.role_allocator import CityCover
    from civ6_ai.threat_map import CityReading

    cid = capital().city_id
    reading = CityReading(51.25, 0.0, 62.53, 55.25, 35.25, turns=5.7, horizon=8.0)
    return threatened_ctx(
        assigned=3, residual=3.75, readings={cid: reading}, turn=20, near={cid: 2},
        cover={cid: CityCover(3, 3.75, 35.25, 5.7)}, route_heat=42.0,
        camp_units=2, camp_wants="any",
        camp_target=(CITY[0] + 3, CITY[1]), hostile=8.0,
    )  # fmt: skip


def test_a_refused_winner_is_replaced_by_the_next_best_valued_option():
    # T20 numbers on a hotter route: the Warrior is the valued winner (4.7) over the settler
    # (4.2), the Slinger is not (1.6).
    # The Warrior refused, the Slinger must not stay on its policy score and be built: it has to
    # beat the settler on its own value, and does not.
    ctx, menu = t20_ctx(), t20_menu()
    assert first(ctx, options=menu) == "UNIT_WARRIOR"
    game = _Game(refuse={"UNIT_WARRIOR"})
    picked = asyncio.run(choose_for_city(game, capital(), menu, ctx, W))
    assert game.tried[0] == "UNIT_WARRIOR"
    assert picked is not None and picked.item == "UNIT_SETTLER"
    assert "UNIT_SLINGER" not in game.tried


def test_default_valuation_settings_follow_the_active_weights():
    # Codex on PR 465: a customised coverage threshold must reach the defender's valuation, or
    # coverage and valuation read the unmet share on different scales.
    weights = replace(
        ProductionWeights(),
        pressed_cover_residual=16.0,
        walls_full_pressure=12.0,
        walls_fog_weight=0.25,
    )
    s = settings_for(weights)
    assert s.unmet_residual == 16.0
    assert s.threat_scale == 16.0
    assert s.full_pressure == 12.0
    assert s.fog_weight == 0.25
    assert settings_for(ProductionWeights()) == BuildValueSettings()
