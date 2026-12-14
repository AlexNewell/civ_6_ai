import asyncio

import pytest
from civ_mcp import game_state

from civ6_ai import combat_confirm as cc
from civ6_ai.policies.military import _DAMAGE_DEALT, attack_landed

# STD_T1_03 turn 16: the first Warrior's reply, as civ6-mcp gave it (target still at 100 HP), and
# the second's, which read the Slinger at 43 in one run and 100 in the other.
FIRST = (
    "MELEE_ATTACK|target:UNIT_SLINGER at (58,9)|enemy HP:100 -> 100/100|your HP:100 -> 100 CS:20"
)
SECOND_STALE = (
    "MELEE_ATTACK|target:UNIT_SLINGER at (58,9)|enemy HP:100 -> 100/100|your HP:100 -> 100 CS:20"
)
SECOND = "MELEE_ATTACK|target:UNIT_SLINGER at (58,9)|enemy HP:43 -> 43/100|your HP:83 -> 83 CS:20"


def reading(target, attacker=100, city=False):
    return cc.Reading(target, 100, attacker, city)


class Script:
    """Hands out readings in order, repeating the last."""

    def __init__(self, *readings):
        self.readings = list(readings)
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        return self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]


def run(coro):
    return asyncio.run(coro)


def test_stale_then_fresh_ends_on_the_fresh_value():
    core = Script(reading(100), reading(100), reading(24, 92))
    ui = Script(reading(100, 100), reading(24, 92))
    c = run(cc.confirm_combat(core, ui, 100, 100))
    assert (c.target_hp, c.attacker_hp) == (24, 92)
    assert c.confirmed and c.ui_synced
    assert (c.core_reads, c.ui_reads) == (3, 2)


def test_the_target_gone_confirms_a_kill():
    c = run(cc.confirm_combat(Script(reading(None, 80)), Script(reading(None, 80)), 43, 83))
    assert c.confirmed and c.target_hp is None and c.core_reads == 1


def test_the_attacker_hit_alone_confirms_the_combat():
    c = run(cc.confirm_combat(Script(reading(100, 70)), Script(reading(100, 70)), 100, 100))
    assert c.confirmed and c.attacker_hp == 70


def test_gives_up_after_the_bound_and_asks_nothing_of_the_ui():
    s = cc.ConfirmSettings(max_core_reads=4)
    core, ui = Script(reading(100)), Script(reading(50))
    c = run(cc.confirm_combat(core, ui, 100, 100, s))
    assert not c.confirmed and core.calls == 4 and ui.calls == 0


def test_a_ui_that_never_agrees_stops_at_its_bound():
    s = cc.ConfirmSettings(max_ui_reads=3)
    ui = Script(reading(100))
    c = run(cc.confirm_combat(Script(reading(24)), ui, 100, 100, s))
    assert c.confirmed and not c.ui_synced and ui.calls == 3


def test_a_city_tile_gets_the_shorter_bound():
    core = Script(reading(100, 100, city=True))
    c = run(cc.confirm_combat(core, Script(reading(100)), 100, 100))
    assert not c.confirmed and core.calls == cc.ConfirmSettings().max_city_reads


def test_time_is_measured_with_the_given_clock():
    ticks = iter([10.0, 10.5])
    c = run(
        cc.confirm_combat(
            Script(reading(1)), Script(reading(1)), 100, 100, clock=lambda: next(ticks)
        )
    )
    assert c.seconds == pytest.approx(0.5)


def test_parse_reading_skips_our_own_unit_on_the_tile_after_a_kill():
    lines = ["ATT|83/100", "UNIT|UNIT_WARRIOR|83/100|owner:0", "---END---"]
    r = cc.parse_reading(lines, "UNIT_SLINGER", 0)
    assert r.target_hp is None and r.attacker_hp == 83


def test_parse_reading_picks_the_unit_of_the_attacked_type():
    lines = [
        "ATT|100/100",
        "UNIT|UNIT_BUILDER|100/100|owner:63",
        "UNIT|UNIT_SLINGER|43/100|owner:63",
        "CITY|owner:63",
    ]
    r = cc.parse_reading(lines, "UNIT_SLINGER", 0)
    assert (r.target_hp, r.target_max, r.city) == (43, 100, True)


def test_the_lua_holds_only_integers_and_no_template_leftovers():
    for core in (True, False):
        lua = cc.build_combat_read("327683", 58.0, 9, core)
        assert "{target_x}" not in lua and "{find}" not in lua and "{SENTINEL}" not in lua
        assert "58" in lua and lua.rstrip().endswith('print("---END---")')
    assert "FindID(327683)" in cc.build_combat_read(327683, 1, 2, True)
    assert "UnitManager.GetUnit(me, 327683)" in cc.build_combat_read(327683, 1, 2, False)
    with pytest.raises(ValueError):
        cc.build_combat_read(1, "2; os.exit()", 3, True)  # type: ignore[arg-type]


def test_a_confirmed_hit_rewrites_the_stale_result_line():
    c = cc.Confirmation(24, 100, 92, True, True, 3, 2, 0.4)
    out = cc.rewrite_result(FIRST, 100, c, 76)
    assert "enemy HP:100 -> 24/100" in out
    assert "your HP:100 -> 92" in out
    assert "Post-combat: 24/100 (confirmed)" in out
    assert _DAMAGE_DEALT.search(out)[1] == "76"
    assert cc.confirmed_target_hp(out) == 24 and cc.confirmed_attacker_hp(out) == 92
    assert attack_landed(out)
    assert cc.combat_read_fields(out) == {
        "core_reads": 3, "ui_reads": 2, "seconds": 0.4, "confirmed": True, "synced": True,
    }  # fmt: skip


def test_a_confirmed_kill_says_killed():
    c = cc.Confirmation(None, 0, 83, True, True, 1, 1, 0.1)
    out = cc.rewrite_result(SECOND, 43, c, 43)
    assert "enemy HP:43 -> KILLED" in out and "damage dealt:43 (killed)" in out
    assert "Target eliminated" in out


def test_the_second_attack_reads_the_same_whether_the_first_was_slow_or_fast():
    # The same game, two timings: the second reply must not depend on which one it was.
    fast = cc.Confirmation(43, 100, 83, True, True, 1, 1, 0.1)
    slow = cc.Confirmation(43, 100, 83, True, True, 4, 2, 0.9)
    a = cc.rewrite_result(SECOND_STALE, 100, fast, 65)
    b = cc.rewrite_result(SECOND_STALE, 100, slow, 65)
    strip = lambda s: s.split("Combat read")[0]  # noqa: E731
    assert strip(a) == strip(b) and "43/100 (confirmed)" in a


def test_unconfirmed_keeps_the_estimate_and_says_so():
    c = cc.Confirmation(None, 0, None, False, False, 6, 0, 1.2)
    out = cc.rewrite_result(FIRST, 100, c, 76)
    assert "est damage dealt:~76" in out and "unconfirmed" in out
    assert cc.confirmed_target_hp(out) is None and cc.confirmed_attacker_hp(out) is None


class FakeConn:
    def __init__(self, core_replies, ui_replies):
        self.core = list(core_replies)
        self.ui = list(ui_replies)
        self.writes = []

    async def execute_read(self, lua, timeout=5.0):
        return self.core.pop(0) if len(self.core) > 1 else self.core[0]

    async def execute_write(self, lua, timeout=5.0):
        self.writes.append(lua)
        if "Combat" in lua or "RequestOperation" in lua or "ATT|" not in lua:
            return ["OK:" + FIRST, "---END---"]
        return self.ui.pop(0) if len(self.ui) > 1 else self.ui[0]


def test_fix_attack_unit_replaces_the_method_and_confirms(monkeypatch):
    monkeypatch.setattr(game_state.GameState, "attack_unit", game_state.GameState.attack_unit)
    original = game_state.GameState.attack_unit
    cc.fix_attack_unit()
    try:
        assert game_state.GameState.attack_unit is not original
        gs = game_state.GameState.__new__(game_state.GameState)
        gs._local_player_id = 0
        gs.conn = FakeConn(
            [
                ["ATT|100/100", "UNIT|UNIT_SLINGER|100/100|owner:63"],
                ["ATT|92/100", "UNIT|UNIT_SLINGER|24/100|owner:63"],
            ],
            [["ATT|92/100", "UNIT|UNIT_SLINGER|24/100|owner:63"]],
        )

        async def no_popup():
            return ""

        gs.dismiss_popup = no_popup
        out = run(gs.attack_unit(1, 58, 9))
        assert "Post-combat: 24/100 (confirmed)" in out
        assert "core=2 ui=1" in out
    finally:
        game_state.GameState.attack_unit = original


def test_fix_attack_unit_raises_if_civ6_mcp_changed(monkeypatch):
    async def attack_unit(self, a, b, c):
        return ""

    monkeypatch.setattr(game_state.GameState, "attack_unit", attack_unit)
    with pytest.raises(RuntimeError):
        cc.fix_attack_unit()


def test_the_policy_takes_the_confirmed_hp_over_its_own_sum():
    from civ6_ai.policies.military import MilitaryPolicy, _Turn

    t = _Turn(16, (), (), (), [], frozenset())
    policy = MilitaryPolicy()
    # The bot believed 100 and the first blow (estimated 76) left 24 after the game's own roll.
    c = cc.Confirmation(31, 100, 90, True, True, 2, 1, 0.2)
    result = cc.rewrite_result(FIRST, 100, c, 76)
    policy._record_hit(t, (58, 9), result, 34.0, 100)
    assert t.target_hp[58, 9] == 31
    assert (58, 9) not in t.killed


def test_a_hidden_target_tile_is_never_read_as_gone():
    # Fog of war (docs/decisions.md): the Lua reads units only on a visible tile, and an unseen
    # tile must not turn into a kill.
    lua = cc.build_combat_read(5, 58, 9, core=True)
    assert lua.index("IsVisible(58, 9)") < lua.index("GetUnits():Members()")
    hidden = cc.parse_reading(["ATT|100/100", "HIDDEN"], "UNIT_SLINGER", 0)
    assert hidden.hidden and hidden.target_hp is None
    assert not cc.changed(100, 100, hidden)

    async def core():
        return hidden

    async def ui():
        return hidden

    c = asyncio.run(cc.confirm_combat(core, ui, 100, 100))
    assert c.target_hp == 100
    assert not c.confirmed
