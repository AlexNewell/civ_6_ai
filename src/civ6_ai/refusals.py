# ruff: noqa: E501  (the Lua has long lines)
"""Log the game's own reason when it refuses a unit action (issue 451).

A refused move, attack, fortify or found-city came back as text like "Error: CANNOT_MOVE" or
"MOVING_TO ... |BLOCKED (...)", which says nothing of why: zone of control, a river, stacking,
no moves left, a border, or a unit still busy. `RefusalWatch` wraps the game. When one of the
watched unit actions comes back refused it makes ONE read-only InGame call that asks the game
again with `UnitManager.CanStartOperation(unit, op, params, true)` (bTestResults = true) and
prints the result's `FAILURE_REASONS`, with the unit's moves and state and the target tile's
terrain, feature, river, owner, units and the hostiles that exert zone of control. One
`action_refused` line is logged per refusal.

Logging only. The answer of the action is returned unchanged, and nothing here runs on a success.
Only integers and names from a fixed table are written into the Lua. Whether the unit API
exposes `UnitOperationResults.FAILURE_REASONS` has not been seen live: every read is in a pcall,
and the raw result table's fields are printed too, so the line is useful either way.
"""

import inspect
import json
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any

log = logging.getLogger(__name__)

SENTINEL = "---END---"
MAX_TEXT = 200

# Operation names, as the callers say them, to the Lua that names the operation. Fixed text: no
# caller's string is ever written into the Lua.
_OPERATIONS: dict[str, str] = {
    "MOVE_TO": "UnitOperationTypes.MOVE_TO",
    "MOVE_ATTACK": "UnitOperationTypes.MOVE_TO",  # A melee attack is a move with the ATTACK modifier.
    "RANGE_ATTACK": "UnitOperationTypes.RANGE_ATTACK",
    "FORTIFY": "UnitOperationTypes.FORTIFY",
    "FOUND_CITY": "UnitOperationTypes.FOUND_CITY",
    "HEAL": 'GameInfo.UnitOperations["UNITOPERATION_HEAL"].Hash',
}
_TARGETED = frozenset({"MOVE_TO", "MOVE_ATTACK", "RANGE_ATTACK"})

# Which game method asks which operations (tried in this order).
_WATCHED: dict[str, tuple[str, ...]] = {
    "move_unit": ("MOVE_TO",),
    "attack_unit": ("RANGE_ATTACK", "MOVE_ATTACK"),
    "fortify_unit": ("FORTIFY",),
    "found_city": ("FOUND_CITY",),
    "heal_unit": ("HEAL",),
}

# Unit methods whose value is printed when the unit has them (busy and activity flags differ
# between game builds, so a missing one is skipped).
_UNIT_PROBES = (
    "GetMovesRemaining",
    "GetMaxMoves",
    "GetActivityType",
    "IsReadyToMove",
    "IsReadyToSelect",
    "IsBusy",
    "GetDamage",
    "GetFortifyTurns",
)
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def operation_names() -> tuple[str, ...]:
    return tuple(_OPERATIONS)


def build_refusal_query(
    unit_index: int, operations: tuple[str, ...] | str, x: int | None, y: int | None
) -> str:
    """InGame Lua that asks the game why it would not start each of `operations` for the unit.

    Read-only, one call. Every operation must be a name in the fixed table, and the numbers are
    written as integers, so no caller text reaches the Lua. Each line printed starts with a tag:
    `RTYPE|unit type`, `RREASON|operation|ok|reasons`, `RRESULT|operation|key=value;...`,
    `RUNIT|name|value`, `RTILE|key|value`, `RZOC|where|hostiles`.
    """
    names = (operations,) if isinstance(operations, str) else tuple(operations)
    if not names:
        raise ValueError("no unit operation asked")
    for operation in names:
        if operation not in _OPERATIONS:
            raise ValueError(f"unknown unit operation: {operation!r}")
    for probe in _UNIT_PROBES:
        if not _NAME.match(probe):
            raise ValueError(f"bad probe name: {probe!r}")
    index = int(unit_index)
    targeted = x is not None and y is not None
    tx, ty = (int(x), int(y)) if targeted else (-1, -1)
    asks = []
    for operation in names:
        op_lua = _OPERATIONS[operation]
        with_target = targeted and operation in _TARGETED
        modifier = ""
        if operation == "MOVE_ATTACK":
            modifier = (
                " pcall(function() params[UnitOperationTypes.PARAM_MODIFIERS]"
                " = UnitOperationMoveModifiers.ATTACK end)"
            )
        fill = ""
        if with_target:
            fill = (
                f" params[UnitOperationTypes.PARAM_X] = {tx}"
                f" params[UnitOperationTypes.PARAM_Y] = {ty}{modifier}"
            )
        passed = "true" if with_target else "false"
        asks.append(f'ask("{operation}", {op_lua}, {passed}, function(params){fill} end)')
    probes = ", ".join(f'"{p}"' for p in _UNIT_PROBES)
    ask_calls = "\n".join(asks)
    return f"""
local me = Game.GetLocalPlayer()
local unit = UnitManager.GetUnit(me, {index})
if unit == nil then print("RERR|UNIT_NOT_FOUND"); print("{SENTINEL}"); return end
local function clean(v) return (tostring(v):gsub("[|\\r\\n]", " ")) end
pcall(function() print("RTYPE|" .. clean(GameInfo.Units[unit:GetType()].UnitType)) end)
local function ask(label, opType, withParams, build)
    pcall(function()
        local params = nil
        if withParams then params = {{}}; build(params) end
        local ok, res = UnitManager.CanStartOperation(unit, opType, params, true)
        local why = {{}}
        pcall(function()
            for _, r in ipairs(res[UnitOperationResults.FAILURE_REASONS]) do table.insert(why, clean(r)) end
        end)
        print("RREASON|" .. label .. "|" .. tostring(ok) .. "|" .. table.concat(why, ";"))
        if type(res) == "table" then
            local parts = {{}}
            for k, v in pairs(res) do
                pcall(function()
                    local shown = v
                    if type(v) == "table" then
                        local items = {{}}
                        for _, item in ipairs(v) do table.insert(items, clean(item)) end
                        shown = table.concat(items, ",")
                    end
                    table.insert(parts, clean(k) .. "=" .. clean(shown))
                end)
            end
            print("RRESULT|" .. label .. "|" .. table.concat(parts, ";"))
        end
    end)
end
{ask_calls}
for _, name in ipairs({{{probes}}}) do
    pcall(function() print("RUNIT|" .. name .. "|" .. clean(unit[name](unit))) end)
end
local ux, uy = unit:GetX(), unit:GetY()
print("RUNIT|At|" .. ux .. "," .. uy)
local function hostiles(x, y)
    local out = {{}}
    for dir = 0, 5 do
        pcall(function()
            local p = Map.GetAdjacentPlot(x, y, dir)
            if p == nil then return end
            local here = Map.GetUnitsAt(p:GetX(), p:GetY())
            if here == nil then return end
            for other in here:Units() do
                local owner = other:GetOwner()
                local foe = owner ~= me and (owner == 63 or Players[me]:GetDiplomacy():IsAtWarWith(owner))
                if foe then
                    local info = GameInfo.Units[other:GetType()]
                    table.insert(out, p:GetX() .. "," .. p:GetY() .. ":" .. clean(info and info.UnitType or "UNKNOWN"))
                end
            end
        end)
    end
    return table.concat(out, ";")
end
pcall(function() print("RZOC|unit|" .. hostiles(ux, uy)) end)
if {"true" if targeted else "false"} then
    pcall(function()
        local plot = Map.GetPlot({tx}, {ty})
        if plot == nil then print("RTILE|exists|false"); return end
        pcall(function() print("RTILE|terrain|" .. clean(GameInfo.Terrains[plot:GetTerrainType()].TerrainType)) end)
        pcall(function()
            local f = plot:GetFeatureType()
            if f ~= nil and f >= 0 then print("RTILE|feature|" .. clean(GameInfo.Features[f].FeatureType)) end
        end)
        pcall(function() print("RTILE|river|" .. tostring(plot:IsRiver())) end)
        pcall(function() print("RTILE|owner|" .. tostring(plot:GetOwner())) end)
        pcall(function() print("RTILE|water|" .. tostring(plot:IsWater())) end)
        pcall(function() print("RTILE|impassable|" .. tostring(plot:IsMountain() or plot:IsImpassable())) end)
        pcall(function()
            local names = {{}}
            local here = Map.GetUnitsAt({tx}, {ty})
            if here then
                for other in here:Units() do
                    local info = GameInfo.Units[other:GetType()]
                    table.insert(names, other:GetOwner() .. ":" .. clean(info and info.UnitType or "UNKNOWN"))
                end
            end
            print("RTILE|units|" .. table.concat(names, ";"))
        end)
        -- The first step toward the target: the neighbour of the unit nearest to it.
        pcall(function()
            local bx, by, best = nil, nil, 1000
            for dir = 0, 5 do
                local p = Map.GetAdjacentPlot(ux, uy, dir)
                if p then
                    local d = Map.GetPlotDistance(p:GetX(), p:GetY(), {tx}, {ty})
                    if d < best then best, bx, by = d, p:GetX(), p:GetY() end
                end
            end
            if bx then print("RZOC|step " .. bx .. "," .. by .. "|" .. hostiles(bx, by)) end
        end)
    end)
end
print("{SENTINEL}")
"""


@dataclass
class Refusal:
    """What the game said about one refused action."""

    turn: int
    unit_index: int
    method: str
    operation: str
    target: tuple[int, int] | None
    unit_type: str = ""
    # (operation, whether the game would start it, its failure reasons), one per operation tried.
    answers: list[tuple[str, bool, list[str]]] = field(default_factory=list)
    result_fields: dict[str, str] = field(default_factory=dict)
    unit: dict[str, str] = field(default_factory=dict)
    tile: dict[str, str] = field(default_factory=dict)
    zoc: dict[str, str] = field(default_factory=dict)
    result: str = ""  # The action's own text, cut short.
    error: str = ""
    category: str = ""  # The reason when the game gave none: read from the action's text.
    estimate_only: bool = False  # An attack call that returned only a combat estimate.
    moves_after: str = ""  # The unit's moves left when the game was asked.

    @property
    def reasons(self) -> list[str]:
        out: list[str] = []
        for _op, _ok, why in self.answers:
            out.extend(r for r in why if r and r not in out)
        return out

    def line(self) -> dict[str, Any]:
        row = asdict(self)
        if not row["result_fields"]:
            del row["result_fields"]  # Empty on every unit refusal seen live: keep lines short.
        row["reasons"] = self.reasons
        row["target"] = list(self.target) if self.target else None
        return row


def parse_refusal(lines: list[str], refusal: Refusal) -> None:
    """Read the lines of `build_refusal_query` into `refusal`. Unknown or short lines are skipped."""
    for raw in lines:
        parts = raw.strip().split("|")
        tag = parts[0]
        if tag == "RERR":
            refusal.error = parts[1] if len(parts) > 1 else "error"
        elif tag == "RTYPE" and len(parts) > 1:
            refusal.unit_type = parts[1]
        elif tag == "RREASON" and len(parts) >= 4:
            refusal.answers.append(
                (parts[1], parts[2] == "true", [r for r in parts[3].split(";") if r])
            )
        elif tag == "RRESULT" and len(parts) > 2:
            for item in parts[2].split(";"):
                key, _, value = item.partition("=")
                if key:
                    refusal.result_fields[f"{parts[1]}.{key}"] = value
        elif tag == "RUNIT" and len(parts) >= 3:
            refusal.unit[parts[1]] = parts[2]
        elif tag == "RTILE" and len(parts) >= 3:
            refusal.tile[parts[1]] = parts[2]
        elif tag == "RZOC" and len(parts) >= 3:
            refusal.zoc[parts[1]] = parts[2]


def _attack_landed(result: str) -> bool:
    from civ6_ai.policies.military import attack_landed

    return attack_landed(result)


_CATEGORIES = (
    ("water_or_embark", ("water tile", "embark")),
    ("mountain_or_impassable", ("mountain", "impassable")),
    ("cannot_fortify", ("cannot fortify",)),
    ("zone_of_control", ("zoc", "zone of control")),
    ("no_moves", ("no_moves", "no movement", "no moves")),
    ("no_enemy", ("no_enemy",)),
    ("not_at_war", ("not_at_war",)),
    ("no_line_of_sight", ("no_los", "line of sight")),
    ("out_of_range", ("out_of_range",)),
    ("stacking", ("stacking",)),
    ("foreign_border", ("border",)),
)


def is_estimate_only(method: str, result: str) -> bool:
    """An attack call whose text is only the combat estimate: no attack was ordered."""
    if method != "attack_unit" or "Combat Estimate" not in result or _attack_landed(result):
        return False
    return not any(line.strip().startswith("Error") for line in result.splitlines())


def classify(method: str, result: str) -> str:
    """Name the refusal from the game's own text, for when the game gives no failure reason."""
    if is_estimate_only(method, result):
        return "estimate_only_attack"
    low = result.lower()
    for name, marks in _CATEGORIES:
        if any(mark in low for mark in marks):
            return name
    return "other"


def is_refused(method: str, result: Any) -> bool:
    """True if the game's text for a watched action says it did not happen."""
    if not isinstance(result, str):
        return False
    if method == "attack_unit":
        return not _attack_landed(result)
    if method == "move_unit":
        return result.startswith(("Error", "ERR:")) or "BLOCKED" in result
    return result.startswith(("Error", "ERR:"))


Read = Callable[[str], Awaitable[list[str]]]


class RefusalWatch:
    """A game that explains each refused unit action. Everything else passes straight through."""

    def __init__(self, game: Any, read: Read | None = None) -> None:
        self._game = game
        self._read = read
        self.turn = 0
        self.counts: Counter[int] = Counter()  # Refusals per turn, for the turn's offense line.
        self.reasons: Counter[str] = Counter()

    def begin_turn(self, turn: int) -> None:
        self.turn = turn

    def count_for(self, turn: int) -> int:
        return self.counts.get(turn, 0)

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._game, name)
        if name not in _WATCHED or not inspect.iscoroutinefunction(attribute):
            return attribute
        return self._watched(name, attribute)

    def _watched(self, name: str, call: Callable[..., Awaitable[Any]]) -> Callable[..., Any]:
        async def watched(*args: Any, **kwargs: Any) -> Any:
            result = await call(*args, **kwargs)
            if is_refused(name, result):
                await self.explain(name, args, kwargs, result)
            return result

        return watched

    async def explain(self, method: str, args: tuple, kwargs: dict, result: str) -> Refusal | None:
        """Ask the game why, once, and log it. Never raises (the action's answer is unchanged)."""
        try:
            unit_index = int(kwargs.get("unit_index", args[0] if args else -1))
            if len(args) >= 3 or "target_x" in kwargs:
                target = (
                    int(kwargs.get("target_x", args[1] if len(args) > 1 else 0)),
                    int(kwargs.get("target_y", args[2] if len(args) > 2 else 0)),
                )
            else:
                target = None
        except (TypeError, ValueError):
            return None
        operations = _WATCHED[method]
        refusal = Refusal(
            turn=self.turn,
            unit_index=unit_index,
            method=method,
            operation="/".join(operations),
            target=target,
            category=classify(method, result),
            estimate_only=is_estimate_only(method, result),
            result=result.replace("\n", " ")[:MAX_TEXT],
        )
        read = self._read or getattr(getattr(self._game, "conn", None), "execute_write", None)
        self.counts[self.turn] += 1
        if read is not None:
            try:
                # One call: an attack asks both its operations (ranged, then melee) in it.
                x, y = target or (None, None)
                parse_refusal(
                    list(await read(build_refusal_query(unit_index, operations, x, y))), refusal
                )
            except Exception as error:  # Logging only: a failed read must not change the play.
                refusal.error = repr(error)[:MAX_TEXT]
        refusal.moves_after = refusal.unit.get("GetMovesRemaining", "")
        for reason in refusal.reasons or [refusal.category]:
            self.reasons[reason] += 1
        log.info("action_refused %s", json.dumps(refusal.line(), sort_keys=True))
        return refusal


def read_refusals(text: str) -> list[dict[str, Any]]:
    """The `action_refused` lines of a bot log, as dicts. Lines that do not parse are skipped."""
    rows = []
    for line in text.splitlines():
        if "action_refused " not in line:
            continue
        try:
            row = json.loads(line.split("action_refused ", 1)[1])
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Refusals by reason, by operation, by turn, and the ones with neither reason nor context."""
    by_reason: Counter[str] = Counter()
    by_op: Counter[str] = Counter()
    by_reason_op: Counter[tuple[str, str]] = Counter()
    by_turn: Counter[int] = Counter()
    empty = 0
    for row in rows:
        op = str(row.get("method") or row.get("operation") or "?")
        reasons = [str(r) for r in row.get("reasons") or []] or [
            str(row.get("category") or classify(str(row.get("method")), str(row.get("result"))))
        ]
        by_op[op] += 1
        by_turn[int(row.get("turn") or 0)] += 1
        for reason in reasons:
            by_reason[reason] += 1
            by_reason_op[reason, op] += 1
        if not row.get("reasons") and not (row.get("unit") or row.get("tile") or row.get("zoc")):
            empty += 1
    return {
        "total": len(rows),
        "no_reason_or_context": empty,
        "by_reason": by_reason,
        "by_op": by_op,
        "by_reason_op": by_reason_op,
        "by_turn": by_turn,
    }
