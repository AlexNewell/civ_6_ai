"""Issue 434: settler now, in the soonest city, queued after its current build."""

import asyncio
import logging
from dataclasses import replace

import pytest
from civ_mcp import lua as lq
from civ_mcp.lua._helpers import SENTINEL

from civ6_ai.policies.production import (
    CityProductionPolicy,
    ProductionContext,
    ProductionWeights,
    SettlerPeer,
    faster_settler_peer,
    score,
    settler_block,
    settler_peer_factor,
)
from civ6_ai.policies.settler_plan import (
    AppendRequest,
    QueueRead,
    Reservation,
    build_append_query,
    build_queue_query,
    keep_reservation,
    parse_append,
    parse_queue,
    plan_line,
    queue_grew,
    soonest_peer,
)
from fixtures import civ_state as fx
from test_policy_production import ScriptedGame, option
from test_policy_production import city as make_city

ALPHA, BETA = 65536, 65537
MENU = [
    lq.ProductionOption("UNIT", "UNIT_SETTLER", 80, 8, -1),
    lq.ProductionOption("BUILDING", "BUILDING_LIBRARY", 90, 9, -1),
]


class FakeConn:
    """Answers the append and queue reads; `grows` says whether the append takes effect."""

    def __init__(self, grows=True, size=1):
        self.grows = grows
        self.sizes = {ALPHA % 65536: size, BETA % 65536: size}
        self.queued: set[int] = set()
        self.appended: list[str] = []

    async def execute_write(self, lua):
        if "VALUE_APPEND" in lua:
            self.appended.append(lua)
            cid = int(lua.split("GetCity(me, ")[1].split(" %")[0]) % 65536
            before = self.sizes[cid]
            if self.grows:
                self.sizes[cid] += 1
                self.queued.add(cid)
            return [f"APPENDED|{before}|true", SENTINEL]
        out = []
        for cid, size in self.sizes.items():
            n = 1 if cid in self.queued else 0
            out.append(f"QUEUE|{cid}|{size}|{n}|false")
        return out + [SENTINEL]


def cities(alpha_left=2, beta_left=9, **alpha):
    return [
        fx.city_info(
            city_id=ALPHA,
            name="Alpha",
            production=12.0,
            production_turns_left=alpha_left,
            currently_building="BUILDING_LIBRARY",
            **alpha,
        ),
        fx.city_info(
            city_id=BETA,
            name="Beta",
            x=30,
            y=20,
            production=4.0,
            production_turns_left=beta_left,
            currently_building="BUILDING_LIBRARY",
        ),
    ]


def make(conn=None, **game_kw):
    game = ScriptedGame(production=MENU, **game_kw)
    game.conn = conn
    return game


def run(coro):
    return asyncio.run(coro)


def policy(**weights):
    p = CityProductionPolicy(weights=ProductionWeights(**weights) if weights else None)
    p.expansion.sites_known = True
    return p


def plan_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("settler_plan")]


def test_busy_soonest_city_gets_the_settler_queued_and_nothing_switches(caplog):
    caplog.set_level(logging.INFO)
    conn = FakeConn()
    game = make(conn, cities=cities())
    run(policy().assign(game))
    assert len(conn.appended) == 1 and "% 65536" in conn.appended[0]
    assert game.set_calls == []  # No busy city switched, no queue replaced.
    line = plan_lines(caplog)[-1]
    assert "city=Alpha" in line and "mode=queued" in line and "queue=2" in line


def test_failed_append_makes_a_reservation_that_scales_the_others(caplog):
    caplog.set_level(logging.INFO)
    conn = FakeConn(grows=False)
    p = policy()
    run(p.assign(make(conn, cities=cities())))
    assert p._reservation is not None and p._reservation.city_id == ALPHA
    assert "mode=reserved" in plan_lines(caplog)[-1]
    w = ProductionWeights()
    ctx = ProductionContext(
        turn=42, num_cities=2, builders=2, recon=1, army=4, settler_reserved=ALPHA
    )
    opt = option("UNIT", "UNIT_SETTLER", 8, cost=80)
    free = replace(ctx, settler_reserved=None)
    beta = make_city(population=3, buildings=["PALACE"], city_id=BETA)
    alpha = make_city(population=3, buildings=["PALACE"], city_id=ALPHA)
    assert score(opt, beta, ctx, w) == pytest.approx(
        score(opt, beta, free, w) * w.settler_reserve_factor
    )
    assert score(opt, alpha, ctx, w) == pytest.approx(
        score(opt, alpha, free, w) * w.settler_reserve_boost
    )


def test_reservation_is_honoured_when_the_city_goes_idle():
    conn = FakeConn(grows=False)
    p = policy()
    run(p.assign(make(conn, cities=cities())))
    assert p._reservation is not None
    idle = cities()
    idle[0] = fx.city_info(
        city_id=ALPHA, name="Alpha", production=12.0, currently_building="nothing"
    )
    game = make(conn, cities=idle)
    run(p.assign(game))
    assert [c[2] for c in game.set_calls] == ["UNIT_SETTLER"]
    assert game.set_calls[0][0] == ALPHA


def test_reservation_dropped_when_its_city_is_threatened(caplog):
    caplog.set_level(logging.INFO)
    conn = FakeConn(grows=False)
    p = policy()
    run(p.assign(make(conn, cities=cities())))
    assert p._reservation is not None
    hot = cities(population=1)  # Too small to build a settler: no longer eligible.
    run(p.assign(make(conn, cities=hot)))
    assert p._reservation is None or p._reservation.city_id != ALPHA
    assert any("dropped" in r.getMessage() for r in caplog.records)


def test_reservation_drops_when_another_city_is_clearly_sooner():
    peers = [SettlerPeer(1, "A", 12.0, 2), SettlerPeer(2, "B", 4.0, 9)]
    res = Reservation(2, 29, 40)
    kept, why = keep_reservation(res, peers, 9, 80, 41, 3.0, 12)
    assert kept is None and "sooner" in why
    kept, why = keep_reservation(Reservation(1, 9, 40), peers, 9, 80, 41, 3.0, 12)
    assert kept is not None and not why
    assert keep_reservation(Reservation(1, 9, 40), peers, 9, 80, 60, 3.0, 12)[0] is None
    assert keep_reservation(Reservation(3, 9, 40), peers, 9, 80, 41, 3.0, 12)[0] is None


def test_idle_city_just_picks_the_settler(caplog):
    caplog.set_level(logging.INFO)
    conn = FakeConn()
    idle = cities()
    idle[0] = fx.city_info(
        city_id=ALPHA, name="Alpha", production=12.0, currently_building="nothing"
    )
    game = make(conn, cities=idle)
    run(policy().assign(game))
    assert conn.appended == []
    assert [c[2] for c in game.set_calls] == ["UNIT_SETTLER"]
    assert "mode=idle" in plan_lines(caplog)[-1]


def test_queued_settler_counts_toward_the_in_flight_cap(caplog):
    caplog.set_level(logging.INFO)
    conn = FakeConn()
    p = policy()
    run(p.assign(make(conn, cities=cities())))
    assert len(conn.appended) == 1
    run(p.assign(make(conn, cities=cities(alpha_left=1))))
    assert len(conn.appended) == 1  # Not a second one.
    line = plan_lines(caplog)[-1]
    assert "wanted=false" in line  # The queued one counted: the cap or in-flight gate blocks.
    ctx = ProductionContext(turn=42, num_cities=1, settlers=0)
    assert settler_block(ctx, ProductionWeights()) == ""
    assert settler_block(replace(ctx, settlers=1), ProductionWeights())


def test_a_queued_settler_in_another_city_is_not_queued_again_after_a_restart():
    conn = FakeConn()
    conn.queued.add(BETA % 65536)  # The queue already holds one; this policy has no memory.
    p = policy()
    run(p.assign(make(conn, cities=cities())))
    assert conn.appended == []


def test_without_a_connection_the_plan_reserves():
    p = policy()
    game = make(None, cities=cities())
    run(p.assign(game))
    assert game.set_calls == []
    assert p._reservation is not None


def test_plan_off_does_nothing():
    conn = FakeConn()
    game = make(conn, cities=cities())
    run(policy(settler_queue=False).assign(game))
    assert conn.appended == []


def test_repeated_failures_stop_the_append_attempts():
    conn = FakeConn(grows=False)
    p = policy(settler_append_tries=2)
    for _ in range(4):
        run(p.assign(make(conn, cities=cities())))
    assert len(conn.appended) == 2


def test_soonest_peer_picks_the_least_wait_plus_build():
    peers = [SettlerPeer(1, "A", 12.0, 2), SettlerPeer(2, "B", 4.0, 0)]
    assert soonest_peer(peers, 80) == (peers[0], 9)
    assert soonest_peer([], 80) is None


# ---- Lua -------------------------------------------------------------------------------------


def test_append_lua_checks_then_appends_and_validates_names():
    lua = build_append_query(65536, "UNIT_SETTLER")
    assert (
        lua.index("CanStartOperation") < lua.index("VALUE_APPEND") < lua.index("RequestOperation")
    )
    assert "VALUE_EXCLUSIVE" not in lua and '"UNIT_SETTLER"' in lua
    for bad in ('UNIT_X"] print("x', "unit_settler", "UNIT_A B", ""):
        with pytest.raises(ValueError):
            build_append_query(1, bad)
    for bad_id in ("1; os.exit()", -1, True, 1.5):
        with pytest.raises(ValueError):
            build_append_query(bad_id)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        build_queue_query("UNIT_X') end")


def test_parsing_and_success_requires_the_queue_to_grow():
    req = parse_append(["APPENDED|1|true", SENTINEL])
    assert req == AppendRequest(True, 1)
    assert not parse_append(["ERR:CANNOT_START|1"]).ok
    assert not parse_append([]).ok
    grown = QueueRead(2, 1, False)
    assert queue_grew(req, grown) and grown.queued == 1
    assert not queue_grew(req, QueueRead(1, 1, True))
    assert not queue_grew(req, None)
    assert not queue_grew(AppendRequest(False, None, "x"), grown)
    reads = parse_queue(["QUEUE|1|2|2|true", "junk", "QUEUE|x|1|1|true", SENTINEL])
    assert reads[1].queued == 1  # Two entries, the current one a settler.


def test_plan_line_is_one_structured_line():
    line = plan_line(42, True, "", "Rome", 7, "queued", 2)
    assert (
        line == "settler_plan turn=42 wanted=true why=- city=Rome eta=7 walk=- mode=queued queue=2"
    )
    assert "wanted=false why=no safe site" in plan_line(
        5, False, "no safe site", None, None, "none", None
    )


# ---- Walk-inclusive delivery (issue 434 revision) ----------------------------------------------


class FakeMovement:
    """Stands in for the shared movement service: walking turns by the city's start tile."""

    def __init__(self, turns_by_x):
        self.turns_by_x = turns_by_x
        self.asked: list[tuple] = []

    def estimate(self, start, goal, moves):
        self.asked.append((start, goal, moves))
        return self.turns_by_x[start[0]], "walk"


def far_capital_cities():
    # Alpha (capital, x=10) frees in 2 turns at 12 production; Beta (x=30) in 3 at 8.
    return [
        fx.city_info(
            city_id=ALPHA,
            name="Alpha",
            production=12.0,
            production_turns_left=2,
            currently_building="BUILDING_LIBRARY",
        ),
        fx.city_info(
            city_id=BETA,
            name="Beta",
            x=30,
            y=20,
            production=8.0,
            production_turns_left=3,
            currently_building="BUILDING_LIBRARY",
        ),
    ]


def test_nearer_secondary_city_beats_the_capital_when_its_walk_is_long(caplog):
    caplog.set_level(logging.INFO)
    conn = FakeConn()
    p = policy()
    p.expansion.best_site = (35, 20)
    p.movement = FakeMovement({10: 20, 30: 3})  # Alpha 2+7+20 = 29; Beta 3+10+3 = 16.
    run(p.assign(make(conn, cities=far_capital_cities())))
    assert conn.queued == {BETA % 65536}
    line = plan_lines(caplog)[-1]
    assert "city=Beta" in line and "eta=16" in line and "walk=3" in line
    assert p.movement.asked[0][2] == ProductionWeights().settler_moves


def test_capital_still_wins_with_equal_walks():
    conn = FakeConn()
    p = policy()
    p.expansion.best_site = (35, 20)
    p.movement = FakeMovement({10: 3, 30: 3})  # Alpha 12, Beta 16.
    run(p.assign(make(conn, cities=far_capital_cities())))
    assert conn.queued == {ALPHA % 65536}


def test_unknown_best_site_falls_back_to_build_turns_and_says_so(caplog):
    caplog.set_level(logging.INFO)
    conn = FakeConn()
    p = policy()
    p.movement = FakeMovement({10: 20, 30: 3})  # No best site: never asked.
    run(p.assign(make(conn, cities=far_capital_cities())))
    assert conn.queued == {ALPHA % 65536}
    assert p.movement.asked == []
    line = plan_lines(caplog)[-1]
    assert "walk=-" in line and "walk unknown" in line


def test_peer_factor_counts_the_walk_on_both_sides():
    w = ProductionWeights()
    own = SettlerPeer(1, "Own", 8.0, 0, 3)
    far_capital = SettlerPeer(2, "Rome", 12.0, 2, 20)  # 2 + 7 + 20 = 29.
    assert faster_settler_peer(1, 80, [own, far_capital]) == (far_capital, 29)
    # Own settler 8 turns + 3 walk = 11 against 29: not slower, so no discount.
    assert settler_peer_factor(1, 8, 80, [own, far_capital], w) == 1.0
    near = SettlerPeer(3, "Near", 12.0, 0, 0)  # 7.
    assert settler_peer_factor(1, 8, 80, [own, near], w) == w.settler_peer_factor


# ---- Codex findings on a36e950 ------------------------------------------------------------------


def test_settler_cost_is_read_afresh_before_comparing_cities():
    # Waits/production 1/4 and 16/12: cost 80 favours the first (21 v 23), cost 110 the second
    # (29 v 26). The cached cost was 80; the game now says 110.
    menu = [lq.ProductionOption("UNIT", "UNIT_SETTLER", 110, 8, -1), MENU[1]]
    conn = FakeConn()
    p = policy()
    p._settler_cost = 80.0
    two = [
        fx.city_info(
            city_id=ALPHA,
            name="Alpha",
            production=4.0,
            production_turns_left=1,
            currently_building="BUILDING_LIBRARY",
        ),
        fx.city_info(
            city_id=BETA,
            name="Beta",
            x=30,
            y=20,
            production=12.0,
            production_turns_left=16,
            currently_building="BUILDING_LIBRARY",
        ),
    ]
    game = ScriptedGame(production=menu, cities=two)
    game.conn = conn
    run(p.assign(game))
    assert conn.queued == {BETA % 65536}


def test_a_city_that_just_took_a_long_build_no_longer_counts_as_free():
    class RefusesSettlerInAlpha(ScriptedGame):
        async def set_city_production(self, city_id, item_type, item_name, x=None, y=None):
            if city_id == ALPHA and item_name == "UNIT_SETTLER":
                return "ERR:CANNOT_PRODUCE|UNIT_SETTLER"
            return await super().set_city_production(city_id, item_type, item_name, x, y)

    idle = [
        fx.city_info(city_id=ALPHA, name="Alpha", production=40.0, currently_building="nothing"),
        fx.city_info(
            city_id=BETA, name="Beta", x=30, y=20, production=4.0, currently_building="nothing"
        ),
    ]
    game = RefusesSettlerInAlpha(production=MENU, cities=idle)
    run(policy(science=3.0).assign(game))  # A Library worth more than a discounted settler.
    picked = {c[0]: c[2] for c in game.set_calls if c[2] != "UNIT_SETTLER" or c[0] == BETA}
    # Alpha took the Library (9 turns), so it would deliver after 9 + 2 = 11 turns, not 2:
    # Beta's own settler (8 turns) is no longer slower, and Beta builds it.
    assert picked[BETA] == "UNIT_SETTLER"
