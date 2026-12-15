# ruff: noqa: E501  (the Lua has long lines)
"""Read a combat's outcome only once the game has applied it (issue 471).

civ6-mcp's `GameState.attack_unit` sends the attack, waits a fixed 0.3 or 0.5 s, and reads the
target once from the UI Lua state (InGame). The game core applies a combat on its own schedule
and the UI state catches up after it, so that single read sometimes shows the target as it was
before the blow (`enemy HP:100 -> 100/100`), and the next unit's combat estimate, which is also
read from the UI state, then sees the stale HP too (STD_T1_03, turn 16: `HP:43` in one run and
`HP:100` in the other for the same two orders). Which one happened depended on how fast the bot
ran, so two runs of the same save and code split.

The replacement here confirms the result instead of waiting for it: it reads the target tile and
the attacker from GameCore (the game's own state) until the target's HP, its presence, or the
attacker's HP differs from before the attack. That is the game having applied the combat.
Bounded: after `max_core_reads` the estimate stands, and the reply says so. The bot's own
decisions (kill, follow-up, role plan) use this value.

A wait for the InGame state to agree was tried and dropped: it never matched (6 reads, about
0.7 s, every combat) although the next combat's InGame estimate already showed the true HP.

There is no sleep: each read is a round trip, and the loop ends as soon as the state changes.
Only the target tile and our own attacker are read, both in sight of the attacker, so nothing
here looks past the player's fog of war.

`fix_attack_unit` swaps `GameState.attack_unit` for a copy that does this and otherwise keeps
civ6-mcp's order and reply format: estimate, the attack's own line, then `Post-combat:`.
"""

import contextlib
import inspect
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from civ_mcp.lua._helpers import SENTINEL

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConfirmSettings:
    # Reads of GameCore before giving up on seeing a change. A combat is applied within a
    # round trip or two; a blow that changes nothing (a city's walls took it) runs to the end,
    # so this stays small.
    max_core_reads: int = 6
    # A city tile takes damage on its walls first, so the garrison's HP often does not move.
    # A shorter bound there.
    max_city_reads: int = 2


@dataclass(frozen=True)
class Reading:
    """The target and the attacker as one context shows them. None HP means not there."""

    target_hp: int | None
    target_max: int
    attacker_hp: int | None
    city: bool = False
    # The target tile is not visible to us, so nothing on it was read (fog of war,
    # docs/decisions.md). Never taken as the target gone.
    hidden: bool = False
    # The reply ended with `END|ok` and held an `ATT|` record. civ6-mcp drops the sentinel and
    # returns what it has when a read times out, so a short reply looks like "nothing there".
    # An incomplete reading is never read as a kill (Codex, PR 473).
    complete: bool = True


@dataclass(frozen=True)
class Confirmation:
    target_hp: int | None  # None: the target is gone.
    target_max: int
    attacker_hp: int | None
    confirmed: bool  # GameCore showed a change.
    core_reads: int
    seconds: float


Read = Callable[[], Awaitable[Reading]]


def build_combat_read(unit_index: int, target_x: int, target_y: int) -> str:
    """Lua for one context: our attacker's HP and every unit on the target tile.

    `unit_index` is the per-player index the attack commands take (`unit_id % 65536`), while
    GameCore's `FindID` wants the composite `GetID()` (131073 for index 1 in the fixtures), so
    the attacker is found by scanning our units for that index, which holds for either form.
    Prints `ATT|hp/max` (or `ATT|GONE`), then `UNIT|type|hp/max|owner:N` per unit on the tile,
    and `CITY|owner:N` if a city stands there. Only integers are written into the Lua.
    """
    unit_index, target_x, target_y = int(unit_index), int(target_x), int(target_y)
    return f"""
local me = Game.GetLocalPlayer()
local att = nil
pcall(function()
    for _, u in Players[me]:GetUnits():Members() do
        if u:GetID() % 65536 == {unit_index} then att = u; break end
    end
end)
if att ~= nil then
    local ok, hp = pcall(function() return att:GetMaxDamage() - att:GetDamage() end)
    if ok then print("ATT|" .. hp .. "/" .. att:GetMaxDamage()) else print("ATT|GONE") end
else
    print("ATT|GONE")
end
local vis = PlayersVisibility[me]
if not (vis and vis:IsVisible({target_x}, {target_y})) then
    print("HIDDEN")
else
for i = 0, 63 do
    if Players[i] and Players[i]:IsAlive() then
        for _, u in Players[i]:GetUnits():Members() do
            if u:GetX() == {target_x} and u:GetY() == {target_y} then
                local hp = u:GetMaxDamage() - u:GetDamage()
                local entry = GameInfo.Units[u:GetType()]
                local name = entry and entry.UnitType or "UNKNOWN"
                print("UNIT|" .. name .. "|" .. hp .. "/" .. u:GetMaxDamage() .. "|owner:" .. i)
            end
        end
        pcall(function()
            for _, c in Players[i]:GetCities():Members() do
                if c:GetX() == {target_x} and c:GetY() == {target_y} then
                    print("CITY|owner:" .. i)
                end
            end
        end)
    end
end
end
print("END|ok")
print("{SENTINEL}")
"""


def parse_reading(lines: list[str], target_type: str | None, local_id: int) -> Reading:
    """The reading in a `build_combat_read` reply. The target is the unit of `target_type`
    that is not ours (the first such, else the first foreign unit if the type is unknown)."""
    attacker: int | None = None
    target: tuple[int, int] | None = None
    fallback: tuple[int, int] | None = None
    city = False
    hidden = False
    ended = False
    saw_attacker = False
    for line in lines:
        parts = line.strip().split("|")
        if parts[0] == "END":
            ended = True
        elif parts[0] == "ATT" and len(parts) >= 2:
            saw_attacker = True
            m = re.match(r"(\d+)/", parts[1])
            attacker = int(m[1]) if m else None
        elif parts[0] == "HIDDEN":
            hidden = True
        elif parts[0] == "CITY":
            city = True
        elif parts[0] == "UNIT" and len(parts) >= 4:
            if parts[3] == f"owner:{local_id}":
                continue
            m = re.match(r"(\d+)/(\d+)", parts[2])
            if not m:
                continue
            hp = (int(m[1]), int(m[2]))
            if target_type is not None and parts[1] == target_type and target is None:
                target = hp
            elif fallback is None:
                fallback = hp
    if target is None and target_type is None:
        target = fallback
    return Reading(
        target[0] if target else None,
        target[1] if target else 0,
        attacker,
        city,
        hidden,
        ended and saw_attacker,
    )


def changed(before_target: int, before_attacker: int | None, now: Reading) -> bool:
    """True if the combat shows: the target is gone or hurt, or the attacker was hit. A hidden
    target tile shows nothing about the target."""
    if not now.hidden and (now.target_hp is None or now.target_hp != before_target):
        return True
    # `ATT|GONE` (attacker_hp None) says the lookup found no unit, not that it was hit: it is no
    # evidence the combat resolved (Codex, PR 473).
    return (
        before_attacker is not None
        and now.attacker_hp is not None
        and now.attacker_hp != before_attacker
    )


async def confirm_combat(
    read_core: Read,
    before_target: int,
    before_attacker: int | None,
    settings: ConfirmSettings | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> Confirmation:
    """Read GameCore until it shows the combat. Bounded, no sleeps."""
    settings = settings or ConfirmSettings()
    start = clock()
    core_reads = 0
    now = Reading(before_target, 0, before_attacker)
    confirmed = False
    limit = settings.max_core_reads
    while core_reads < limit:
        now = await read_core()
        core_reads += 1
        if not now.complete:
            # A short reply shows nothing: not a kill, not a change. Read again within the bound.
            now = Reading(before_target, 0, before_attacker, complete=False)
            continue
        if now.hidden:
            # Unseen: keep the pre-combat figure rather than read the target as gone.
            now = Reading(before_target, now.target_max, now.attacker_hp, now.city, True)
        if now.city:
            limit = min(limit, settings.max_city_reads)
        if changed(before_target, before_attacker, now):
            confirmed = True
            break
    if now.hidden or not now.complete:
        confirmed = False  # The target's outcome was not seen.
    return Confirmation(
        now.target_hp, now.target_max, now.attacker_hp, confirmed,
        core_reads, clock() - start,
    )  # fmt: skip


_ENEMY_HP = re.compile(r"enemy HP:\d+ -> [^|\n]*")
_YOUR_HP = re.compile(r"your HP:(\d+)(?: -> \d+)?")
_COMBAT_READ = re.compile(r"Combat read: core=(\d+) seconds=([\d.]+) confirmed=(\w+)")
_CONFIRMED_HP = re.compile(r"Post-combat: (\d+)/(\d+) \(confirmed")
_CONFIRMED_ATTACKER = re.compile(r"your HP:\d+ -> (\d+)")


def rewrite_result(
    result: str, before_target: int, c: Confirmation, estimated_damage: int | None
) -> str:
    """The attack's reply with the confirmed outcome: the pre-combat figures in its own line are
    replaced, `damage dealt` and `Post-combat:` follow it, and `Combat read:` records the cost.
    Unconfirmed, the estimate stands as civ6-mcp had it and the reply says so."""
    note = (
        f"\n  Combat read: core={c.core_reads} seconds={c.seconds:.2f} "
        f"confirmed={str(c.confirmed).lower()}"
    )
    if not c.confirmed:
        info = post = ""
        if estimated_damage and estimated_damage > 0:
            dmg = min(estimated_damage, before_target)
            info = f"|est damage dealt:~{dmg}"
            post = f"~{before_target - dmg}/{before_target} (estimate, unconfirmed)"
        else:
            post = "unknown (unconfirmed)"
        return result + info + "\n  Post-combat: " + post + note
    if c.target_hp is None:
        out = _ENEMY_HP.sub(f"enemy HP:{before_target} -> KILLED", result, count=1)
        info = f"|damage dealt:{before_target} (killed)"
        post = "Target eliminated (confirmed)"
    else:
        out = _ENEMY_HP.sub(
            f"enemy HP:{before_target} -> {c.target_hp}/{c.target_max}", result, count=1
        )
        info = f"|damage dealt:{max(0, before_target - c.target_hp)}"
        post = f"{c.target_hp}/{c.target_max} (confirmed)"
    if c.attacker_hp is not None:
        out = _YOUR_HP.sub(lambda m: f"your HP:{m[1]} -> {c.attacker_hp}", out, count=1)
    return out + info + "\n  Post-combat: " + post + note


def confirmed_attacker_hp(result: str) -> int | None:
    """The attacker's HP after the combat, if the reply carries a confirmed one."""
    if "confirmed=true" not in result:
        return None
    m = _CONFIRMED_ATTACKER.search(result)
    return int(m[1]) if m else None


def confirmed_target_hp(result: str) -> int | None:
    """The target's HP after the combat if the reply carries a confirmed one."""
    m = _CONFIRMED_HP.search(result)
    return int(m[1]) if m else None


def combat_read_fields(result: str) -> dict[str, object] | None:
    """`{core_reads, seconds, confirmed}` from a reply's `Combat read:` line."""
    m = _COMBAT_READ.search(result)
    if not m:
        return None
    return {
        "core_reads": int(m[1]),
        "seconds": float(m[2]),
        "confirmed": m[3] == "true",
    }


_NEEDS = (
    "build_attack_followup_query",
    "_extract_pre_hp",
    "asyncio.sleep(0.3 if not is_melee else 0.5)",
    "_action_result(lines)",
)


def fix_attack_unit(settings: ConfirmSettings | None = None) -> None:
    """Replace `GameState.attack_unit` with a copy that confirms the combat. Raises
    RuntimeError if civ6-mcp's version no longer has the shape this copies."""
    from civ_mcp import game_state
    from civ_mcp import lua as lq

    settings = settings or ConfirmSettings()
    original = game_state.GameState.attack_unit
    if getattr(original, "_confirms_combat", False):
        return
    source = inspect.getsource(original)
    missing = [n for n in _NEEDS if n not in source]
    if missing:
        raise RuntimeError(f"civ6-mcp's attack_unit no longer has {missing}")
    gs = game_state

    async def attack_unit(self, unit_index: int, target_x: int, target_y: int) -> str:
        with contextlib.suppress(Exception):
            await self.dismiss_popup()
        estimate_str = ""
        est = None
        try:
            est_lines = await self.conn.execute_write(
                lq.build_combat_estimate_query(unit_index, target_x, target_y)
            )
            est = lq.parse_combat_estimate(est_lines, 0, 0)
            if est:
                estimate_str = gs.narrate_combat_estimate(est) + "\n"
        except Exception as e:
            log.debug("Combat estimate failed: %s", e)
        # The baseline comes from GameCore, read just before the attack: the reply's own figure is
        # the InGame one and can still be from before an earlier hit (Codex, PR 473).
        pre_lines: list[str] = []
        try:
            pre_lines = await self.conn.execute_read(
                build_combat_read(unit_index, target_x, target_y)
            )
        except ConnectionError:
            raise
        except Exception:
            log.debug("Pre-attack combat read failed", exc_info=True)
        lines = await self.conn.execute_write(lq.build_attack_unit(unit_index, target_x, target_y))
        result = gs._action_result(lines)
        if result.startswith(("RANGE_ATTACK", "MELEE_ATTACK", "AIR_ATTACK")):
            result = await _confirm(
                self, result, est, unit_index, target_x, target_y, settings, pre_lines
            )
        return estimate_str + result

    attack_unit._confirms_combat = True  # type: ignore[attr-defined]
    game_state.GameState.attack_unit = attack_unit  # type: ignore[method-assign]


async def _confirm(
    self, result, est, unit_index, target_x, target_y, settings, pre_lines=()
) -> str:
    from civ_mcp import game_state as gs

    before = gs._extract_pre_hp(result)
    if before is None:
        return result
    m = re.search(r"target:(\w+) at", result)
    target_type = m[1] if m else None
    m = _YOUR_HP.search(result)
    before_att = int(m[1]) if m else None
    local = self._local_player_id
    base = parse_reading(list(pre_lines), target_type, local)
    from_core = base.complete and not base.hidden and base.target_hp is not None
    if from_core:
        before = base.target_hp
        if base.attacker_hp is not None:
            before_att = base.attacker_hp

    async def core() -> Reading:
        lines = await self.conn.execute_read(build_combat_read(unit_index, target_x, target_y))
        return parse_reading(lines, target_type, local)

    try:
        c = await confirm_combat(core, before, before_att, settings)
    except ConnectionError:
        raise
    except Exception:
        log.exception("Confirming the combat failed")
        c = Confirmation(None, 0, None, False, 0, 0.0)
    est_dmg = est.est_damage_to_defender if est else None
    log.info(
        "combat read target=(%d,%d) core=%d seconds=%.2f confirmed=%s baseline=%s before=%d",
        target_x, target_y, c.core_reads, c.seconds, c.confirmed,
        "core" if from_core else "reply", before,
    )  # fmt: skip
    return rewrite_result(result, before, c, est_dmg)
