import asyncio
import random
from dataclasses import replace
from types import SimpleNamespace

import pytest
from civ_mcp import lua as lq

from civ6_ai.blockers import BlockerResolver, BlockerType
from civ6_ai.orchestrator import Orchestrator, StopReason, TurnLog
from civ6_ai.policies.production import (
    CityProductionPolicy,
    ProductionContext,
    ProductionWeights,
    build_context,
    choose_for_city,
    drop_dominated,
    rank_production,
    score,
)
from civ6_ai.state import ProductionChoice, Threat, read_empire
from civ6_ai.state.reader import build_city, build_production, build_unit
from fixtures import civ_state as fx


def city(threats=(), **changes):
    return build_city(fx.city_info(**changes), threats, set())


def option(category, item, turns=5, cost=50, **changes):
    return ProductionChoice(category, item, cost, turns, **changes)


def threat(**changes):
    base = dict(
        owner_id=fx.BARBARIANS,
        owner="Barbarians",
        unit_type="UNIT_WARRIOR",
        x=12,
        y=11,
        hp=100,
        max_hp=100,
        combat_strength=8,
        ranged_strength=0,
        distance=2,
        hostile=True,
    )
    return Threat(**{**base, **changes})


EARLY = ProductionContext(turn=3, num_cities=1)
# No safe site known: these tests are about buildings, not the settler, which a mid-game city
# with room would now keep building (issue 316).
MID = ProductionContext(turn=120, num_cities=6, builders=6, recon=1, army=9, sites_ok=False)

MENU = [
    option("UNIT", "UNIT_WARRIOR", 4),
    option("UNIT", "UNIT_SETTLER", 8),
    option("UNIT", "UNIT_BUILDER", 5),
    option("UNIT", "UNIT_SCOUT", 3),
    option("BUILDING", "BUILDING_MONUMENT", 5),
    option("BUILDING", "BUILDING_LIBRARY", 9),
    option("BUILDING", "BUILDING_WALLS", 10),
]


def score_of(item, city_, ctx=MID):
    return score(next(o for o in MENU if o.item == item), city_, ctx, ProductionWeights())


def best(city_, options, ctx, weights=None):
    return rank_production(city_, options, ctx, weights)[0].item


def test_early_city_without_a_garrison_builds_a_defender_first():
    c = city(garrison_unit="", population=1, buildings=["PALACE"])
    assert best(c, MENU, EARLY) == "UNIT_WARRIOR"


def test_early_garrisoned_city_expands_once_it_can():
    small = city(population=1, buildings=["PALACE"])
    grown = city(population=3, buildings=["PALACE"])
    scouted = replace(EARLY, recon=1)
    assert best(small, MENU, scouted) != "UNIT_SETTLER"
    assert best(grown, MENU, scouted) == "UNIT_SETTLER"  # Over the early Monument (issue 299).


def test_the_first_scout_comes_before_a_settler():
    # Live: with nothing exploring, a settler found no site on the 30-tile revealed map.
    grown = city(population=3, buildings=["PALACE"])
    assert best(grown, MENU, EARLY) == "UNIT_SCOUT"


def test_expansion_stops_at_the_ceiling_and_while_a_settler_is_already_out():
    grown = city(population=4)
    capped = ProductionContext(turn=40, num_cities=12, builders=6, recon=1, army=9)
    assert best(grown, MENU, capped) != "UNIT_SETTLER"
    out = ProductionContext(turn=40, num_cities=2, settlers=1, builders=2, recon=1, army=3)
    assert best(grown, MENU, out) != "UNIT_SETTLER"


def test_mid_game_city_builds_infrastructure_by_weight():
    c = city(buildings=["PALACE", "MONUMENT"])
    menu = [m for m in MENU if m.item != "BUILDING_MONUMENT"]
    assert best(c, menu, MID) == "BUILDING_LIBRARY"
    culture = [
        option("BUILDING", "BUILDING_MONUMENT", 5),
        option("BUILDING", "BUILDING_LIBRARY", 5),
    ]
    c = city(buildings=["PALACE"])
    no_bonus = ProductionWeights(early_monument=0.0)  # The early Monument bonus (299) aside.
    assert best(c, culture, MID, no_bonus) == "BUILDING_LIBRARY"
    leaning = ProductionWeights(culture=5.0, science=0.2)
    assert best(c, culture, MID, leaning) == "BUILDING_MONUMENT"


def test_zero_weight_turns_a_kind_off_but_never_leaves_nothing():
    c = city()
    menu = [option("BUILDING", "BUILDING_LIBRARY", 9), option("BUILDING", "BUILDING_MARKET", 9)]
    ranked = rank_production(c, menu, MID, ProductionWeights(science=0.0, gold=0.0))
    assert [r.item for r in ranked] == ["BUILDING_LIBRARY", "BUILDING_MARKET"]  # Tied, by name.


def test_threatened_city_defends_before_anything_else():
    c = city(threats=[threat()], population=4)
    assert c.is_threatened
    first = rank_production(c, MENU, MID)[0]
    assert first.item in {"UNIT_WARRIOR", "BUILDING_WALLS"}
    ranked = [r.item for r in rank_production(c, MENU, MID)]
    assert ranked.index("UNIT_SETTLER") > ranked.index("BUILDING_LIBRARY") or (
        ranked.index("UNIT_SETTLER") > 1
    )
    walled = city(threats=[threat()], wall_hp=100, wall_max_hp=100)
    assert best(walled, MENU, MID) == "UNIT_WARRIOR"


def test_threat_picks_the_strongest_defender_by_the_games_numbers():
    c = city(threats=[threat()])
    menu = [
        option("UNIT", "UNIT_WARRIOR", 4),
        option("UNIT", "UNIT_SWORDSMAN", 6),
        option("UNIT", "UNIT_ARCHER", 5),
        option("BUILDING", "BUILDING_LIBRARY", 5),
    ]
    assert best(c, menu, MID) == "UNIT_SWORDSMAN"
    kept, _ = drop_dominated(menu, c)
    assert "UNIT_WARRIOR" not in [k.item for k in kept]  # Its upgrade is offered.


def test_threat_never_picks_siege_over_a_real_defender_by_name():
    c = city(threats=[threat()])
    menu = [
        option("UNIT", "UNIT_CATAPULT", 5),
        option("UNIT", "UNIT_ARCHER", 5),
        option("UNIT", "UNIT_BOMBARD", 5),
        option("UNIT", "UNIT_CROSSBOWMAN", 5),
    ]
    assert best(c, menu, MID) == "UNIT_CROSSBOWMAN"  # The archer upgrades to it.
    assert score(menu[0], c, MID, ProductionWeights()) == 0.0


def test_late_ranged_units_count_as_defenders():
    c = city(threats=[threat()])
    menu = [option("UNIT", "UNIT_FIELD_CANNON", 6), option("UNIT", "UNIT_SCOUT", 3)]
    assert best(c, menu, MID) == "UNIT_FIELD_CANNON"


def test_unique_and_unlisted_units_are_kept_and_scored():
    c = city(garrison_unit="")
    legion = option("UNIT", "UNIT_ROMAN_LEGION", 6)
    kept, _ = drop_dominated([legion], c)
    assert [k.item for k in kept] == ["UNIT_ROMAN_LEGION"]
    assert best(c, [legion, option("BUILDING", "BUILDING_X")], MID) == "UNIT_ROMAN_LEGION"
    extras = [option("UNIT", "UNIT_NEW_THING"), option("UNIT", "UNIT_MISSIONARY")]
    kept, _ = drop_dominated(extras, city())
    assert [k.item for k in kept] == ["UNIT_NEW_THING"]


def test_a_unique_unit_does_not_remove_its_neighbours():
    menu = [option("UNIT", "UNIT_JAPANESE_SAMURAI", 8), option("UNIT", "UNIT_MAN_AT_ARMS", 8)]
    kept, _ = drop_dominated(menu, city())
    assert len(kept) == 2


def test_wonders_use_the_wonders_weight():
    c = city()
    menu = [
        option("BUILDING", "BUILDING_PYRAMIDS", 10),
        option("BUILDING", "BUILDING_LIBRARY", 10),
    ]
    assert best(c, menu, MID, ProductionWeights(wonders=0.0)) == "BUILDING_LIBRARY"
    assert best(c, menu, MID, ProductionWeights(wonders=5.0)) == "BUILDING_PYRAMIDS"
    threatened = city(threats=[threat()])
    assert score(menu[0], threatened, MID, ProductionWeights(wonders=5.0)) == 0.0


def test_context_counts_what_busy_cities_are_building():
    empire = run(read_empire(fx.FakeGame()))
    ctx = build_context(empire, [], ["UNIT_SETTLER", "UNIT_BUILDER"])
    assert (ctx.settlers, ctx.builders) == (1, 1)
    grown = city(population=4)
    assert score(option("UNIT", "UNIT_SETTLER", 8), grown, ctx, ProductionWeights()) == 0.0


def test_unthreatened_walls_are_a_last_resort():
    c = city()
    ranked = [r.item for r in rank_production(c, MENU, MID)]
    assert ranked[0] == "BUILDING_LIBRARY"
    assert score_of("BUILDING_WALLS", c) == 0.0
    assert ranked.index("BUILDING_LIBRARY") < ranked.index("BUILDING_WALLS")


def test_dominated_options_are_dropped():
    c = city(buildings=["PALACE", "MONUMENT"], districts=["DISTRICT_CITY_CENTER@10,10"])
    menu = [
        option("BUILDING", "BUILDING_MONUMENT"),  # Already built.
        option("BUILDING", "BUILDING_LIBRARY"),
        option("BUILDING", "BUILDING_LIBRARY"),  # Duplicate.
        option("DISTRICT", "DISTRICT_CITY_CENTER"),  # Already there.
        option("DISTRICT", "DISTRICT_SPACEPORT"),
        option("PROJECT", "PROJECT_BUILD_ROCKET"),
        option("UNIT", "UNIT_MISSIONARY"),
        option("UNIT", "UNIT_SLINGER"),
        option("UNIT", "UNIT_ARCHER"),
        option("BUILDING", "BUILDING_LIBRARY", 1, is_repair=True),  # A building repair has no tile.
        option("DISTRICT", "DISTRICT_CAMPUS", is_repair=True, repair_x=11, repair_y=10),
    ]
    kept, repairs = drop_dominated(menu, c)
    assert [k.item for k in kept] == ["BUILDING_LIBRARY", "UNIT_ARCHER"]
    assert [r.item for r in repairs] == ["BUILDING_LIBRARY", "DISTRICT_CAMPUS"]


def test_ranking_ignores_input_order():
    c = city()
    shuffled = list(MENU)
    random.Random(7).shuffle(shuffled)
    assert rank_production(c, MENU, MID) == rank_production(c, shuffled, MID)


def test_weights_are_validated():
    with pytest.raises(ValueError):
        ProductionWeights(science=-1.0)
    with pytest.raises(ValueError):
        ProductionWeights(gold=float("nan"))


# A scripted game for the handler itself.
class ScriptedGame(fx.FakeGame):
    def __init__(self, refuse=(), **overrides):
        count = len(overrides["cities"]) if "cities" in overrides else 2  # The fixture's two.
        overrides.setdefault("overview", fx.overview(num_cities=count))
        # With no threat, an army at the floor (issue 267), so these tests see no military
        # pushed ahead of the rest.
        if not overrides.get("threats"):
            overrides.setdefault(
                "units",
                [fx.unit_info(unit_id=131073 + i, unit_index=i + 1) for i in range(2 * count)],
            )
        overrides.setdefault("threats", [])
        super().__init__(**overrides)
        self.refuse = dict(refuse)
        self.set_calls: list[tuple] = []
        self.districts = [
            lq.DistrictPlacement(5, 5, {}, 1, "Plains"),
            lq.DistrictPlacement(6, 6, {}, 3, "Hills"),
        ]
        self.wonders = [
            lq.WonderPlacement(9, 9, "TERRAIN_GRASS", "none", False, False, "none", "none", 4),
            lq.WonderPlacement(8, 8, "TERRAIN_GRASS", "none", False, False, "none", "none", 0),
        ]

    async def set_city_production(
        self, city_id, item_type, item_name, target_x=None, target_y=None
    ):
        self.set_calls.append((city_id, item_type, item_name, target_x, target_y))
        if item_name in self.refuse:
            return self.refuse[item_name]
        return f"PRODUCING|{item_name}|5"

    async def get_district_advisor(self, city_id, district_type):
        return self.districts

    async def get_wonder_advisor(self, city_id, wonder_name):
        return self.wonders


def idle_cities():
    return [fx.city_info(currently_building="nothing", buildings=["PALACE", "MONUMENT"])]


def run(coro):
    return asyncio.run(coro)


def test_handler_places_a_district_on_the_best_tile():
    options = [lq.ProductionOption("DISTRICT", "DISTRICT_THEATER", 54, 5, -1)]
    game = ScriptedGame(cities=idle_cities(), production=options)
    run(CityProductionPolicy().run(game))
    assert game.set_calls == [(65536, "DISTRICT", "DISTRICT_THEATER", 6, 6)]


@pytest.mark.parametrize(
    "reply",
    [
        "ERR:MISSING_COORDS|BUILDING_PYRAMIDS is a wonder",
        # The wording civ6-mcp really returns, seen live in Run 4 on every wonder.
        "Error: MISSING_COORDS|BUILDING_PYRAMIDS is a wonder and requires target_x/target_y",
    ],
)
def test_handler_finds_a_wonder_tile_after_the_game_asks_for_one(reply):
    options = [lq.ProductionOption("BUILDING", "BUILDING_PYRAMIDS", 200, 9, -1)]
    refuse = {"BUILDING_PYRAMIDS": reply}
    game = ScriptedGame(refuse=refuse, cities=idle_cities(), production=options)
    # The first call is refused; the retry carries coordinates, which the fake accepts.
    original = game.set_city_production

    async def accept_with_coords(city_id, item_type, item_name, x=None, y=None):
        if x is not None:
            game.set_calls.append((city_id, item_type, item_name, x, y))
            return "PRODUCING|BUILDING_PYRAMIDS|9"
        return await original(city_id, item_type, item_name, x, y)

    game.set_city_production = accept_with_coords
    run(CityProductionPolicy().run(game))
    assert game.set_calls[-1] == (65536, "BUILDING", "BUILDING_PYRAMIDS", 8, 8)


def test_handler_falls_through_refusals_to_the_next_option():
    options = [
        lq.ProductionOption("BUILDING", "BUILDING_LIBRARY", 90, 9, -1),
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
    ]
    refuse = {"BUILDING_LIBRARY": "ERR:CANNOT_PRODUCE|BUILDING_LIBRARY"}
    game = ScriptedGame(refuse=refuse, cities=idle_cities(), production=options)
    unfinished = run(CityProductionPolicy().assign(game))
    assert unfinished == []
    assert [c[2] for c in game.set_calls] == ["BUILDING_LIBRARY", "UNIT_WARRIOR"]


def test_handler_reports_a_city_it_could_not_start_and_leaves_idle_ones_alone():
    options = [lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1)]
    game = ScriptedGame(
        refuse={"UNIT_WARRIOR": "Error: nope"}, cities=idle_cities(), production=options
    )
    assert run(CityProductionPolicy().assign(game)) == ["Alpha"]
    busy = ScriptedGame(production=options)
    run(CityProductionPolicy().run(busy))
    assert busy.set_calls == []  # Both fixture cities are already building.


def test_policy_takes_over_the_production_blocker_with_the_default_as_fallback():
    policy = CityProductionPolicy()
    resolver = BlockerResolver(policy.blocker_policies())
    assert BlockerType.PRODUCTION in resolver._policies
    options = [lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1)]
    game = ScriptedGame(cities=idle_cities(), production=options)
    assert run(policy.resolve(game, None)) is True


def test_weights_can_be_replaced_between_turns():
    options = [
        lq.ProductionOption("BUILDING", "BUILDING_MONUMENT", 40, 5, -1),
        lq.ProductionOption("BUILDING", "BUILDING_LIBRARY", 40, 5, -1),
    ]
    infos = [fx.city_info(currently_building="nothing", buildings=["PALACE"])]
    policy = CityProductionPolicy()
    policy.weights = replace(policy.weights, early_monument=0.0)  # Issue 299 aside.
    first = ScriptedGame(cities=infos, production=options)
    run(policy.run(first))
    policy.weights = replace(policy.weights, culture=10.0)
    second = ScriptedGame(cities=infos, production=options)
    run(policy.run(second))
    assert first.set_calls[0][2] == "BUILDING_LIBRARY"
    assert second.set_calls[0][2] == "BUILDING_MONUMENT"


# A fake game that really builds things, for the 100-turn test.
CATALOGUE = {
    ("UNIT", "UNIT_WARRIOR"): 30,
    ("UNIT", "UNIT_SCOUT"): 20,
    ("UNIT", "UNIT_BUILDER"): 50,
    ("UNIT", "UNIT_SETTLER"): 80,
    ("BUILDING", "BUILDING_MONUMENT"): 40,
    ("BUILDING", "BUILDING_GRANARY"): 40,
    ("BUILDING", "BUILDING_LIBRARY"): 60,
    ("BUILDING", "BUILDING_WALLS"): 60,
    ("BUILDING", "BUILDING_MARKET"): 80,
    ("DISTRICT", "DISTRICT_CAMPUS"): 60,
}


class SimGame(ScriptedGame):
    """Cities make 8 production a turn. Finished buildings are removed from the menu."""

    def __init__(self):
        super().__init__()
        self.turn = 1
        self.cities = {1: self._new_city(1, "A"), 2: self._new_city(2, "B")}
        self.units = [("UNIT_WARRIOR", 1), ("UNIT_WARRIOR", 2)]
        self.next_id = 3
        self.idle_after_policy = 0
        self.never_idle_checks = 0

    @staticmethod
    def _new_city(city_id, name):
        return dict(id=city_id, name=name, building=None, progress=0, buildings=["PALACE"])

    async def check_game_over(self):
        return None

    async def get_game_overview(self):
        return fx.overview(turn=self.turn, num_cities=len(self.cities))

    async def get_cities(self):
        out = []
        for c in self.cities.values():
            out.append(
                fx.city_info(
                    city_id=c["id"],
                    name=c["name"],
                    x=10 + 5 * c["id"],
                    population=3,
                    currently_building=c["building"] or "nothing",
                    buildings=c["buildings"],
                    garrison_unit="UNIT_WARRIOR",
                    unimproved_resources=[],
                )
            )
        return out, []

    async def get_units(self):
        return [
            fx.unit_info(unit_id=i, unit_index=i, unit_type=t, name=t)
            for i, (t, _) in enumerate(self.units, 1)
        ]

    async def get_threat_scan(self):
        # A barbarian shows up next to city 1 on turns 40-50.
        return [fx.threat_info(x=15, y=11)] if 40 <= self.turn <= 50 else []

    async def list_city_production(self, city_id):
        have = self.cities[city_id]["buildings"]
        return [
            lq.ProductionOption(cat, name, cost, cost // 8, -1)
            for (cat, name), cost in CATALOGUE.items()
            if not (cat == "BUILDING" and name.removeprefix("BUILDING_") in have)
        ]

    async def set_city_production(self, city_id, item_type, item_name, x=None, y=None):
        if item_type == "DISTRICT" and x is None:
            return "ERR:MISSING_COORDS|district"
        self.cities[city_id]["building"] = item_name
        self.cities[city_id]["progress"] = 0
        self.set_calls.append((city_id, item_type, item_name, x, y))
        return f"PRODUCING|{item_name}|5"

    async def end_turn(self):
        for c in list(self.cities.values()):
            if c["building"] is None:
                continue
            c["progress"] += 8
            kind = "BUILDING" if c["building"].startswith("BUILDING_") else "UNIT"
            if c["building"].startswith("DISTRICT_"):
                kind = "DISTRICT"
            if c["progress"] >= CATALOGUE[(kind, c["building"])]:
                self._finish(c, kind)
        self.turn += 1
        return f"Turn {self.turn - 1} -> {self.turn}"

    def _finish(self, c, kind):
        name = c["building"]
        c["building"] = None
        if kind == "UNIT":
            self.units.append((name, c["id"]))
            if name == "UNIT_SETTLER":
                self.units.remove((name, c["id"]))
                self.cities[self.next_id] = self._new_city(self.next_id, f"C{self.next_id}")
                self.next_id += 1
        else:
            c["buildings"].append(name.removeprefix("BUILDING_").removeprefix("DISTRICT_"))


class IdleAudit:
    name = "idle_audit"

    def __init__(self, game):
        self.game = game
        self.idle_seen = 0
        self.cities_seen = 0

    async def run(self, game):
        cities, _ = await game.get_cities()
        self.cities_seen += len(cities)
        self.idle_seen += sum(c.currently_building == "nothing" for c in cities)


def test_no_city_sits_idle_in_a_100_turn_game(tmp_path):
    game = SimGame()
    audit = IdleAudit(game)
    policy = CityProductionPolicy()
    orchestrator = Orchestrator(game, [policy, audit], TurnLog(tmp_path / "turns.jsonl"))
    assert asyncio.run(orchestrator.play(100)) == StopReason.TURN_LIMIT
    assert audit.idle_seen == 0
    assert audit.cities_seen >= 200
    assert len(game.cities) > 2  # It expanded.
    assert all(not r.handler_errors for r in orchestrator._log.records)
    # The barbarian turns brought a defender or walls to city 1 at least once.
    assert any(
        call[0] == 1 and call[2] in {"UNIT_WARRIOR", "BUILDING_WALLS"} and call[2] is not None
        for call in game.set_calls
    )


def test_the_same_game_gives_the_same_choices():
    def play():
        game = SimGame()
        policy = CityProductionPolicy()
        for _ in range(60):
            asyncio.run(policy.run(game))
            asyncio.run(game.end_turn())
        return game.set_calls

    assert play() == play()


class BlockerGame(ScriptedGame):
    """Adds the reads `BlockerResolver` makes. A production blocker is open while a city is idle."""

    async def execute_lua(self, code, context="gamecore"):
        cities, _ = await self.get_cities()
        idle = any(c.currently_building == "nothing" for c in cities)
        return f"BLOCKING|{BlockerType.PRODUCTION}|choose" if idle else "NONE"

    async def get_notifications(self):
        return []

    async def get_diplomacy_sessions(self):
        return []

    async def get_pending_deals(self):
        return []

    async def get_world_congress(self):
        return SimpleNamespace(turns_until_next=-1, is_in_session=False, resolutions=[])

    async def set_city_production(self, *args, **kwargs):
        result = await super().set_city_production(*args, **kwargs)
        if not result.startswith(("ERR", "Error")):
            infos, _ = await self.get_cities()
            self.data["cities"] = [replace(c, currently_building=args[2]) for c in infos]
        return result


def test_a_real_resolver_hands_the_production_blocker_to_the_policy():
    options = [lq.ProductionOption("DISTRICT", "DISTRICT_THEATER", 54, 5, -1)]
    game = BlockerGame(cities=idle_cities(), production=options)
    resolver = BlockerResolver(CityProductionPolicy().blocker_policies())
    assert run(resolver.resolve(game)) == []
    # The default skips districts, so only the policy could have placed this one.
    assert game.set_calls == [(65536, "DISTRICT", "DISTRICT_THEATER", 6, 6)]


def test_a_real_resolver_falls_back_to_the_default_when_the_policy_fails():
    options = [
        lq.ProductionOption("BUILDING", "BUILDING_LIBRARY", 90, 9, -1),
        lq.ProductionOption("DISTRICT", "DISTRICT_THEATER", 54, 5, -1),
    ]
    game = BlockerGame(cities=idle_cities(), production=options)

    async def broken(*args):
        raise RuntimeError("advisor down")

    game.get_district_advisor = broken
    resolver = BlockerResolver(CityProductionPolicy().blocker_policies())
    assert run(resolver.resolve(game)) == []
    assert game.set_calls[-1][2] == "BUILDING_LIBRARY"


def threatened_game(building, turns_left=6):
    info = fx.city_info(
        currently_building=building,
        production_turns_left=turns_left,
        buildings=["PALACE", "MONUMENT"],
    )
    options = [
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
        lq.ProductionOption("BUILDING", "BUILDING_LIBRARY", 90, 9, -1),
    ]
    return ScriptedGame(cities=[info], production=options, threats=[fx.threat_info(x=12, y=11)])


def test_a_threatened_city_switches_from_a_library_to_a_defender():
    game = threatened_game("BUILDING_LIBRARY")
    run(CityProductionPolicy().run(game))
    assert [c[2] for c in game.set_calls] == ["UNIT_WARRIOR"]


def test_a_threatened_city_does_not_switch_when_nearly_done_or_already_defending():
    near_done = threatened_game("BUILDING_LIBRARY", turns_left=1)
    run(CityProductionPolicy().run(near_done))
    assert near_done.set_calls == []
    for building in ("UNIT_WARRIOR", "BUILDING_WALLS"):
        game = threatened_game(building)
        run(CityProductionPolicy().run(game))
        assert game.set_calls == []


def test_an_unthreatened_busy_city_is_never_switched():
    game = ScriptedGame(
        cities=[fx.city_info(currently_building="BUILDING_LIBRARY")],
        production=[lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1)],
    )
    run(CityProductionPolicy().run(game))
    assert game.set_calls == []


def test_two_cities_do_not_both_start_a_settler():
    infos = [
        fx.city_info(city_id=1, name="A", currently_building="UNIT_SETTLER", population=4),
        fx.city_info(city_id=2, name="B", currently_building="nothing", population=4),
    ]
    options = [
        lq.ProductionOption("UNIT", "UNIT_SETTLER", 80, 8, -1),
        lq.ProductionOption("BUILDING", "BUILDING_LIBRARY", 90, 9, -1),
    ]
    game = ScriptedGame(cities=infos, production=options)
    run(CityProductionPolicy().run(game))
    assert [c[:3] for c in game.set_calls] == [(2, "BUILDING", "BUILDING_LIBRARY")]


def test_a_unique_replacement_counts_as_the_unit_it_replaces():
    empire = run(read_empire(fx.FakeGame(overview=fx.overview(turn=5))))
    ctx = build_context(empire, [], ["UNIT_CREE_OKIHTCITAW"])
    assert (ctx.recon, ctx.army) == (1, 0)
    fresh = ProductionContext(turn=5, num_cities=1)
    c = city()
    unique = option("UNIT", "UNIT_CREE_OKIHTCITAW", 3)
    scout = option("UNIT", "UNIT_SCOUT", 3)
    assert score(unique, c, fresh, ProductionWeights()) == score(
        scout, c, fresh, ProductionWeights()
    )
    assert score(unique, c, fresh, ProductionWeights()) > 0
    assert score(unique, c, ctx, ProductionWeights()) == 0.0


def test_a_dropped_settler_does_not_block_another_city():
    infos = [
        fx.city_info(
            city_id=1,
            name="A",
            currently_building="UNIT_SETTLER",
            production_turns_left=6,
            population=4,
        ),
        fx.city_info(city_id=2, name="B", x=40, y=40, currently_building="nothing", population=4),
    ]
    options = [
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
        lq.ProductionOption("UNIT", "UNIT_SETTLER", 80, 8, -1),
    ]
    # Only city A is threatened, because the barbarian is next to it and far from B.
    game = ScriptedGame(cities=infos, production=options, threats=[fx.threat_info(x=12, y=11)])
    game.data["overview"] = fx.overview(num_cities=2)
    run(CityProductionPolicy().run(game))
    picks = {c[0]: c[2] for c in game.set_calls}
    assert picks[1] == "UNIT_WARRIOR"
    assert picks[2] == "UNIT_SETTLER"


def test_a_refused_switch_keeps_counting_the_build():
    infos = [
        fx.city_info(
            city_id=1,
            name="A",
            currently_building="UNIT_SETTLER",
            production_turns_left=6,
            population=4,
        ),
        fx.city_info(city_id=2, name="B", x=40, y=40, currently_building="nothing", population=4),
    ]
    options = [
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
        lq.ProductionOption("UNIT", "UNIT_SETTLER", 80, 8, -1),
        lq.ProductionOption("BUILDING", "BUILDING_LIBRARY", 90, 9, -1),
    ]
    game = ScriptedGame(
        refuse={"UNIT_WARRIOR": "Error: nope"},
        cities=infos,
        production=options,
        threats=[fx.threat_info(x=12, y=11)],
    )
    game.data["overview"] = fx.overview(num_cities=2)
    run(CityProductionPolicy().run(game))
    picks = [c[2] for c in game.set_calls if c[0] == 2]
    assert "UNIT_SETTLER" not in picks
    assert picks[-1] == "BUILDING_LIBRARY"


def test_a_long_siege_by_barbarians_does_not_stop_expansion_once_defended():
    # Live, turns 9 to 25: barbarians camped beside the capital and never attacked. The capital
    # built six defenders and, as threatened, never scored a settler or builder again.
    camp = [threat(unit_type="UNIT_WARRIOR", x=11, y=10, distance=1) for _ in range(4)]
    c = city(threats=camp, population=3)
    assert len(c.threats) == 4
    held = ProductionContext(turn=25, num_cities=1, army=6, recon=1)
    assert best(c, MENU, held) == "UNIT_SETTLER"
    thin = ProductionContext(turn=25, num_cities=1, army=2, recon=1)
    assert best(c, MENU, thin) in {"UNIT_WARRIOR", "BUILDING_WALLS"}


# Replies copied from live bot logs.
NO_PLACEMENT = "ERR:NO_PLACEMENT|DISTRICT_HARBOR: no valid tile"
CANNOT_START = (
    "Error: CANNOT_START|BUILDING_TAJ_MAHAL cannot start. Hint: TAJ_MAHAL may require a "
    "completed district or prerequisite building"
)
SILENT_FAILURE = (
    "Error: SILENT_FAILURE|DISTRICT_THEATER appeared to set but the game engine did not persist it"
)


def attempts(game, item):
    return sum(1 for c in game.set_calls if c[2] == item)


def memory_game(reply, item="BUILDING_TAJ_MAHAL", cities=None):
    options = [
        lq.ProductionOption("BUILDING", item, 200, 9, -1),
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
    ]
    return ScriptedGame(refuse={item: reply}, cities=cities or idle_cities(), production=options)


@pytest.mark.parametrize("reply", [CANNOT_START, SILENT_FAILURE])
def test_a_refused_item_is_not_tried_again_until_the_backoff_ends(reply):
    item = "BUILDING_TAJ_MAHAL" if reply is CANNOT_START else "DISTRICT_THEATER"
    kind = "BUILDING" if reply is CANNOT_START else "DISTRICT"
    options = [
        lq.ProductionOption(kind, item, 200, 9, -1),
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
    ]
    game = ScriptedGame(refuse={item: reply}, cities=idle_cities(), production=options)
    if kind == "DISTRICT":
        game.districts = [lq.DistrictPlacement(5, 5, {}, 1, "Plains")]
    policy = CityProductionPolicy()
    for _ in range(3):
        run(policy.assign(game))
    assert attempts(game, item) == 1


def test_no_placement_is_remembered_and_the_pair_is_not_retried():
    options = [
        lq.ProductionOption("DISTRICT", "DISTRICT_HARBOR", 60, 5, -1),
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
    ]
    game = ScriptedGame(cities=idle_cities(), production=options)
    game.districts = []  # The advisor finds no tile, as in the live harbor case.
    policy = CityProductionPolicy()
    for _ in range(4):
        run(policy.assign(game))
    assert attempts(game, "DISTRICT_HARBOR") == 0  # Never reached set_city_production
    assert [c[2] for c in game.set_calls] == ["UNIT_WARRIOR"] * 4
    assert (65536, "DISTRICT_HARBOR") in policy.refusals._entries


@pytest.mark.parametrize(
    "reply",
    ["Error: Could not read cities: timeout", "Error: LUA_ERROR|nil value", "ERR:GAME_BUSY"],
)
def test_transient_failures_are_not_remembered(reply):
    game = memory_game(reply)
    policy = CityProductionPolicy()
    for _ in range(3):
        run(policy.assign(game))
    assert attempts(game, "BUILDING_TAJ_MAHAL") == 3
    assert policy.refusals._entries == {}


def test_an_accepted_item_clears_its_memory():
    game = memory_game(CANNOT_START)
    policy = CityProductionPolicy()
    run(policy.assign(game))
    game.refuse = {}
    policy.refusals._entries.clear()
    run(policy.assign(game))
    assert policy.refusals._entries == {}


def test_an_advisor_read_error_is_not_remembered_as_a_refusal():
    options = [lq.ProductionOption("DISTRICT", "DISTRICT_HARBOR", 60, 5, -1)]
    game = ScriptedGame(cities=idle_cities(), production=options)
    game.districts = "Error: timed out reading the advisor"
    policy = CityProductionPolicy()
    for _ in range(3):
        run(policy.assign(game))
    assert policy.refusals._entries == {}


# Special districts: each is wanted in a situation that needs it and skipped in one that doesn't.
def _districts_kept(name, c=None, ctx=None, victory="any"):
    from civ6_ai.policies.production import ProductionWeights

    menu = [option("DISTRICT", f"DISTRICT_{name}", 6)]
    kept, _ = drop_dominated(
        menu,
        c or city(),
        ctx or ProductionContext(turn=100, num_cities=4),
        ProductionWeights(victory=victory),
    )
    return bool(kept)


def _capped():
    return city(population=6, housing=6.0)


def test_spaceport_wanted_for_science_even_early_and_skipped_with_no_aim():
    early = ProductionContext(turn=60, num_cities=4)
    assert _districts_kept("SPACEPORT", ctx=early, victory="science")
    assert not _districts_kept("SPACEPORT", ctx=early, victory="any")
    assert not _districts_kept("SPACEPORT", victory="culture")


def test_spaceport_with_no_aim_waits_for_the_late_game_and_is_built_once():
    late = ProductionContext(turn=250, num_cities=4)
    assert _districts_kept("SPACEPORT", ctx=late, victory="any")
    held = ProductionContext(turn=250, num_cities=4, districts=frozenset({"SPACEPORT"}))
    assert not _districts_kept("SPACEPORT", ctx=held, victory="science")


def test_aerodrome_wanted_only_for_domination():
    assert _districts_kept("AERODROME", victory="domination")
    assert not _districts_kept("AERODROME", victory="any")
    assert not _districts_kept("AERODROME", victory="science")


def test_dam_wanted_when_housing_caps_a_grown_city():
    assert _districts_kept("DAM", c=_capped())
    assert not _districts_kept("DAM", c=city(population=6, housing=12.0))
    assert not _districts_kept("DAM", c=city(population=2, housing=2.0))


def test_canal_wanted_in_a_capped_city_but_not_early():
    assert _districts_kept("CANAL", c=_capped())
    assert not _districts_kept("CANAL", c=_capped(), ctx=ProductionContext(turn=30, num_cities=2))
    assert not _districts_kept("CANAL", c=city(population=6, housing=12.0))


def test_stadium_wanted_for_culture_in_an_established_city():
    assert _districts_kept("STADIUM", c=city(population=6), victory="culture")
    assert not _districts_kept("STADIUM", c=city(population=6), victory="any")
    assert not _districts_kept("STADIUM", c=city(population=2), victory="culture")
    early = ProductionContext(turn=30, num_cities=2)
    assert not _districts_kept("STADIUM", c=city(population=6), ctx=early, victory="culture")


def test_wanted_special_district_scores_above_unknown_and_planned_above_base():
    from civ6_ai.policies.production import ProductionWeights

    spaceport = option("DISTRICT", "DISTRICT_SPACEPORT", 6)
    ctx = ProductionContext(turn=100, num_cities=4)
    planned = score(spaceport, city(), ctx, ProductionWeights(victory="science"))
    base = score(spaceport, city(), ctx, ProductionWeights())
    assert planned > base > 0


def test_context_collects_the_districts_every_city_built():
    from civ6_ai.state.models import District

    built = city(population=5)
    built = replace(built, districts=(District("DISTRICT_SPACEPORT", 1, 1),))
    empire = run(read_empire(fx.FakeGame()))
    assert "SPACEPORT" in build_context(empire, [], (), [built]).districts


def test_a_district_being_chosen_counts_toward_the_one_spaceport():
    ctx = ProductionContext(turn=250, num_cities=4).after_choosing("DISTRICT_SPACEPORT")
    assert not _districts_kept("SPACEPORT", ctx=ctx, victory="science")


# ----- science district (Run 11: the Observatory scored as an unknown district) -----


def _science_menu():
    return [
        option("DISTRICT", "DISTRICT_OBSERVATORY", 4, cost=27),
        option("DISTRICT", "DISTRICT_COMMERCIAL_HUB", 8, cost=54),
        option("DISTRICT", "DISTRICT_THEATER", 8, cost=54),
    ]


def test_a_unique_science_district_scores_as_the_campus_it_replaces():
    ctx = ProductionContext(turn=100, num_cities=4)
    obs = score(option("DISTRICT", "DISTRICT_OBSERVATORY", 8), city(), ctx, ProductionWeights())
    campus = score(option("DISTRICT", "DISTRICT_CAMPUS", 8), city(), ctx, ProductionWeights())
    unknown = score(option("DISTRICT", "DISTRICT_NOT_A_THING", 8), city(), ctx, ProductionWeights())
    assert obs == campus > unknown


def test_other_unique_districts_score_as_their_base_district():
    ctx = ProductionContext(turn=100, num_cities=4)
    for unique, base in (("HANSA", "INDUSTRIAL_ZONE"), ("ACROPOLIS", "THEATER")):
        a = score(option("DISTRICT", f"DISTRICT_{unique}", 8), city(), ctx, ProductionWeights())
        b = score(option("DISTRICT", f"DISTRICT_{base}", 8), city(), ctx, ProductionWeights())
        assert a == b


def test_observatory_beats_the_other_base_districts_while_cities_lack_one():
    c = city(population=6)
    ctx = ProductionContext(turn=100, num_cities=5)
    menu = _science_menu()[:3]
    assert best(c, menu, ctx) == "DISTRICT_OBSERVATORY"


def test_the_science_bonus_fades_as_cities_get_a_science_district():
    c = city(population=6)
    obs = option("DISTRICT", "DISTRICT_OBSERVATORY", 8)
    few = ProductionContext(turn=100, num_cities=4)
    most = replace(few, science_districts=4)
    assert score(obs, c, few, ProductionWeights()) > score(obs, c, most, ProductionWeights())
    # With one in every city it is an ordinary district, level with the other base districts.
    hub = option("DISTRICT", "DISTRICT_COMMERCIAL_HUB", 8)
    assert score(obs, c, most, ProductionWeights()) > score(hub, c, most, ProductionWeights())


def test_a_threatened_city_still_builds_its_defender_before_the_science_district():
    c = city(threats=(threat(),), population=6)
    ctx = ProductionContext(
        turn=100, num_cities=5, threatened=frozenset({c.city_id}), short=frozenset({c.city_id})
    )
    menu = [
        option("DISTRICT", "DISTRICT_OBSERVATORY", 4, cost=27),
        option("UNIT", "UNIT_WARRIOR", 3),
    ]
    assert best(c, menu, ctx) == "UNIT_WARRIOR"


def test_context_counts_science_districts_built_and_begun():
    from civ6_ai.state.models import District

    built = replace(city(population=5), districts=(District("DISTRICT_OBSERVATORY", 1, 1),))
    empire = run(read_empire(fx.FakeGame()))
    ctx = build_context(empire, [], (), [built])
    assert ctx.science_districts == 1
    assert ctx.after_choosing("DISTRICT_CAMPUS").science_districts == 2
    assert ctx.after_choosing("DISTRICT_THEATER").science_districts == 1


# ----- expansion target (1.41) -----


def _settler_score(ctx, **city_changes):
    grown = city(population=4, **city_changes)
    return score(option("UNIT", "UNIT_SETTLER"), grown, ctx, ProductionWeights())


def test_settler_priority_rises_when_behind_the_schedule():
    behind = ProductionContext(turn=100, num_cities=2, builders=2, recon=1, army=2)
    on_pace = replace(behind, num_cities=6, army=6, builders=6)
    assert _settler_score(behind) > _settler_score(on_pace) > 0
    assert _settler_score(behind) > 14.0


def test_no_boost_without_safe_sites_a_garrison_or_a_defender_per_city():
    behind = ProductionContext(turn=100, num_cities=2, builders=2, recon=1, army=2)
    boosted = _settler_score(behind)
    assert _settler_score(replace(behind, sites_ok=False)) == 0  # No site, no settler at all.
    for plain in (
        _settler_score(behind, garrison_unit=""),
        _settler_score(replace(behind, army=1)),  # A city would be left bare.
    ):
        assert 0 < plain < boosted


def test_a_second_settler_is_queued_only_when_behind():
    behind = ProductionContext(turn=100, num_cities=2, settlers=1, builders=2, recon=1, army=2)
    assert _settler_score(behind) > 0
    on_pace = replace(behind, num_cities=6, army=6, builders=6)
    assert _settler_score(on_pace) == 0
    assert _settler_score(replace(behind, settlers=2)) == 0


def test_boosted_settler_beats_a_builder_but_not_defence_under_threat():
    behind = ProductionContext(turn=100, num_cities=2, builders=0, recon=1, army=2)
    menu = [option("UNIT", "UNIT_SETTLER"), option("UNIT", "UNIT_BUILDER")]
    assert best(city(population=4), menu, behind) == "UNIT_SETTLER"
    pressed = city(population=4, threats=[threat()])
    assert score(option("UNIT", "UNIT_SETTLER"), pressed, behind, ProductionWeights()) == 0


# 1.45: placement precheck, builder cap and starving cities.


class CountingGame(ScriptedGame):
    advisor_calls = 0

    async def get_district_advisor(self, city_id, district_type):
        self.advisor_calls += 1
        return await super().get_district_advisor(city_id, district_type)


def harbor_game(cities=None):
    options = [
        lq.ProductionOption("DISTRICT", "DISTRICT_HARBOR", 60, 5, -1),
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
    ]
    game = CountingGame(cities=cities or idle_cities(), production=options)
    game.districts = []
    return game


def test_a_district_with_no_tile_is_not_asked_for_after_the_city_builds_something_else():
    game = harbor_game()
    policy = CityProductionPolicy()
    run(policy.assign(game))
    assert game.advisor_calls == 1
    # The city gains a building and a district, as it does every few turns. Still no tile.
    grown = fx.city_info(
        currently_building="nothing",
        buildings=["PALACE", "MONUMENT", "BUILDING_LIBRARY"],
        districts=["DISTRICT_CITY_CENTER@10,10", "DISTRICT_CAMPUS@11,10", "DISTRICT_THEATER@9,9"],
    )
    game.data["cities"] = [grown]
    run(policy.assign(game))
    assert game.advisor_calls == 1


def test_a_refused_wonder_is_not_asked_for_again_as_buildings_come_and_go():
    options = [
        lq.ProductionOption("BUILDING", "BUILDING_TAJ_MAHAL", 200, 9, -1),
        lq.ProductionOption("UNIT", "UNIT_WARRIOR", 40, 4, -1),
    ]
    game = ScriptedGame(
        refuse={"BUILDING_TAJ_MAHAL": CANNOT_START}, cities=idle_cities(), production=options
    )
    policy = CityProductionPolicy()
    for n in range(4):
        game.data["cities"] = [
            fx.city_info(
                currently_building="nothing",
                buildings=["PALACE", "MONUMENT", *[f"BUILDING_X{i}" for i in range(n)]],
            )
        ]
        run(policy.assign(game))
    assert attempts(game, "BUILDING_TAJ_MAHAL") == 1


def test_builders_are_not_trained_while_one_is_idle():
    ctx = replace(MID, builders=2, idle_builders=1)
    assert score_of("UNIT_BUILDER", city(), ctx) == 0.0
    assert score_of("UNIT_BUILDER", city(), replace(MID, builders=2)) > 0.0


def test_the_builder_hold_before_the_first_settler_is_a_default_that_can_be_lifted():
    early = ProductionContext(turn=20, num_cities=1, builders=0, recon=1, army=2, sites_ok=True)
    builder = next(o for o in MENU if o.item == "UNIT_BUILDER")

    def builder_score(ctx, **weights):
        return score(builder, city(), ctx, ProductionWeights(**weights))

    # Issue 487: off by default; the opening's valued choice weighs builder against settler.
    assert builder_score(early) > 0.0
    # A document can bring it back (Run 15's 45 turns).
    assert builder_score(early, builder_hold_turns=45) == 0.0
    # Nowhere to settle, expansion off, or one city the goal: nothing to put first.
    assert builder_score(replace(early, sites_ok=False), builder_hold_turns=45) > 0.0
    assert builder_score(early, expansion=0.0, builder_hold_turns=45) > 0.0
    assert builder_score(early, target_cities=1, builder_hold_turns=45) > 0.0
    # And it ends on its own.
    assert builder_score(replace(early, turn=46), builder_hold_turns=45) > 0.0


def test_builders_are_capped_by_the_jobs_nobody_holds():
    short = replace(MID, builders=2, spare_jobs=0)
    assert score_of("UNIT_BUILDER", city(), short) == 0.0
    assert score_of("UNIT_BUILDER", city(), replace(short, spare_jobs=2)) > 0.0
    # With no builders at all, a stale count never stops the first one.
    assert score_of("UNIT_BUILDER", city(), replace(short, builders=0)) > 0.0


def test_the_policy_reads_the_builder_demand():
    from civ6_ai.policies.builder import BuilderDemand

    demand = BuilderDemand(idle=1, spare_jobs=0)
    policy = CityProductionPolicy(builder_demand=demand)
    empire = run(read_empire(fx.FakeGame()))
    ctx = policy._context(empire, [], [], [])
    assert (ctx.idle_builders, ctx.spare_jobs) == (1, 0)
    ctx = CityProductionPolicy()._context(empire, [], [], [])
    assert (ctx.idle_builders, ctx.spare_jobs) == (0, None)


def starving(**changes):
    return city(food_surplus=-0.1, population=4, **changes)


def test_a_starving_city_prefers_a_food_building():
    c, ctx = starving(), MID
    granary, sewer = option("BUILDING", "BUILDING_GRANARY"), option("BUILDING", "BUILDING_SEWER")
    weights = ProductionWeights()
    assert score(granary, c, ctx, weights) > 3 * score(granary, city(), ctx, weights)
    options = [granary, option("BUILDING", "BUILDING_LIBRARY")]
    assert best(c, options, ctx) == "BUILDING_GRANARY"
    assert best(city(), options, ctx) == "BUILDING_LIBRARY"
    # Housing does not feed anyone.
    assert score(sewer, c, ctx, weights) == score(sewer, city(), ctx, weights)


def test_a_starving_city_trains_no_settler():
    ctx = replace(MID, num_cities=2, army=9, turn=40, sites_ok=True)
    assert score_of("UNIT_SETTLER", city(), ctx) > 0
    assert score_of("UNIT_SETTLER", starving(), ctx) == 0


class FocusGame(ScriptedGame):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.focus_calls: list[tuple] = []

    async def set_city_focus(self, city_id, focus):
        self.focus_calls.append((city_id, focus))
        return f"FOCUS|{focus}"


def test_a_starving_city_gets_a_food_focus_once_and_default_after_it_recovers():
    busy = dict(currently_building="BUILDING_LIBRARY")
    game = FocusGame(cities=[fx.city_info(food_surplus=-0.1, **busy)])
    policy = CityProductionPolicy()
    for _ in range(3):
        run(policy.assign(game))
    assert game.focus_calls == [(65536, "food")]  # One call, not one per turn.
    game.data["cities"] = [fx.city_info(food_surplus=1.0, **busy)]
    run(policy.assign(game))
    assert game.focus_calls == [(65536, "food")]  # Not yet recovered.
    game.data["cities"] = [fx.city_info(food_surplus=2.5, **busy)]
    run(policy.assign(game))
    run(policy.assign(game))
    assert game.focus_calls == [(65536, "food"), (65536, "default")]


def test_a_failed_focus_call_is_retried_and_never_stops_production():
    class Broken(FocusGame):
        async def set_city_focus(self, city_id, focus):
            self.focus_calls.append((city_id, focus))
            raise RuntimeError("no connection")

    game = Broken(cities=[fx.city_info(food_surplus=-1.0, currently_building="nothing")])
    policy = CityProductionPolicy()
    run(policy.assign(game))
    run(policy.assign(game))
    assert len(game.focus_calls) == 2
    assert game.set_calls  # The idle city still got something to build.


def test_each_builder_order_uses_up_an_unclaimed_job():
    ctx = replace(MID, builders=1, spare_jobs=1)
    assert score_of("UNIT_BUILDER", city(), ctx) > 0
    ctx = ctx.after_choosing("UNIT_BUILDER")
    assert ctx.spare_jobs == 0 and score_of("UNIT_BUILDER", city(), ctx) == 0.0
    # Builders that already exist were counted in the job figure, so they take none.
    empire = run(read_empire(fx.FakeGame()))
    built = build_context(empire, [], (), (), None, 0, 1)
    assert built.spare_jobs == 1
    ordering = build_context(empire, [], ["UNIT_BUILDER"], (), None, 0, 1)
    assert ordering.spare_jobs == 0


def test_a_city_that_starves_again_after_the_reset_keeps_its_food_focus():
    busy = dict(currently_building="BUILDING_LIBRARY")
    game = FocusGame(cities=[fx.city_info(food_surplus=-0.1, **busy)])
    policy = CityProductionPolicy()
    for surplus in (-0.1, 2.5, -0.1, 2.5, 2.5):
        game.data["cities"] = [fx.city_info(food_surplus=surplus, **busy)]
        run(policy.assign(game))
    assert game.focus_calls == [(65536, "food"), (65536, "default"), (65536, "food")]


class TileGame(FocusGame):
    def __init__(self, reply, **kw):
        super().__init__(**kw)
        self.reply = reply
        self.lua_calls = 0

    async def execute_lua(self, code, context="gamecore"):
        if "BuildingReplaces" in code:  # The once-per-game replacement read (issue 354).
            return "RPDONE"
        self.lua_calls += 1
        return self.reply


def test_no_food_focus_when_no_free_tile_could_take_it_and_one_read_serves_several_turns():
    busy = dict(currently_building="BUILDING_LIBRARY")
    game = TileGame(
        "CT|65536|5|1,1,1,1||\nCTDONE\n",
        cities=[fx.city_info(food_surplus=-1.0, **busy)],
    )
    policy = CityProductionPolicy()
    for _ in range(3):
        run(policy.assign(game))
    assert game.focus_calls == []  # Run 13: the focus changed nothing for such a city.
    assert game.lua_calls == 1  # Size and food sign unchanged: no re-read within the interval.
    game.reply = "CT|65536|5|1,1,1,1|3|\nCTDONE\n"
    game.data["cities"] = [fx.city_info(population=6, food_surplus=-1.0, **busy)]
    run(policy.assign(game))  # The city changed size: read again; a free 3-food tile exists.
    assert game.lua_calls == 2
    assert game.focus_calls == [(65536, "food")]


def test_a_partial_tile_read_is_dropped():
    busy = dict(currently_building="BUILDING_LIBRARY")
    game = TileGame("CT|65536|5|1,1||\n", cities=[fx.city_info(food_surplus=-1.0, **busy)])
    run(CityProductionPolicy().assign(game))
    assert game.focus_calls == [(65536, "food")]  # No usable read: the old behaviour.


# ----- military readiness (Run 10) -----


def test_a_city_short_of_defenders_for_the_enemy_beside_it_builds_a_unit_not_a_building():
    """The empire's army was large, so no unit scored in a city with five enemies beside it."""
    ctx = replace(MID, army=15, threatened=frozenset({65536}), short=frozenset({65536}))
    menu = [
        option("BUILDING", "BUILDING_AMPHITHEATER", 6),
        option("UNIT", "UNIT_CROSSBOWMAN", 4),
    ]
    ranked = rank_production(city(threats=[threat()]), menu, ctx)
    assert ranked[0].item == "UNIT_CROSSBOWMAN"
    held = replace(ctx, short=frozenset())
    assert rank_production(city(), menu, held)[0].item == "BUILDING_AMPHITHEATER"


def test_a_pressed_city_prefers_the_much_stronger_defender_over_the_slightly_faster():
    ctx = replace(MID, threatened=frozenset({65536}), short=frozenset({65536}))
    menu = [
        option("UNIT", "UNIT_CROSSBOWMAN", 4),
        option("UNIT", "UNIT_PIKE_AND_SHOT", 6),
    ]
    assert rank_production(city(threats=[threat()]), menu, ctx)[0].item == "UNIT_PIKE_AND_SHOT"


def test_no_settler_when_the_survey_found_no_safe_site():
    # Run 11: a settler was built five times with no site on the map; four were disbanded.
    grown = city(population=4)
    ctx = ProductionContext(turn=60, num_cities=3, builders=3, recon=1, army=4)
    assert best(grown, MENU, ctx) == "UNIT_SETTLER"
    assert best(grown, MENU, replace(ctx, sites_ok=False)) != "UNIT_SETTLER"
    behind = replace(ctx, turn=140, sites_ok=False)
    assert best(grown, MENU, behind) != "UNIT_SETTLER"


# ----- units for a camp force (issue 268) -----


def camp_menu_score(item, **ctx):
    garrisoned = city()
    context = ProductionContext(turn=100, num_cities=2, builders=2, recon=1, army=4, **ctx)
    opt = option("UNIT", item, 4)
    return score(opt, garrisoned, context, ProductionWeights())


def test_a_camp_force_demand_lifts_military_units_above_the_army_floor():
    quiet = camp_menu_score("UNIT_WARRIOR")
    wanted = camp_menu_score("UNIT_WARRIOR", camp_units=2, camp_wants="melee")
    assert quiet == 0.0 and wanted >= 15.0


def test_a_camp_demand_prefers_the_kind_the_force_lacks():
    melee = camp_menu_score("UNIT_WARRIOR", camp_units=1, camp_wants="melee")
    ranged = camp_menu_score("UNIT_ARCHER", camp_units=1, camp_wants="melee")
    assert melee > ranged == 0.0
    archer = camp_menu_score("UNIT_ARCHER", camp_units=1, camp_wants="ranged")
    warrior = camp_menu_score("UNIT_WARRIOR", camp_units=1, camp_wants="ranged")
    assert archer > warrior > 0


def test_a_camp_demand_combines_with_the_army_floor_and_never_adds_to_it():
    ctx = ProductionContext(turn=100, num_cities=4, builders=4, recon=1, army=0, camp_units=1)
    plain = ProductionContext(turn=100, num_cities=4, builders=4, recon=1, army=0)
    c = city()
    opt = option("UNIT", "UNIT_WARRIOR", 4)
    w = ProductionWeights()
    assert score(opt, c, ctx, w) == max(score(opt, c, plain, w), score(opt, c, ctx, w))
    assert score(opt, c, ctx, w) < 14.0 + 20.0  # Under a threatened city's defender.


def test_each_unit_chosen_counts_off_the_camp_demand():
    ctx = ProductionContext(turn=100, num_cities=2, camp_units=2, camp_wants="any")
    once = ctx.after_choosing("UNIT_WARRIOR")
    twice = once.after_choosing("UNIT_ARCHER")
    assert (once.camp_units, twice.camp_units) == (1, 0)
    assert ctx.after_choosing("BUILDING_LIBRARY").camp_units == 2


def test_build_context_reads_the_camp_plan_from_the_defence_state():
    from civ6_ai.policies.defence import DefenceState
    from civ6_ai.policies.military import CampPlan

    state = DefenceState()
    state.camp_plan = CampPlan((55, 7), 5, 1, 102.0, 40.0, 2, 3, "melee", 14, 0.04)
    empire = run(read_empire(fx.FakeGame(overview=fx.overview(turn=100, num_cities=2))))
    ctx = build_context(empire, [], defence=state)
    assert (ctx.camp_units, ctx.camp_wants) == (3, "melee")
    state.reset(101, {})
    assert build_context(empire, [], defence=state).camp_units == 0


def test_existing_units_do_not_count_off_the_camp_demand():
    from civ6_ai.policies.defence import DefenceState
    from civ6_ai.policies.military import CampPlan

    state = DefenceState()
    state.camp_plan = CampPlan((55, 7), 5, 1, 102.0, 40.0, 2, 3, "any", 14, 0.04)
    empire = run(read_empire(fx.FakeGame(overview=fx.overview(turn=100, num_cities=2))))
    units = [build_unit(fx.unit_info(unit_id=i, unit_index=i)) for i in (1, 2, 3, 4)]
    assert build_context(empire, units, defence=state).camp_units == 3
    assert build_context(empire, units, ["UNIT_WARRIOR"], defence=state).camp_units == 2


def test_a_city_beyond_the_forces_reach_builds_nothing_for_the_camp():
    here = city(x=50, y=7)
    far = city(x=20, y=7)
    ctx = ProductionContext(
        turn=100, num_cities=2, army=4, camp_units=2, camp_wants="any", camp_target=(55, 7)
    )
    opt = option("UNIT", "UNIT_WARRIOR", 4)
    w = ProductionWeights()
    assert score(opt, here, ctx, w) > 0.0
    assert score(opt, far, ctx, w) == 0.0


def test_a_melee_demand_is_met_by_melee_units_only():
    ctx = ProductionContext(turn=100, num_cities=2, camp_units=1, camp_wants="melee")
    assert ctx.after_choosing("UNIT_ARCHER").camp_units == 1  # An Archer does not fill it.
    assert ctx.after_choosing("UNIT_WARRIOR").camp_units == 0
    assert camp_menu_score("UNIT_ARCHER", camp_units=1, camp_wants="melee") == 0.0


# ----- camp units by matchup and a cap on the share of cities (issue 275) -----


def test_a_camp_unit_is_chosen_by_its_matchup_against_the_strongest_defender():
    # Iteration 1: Men-at-Arms (45) defended the camp and our main unit was the Heavy Chariot (28).
    ctx = dict(camp_units=2, camp_wants="any", camp_defender=45.0)
    chariot = camp_menu_score("UNIT_HEAVY_CHARIOT", **ctx)
    archer = camp_menu_score("UNIT_ARCHER", **ctx)
    warrior = camp_menu_score("UNIT_WARRIOR", **ctx)
    assert chariot == 0.0 and warrior == 0.0  # Both lose one-on-one and nothing covers them.
    assert archer > 17.0  # Shoots and takes nothing back from a melee defender.
    # The force has no melee unit to take the tile: the chariot is then wanted.
    assert camp_menu_score("UNIT_HEAVY_CHARIOT", **{**ctx, "camp_wants": "melee"}) > 17.0


def test_a_ranged_defender_makes_a_ranged_camp_unit_worth_less():
    ctx = dict(camp_units=2, camp_wants="any", camp_defender=30.0)
    plain = camp_menu_score("UNIT_ARCHER", **ctx)
    hit_back = camp_menu_score("UNIT_ARCHER", **ctx, camp_defender_ranged=40.0)
    assert plain > hit_back > 0


def test_with_no_defender_known_a_camp_unit_scores_by_strength_as_before():
    assert camp_menu_score("UNIT_WARRIOR", camp_units=1, camp_wants="melee") >= 15.0


def test_only_a_share_of_the_cities_builds_camp_units():
    base = dict(camp_units=3, camp_wants="any")
    free = camp_menu_score("UNIT_WARRIOR", **base)
    held = camp_menu_score("UNIT_WARRIOR", **base, camp_building=1)  # Two cities, share 0.5.
    assert free > 0 and held == 0.0
    ctx = ProductionContext(turn=100, num_cities=2, camp_units=3, camp_wants="any")
    assert ctx.after_choosing("UNIT_WARRIOR").camp_building == 1
    assert ctx.after_choosing("BUILDING_LIBRARY").camp_building == 0
    from civ6_ai.policies.production import camp_share_cap

    assert [camp_share_cap(n, 0.5) for n in (1, 2, 3, 4, 6)] == [1, 1, 1, 2, 3]


def test_a_city_kept_off_the_camp_builds_something_else():
    ctx = ProductionContext(
        turn=100, num_cities=2, builders=2, recon=1, army=4,
        camp_units=3, camp_wants="any", camp_building=1,
    )  # fmt: skip
    options = [option("UNIT", "UNIT_WARRIOR"), option("BUILDING", "BUILDING_LIBRARY")]
    ranked = rank_production(city(), options, ctx, ProductionWeights())
    assert ranked[0].item == "BUILDING_LIBRARY"
    free = replace(ctx, camp_building=0)
    assert rank_production(city(), options, free, ProductionWeights())[0].item == "UNIT_WARRIOR"


# ----- repairs (issue 280) -----

# What the game offered live on turn 150: building repairs have no tile and one turn to build.
LIVE_OPTIONS = [
    lq.ProductionOption("BUILDING", "BUILDING_LIBRARY", 0, 1, -1, True),
    lq.ProductionOption("BUILDING", "BUILDING_MARKET", 0, 1, -1, True),
    lq.ProductionOption("DISTRICT", "DISTRICT_INDUSTRIAL_ZONE", 54, 8, -1),
    lq.ProductionOption("UNIT", "UNIT_SETTLER", 80, 10, -1),
    lq.ProductionOption("BUILDING", "BUILDING_WORKSHOP", 80, 9, -1),
]
LIVE_REPAIRS = list(build_production(LIVE_OPTIONS))


def pillaged_game(building="UNIT_SETTLER", turns_left=8, pillaged=("BUILDING_LIBRARY",), **kw):
    info = fx.city_info(
        currently_building=building,
        production_turns_left=turns_left,
        buildings=["PALACE", "MONUMENT", "LIBRARY", "MARKET"],
        pillaged_buildings=list(pillaged),
        **kw,
    )
    return ScriptedGame(cities=[info], production=LIVE_OPTIONS)


def test_building_repairs_are_kept_and_rank_above_a_new_district():
    c = city(buildings=["PALACE", "MONUMENT", "LIBRARY", "MARKET"])
    ranked = [o for o in rank_production(c, LIVE_REPAIRS, MID)]
    names = [(o.item, o.is_repair) for o in ranked]
    assert ("BUILDING_LIBRARY", True) in names and ("BUILDING_MARKET", True) in names
    first_district = next(i for i, (n, _) in enumerate(names) if n == "DISTRICT_INDUSTRIAL_ZONE")
    assert names.index(("BUILDING_LIBRARY", True)) < first_district
    assert names.index(("BUILDING_MARKET", True)) < first_district


def test_a_repair_is_scored_by_what_it_restores():
    c = city(buildings=["PALACE", "LIBRARY", "MARKET"])
    w = ProductionWeights()
    library, market = LIVE_REPAIRS[:2]
    unknown = option("BUILDING", "BUILDING_LIGHTHOUSE_X", 1, is_repair=True)
    assert score(library, c, MID, w) > score(unknown, c, MID, w)
    # Science is weighted above gold, so a Library is worth more than a Market.
    assert score(library, c, MID, w) > score(market, c, MID, w) > 2.0
    assert score(library, c, MID, w) != 8.0 * 20 / 21


def test_defence_still_comes_before_a_repair_under_threat():
    c = city(threats=[threat()], buildings=["PALACE", "LIBRARY"])
    menu = [*LIVE_REPAIRS[:1], option("UNIT", "UNIT_WARRIOR", 4)]
    assert rank_production(c, menu, MID)[0].item == "UNIT_WARRIOR"


def test_an_idle_city_starts_a_building_repair_without_a_tile():
    game = pillaged_game(building="nothing")
    game.data["production"] = [o for o in LIVE_OPTIONS if o.item_name != "UNIT_SETTLER"]
    run(CityProductionPolicy().run(game))
    assert game.set_calls[0] == (65536, "BUILDING", "BUILDING_LIBRARY", None, None)


def test_a_busy_city_puts_a_repair_before_a_long_build_and_resumes_it():
    game = pillaged_game()
    policy = CityProductionPolicy()
    run(policy.run(game))
    assert [c[2] for c in game.set_calls] == ["BUILDING_LIBRARY"]
    assert policy._replaced[65536] == "UNIT_SETTLER"


def test_a_busy_city_that_is_nearly_done_or_unpillaged_is_left_alone():
    game = pillaged_game(turns_left=1)
    run(CityProductionPolicy().run(game))
    assert game.set_calls == []
    game = pillaged_game(pillaged=())
    run(CityProductionPolicy().run(game))
    assert game.set_calls == []


def test_a_threatened_city_does_not_stop_for_a_repair():
    game = pillaged_game(building="BUILDING_WALLS")
    game.data["threats"] = [fx.threat_info(x=12, y=11)]
    run(CityProductionPolicy().run(game))
    assert all(not c[2].endswith("LIBRARY") for c in game.set_calls)


def test_pillaged_items_and_repairs_are_logged(caplog):
    import logging

    policy = CityProductionPolicy()
    game = pillaged_game(pillaged=("BUILDING_LIBRARY", "BUILDING_MARKET"))
    with caplog.at_level(logging.INFO):
        run(policy.assign(game))
    assert any("pillaged: building LIBRARY, building MARKET" in m for m in caplog.messages)
    assert any("repairs BUILDING_LIBRARY" in m for m in caplog.messages)
    game = pillaged_game(pillaged=("BUILDING_MARKET",))
    caplog.clear()
    with caplog.at_level(logging.INFO):
        run(policy.assign(game))
    assert any("repaired: building LIBRARY" in m for m in caplog.messages)


# ----- the army floor by matchup (issue 279) -----


def floor_score(item, **ctx):
    context = ProductionContext(turn=100, num_cities=3, builders=3, recon=1, army=1, **ctx)
    return score(option("UNIT", item, 4), city(), context, ProductionWeights())


def test_the_army_floor_prefers_the_unit_that_matches_the_strongest_hostile_unit():
    # Iteration 2: "Nicaea options: UNIT_HEAVY_CHARIOT 8.2, UNIT_SPEARMAN 8.1" with a Man-at-Arms
    # (45) about. A Heavy Chariot loses to it; an Archer shoots it for nothing back.
    known = dict(hostile=45.0)
    chariot = floor_score("UNIT_HEAVY_CHARIOT", **known)
    archer = floor_score("UNIT_ARCHER", **known)
    spear = floor_score("UNIT_SPEARMAN", **known)
    assert archer > chariot and archer > spear
    assert (
        floor_score("UNIT_HEAVY_CHARIOT") > chariot
    )  # With none known, strength decides as before.


def test_the_army_floor_counts_the_cost_of_the_unit_and_a_ranged_hostile():
    ctx = dict(hostile=45.0, hostile_ranged=0.0)
    assert floor_score("UNIT_ARCHER", **ctx) > floor_score("UNIT_CROSSBOWMAN", **ctx)  # Dearer.
    back = dict(hostile=45.0, hostile_ranged=40.0)
    assert floor_score("UNIT_ARCHER", **back) < floor_score("UNIT_ARCHER", **ctx)


def test_build_context_takes_the_strongest_hostile_from_the_camp_or_a_roaming_barbarian():
    from civ6_ai.policies.defence import DefenceState
    from civ6_ai.policies.military import CampPlan

    empire = run(read_empire(fx.FakeGame(overview=fx.overview(turn=100, num_cities=2))))
    state = DefenceState()
    state.hostile = (36.0, 20.0)
    assert build_context(empire, [], defence=state).hostile == 36.0
    state.camp_plan = CampPlan((55, 7), 5, 1, 20, 6, 2, 3, "any", 14, 0.04, defender=45.0)
    ctx = build_context(empire, [], defence=state)
    assert (ctx.hostile, ctx.hostile_ranged) == (45.0, 20.0)


# ----- the camp force before a settler while the camp holds settling back (issues 283, 284) -----


def test_no_settler_while_one_is_already_held_with_nowhere_to_go():
    grown = city(population=4)
    ctx = ProductionContext(turn=60, num_cities=3, builders=3, recon=1, army=4)
    settler = option("UNIT", "UNIT_SETTLER", 5)
    w = ProductionWeights()
    assert score(settler, grown, ctx, w) > 0
    assert score(settler, grown, replace(ctx, held_settlers=1), w) == 0.0


def test_a_blocking_camp_lifts_the_share_cap_so_every_city_builds_for_it():
    base = dict(camp_units=3, camp_wants="any")
    assert camp_menu_score("UNIT_WARRIOR", **base, camp_building=1) == 0.0  # Cap: one of two.
    held = camp_menu_score("UNIT_WARRIOR", **base, camp_building=1, held_settlers=1)
    assert held >= 15.0


def test_a_camp_blocks_expansion_only_while_a_force_is_short_and_settling_is_stuck():
    ctx = ProductionContext(turn=100, num_cities=2, camp_units=2, held_settlers=1)
    assert ctx.camp_blocks
    assert not replace(ctx, held_settlers=0).camp_blocks
    assert replace(ctx, held_settlers=0, sites_ok=False).camp_blocks
    assert not replace(ctx, camp_units=0).camp_blocks


def test_the_options_line_shows_the_camp_demand(caplog):
    import logging

    c = city()
    ctx = ProductionContext(
        turn=100, num_cities=2, builders=2, recon=1, army=4, camp_units=2, camp_wants="any"
    )
    menu = [option("UNIT", "UNIT_WARRIOR", 4), option("BUILDING", "BUILDING_LIBRARY", 5)]
    with caplog.at_level(logging.INFO):
        run(choose_for_city(ScriptedGame(), c, menu, ctx, ProductionWeights()))
    line = next(m for m in caplog.messages if "options" in m)
    assert "camp demand: UNIT_WARRIOR" in line and "2 wanted" in line
    assert "blocks expansion=no" in line


def test_a_zero_scored_settler_is_never_started_as_the_last_item():
    c = city(population=4)
    ctx = ProductionContext(turn=60, num_cities=3, builders=3, recon=1, army=4, held_settlers=1)
    game = ScriptedGame()
    picked = run(
        choose_for_city(game, c, [option("UNIT", "UNIT_SETTLER", 5)], ctx, ProductionWeights())
    )
    assert picked is None and game.set_calls == []


# Issue 301: early production favours growth over scouts and idle garrison units.
GARRISONED_EARLY = ProductionContext(turn=40, num_cities=2, builders=2, recon=0, army=1)
GROWTH_MENU = [
    option("UNIT", "UNIT_WARRIOR", 4),
    option("DISTRICT", "DISTRICT_CAMPUS", 8),
    option("DISTRICT", "DISTRICT_HOLY_SITE", 8),
]


def test_no_third_scout_before_turn_60():
    c = city(population=3)
    scout = option("UNIT", "UNIT_SCOUT", 3)
    w = ProductionWeights()
    assert score(scout, c, replace(EARLY, turn=30, scouts_built=1), w) > 0
    assert score(scout, c, replace(EARLY, turn=30, scouts_built=2), w) == 0.0


def test_the_policy_starts_with_no_scouts_counted():
    assert CityProductionPolicy().scouts_built == 0


def test_a_safe_garrisoned_city_builds_a_district_before_the_army_floor_unit():
    c = city(population=3)
    ranked = rank_production(c, GROWTH_MENU, GARRISONED_EARLY)
    assert ranked[-1].item == "UNIT_WARRIOR"
    assert ranked[0].category == "DISTRICT"


def test_a_safe_garrisoned_city_builds_a_builder_before_the_army_floor_unit():
    c = city(population=3)
    ctx = replace(GARRISONED_EARLY, builders=0, army=0)
    menu = [option("UNIT", "UNIT_WARRIOR", 4), option("UNIT", "UNIT_BUILDER", 5)]
    assert best(c, menu, ctx) == "UNIT_BUILDER"


def test_the_army_floor_still_wins_without_growth_to_build():
    c = city(population=3)
    menu = [option("UNIT", "UNIT_WARRIOR", 4), option("BUILDING", "BUILDING_MONUMENT", 5)]
    assert best(c, menu, GARRISONED_EARLY) == "UNIT_WARRIOR"


def test_after_turn_60_the_army_floor_is_not_held_back():
    from civ6_ai.policies.production import _growth_before_garrison

    c = city(population=3)
    assert _growth_before_garrison(c, GARRISONED_EARLY)
    late = replace(GARRISONED_EARLY, turn=90)
    assert not _growth_before_garrison(c, late)
    # Late, the ranking is the plain score order: nothing is pulled down under a district.
    ranked = rank_production(c, GROWTH_MENU, late)
    weights = ProductionWeights()
    scores = [score(o, c, late, weights) for o in ranked]
    assert scores == sorted(scores, reverse=True)


def test_a_threatened_city_still_builds_military_over_a_district():
    c = city([threat()], population=3)
    assert best(c, GROWTH_MENU, GARRISONED_EARLY) == "UNIT_WARRIOR"


def test_a_city_without_a_garrison_still_builds_a_defender_first():
    c = city(garrison_unit="", population=3)
    assert best(c, GROWTH_MENU, GARRISONED_EARLY) == "UNIT_WARRIOR"


def test_a_short_camp_force_still_outranks_a_district_early():
    c = city(population=3)
    ctx = replace(GARRISONED_EARLY, camp_units=2, camp_wants="melee")
    assert best(c, GROWTH_MENU, ctx) == "UNIT_WARRIOR"


def test_a_district_the_city_cannot_start_does_not_demote_the_army_floor_unit():
    # Issue 301 review: a capped district must not leave the Warrior under a building. No
    # Monument is built here, so the building is really ranked against the Warrior.
    c = city(population=3, buildings=["PALACE"])
    menu = [
        option("UNIT", "UNIT_WARRIOR", 4),
        option("BUILDING", "BUILDING_LIBRARY", 1),
        option("DISTRICT", "DISTRICT_HOLY_SITE", 30),
    ]
    ctx = replace(GARRISONED_EARLY, army=0)
    w = ProductionWeights()
    library, campus = (score(o, c, ctx, w) for o in menu[1:])
    assert library > campus  # The slow district is worth less than the quick building.

    async def capped(city_id, item):
        return SimpleNamespace(zoned=1, allowed=1)

    async def not_denied(city_id, item):
        return None

    reads = SimpleNamespace(district_cap=capped, district_denied=not_denied)
    blocked = run(choose_for_city(ScriptedGame(), c, menu, ctx, w, reads=reads))
    assert blocked.item == "UNIT_WARRIOR"
    assert best(c, menu, ctx) == "UNIT_WARRIOR"  # A weaker district never lowers it either.


# Issue 299: a Monument in a city's first build cycle outranks the second garrison or scout unit.
_FRESH = ProductionContext(turn=15, num_cities=1, builders=1, recon=1, army=1)
_FRESH_MENU = [
    option("UNIT", "UNIT_WARRIOR", 4),
    option("UNIT", "UNIT_SCOUT", 3),
    option("UNIT", "UNIT_SLINGER", 4),
    option("BUILDING", "BUILDING_MONUMENT", 5),
]
_WEIGHTS = ProductionWeights()


def _monument_score(c, ctx=_FRESH):
    return score(option("BUILDING", "BUILDING_MONUMENT", 5), c, ctx, _WEIGHTS)


def test_a_fresh_city_builds_its_monument_before_a_second_unit():
    c = city(population=1, buildings=["PALACE"])
    assert best(c, _FRESH_MENU, _FRESH) == "BUILDING_MONUMENT"
    # Below the army floor too (a second unit wanted).
    assert best(c, _FRESH_MENU, replace(_FRESH, army=0)) == "BUILDING_MONUMENT"


def test_a_ready_settler_still_beats_the_early_monument():
    grown = city(population=3, buildings=["PALACE"])
    menu = [option("UNIT", "UNIT_SETTLER", 5), option("BUILDING", "BUILDING_MONUMENT", 5)]
    assert best(grown, menu, _FRESH) == "UNIT_SETTLER"
    # No safe site: the settler scores 0 and the Monument is built.
    assert best(grown, menu, replace(_FRESH, sites_ok=False)) == "BUILDING_MONUMENT"


def test_no_early_bonus_once_the_city_has_a_monument():
    bare = city(population=1, buildings=["PALACE"])
    built = city(population=1, buildings=["PALACE", "MONUMENT"])
    assert _monument_score(bare) > _monument_score(built)
    assert _monument_score(built) == pytest.approx(
        score(option("BUILDING", "BUILDING_MONUMENT", 5), built, _FRESH, _WEIGHTS)
    )
    assert best(built, _FRESH_MENU, _FRESH) != "BUILDING_MONUMENT"
    # The bonus can be turned off.
    off = ProductionWeights(early_monument=0.0)
    assert score(option("BUILDING", "BUILDING_MONUMENT", 5), bare, _FRESH, off) == pytest.approx(
        _monument_score(built)
    )


def test_no_early_monument_bonus_under_threat():
    c = city(threats=[threat()], population=1, buildings=["PALACE"])
    assert _monument_score(c) == pytest.approx(_monument_score(built_city()))
    assert best(c, _FRESH_MENU, _FRESH) != "BUILDING_MONUMENT"
    marked = replace(_FRESH, threatened=frozenset({city().city_id}))
    assert best(city(buildings=["PALACE"]), _FRESH_MENU, marked) != "BUILDING_MONUMENT"


def built_city():
    return city(population=1, buildings=["PALACE", "MONUMENT"])


def test_settlers_continue_past_six_cities_while_safe_sites_exist():
    # Issue 316: the cap was a fixed 6. Now it follows the cities while a safe site is known.
    grown = city(population=4)
    base = dict(turn=150, num_cities=7, builders=7, recon=1, army=10)
    assert best(grown, MENU, ProductionContext(**base, sites_ok=True)) == "UNIT_SETTLER"
    # Safety is unchanged: no safe site, or one already in flight, builds no settler.
    assert best(grown, MENU, ProductionContext(**base, sites_ok=False)) != "UNIT_SETTLER"
    assert best(grown, MENU, ProductionContext(**base, settlers=2)) != "UNIT_SETTLER"


def _monument_and_growth_menu():
    return [
        option("UNIT", "UNIT_WARRIOR", 4),
        option("BUILDING", "BUILDING_MONUMENT", 5),
        option("DISTRICT", "DISTRICT_CAMPUS", 4),
        option("UNIT", "UNIT_BUILDER", 5),
    ]


def test_the_army_floor_yields_only_to_growth_that_outranks_the_early_monument():
    # Issues 299 and 301 together: a safe garrisoned city with no Monument yet. The Monument
    # bonus (12.0) puts it over a Campus and a Builder, and the floor unit must not fall under it.
    centre = ["DISTRICT_CITY_CENTER@10,10"]
    c = city(population=3, buildings=["PALACE"], districts=centre)
    ctx = replace(GARRISONED_EARLY, army=0, builders=0)
    order = [o.item for o in rank_production(c, _monument_and_growth_menu(), ctx)]
    assert order.index("UNIT_WARRIOR") < order.index("BUILDING_MONUMENT")
    assert order.index("BUILDING_MONUMENT") < order.index("DISTRICT_CAMPUS")
    assert order.index("BUILDING_MONUMENT") < order.index("UNIT_BUILDER")


def test_with_the_monument_built_a_campus_or_builder_outranks_the_army_floor_unit():
    centre = ["DISTRICT_CITY_CENTER@10,10"]
    c = city(population=3, buildings=["PALACE", "MONUMENT"], districts=centre)
    ctx = replace(GARRISONED_EARLY, army=0, builders=0)
    order = [o.item for o in rank_production(c, _monument_and_growth_menu(), ctx)]
    assert order[0] == "UNIT_BUILDER"  # The best growth option; the Warrior yields to it only.
    campus_only = [o for o in _monument_and_growth_menu() if o.item != "UNIT_BUILDER"]
    assert rank_production(c, campus_only, ctx)[0].item == "DISTRICT_CAMPUS"


def test_demoted_army_floor_units_keep_their_order_when_the_district_fails():
    c = city(population=3, buildings=["PALACE"], districts=["DISTRICT_CITY_CENTER@10,10"])
    ctx = replace(GARRISONED_EARLY, army=0)
    warrior = option("UNIT", "UNIT_WARRIOR", 3)
    archer = option("UNIT", "UNIT_ARCHER", 12)
    holy = option("DISTRICT", "DISTRICT_HOLY_SITE", 4)
    w = ProductionWeights()
    assert score(warrior, c, ctx, w) > score(archer, c, ctx, w) > score(holy, c, ctx, w)
    demoted = [o.item for o in rank_production(c, [warrior, archer, holy], ctx)]
    assert demoted.index("DISTRICT_HOLY_SITE") < demoted.index("UNIT_WARRIOR")
    assert demoted.index("UNIT_WARRIOR") < demoted.index("UNIT_ARCHER")
    # The district is skipped or fails in `_start`: the next choice is the Warrior, not the Archer.
    after = [o.item for o in rank_production(c, [warrior, archer, holy], ctx, w, {holy.item})]
    assert after[0] == "UNIT_WARRIOR" and after.index("UNIT_ARCHER") > 0


def test_a_rejected_wonder_race_is_not_started_when_everything_above_it_is_refused():
    # Issue 323: with wonder_races on, a NO-GO wonder scores 0 but used to stay in the list.
    c = city()
    menu = [option("BUILDING", "BUILDING_STONEHENGE", 20, cost=180), option("UNIT", "UNIT_BUILDER")]
    ctx = replace(MID, turn=77, difficulty="DEITY", rivals=5, army=9)
    game = ScriptedGame(refuse={"UNIT_BUILDER": "ERR:NOPE"})
    run(choose_for_city(game, c, menu, ctx, ProductionWeights(wonder_races=True)))
    assert all(call[2] != "BUILDING_STONEHENGE" for call in game.set_calls)
    off = ScriptedGame(refuse={"UNIT_BUILDER": "ERR:NOPE"})
    run(choose_for_city(off, c, menu, ctx, ProductionWeights()))
    assert any(call[2] == "BUILDING_STONEHENGE" for call in off.set_calls)


def test_a_wonder_the_ranking_approved_is_started_with_the_same_alternative():
    # Issue 328 (review): expected value 5.41 beats a Granary's 1.0 but not the old constant
    # 5.0 (needs 5.75), so a guard scoring with the unchanged context rejected a ranked wonder.
    c = city(production=8.0)
    menu = [
        option("BUILDING", "BUILDING_STONEHENGE", 20, cost=180),
        option("BUILDING", "BUILDING_GRANARY", 20, cost=60),
    ]
    ctx = ProductionContext(
        turn=33, num_cities=2, army=9, builders=2, difficulty="PRINCE", rivals=4
    )
    w = ProductionWeights(wonder_races=True)
    assert rank_production(c, menu, ctx, w)[0].item == "BUILDING_STONEHENGE"
    game = ScriptedGame()
    run(choose_for_city(game, c, menu, ctx, w))
    assert game.set_calls and game.set_calls[0][2] == "BUILDING_STONEHENGE"
    off = ScriptedGame()
    run(choose_for_city(off, c, menu, ctx, ProductionWeights()))
    assert off.set_calls


def test_an_unavailable_district_refreshes_the_race_alternative_for_the_guard():
    # Issue 328 (review): a Commercial Hub worth 5.0 makes the race NO-GO;
    # when the game will not start it, the alternative is the Granary and the wonder is GO.
    c = city(production=8.0)
    hub = option("DISTRICT", "DISTRICT_COMMERCIAL_HUB", 20, cost=54)
    menu = [hub, option("BUILDING", "BUILDING_STONEHENGE", 20, cost=180)]
    menu.append(option("BUILDING", "BUILDING_GRANARY", 20, cost=60))
    ctx = ProductionContext(
        turn=33, num_cities=2, army=9, builders=2, difficulty="PRINCE", rivals=4
    )
    w = ProductionWeights(wonder_races=True)
    assert rank_production(c, menu, ctx, w)[0].item == "DISTRICT_COMMERCIAL_HUB"

    async def capped(city_id, item):
        return SimpleNamespace(zoned=1, allowed=1)  # At the population limit: the hub is skipped.

    reads = SimpleNamespace(district_cap=capped, district_denied=capped)
    game = ScriptedGame()
    run(choose_for_city(game, c, menu, ctx, w, reads=reads))
    assert any(call[2] == "BUILDING_STONEHENGE" for call in game.set_calls)
    off = ScriptedGame()
    run(choose_for_city(off, c, menu, ctx, ProductionWeights(), reads=reads))
    assert off.set_calls


def test_a_refused_district_stops_vetoing_the_wonder_race(caplog):
    import logging

    from civ6_ai.policies.production import _LOGGED_RACES

    _LOGGED_RACES.clear()  # Logged once per key for the process; start this test clean.

    # Issue 328 (review): the Hub is refused at start (not by the cap check); the wonder must
    # then be judged against the Granary, not the Hub that cannot be built.
    c = city(production=8.0)
    menu = [
        option("DISTRICT", "DISTRICT_COMMERCIAL_HUB", 20, cost=54),
        option("BUILDING", "BUILDING_STONEHENGE", 20, cost=180),
        option("BUILDING", "BUILDING_GRANARY", 20, cost=60),
    ]
    ctx = ProductionContext(
        turn=33, num_cities=2, army=9, builders=2, difficulty="PRINCE", rivals=4
    )
    w = ProductionWeights(wonder_races=True)
    game = ScriptedGame(refuse={"DISTRICT_COMMERCIAL_HUB": "ERR:NOPE"})
    with caplog.at_level(logging.INFO):
        run(choose_for_city(game, c, menu, ctx, w))
    assert game.set_calls[-1][2] == "BUILDING_STONEHENGE"
    race = [m for m in caplog.messages if m.startswith("wonder race")]
    assert "NO-GO" in race[0] and "GO" in race[-1] and "NO-GO" not in race[-1]
    assert "alt 1.0" in race[-1]


def test_a_refused_district_leaves_the_ranking_alone_with_wonder_races_off(monkeypatch):
    # Issue 328 (review): the refusal rerank is part of the opt-in race wiring, so a run with the
    # flag off ranks once, as before the change.
    import civ6_ai.policies.production as production

    calls = []
    real = production.rank_production

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(production, "rank_production", counting)
    menu = [
        option("DISTRICT", "DISTRICT_COMMERCIAL_HUB", 20, cost=54),
        option("BUILDING", "BUILDING_GRANARY", 20, cost=60),
    ]
    ctx = ProductionContext(turn=33, num_cities=2, army=9, builders=2)
    game = ScriptedGame(refuse={"DISTRICT_COMMERCIAL_HUB": "ERR:NOPE"})
    run(choose_for_city(game, city(production=8.0), menu, ctx, ProductionWeights()))
    assert game.set_calls[-1][2] == "BUILDING_GRANARY"
    assert len(calls) == 1


def test_replacements_are_read_once_per_game_and_logged(caplog, monkeypatch):
    from civ6_ai.policies import game_data

    monkeypatch.setattr(game_data, "UNIQUE_BUILDINGS", dict(game_data.UNIQUE_BUILDINGS))

    class ReplaceGame(FocusGame):
        reads = 0

        async def execute_lua(self, code, context="gamecore"):
            if "BuildingReplaces" not in code:
                return "CTDONE"
            ReplaceGame.reads += 1
            return "BR|BUILDING_PRASAT|BUILDING_TEMPLE\nRPDONE"

    game = ReplaceGame(cities=[fx.city_info()])
    policy = CityProductionPolicy()
    with caplog.at_level("INFO"):
        for _ in range(3):
            run(policy.assign(game))
    assert ReplaceGame.reads == 1
    assert "1 buildings" in caplog.text


# ----- a settler before the camp force (issue 369) -----


def settler_vs_slinger(weights=None, threats=(), **ctx):
    """The T24 pick: a settler (about 10 after the discount) against a camp Slinger."""
    base = dict(
        turn=24, num_cities=2, builders=2, recon=1, army=4, sites_ok=True, camp_units=4,
        camp_wants="any",
    )  # fmt: skip
    context = ProductionContext(**{**base, **ctx})
    options = [option("UNIT", "UNIT_SLINGER", 3), option("UNIT", "UNIT_SETTLER", 8)]
    ranked = rank_production(city(threats=threats, population=3), options, context, weights)
    return [o.item for o in ranked]


def test_a_buildable_settler_outranks_a_camp_unit_when_the_camp_does_not_block():
    assert settler_vs_slinger()[0] == "UNIT_SETTLER"


def test_the_camp_unit_wins_when_the_camp_blocks_expansion():
    assert settler_vs_slinger(held_settlers=1)[0] == "UNIT_SLINGER"


def test_the_camp_unit_wins_in_a_threatened_city():
    near = [threat(distance=1) for _ in range(3)]
    assert settler_vs_slinger(threats=near)[0] != "UNIT_SETTLER"


def test_the_camp_unit_wins_when_the_settler_posture_is_off():
    weights = ProductionWeights(settler_before_camp=False, opening_choice=False)  # 459 off.
    assert settler_vs_slinger(weights)[0] == "UNIT_SLINGER"


def test_the_settler_first_rule_keeps_the_first_defender_and_the_scout():
    ctx = ProductionContext(
        turn=24, num_cities=2, builders=2, recon=0, army=4, sites_ok=True, camp_units=4
    )
    options = [option("UNIT", "UNIT_WARRIOR", 3), option("UNIT", "UNIT_SETTLER", 8)]
    ungarrisoned = city(population=3, garrison_unit=None)
    base = score(options[0], ungarrisoned, ctx, ProductionWeights())
    ranked = rank_production(ungarrisoned, options, ctx)
    assert ranked[0].item == "UNIT_WARRIOR" and base > 10
    scout = [option("UNIT", "UNIT_SCOUT", 3), option("UNIT", "UNIT_SETTLER", 8)]
    assert rank_production(city(population=3), scout, ctx)[0].item == "UNIT_SCOUT"


def test_demoted_camp_units_keep_their_relative_order():
    ctx = ProductionContext(
        turn=24, num_cities=2, builders=2, recon=1, army=4, sites_ok=True, camp_units=4,
        camp_wants="any",
    )  # fmt: skip
    units = [option("UNIT", "UNIT_WARRIOR", 3), option("UNIT", "UNIT_SLINGER", 3)]
    before = [o.item for o in rank_production(city(population=3), units, ctx)]
    both = [*units, option("UNIT", "UNIT_SETTLER", 8)]
    after = [o.item for o in rank_production(city(population=3), both, ctx)]
    assert after[0] == "UNIT_SETTLER" and after[1:] == before


# Issue 388: Walls in a threatened city follow the threat map's reading.
def walls_ctx(**reading):
    from civ6_ai.threat_map import CityReading

    base = dict(threat=21.9, fog=0.0, cover=80.0, damage=8.2, net=0.0, wall_damage=4.1)
    seen = CityReading(**{**base, **reading})
    return replace(
        MID, threatened=frozenset({65536}), mapped=frozenset({65536}), readings={65536: seen}
    )


def walls_score(ctx, c=None):
    c = c or city(threats=[threat()])
    return score(option("BUILDING", "BUILDING_WALLS", 10), c, ctx, ProductionWeights())


def test_walls_in_a_city_the_map_rates_covered_do_not_beat_a_housing_building():
    c = starving(threats=[threat()])
    granary = score(option("BUILDING", "BUILDING_GRANARY"), c, MID, ProductionWeights())
    assert walls_score(walls_ctx(), c) < granary
    assert walls_score(walls_ctx()) < 3.0


def test_walls_with_net_threat_still_rank_first():
    menu = [option("BUILDING", "BUILDING_LIBRARY", 9), option("BUILDING", "BUILDING_WALLS", 10)]
    ctx = walls_ctx(net=15.0, cover=10.0)
    assert best(city(threats=[threat()]), menu, ctx) == "BUILDING_WALLS"
    assert walls_score(ctx) == walls_score(replace(MID, threatened=frozenset({65536})))


def test_fog_keeps_walls_high_and_a_city_without_a_reading_is_unchanged():
    unrated = walls_score(replace(MID, threatened=frozenset({65536})))
    assert walls_score(walls_ctx(fog=12.0)) == unrated
    assert walls_score(walls_ctx()) < walls_score(walls_ctx(fog=5.0)) < unrated


# --- Holy Site when the city is safe and a +3 placement is on offer (issue 375) ------------------

HS = option("DISTRICT", "DISTRICT_HOLY_SITE", turns=8, cost=54)
CAMPUS = option("DISTRICT", "DISTRICT_CAMPUS", turns=8, cost=54)
HS_SETTLER = option("UNIT", "UNIT_SETTLER", turns=6, cost=30)


def holy_ctx(adjacency, **changes):
    base = dict(
        turn=30, num_cities=2, builders=2, recon=1, army=3, sites_ok=True,
        science_districts=0, holy_site_adjacency=adjacency,
    )  # fmt: skip
    return ProductionContext(**{**base, **changes})


def holy_scores(adjacency, c=None, **changes):
    c = c or city(population=3)
    ctx = holy_ctx(adjacency, **changes)
    w = ProductionWeights()
    return score(HS, c, ctx, w), score(CAMPUS, c, ctx, w), score(HS_SETTLER, c, ctx, w)


def test_a_safe_city_ranks_a_plus_3_holy_site_above_a_campus_but_below_a_ready_settler():
    holy, campus, settler = holy_scores(3)
    assert campus < holy < settler


def test_a_plus_2_holy_site_gets_a_smaller_bonus_and_stays_below_a_campus():
    plain, bonus2, bonus3 = (holy_scores(a)[0] for a in (1, 2, 3))
    assert plain < bonus2 < bonus3
    assert bonus2 < holy_scores(2)[1]


def test_a_plus_1_holy_site_gets_no_bonus():
    assert holy_scores(1)[0] == holy_scores(0)[0]
    assert holy_scores(1)[0] < holy_scores(1)[1]


def test_a_threatened_or_ungarrisoned_city_gets_no_bonus():
    base = holy_scores(0)[0]
    assert holy_scores(3, city(population=3, garrison_unit=None))[0] == base
    assert holy_scores(3, city(population=3, threats=[threat(distance=1)]))[0] == base
    assert holy_scores(3, threatened=frozenset({65536}))[0] == base


def test_a_camp_force_short_in_reach_gets_no_bonus():
    base = holy_scores(0)[0]
    near = city(population=3)
    assert holy_scores(3, near, camp_units=2, camp_target=(near.x + 3, near.y))[0] == base
    far = holy_scores(3, near, camp_units=2, camp_target=(near.x + 40, near.y))[0]
    assert far > base


def test_no_bonus_once_a_holy_site_exists_anywhere():
    assert holy_scores(3, districts=frozenset({"HOLY_SITE"}))[0] == holy_scores(0)[0]


def test_a_held_prophet_or_stonehenge_raises_the_value():
    plain = holy_scores(3)[0]
    with_prophet = holy_scores(3, prophet_coming=True)[0]
    assert with_prophet > plain
    assert with_prophet < holy_scores(3, prophet_coming=True)[2]  # Still below a ready settler.
    assert holy_scores(0, prophet_coming=True)[0] > holy_scores(0)[0]


def test_the_appetite_scales_the_bonus_and_zero_turns_it_off():
    ctx = holy_ctx(3)
    c = city(population=3)
    off = score(HS, c, ctx, ProductionWeights(holy_site_appetite=0.0))
    on = score(HS, c, ctx, ProductionWeights())
    half = score(HS, c, ctx, ProductionWeights(holy_site_appetite=0.5))
    assert off < half < on


def test_build_context_sees_a_great_prophet_and_stonehenge():
    empire = run(read_empire(fx.FakeGame()))
    stone = city(buildings=["PALACE", "BUILDING_STONEHENGE"])
    prophet = build_unit(fx.unit_info(unit_type="UNIT_GREAT_PROPHET"))
    assert build_context(empire, [prophet], (), [city()]).prophet_coming
    assert build_context(empire, [], (), [stone]).prophet_coming
    assert build_context(empire, [], ["BUILDING_STONEHENGE"], [city()]).prophet_coming
    assert not build_context(empire, [], (), [city()]).prophet_coming


def holy_game(adjacency=3):
    options = [
        lq.ProductionOption("DISTRICT", "DISTRICT_HOLY_SITE", 54, 8, -1),
        lq.ProductionOption("DISTRICT", "DISTRICT_CAMPUS", 54, 8, -1),
    ]
    game = CountingGame(cities=idle_cities(), production=options)
    game.districts = [lq.DistrictPlacement(6, 6, {}, adjacency, "Hills")]
    return game


def test_the_handler_builds_the_holy_site_in_a_safe_city_and_reads_the_advisor_once_per_city():
    game = holy_game(3)
    policy = CityProductionPolicy()
    run(policy.assign(game))
    assert game.set_calls[0][2] == "DISTRICT_HOLY_SITE"
    # One read for the context; the start reads the placement itself.
    calls = game.advisor_calls
    game.set_calls.clear()
    run(policy.assign(game))
    assert game.advisor_calls - calls == 1  # Only `_start`'s read; the context read is cached.
    assert policy._holy_adjacency[65536][1] == 3


def test_the_cached_adjacency_is_read_again_after_the_reread_turns():
    game = holy_game(1)
    policy = CityProductionPolicy()
    run(policy.assign(game))
    turn = policy._holy_adjacency[65536][0]
    game.districts = [lq.DistrictPlacement(6, 6, {}, 3, "Hills")]  # Borders grew.
    policy._holy_adjacency[65536] = (turn - 3, 1)
    run(policy.assign(game))
    assert policy._holy_adjacency[65536][1] == 1  # Too soon: still the cached read.
    policy._holy_adjacency[65536] = (turn - 10, 1)
    run(policy.assign(game))
    assert policy._holy_adjacency[65536] == (turn, 3)


def test_walls_are_worth_the_damage_they_save_not_the_damage_they_take():
    # Codex review (issue 388): equal incoming damage, so melee (15% reaches the walls) gains more
    # from Walls than siege (all of it reaches them).
    melee = walls_score(walls_ctx(damage=20.0, wall_damage=3.0))
    siege = walls_score(walls_ctx(damage=20.0, wall_damage=20.0))
    assert melee > siege


def test_issue_416_camp_demand_is_dropped_while_the_camp_does_not_block_expansion():
    from dataclasses import replace

    from civ6_ai.policies.production import ProductionContext, ProductionWeights, camp_demand_gate

    w = ProductionWeights()
    # After the opening turns (issue 459 values the unit in them; see test_opening_choice.py).
    open_ctx = replace(
        ProductionContext(turn=90, num_cities=2), camp_units=3, held_settlers=0, sites_ok=True
    )
    assert camp_demand_gate(open_ctx, w).camp_units == 0
    held = replace(open_ctx, held_settlers=1)
    assert camp_demand_gate(held, w).camp_units == 3
    assert camp_demand_gate(held, w).camp_blocks
    no_site = replace(open_ctx, sites_ok=False)
    assert camp_demand_gate(no_site, w).camp_units == 3
    kept = ProductionWeights(camp_demand_when_open=True)
    assert camp_demand_gate(open_ctx, kept).camp_units == 3
    assert camp_demand_gate(replace(open_ctx, camp_units=0), w).camp_units == 0


# ----- issue 453: a pressed city builds its settler when the role plan covers its defence -----

# STD_T1_03, T11 (PR 452): the capital pressed with two hostiles near, garrisoned, a site known.
CID = 65536
T11 = ProductionContext(
    turn=11,
    num_cities=1,
    recon=1,
    army=2,
    sites_ok=True,
    threatened=frozenset({CID}),
    short=frozenset({CID}),
    mapped=frozenset({CID}),
    near={CID: 2},
    reach_aware=True,
)


def with_cover(ctx, assigned, residual):
    from civ6_ai.policies.production import covered_cities
    from civ6_ai.role_allocator import CityCover

    c = replace(ctx, cover={CID: CityCover(assigned, residual, 10.0, 2.0)})
    return replace(c, covered=covered_cities(c.cover, ProductionWeights()))


def t11_city():
    return city(threats=[threat(), threat(x=13)], population=3, buildings=["PALACE"])


def test_a_pressed_city_with_an_assigned_defender_and_modest_threat_builds_the_settler():
    ctx = with_cover(T11, assigned=1, residual=2.5)
    c = t11_city()
    menu = [o for o in MENU if o.item != "BUILDING_WALLS"]  # Not offered this early.
    assert best(c, menu, ctx) == "UNIT_SETTLER"
    # Discounted a little by the threat left over, not zeroed.
    full = score(
        MENU[1],
        c,
        replace(ctx, cover={}, covered=frozenset(), short=frozenset()),
        ProductionWeights(),
    )
    got = score(MENU[1], c, ctx, ProductionWeights())
    assert 0 < got < full


def test_a_short_city_defers_the_settler():
    # No defender available: the plan left the city without one.
    none = with_cover(T11, assigned=0, residual=9.0)
    assert score(MENU[1], t11_city(), none, ProductionWeights()) == 0.0
    # A defender assigned but a large threat left over: still short.
    big = with_cover(T11, assigned=1, residual=20.0)
    assert score(MENU[1], t11_city(), big, ProductionWeights()) == 0.0


def test_without_a_plan_a_pressed_city_defers_the_settler_as_before():
    assert score(MENU[1], t11_city(), T11, ProductionWeights()) == 0.0


def test_a_covered_city_is_not_pressed_so_the_defender_demand_does_not_double_count():
    from civ6_ai.policies.production import is_pressed

    c = t11_city()
    assert is_pressed(c, T11)
    assert not is_pressed(c, with_cover(T11, 1, 2.5))
    assert is_pressed(c, with_cover(T11, 0, 9.0))


def test_city_cover_counts_assigned_defenders_and_the_pressure_left():
    from civ6_ai.role_allocator import (
        AllocatorSettings,
        AllocState,
        Assignment,
        CityIn,
        Plan,
        city_cover,
    )

    city_in = CityIn(CID, 10, 10, net=10.0, hostile_turns=2.0)
    state = AllocState(11, (), (city_in,))
    key = f"city:{CID}"
    plan = Plan(11, (Assignment(7, "defend", key, 1.0, "", 0.0, False),))
    got = city_cover(state, plan, AllocatorSettings())[CID]
    empty = city_cover(state, Plan(11, ()), AllocatorSettings())[CID]
    assert got.assigned == 1 and empty.assigned == 0
    assert got.residual == empty.residual > 0  # Pressure after the first defender, no floor.


# ----- issue 453: the settler's own survival on the way to a site -----


def trip(ctx, heat, turns, escorts):
    tiles = ((11, 10),) if escorts else ()  # Beside the fixture city at 10,10.
    return replace(ctx, route_heat=heat, route_turns=turns, escort_tiles=tiles)


def test_covered_city_with_a_quiet_route_builds_the_settler():
    ctx = trip(with_cover(T11, 1, 2.5), heat=0.0, turns=5.0, escorts=0)
    menu = [o for o in MENU if o.item != "BUILDING_WALLS"]
    assert best(t11_city(), menu, ctx) == "UNIT_SETTLER"


def test_covered_city_with_a_route_the_escort_cannot_protect_defers_the_settler():
    from civ6_ai.policies.production import settler_survival

    w = ProductionWeights()
    hot = trip(with_cover(T11, 1, 2.5), heat=90.0, turns=8.0, escorts=1)
    assert settler_survival(hot, w) < 0.6
    # Raise the risk weight: the fitted loss rate alone leaves a hot route a defer only when the
    # city's other builds are worth more; the weight is the owner's lever.
    heavy = replace(w, settler_risk_weight=3.0)
    menu = [o for o in MENU if o.item != "BUILDING_WALLS"]
    assert best(t11_city(), menu, hot, heavy) != "UNIT_SETTLER"


def test_an_escort_and_a_cooler_route_raise_the_survival_between_the_two():
    from civ6_ai.policies.production import settler_survival

    w = ProductionWeights()
    base = with_cover(T11, 1, 2.5)
    c = city(x=10, y=10)
    alone = settler_survival(trip(base, 30.0, 5.0, 0), w, c)
    escorted = settler_survival(trip(base, 30.0, 5.0, 1), w, c)
    cool = settler_survival(trip(base, 10.0, 5.0, 0), w, c)
    assert 0.6 < alone < escorted < 1.0 and alone < cool < 1.0
    assert settler_survival(base, w) == 1.0  # No reading: unchanged.


def test_an_uncovered_city_still_defers_with_a_quiet_route():
    ctx = trip(with_cover(T11, 0, 9.0), heat=0.0, turns=5.0, escorts=3)
    assert score(MENU[1], t11_city(), ctx, ProductionWeights()) == 0.0


def test_a_defender_that_cannot_arrive_before_the_hostiles_covers_nothing_yet():
    from civ6_ai.role_allocator import (
        AllocatorSettings,
        AllocState,
        Assignment,
        CityIn,
        Plan,
        city_cover,
    )

    key = f"city:{CID}"
    city_in = CityIn(CID, 10, 10, net=10.0, hostile_turns=1.0)
    plan = Plan(11, (Assignment(7, "defend", key, 1.0, "", 0.0, False),))
    far = AllocState(11, (), (city_in,), walk={(7, key): 5.0})
    near = AllocState(11, (), (city_in,), walk={(7, key): 1.0})
    assert city_cover(far, plan, AllocatorSettings())[CID].assigned == 0
    assert city_cover(near, plan, AllocatorSettings())[CID].assigned == 1


def test_the_t11_route_keeps_most_of_the_settler():
    # STD_T1_03 T11: route threat 50.6, trip about 8 turns. Archived trips lost 33% at 50+.
    from civ6_ai.policies.production import settler_survival

    ctx = trip(with_cover(T11, 1, 2.5), heat=50.6, turns=8.0, escorts=0)
    assert 0.7 < settler_survival(ctx, ProductionWeights()) < 0.85


# ----- Codex findings on PR 455 (09ba2ee) -----


def test_survival_reads_the_route_from_the_producing_city():
    from civ6_ai.policies.production import settler_survival

    w = ProductionWeights()
    base = replace(with_cover(T11, 1, 2.5), route_heat=0.0, route_turns=5.0)
    # City 10,10 has a hot route; the global (first city's) route is quiet.
    ctx = replace(base, trips={(10, 10): (60.0, 5.0)})
    here = city(x=10, y=10)
    elsewhere = city(x=30, y=20)
    assert settler_survival(ctx, w, here) < 0.8
    assert settler_survival(ctx, w, elsewhere) == pytest.approx(0.95)  # The quiet base loss.


def test_an_escort_far_from_the_city_gives_no_protection():
    from civ6_ai.policies.production import settler_survival

    w = ProductionWeights()
    base = replace(with_cover(T11, 1, 2.5), route_heat=60.0, route_turns=5.0)
    here = city(x=10, y=10)
    far = replace(base, escort_tiles=((40, 10),))
    near = replace(base, escort_tiles=((12, 10),))
    alone = settler_survival(base, w, here)
    assert settler_survival(far, w, here) == alone
    assert settler_survival(near, w, here) > alone


def test_a_covered_city_is_not_switched_off_its_settler_by_the_short_list():
    from civ6_ai.policies.production import effective_short

    w = ProductionWeights()
    defence = SimpleNamespace(short_ids=frozenset({CID}), cover=with_cover(T11, 1, 2.5).cover)
    assert effective_short(defence, w) == frozenset()
    uncovered = SimpleNamespace(short_ids=frozenset({CID}), cover=with_cover(T11, 0, 9.0).cover)
    assert effective_short(uncovered, w) == frozenset({CID})
    assert effective_short(None, w) is None


def test_escort_reach_uses_the_configured_map_width():
    from civ6_ai.policies.production import settler_survival

    w = ProductionWeights()
    base = replace(with_cover(T11, 1, 2.5), route_heat=60.0, route_turns=5.0)
    c = city(x=0, y=10)
    unit = ((73, 10),)
    narrow = replace(base, escort_tiles=unit, map_width=74)  # Wraps: one tile away.
    wide = replace(base, escort_tiles=unit, map_width=84)  # Eleven tiles away.
    assert settler_survival(narrow, w, c) > settler_survival(wide, w, c)
