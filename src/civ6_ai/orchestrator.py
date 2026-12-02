"""The single process that owns the tuner connection and plays turns."""

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from civ6_ai.call_timer import CallTimer
from civ6_ai.refusals import RefusalWatch
from civ6_ai.role_plan import take_stats
from civ6_ai.screenshots import Screenshotter
from civ6_ai.world_rankings import RankingsHolder

log = logging.getLogger(__name__)

MAX_DETAIL_LENGTH = 300


class Game(Protocol):
    """The part of civ6-mcp's `GameState` that the turn loop uses."""

    async def check_game_over(self): ...

    async def get_game_overview(self): ...

    async def end_turn(self) -> str: ...


class Handler(Protocol):
    """One step of a turn. Handlers run in order before the turn ends."""

    name: str

    async def run(self, game: Game) -> None: ...


class DoNothing:
    """A handler with no effect, for proving the loop itself."""

    name = "do_nothing"

    async def run(self, game: Game) -> None:
        pass


TURN_READ_RETRIES = 3  # Extra looks at the turn before a turn that reported as ended is a block.
TURN_READ_RETRY_SECONDS = 3.0
# When the end-turn report itself says "Turn N -> M", the turn did advance and the UI may just be
# slow to show it (Run 8 stopped on turn 291, the game on 292, after 9 s of looks).
TURN_READ_RETRIES_REPORTED = 12


class StopReason(StrEnum):
    TURN_LIMIT = "turn_limit"
    BLOCKED = "blocked"  # Something the handlers left unresolved stops the turn ending.
    HUNG = "hung"  # The turn was ended but never came back.
    GAME_OVER = "game_over"
    RUN_ABORTED = "run_aborted"  # civ6-mcp refused to continue the run.


_REPORT_PREFIXES = {
    "GAME OVER": StopReason.GAME_OVER,
    "RUN ABORTED": StopReason.RUN_ABORTED,
    "HANG:": StopReason.HUNG,
}


def stop_reason_in_report(report: str) -> StopReason | None:
    """Return the stop reason in `end_turn`'s text. civ6-mcp reports these without raising.

    A marker counts at the start of any line, because a report can open with a turn summary such
    as "Turn 5 -> 6" before it.
    """
    lines = [line.lstrip() for line in report.splitlines()]
    for prefix, reason in _REPORT_PREFIXES.items():
        if any(line.startswith(prefix) for line in lines):
            return reason
    return None


def advance_reported(report: str, turn_before: int) -> bool:
    """True if `end_turn`'s text says the game moved past `turn_before` ("Turn 291 -> 292")."""
    for match in re.finditer(r"^\s*Turn (\d+) -> (\d+)", report, re.MULTILINE):
        if int(match.group(1)) == turn_before and int(match.group(2)) > turn_before:
            return True
    return False


def read_standing(overview: object) -> dict:
    """Pull our score, cities, population and the met rivals' scores out of a game overview.

    The overview's own Lua already reads every met rival's `GetScore()`, and the turn loop reads
    the overview every turn, so this costs no game call. It never raises: what can't be read is
    left out, and the caller's record then holds None for it.
    """
    standing: dict = {}
    try:
        standing["score"] = int(overview.score)  # type: ignore[attr-defined]
        standing["cities"] = int(overview.num_cities)  # type: ignore[attr-defined]
        standing["population"] = int(overview.total_population)  # type: ignore[attr-defined]
        rankings = overview.rankings  # type: ignore[attr-defined]
        if rankings is not None:
            standing["rival_scores"] = {
                str(entry.player_id): int(entry.score) for entry in rankings
            }
    except (AttributeError, TypeError, ValueError):
        if not _standing_warned:
            _standing_warned.append(True)
            log.warning("Could not read the score from the game overview", exc_info=True)
    try:  # Apart from the score, so an overview without era fields keeps the rest.
        standing["era"] = str(overview.era_name)  # type: ignore[attr-defined]
        standing["era_score"] = int(overview.era_score)  # type: ignore[attr-defined]
        standing["era_dark"] = int(overview.era_dark_threshold)  # type: ignore[attr-defined]
        standing["era_golden"] = int(overview.era_golden_threshold)  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        for key in ("era", "era_score", "era_dark", "era_golden"):
            standing.pop(key, None)
    try:  # Issue 462: how much land we have revealed, so exploration can be judged per turn.
        standing["explored_land"] = int(overview.explored_land)  # type: ignore[attr-defined]
        standing["total_land"] = int(overview.total_land)  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        for key in ("explored_land", "total_land"):
            standing.pop(key, None)
    return standing


YIELD_KINDS = ("food", "production", "gold", "science", "culture", "faith")


def read_yields(cities: object) -> dict:
    """Totals and per-city rows from a `get_cities` read's city list. Never raises.

    Returns {} when `cities` isn't a list of cities with these fields, so the record keeps None.
    A city missing a field is left out whole, so the totals never mix full and partial rows.
    """
    rows: list[dict] = []
    try:
        for city in cities:  # type: ignore[attr-defined]
            row = {
                "city_id": int(city.city_id),
                "name": str(city.name),
                "pop": int(city.population),
                **{kind: round(float(getattr(city, kind)), 2) for kind in YIELD_KINDS},
                "housing": round(float(city.housing), 2),
                "amenities": int(city.amenities),
            }
            rows.append(row)
    except (AttributeError, TypeError, ValueError):
        return {}
    if not rows:
        return {}
    totals = {kind: round(sum(r[kind] for r in rows), 2) for kind in YIELD_KINDS}
    return {"yields": totals, "city_yields": rows}


class CitiesHolder:
    """The newest `get_cities` list the turn's reads returned, for the turn record.

    `SharedReads` sets it on each answer. The orchestrator clears it before the handlers run and
    reads it after them, so the record costs no game call and never carries an older turn's list.
    """

    def __init__(self) -> None:
        self.last: list | None = None

    def clear(self) -> None:
        self.last = None


_standing_warned: list[bool] = []  # Set after the first failure, so it logs once per process.


@dataclass(frozen=True)
class TurnRecord:
    turn: int
    handler_seconds: dict[str, float]
    handler_errors: dict[str, str]
    end_turn_seconds: float
    total_seconds: float
    stop_reason: str | None = None
    detail: str = ""
    # Per handler, per game call: [count, seconds]. Empty if the run didn't time calls.
    handler_calls: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    # Issue 448: the role allocator's cost this turn (plans, replans, allocator and build ms, extra
    # game reads), log only. None when it did not run (no land military unit).
    role_plan: dict | None = None
    # Where we stood at the start of the turn, from the overview the turn loop reads anyway: our
    # score, cities and population, and the score of every rival we've met, by player id. None
    # when the overview didn't carry it. See `read_standing`.
    score: int | None = None
    cities: int | None = None
    population: int | None = None
    rival_scores: dict[str, int] | None = None
    # Era score at the start of the turn, and the thresholds for a Dark or Golden Age when the
    # era ends (era_dark, era_golden). None when the overview didn't carry them.
    era: str | None = None
    era_score: int | None = None
    era_dark: int | None = None
    era_golden: int | None = None
    # Land tiles we have revealed and the map's land tiles, from the same overview (issue 462).
    explored_land: int | None = None
    total_land: int | None = None
    # Every living major civ, met or not (issue 256), from the World Rankings read: how many are
    # alive, the others' scores best first (anonymous: no id), our true rank and the best score.
    players_alive: int | None = None
    all_scores: list[int] | None = None
    rank: int | None = None
    leader_score: int | None = None
    # Our empire's yields per turn (issue 400): the sum over our cities of food, production, gold,
    # science, culture and faith, and each city's own row (`city_id`, `name`, `pop`, the six
    # yields, `housing`, `amenities`). From the turn's own `get_cities` read (the newest one the
    # turn made; no call of its own), so the figures are the city screens' per-turn yields as the
    # game reported them early in the turn. None when no handler read the cities that turn.
    yields: dict[str, float] | None = None
    city_yields: list[dict] | None = None


@dataclass
class TurnLog:
    """Writes one JSON line per turn, flushed as it goes so a crash loses nothing."""

    path: Path
    records: list[TurnRecord] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, record: TurnRecord) -> None:
        self.records.append(record)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(asdict(record)) + "\n")


# Answers whether the local player has been defeated or eliminated. It's only asked after a turn
# failed to end, because it costs a game read.
DefeatCheck = Callable[[], Awaitable[bool]]

# Reads the turn from the game core rather than the UI. Only asked when the UI still shows the old
# turn after every other look, as the last check before a turn counts as blocked.
CoreTurn = Callable[[], Awaitable[int]]

CORE_TURN_LUA = 'print(Game.GetCurrentGameTurn()) print("---END---")'


async def read_core_turn(game: object) -> int:
    """The current turn as the game core (not the UI's Lua state) sees it."""
    lines = await game.conn.execute_read(CORE_TURN_LUA)  # type: ignore[attr-defined]
    return int(lines[0])


class Orchestrator:
    def __init__(
        self,
        game: Game,
        handlers: list[Handler],
        turn_log: TurnLog,
        defeat_check: DefeatCheck | None = None,
        call_timer: CallTimer | None = None,
        refusals: RefusalWatch | None = None,
        screenshots: Screenshotter | None = None,
        rankings: RankingsHolder | None = None,
        core_turn: CoreTurn | None = None,
        cities: CitiesHolder | None = None,
    ) -> None:
        self._cities = cities
        self._core_turn = core_turn
        self._rankings = rankings
        self._call_timer = call_timer
        self._refusals = refusals
        # The newest turn a notification has shown the game reached, for a UI that reads stale.
        self._confirmed_turn = 0
        self._overview: object = None  # The newest overview `_read_turn` saw.
        self._screenshots = screenshots
        self._shot_handlers: set[str] = set()
        # Set to a Screenshotter to save the screen after every turn's handlers, before the turn
        # ends (for reviewing a run by eye). Its own game id and cap keep it off the triage budget.
        self.turn_shots: Screenshotter | None = None
        self._game = game
        self._handlers = handlers
        self._log = turn_log
        self._defeat_check = defeat_check

    async def play(self, turns: int) -> StopReason:
        """Play up to `turns` turns, stopping early if the game can't continue."""
        for _ in range(turns):
            reason = await self._play_turn()
            if reason is not None:
                return reason
        return StopReason.TURN_LIMIT

    async def _play_turn(self) -> StopReason | None:
        if await self._game.check_game_over() is not None:
            return StopReason.GAME_OVER  # The run was started on a game that's already over.

        started = time.perf_counter()
        turn = max(await self._read_turn(), self._confirmed_turn)
        standing = read_standing(self._overview)
        if self._refusals is not None:
            self._refusals.begin_turn(turn)
        if self._cities is not None:
            self._cities.clear()
        seconds, errors = await self._run_handlers()
        if self._rankings is not None and self._rankings.last is not None:
            standing.update(self._rankings.last.fields())
        if self._cities is not None and self._cities.last is not None:
            standing.update(read_yields(self._cities.last))
        calls = self._call_timer.take() if self._call_timer else {}
        role_plan = take_stats()
        if self.turn_shots is not None:
            await asyncio.to_thread(self.turn_shots.take, turn, "end-of-turn")

        end_turn_started = time.perf_counter()
        try:
            result = await self._game.end_turn()
        except ConnectionError:
            raise
        except Exception:
            # A defeat can make the call itself fail. If it wasn't one, this is still an error.
            if not await self._defeated():
                raise
            log.warning("end_turn failed and the player is defeated", exc_info=True)
            result = "GAME OVER: end_turn failed after the player was defeated"
        end_turn_seconds = time.perf_counter() - end_turn_started

        reason = stop_reason_in_report(result)
        if reason is None:
            reason = await self._check_after_end_turn(turn, advance_reported(result, turn))
        if reason in (StopReason.BLOCKED, StopReason.HUNG) and await self._defeated():
            # With no city, the game-over check can't see a defeat, so the turn just never ends.
            reason = StopReason.GAME_OVER

        detail = result[:MAX_DETAIL_LENGTH]
        if shot := await self._screenshot(turn, reason, errors):
            detail += f" [screenshot: {shot}]"
        self._log.write(
            TurnRecord(
                turn=turn,
                handler_seconds=seconds,
                handler_errors=errors,
                handler_calls=calls,
                role_plan=role_plan,
                end_turn_seconds=end_turn_seconds,
                total_seconds=time.perf_counter() - started,
                stop_reason=reason,
                detail=detail,
                **standing,
            )
        )
        return reason

    async def _screenshot(
        self, turn: int, reason: StopReason | None, errors: dict[str, str]
    ) -> str | None:
        """Save a screenshot for triage when the run stops or a handler fails for the first time.

        Returns the file name, or None. Never raises, so it can't stop a turn.
        """
        if self._screenshots is None:
            return None
        if reason is not None:
            label, stop = reason.value, True
        else:
            new = [name for name in errors if name not in self._shot_handlers]
            if not new:
                return None
            label, stop = f"handler-{new[0]}", False
        path = await asyncio.to_thread(self._screenshots.take, turn, label, stop)
        if path is not None:
            self._shot_handlers.update(errors)
            return path.name
        return None

    async def _check_after_end_turn(
        self, turn_before: int, reported: bool = False
    ) -> StopReason | None:
        """Confirm the turn advanced. Only called when the report shows the game can be read."""
        # A defeat lands during the AI's turn, and normal reads can fail on the defeat screen.
        if await self._game.check_game_over() is not None:
            return StopReason.GAME_OVER
        try:
            if await self._read_turn() > turn_before:
                return None
            # A popup such as a natural disaster can hold the game's UI on the old turn although
            # the turn has ended (seen live on turn 1: the report said "Turn 1 -> 2" but the UI
            # still read 1). Clearing it lets the UI catch up.
            if await self._dismiss_popup() and await self._read_turn() > turn_before:
                return None
            # The overview is read in the UI's Lua state, which can lag the game itself. STD_T1_03
            # stopped on turn 13 every time this way: the UI state read 13 for over two minutes
            # while the game core (and the screen) were on 14. The game core is the authority, and
            # one read of it settles the question before any waiting.
            reached = await self._core_turn_after(turn_before)
            if reached:
                self._confirmed_turn = reached
                log.warning(
                    "Turn read %d in the UI, but the game core is on %d", turn_before, reached
                )
                return None
            # The report said the turn advanced, so a UI that still reads the old turn may only be
            # slow. Run 4 stopped on turn 318 this way, and the next look read 319.
            retries = TURN_READ_RETRIES_REPORTED if reported else TURN_READ_RETRIES
            for _ in range(retries):
                await asyncio.sleep(TURN_READ_RETRY_SECONDS)
                if await self._read_turn() > turn_before:
                    return None
            # Run 5 stopped here on turns 248 and 264 with the game on the next turn, the second
            # time with its "Make Dedication" notification (era change) up. The notifications are
            # stamped with the turn they were raised on, so one from a later turn shows it moved.
            # The turn it shows is remembered, so the same notification can't vouch for a later
            # end-turn attempt that did not advance.
            reached = await self._notified_turn_after(turn_before)
            if reached:
                self._confirmed_turn = reached
                log.warning("Turn read %d, but notifications show turn %d", turn_before, reached)
                return None
            return StopReason.BLOCKED
        except ConnectionError:
            raise
        except Exception:
            if await self._defeated():
                return StopReason.GAME_OVER  # Reads can fail once the defeat screen is up.
            raise

    async def _core_turn_after(self, turn: int) -> int:
        """The game core's turn, if it is after `turn`, else 0 (also when it can't be read)."""
        if self._core_turn is None:
            return 0
        try:
            core = await self._core_turn()
        except ConnectionError:
            raise
        except Exception:
            log.exception("Reading the game core's turn failed")
            return 0
        return core if core > turn else 0

    async def _notified_turn_after(self, turn: int) -> int:
        """The newest turn a notification was raised on, if it is after `turn`, else 0."""
        get = getattr(self._game, "get_notifications", None)
        if get is None:
            return 0
        try:
            newest = max((n.turn for n in await get()), default=0)
        except ConnectionError:
            raise
        except Exception:
            log.exception("Reading notifications failed")
            return 0
        return newest if newest > turn else 0

    async def _dismiss_popup(self) -> bool:
        """Clear any popup through civ6-mcp (Lua only, no clicks). True if the call was made."""
        dismiss = getattr(self._game, "dismiss_popup", None)
        if dismiss is None:
            return False
        try:
            log.info("Turn did not read as advanced; dismissed: %s", await dismiss())
        except ConnectionError:
            raise
        except Exception:
            log.exception("Popup dismissal failed")
            return False
        return True

    async def _defeated(self) -> bool:
        """Ask the defeat check, if there is one. A check that fails counts as not defeated."""
        if self._defeat_check is None:
            return False
        try:
            return await self._defeat_check()
        except ConnectionError:
            raise
        except Exception:
            log.exception("Defeat check failed")
            return False

    async def _run_handlers(self) -> tuple[dict[str, float], dict[str, str]]:
        """Run each handler, timing it. A failing handler must not stop the turn from ending."""
        seconds: dict[str, float] = {}
        errors: dict[str, str] = {}
        for handler in self._handlers:
            started = time.perf_counter()
            if self._call_timer:
                self._call_timer.begin(handler.name)
            try:
                await handler.run(self._game)
            except ConnectionError:
                raise  # The game is gone, which no later handler can work around.
            except Exception as error:
                log.exception("Handler %s failed", handler.name)
                errors[handler.name] = repr(error)[:MAX_DETAIL_LENGTH]
            seconds[handler.name] = time.perf_counter() - started
        if self._call_timer:
            self._call_timer.begin(None)
        return seconds, errors

    async def _read_turn(self) -> int:
        self._overview = await self._game.get_game_overview()
        return self._overview.turn  # type: ignore[attr-defined]
