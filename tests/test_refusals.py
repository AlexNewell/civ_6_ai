import asyncio
import json
import logging
import re

import pytest

from civ6_ai.refusals import (
    RefusalWatch,
    build_refusal_query,
    is_refused,
    operation_names,
    read_refusals,
    summarise,
)

FIXTURE = [
    "RTYPE|UNIT_WARRIOR",
    "RREASON|MOVE_TO|false|LOC_ZOC;LOC_NO_MOVES",
    "RRESULT|MOVE_TO|Success=false;FailureReasons=LOC_ZOC,LOC_NO_MOVES",
    "RUNIT|GetMovesRemaining|0",
    "RUNIT|GetActivityType|3",
    "RUNIT|At|4,5",
    "RTILE|terrain|TERRAIN_GRASS_HILLS",
    "RTILE|feature|FEATURE_WOODS",
    "RTILE|river|true",
    "RTILE|owner|63",
    "RTILE|units|63:UNIT_BARBARIAN_HORSEMAN",
    "RZOC|unit|5,5:UNIT_BARBARIAN_HORSEMAN",
    "RZOC|step 5,5|",
    "---END---",
]


class Game:
    def __init__(self, results, lines=None, boom=False):
        self.results = list(results)
        self.lines = FIXTURE if lines is None else lines
        self.reads: list[str] = []
        self.boom = boom

        class Conn:
            async def execute_write(inner, code):
                self.reads.append(code)
                if self.boom:
                    raise RuntimeError("socket gone")
                return self.lines

        self.conn = Conn()

    async def move_unit(self, unit_index, target_x, target_y):
        return self.results.pop(0)

    async def attack_unit(self, unit_index, target_x, target_y):
        return self.results.pop(0)

    async def fortify_unit(self, unit_index):
        return self.results.pop(0)

    async def get_units(self):
        return []


def run(coro):
    return asyncio.run(coro)


def test_query_writes_only_integers_and_known_names():
    lua = build_refusal_query("7", ("RANGE_ATTACK", "MOVE_ATTACK"), "3", 4)
    assert "UnitManager.GetUnit(me, 7)" in lua
    assert "UnitOperationTypes.RANGE_ATTACK" in lua
    assert "UnitOperationMoveModifiers.ATTACK" in lua
    assert "UnitOperationResults.FAILURE_REASONS" in lua
    assert "CanStartOperation(unit, opType, params, true)" in lua
    assert "RequestOperation" not in lua  # Read-only.
    assert "Map.GetPlot(3, 4)" in lua


def test_query_refuses_bad_names_and_numbers():
    with pytest.raises(ValueError):
        build_refusal_query(1, "MOVE_TO); os.exit(", 1, 2)
    with pytest.raises(ValueError):
        build_refusal_query(1, (), 1, 2)
    with pytest.raises(ValueError):
        build_refusal_query("1; os.exit()", "MOVE_TO", 1, 2)
    with pytest.raises(ValueError):
        build_refusal_query(1, "FORTIFY", "3 end", 2)


def test_every_operation_builds_and_is_balanced_text():
    for name in operation_names():
        lua = build_refusal_query(1, name, 2, 3)
        assert re.search(r"\n---END---|---END---", lua)
        assert lua.count("(") == lua.count(")")


def test_untargeted_query_has_no_tile_reads():
    lua = build_refusal_query(1, "FORTIFY", None, None)
    assert "if false then" in lua
    assert "PARAM_X" not in lua


def test_refusal_detection():
    assert is_refused("move_unit", "Error: CANNOT_MOVE")
    assert is_refused("move_unit", "MOVING_TO 3,4|now_at:1,1|BLOCKED (zone)")
    assert not is_refused("move_unit", "MOVING_TO 3,4|now_at:3,4")
    assert is_refused("attack_unit", "Error: NO_LOS")
    assert not is_refused("attack_unit", "MELEE_ATTACK|target")
    assert is_refused("fortify_unit", "Error: x")
    assert not is_refused("fortify_unit", "FORTIFIED")
    assert not is_refused("move_unit", None)


def test_refusal_is_explained_once_and_logged(caplog):
    game = Game(["Error: CANNOT_MOVE"])
    watch = RefusalWatch(game)
    watch.begin_turn(14)
    with caplog.at_level(logging.INFO, logger="civ6_ai.refusals"):
        result = run(watch.move_unit(131073, 4, 6))
    assert result == "Error: CANNOT_MOVE"  # The answer is unchanged.
    assert len(game.reads) == 1
    row = json.loads(
        next(m for m in caplog.messages if m.startswith("action_refused ")).split(" ", 1)[1]
    )
    assert row["turn"] == 14
    assert row["unit_index"] == 131073
    assert row["unit_type"] == "UNIT_WARRIOR"
    assert row["target"] == [4, 6]
    assert row["reasons"] == ["LOC_ZOC", "LOC_NO_MOVES"]
    assert row["tile"]["river"] == "true"
    assert row["zoc"]["unit"] == "5,5:UNIT_BARBARIAN_HORSEMAN"
    assert row["unit"]["GetMovesRemaining"] == "0"
    assert watch.count_for(14) == 1
    assert watch.count_for(15) == 0


def test_no_extra_read_on_success_or_other_calls():
    game = Game(["MOVING_TO 3,4|now_at:3,4", "FORTIFIED"])
    watch = RefusalWatch(game)
    run(watch.move_unit(1, 3, 4))
    run(watch.fortify_unit(1))
    run(watch.get_units())
    assert game.reads == []
    assert watch.count_for(0) == 0


def test_attack_asks_both_operations_in_one_read():
    game = Game(["Error: NO_LOS"])
    run(RefusalWatch(game).attack_unit(9, 2, 2))
    assert len(game.reads) == 1
    assert "RANGE_ATTACK" in game.reads[0] and "MOVE_ATTACK" in game.reads[0]


def test_failed_read_still_logs_and_never_raises(caplog):
    game = Game(["Error: CANNOT_MOVE"], boom=True)
    watch = RefusalWatch(game)
    with caplog.at_level(logging.INFO, logger="civ6_ai.refusals"):
        assert run(watch.move_unit(1, 2, 3)) == "Error: CANNOT_MOVE"
    row = json.loads(caplog.messages[-1].split(" ", 1)[1])
    assert "socket gone" in row["error"]
    assert watch.count_for(0) == 1


def test_no_connection_still_logs():
    game = Game(["Error: x"])
    del game.conn
    watch = RefusalWatch(game)
    run(watch.fortify_unit(3))
    assert watch.count_for(0) == 1


def test_summary_by_reason_and_op():
    text = "\n".join(
        [
            "x action_refused " + json.dumps({"turn": 1, "method": "move_unit", "reasons": ["A"]}),
            "x action_refused "
            + json.dumps({"turn": 1, "method": "attack_unit", "reasons": ["A", "B"]}),
            "x action_refused "
            + json.dumps(
                {"turn": 2, "method": "move_unit", "reasons": [], "tile": {"river": "true"}}
            ),
            "x action_refused " + json.dumps({"turn": 2, "method": "move_unit", "reasons": []}),
            "x action_refused not json",
            "unrelated line",
        ]
    )
    out = summarise(read_refusals(text))
    assert out["total"] == 4
    assert out["by_reason"]["A"] == 2
    assert out["by_reason"]["(no reason)"] == 2
    assert out["by_op"]["move_unit"] == 3
    assert out["by_reason_op"]["A", "attack_unit"] == 1
    assert out["no_reason_or_context"] == 1
    assert out["by_turn"][2] == 2


def test_military_offense_line_counts_the_turns_refusals():
    from civ6_ai.policies.military import MilitaryPolicy

    policy = MilitaryPolicy()
    assert policy._refusals_now(3) == 0  # No watch wired.
    game = Game(["Error: a", "Error: b"])
    watch = RefusalWatch(game)
    watch.begin_turn(3)
    run(watch.move_unit(1, 2, 3))
    run(watch.fortify_unit(1))
    policy.refusals = watch
    assert policy._refusals_now(3) == 2
    assert policy._refusals_now(4) == 0
