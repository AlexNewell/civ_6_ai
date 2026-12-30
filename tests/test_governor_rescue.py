"""Governor placement puts a city a governor would save from flipping first (#495)."""

from civ6_ai.policies.government import (
    GovernmentWeights,
    city_value,
    governor_saves,
    rank_cities,
)
from civ6_ai.state.reader import build_city
from fixtures import civ_state as fx

LIANG = "GOVERNOR_THE_BUILDER"  # Production focus.


def city(city_id=65536, **changes):
    return build_city(fx.city_info(city_id=city_id, buildings=[], **changes), (), set())


def test_a_steady_city_needs_no_rescue():
    assert not governor_saves(city(loyalty=60.0, loyalty_per_turn=0.0))
    assert not governor_saves(city(loyalty=60.0, loyalty_per_turn=2.0))


def test_a_city_a_governor_stops_falling_is_saved():
    # Yasodharapura, STD_T1_02 T37: 83 loyalty at -8.8 a turn.
    assert governor_saves(city(loyalty=83.0, loyalty_per_turn=-8.8))


def test_a_city_that_falls_slower_with_a_governor_but_holds_6_turns_is_saved():
    assert governor_saves(city(loyalty=80.0, loyalty_per_turn=-15.0))  # 13 turns at -6.


def test_a_city_lost_anyway_within_6_turns_is_not():
    assert not governor_saves(city(loyalty=20.0, loyalty_per_turn=-24.0))  # 1.3 turns at -15.


def test_a_falling_city_outranks_a_richer_steady_one():
    weights = GovernmentWeights()
    rich = city(65536, name="Vimayapura", production=9.0)
    falling = city(131073, name="Yasodharapura", production=2.0, loyalty=60.0, loyalty_per_turn=-6)
    assert rank_cities([rich, falling], LIANG, weights)[0] is falling
    gain = city_value(falling, LIANG, weights) - city_value(rich, LIANG, weights)
    assert gain == weights.governor_rescue_value + 2.0 - 9.0


def test_rescue_value_zero_keeps_the_focus_order():
    weights = GovernmentWeights(governor_rescue_value=0.0)
    rich = city(65536, production=9.0)
    falling = city(131073, production=2.0, loyalty=60.0, loyalty_per_turn=-6)
    assert rank_cities([rich, falling], LIANG, weights)[0] is rich
