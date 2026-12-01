"""Issue 434: one empire-level "settler now" decision, the soonest city, and the queue append.

The macro gate (is a settler wanted this turn) lives in `production.settler_block`. This module
holds the pure parts of the micro choice and the commit: picking the city that delivers soonest,
the reservation kept when the game's queue cannot be written, and the Lua that appends a unit to
a city's production queue behind its current build (civ6-mcp always replaces the current build).

Verified live: `CityManager.RequestOperation(city, BUILD, {PARAM_UNIT_TYPE = hash,
PARAM_INSERT_MODE = VALUE_APPEND})` after `CanStartOperation` leaves the current build alone and
grows the queue; the size is read back in a separate call, since the same chunk may still see the
old size. `GetAt(i)` gives a table whose UnitType field is a row index into `GameInfo.Units`.
"""

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from civ_mcp.lua._helpers import SENTINEL

_UNIT_NAME = re.compile(r"^UNIT_[A-Z0-9_]+$")
SETTLER = "UNIT_SETTLER"


@dataclass(frozen=True)
class Reservation:
    """A city held for the empire's next settler, when it could not be queued."""

    city_id: int
    eta: int  # Turns until the settler would be delivered, when it was made.
    turn: int  # The turn it was made.


def delivery_eta(wait: int, production: float, cost: float, walk: int = 0) -> int | None:
    """Turns until a settler is founded: the current build's turns left, the settler's own build
    turns, and the walk from the city to the best site (0 when that is not known)."""
    if production <= 0:
        return None
    return wait + math.ceil(cost / production) + walk


def soonest_peer(peers: Iterable[Any], cost: float) -> tuple[Any, int] | None:
    """The eligible city that delivers a settler soonest, with its ETA; ties go to the lowest id.

    Peers need `city_id`, `production` and `wait` (see `production.SettlerPeer`).
    """
    best: tuple[Any, int] | None = None
    for p in sorted(peers, key=lambda p: p.city_id):
        eta = delivery_eta(p.wait, p.production, cost, getattr(p, "walk", 0))
        if eta is not None and (best is None or eta < best[1]):
            best = (p, eta)
    return best


def keep_reservation(
    reservation: Reservation | None,
    peers: Iterable[Any],
    best_eta: int,
    cost: float,
    turn: int,
    margin: float,
    max_age: int,
) -> tuple[Reservation | None, str]:
    """Whether a standing reservation holds, and the reason it was dropped when it does not.

    It is dropped when its city is no longer eligible (pressed, threatened, starving, building a
    settler already), when another city is clearly sooner (more than `margin` turns, as in issue
    430), or when it is older than `max_age` turns.
    """
    if reservation is None:
        return None, ""
    mine = next((p for p in peers if p.city_id == reservation.city_id), None)
    if mine is None:
        return None, "city no longer eligible"
    own = delivery_eta(mine.wait, mine.production, cost, getattr(mine, "walk", 0))
    if own is None:
        return None, "city has no production"
    if own - best_eta > margin:
        return None, "another city is clearly sooner"
    if turn - reservation.turn > max_age:
        return None, "reservation is stale"
    return Reservation(reservation.city_id, own, reservation.turn), ""


# ---- Lua ------------------------------------------------------------------------------------


def _check(city_id: int, unit: str) -> None:
    if isinstance(city_id, bool) or not isinstance(city_id, int) or city_id < 0:
        raise ValueError(f"Bad city id: {city_id!r}")
    if not _UNIT_NAME.match(unit):
        raise ValueError(f"Bad unit name: {unit!r}")


def build_append_query(city_id: int, unit: str = SETTLER) -> str:
    """InGame Lua: append `unit` to the city's queue behind its current build.

    Prints `ERR:...` when the city or unit is unknown or the game says it cannot start, else
    `APPENDED|size_before|can` after the request. The size after is not trusted from this call.
    """
    _check(city_id, unit)
    return f"""
local me = Game.GetLocalPlayer()
local pCity = CityManager.GetCity(me, {city_id} % 65536)
if pCity == nil then print("ERR:CITY_NOT_FOUND") print("{SENTINEL}") return end
local item = GameInfo.Units["{unit}"]
if item == nil then print("ERR:ITEM_NOT_FOUND") print("{SENTINEL}") return end
local bq = pCity:GetBuildQueue()
local before = bq:GetSize()
local t = {{}}
t[CityOperationTypes.PARAM_UNIT_TYPE] = item.Hash
local can = CityManager.CanStartOperation(pCity, CityOperationTypes.BUILD, t, true)
if not can then print("ERR:CANNOT_START|" .. before) print("{SENTINEL}") return end
t[CityOperationTypes.PARAM_INSERT_MODE] = CityOperationTypes.VALUE_APPEND
CityManager.RequestOperation(pCity, CityOperationTypes.BUILD, t)
print("APPENDED|" .. before .. "|true")
print("{SENTINEL}")
"""


def build_queue_query(unit: str = SETTLER) -> str:
    """InGame Lua: for each city, `QUEUE|city_id|size|entries of unit|current is unit`.

    Entries are counted with `GetNumEntriesOfProductionTypeHash` when the game has it, else by
    walking `GetAt(i)` and reading the unit row index. The count includes the current build.
    """
    _check(0, unit)
    return f"""
local me = Game.GetLocalPlayer()
local item = GameInfo.Units["{unit}"]
for _, city in Players[me]:GetCities():Members() do
    local bq = city:GetBuildQueue()
    local size = bq:GetSize()
    local n, first = 0, false
    if item ~= nil then
        local ok, got = pcall(function() return bq:GetNumEntriesOfProductionTypeHash(item.Hash) end)
        if ok and type(got) == "number" then n = got
        else
            for i = 0, size - 1 do
                local e = bq:GetAt(i)
                if e ~= nil and e.UnitType == item.Index then n = n + 1 end
            end
        end
        local e0 = size > 0 and bq:GetAt(0) or nil
        first = e0 ~= nil and e0.UnitType == item.Index
    end
    print("QUEUE|" .. (city:GetID() % 65536) .. "|" .. size .. "|" .. n .. "|" .. tostring(first))
end
print("{SENTINEL}")
"""


@dataclass(frozen=True)
class QueueRead:
    size: int
    units: int  # Entries of the unit asked about, the current build included.
    first: bool  # The current build is that unit.

    @property
    def queued(self) -> int:
        """Entries behind the current build."""
        return max(0, self.units - (1 if self.first else 0))


def parse_queue(lines: Iterable[str]) -> dict[int, QueueRead]:
    """City id (mod 65536) to its queue, from `build_queue_query` output."""
    out: dict[int, QueueRead] = {}
    for line in lines:
        parts = str(line).strip().split("|")
        if len(parts) != 5 or parts[0] != "QUEUE":
            continue
        try:
            out[int(parts[1])] = QueueRead(int(parts[2]), int(parts[3]), parts[4] == "true")
        except ValueError:
            continue
    return out


@dataclass(frozen=True)
class AppendRequest:
    ok: bool  # The game accepted the request (not yet that the queue grew).
    before: int | None
    reason: str = ""


def parse_append(lines: Iterable[str]) -> AppendRequest:
    for line in lines:
        parts = str(line).strip().split("|")
        if parts[0] == "APPENDED" and len(parts) >= 2:
            try:
                return AppendRequest(True, int(parts[1]))
            except ValueError:
                break
        if parts[0].startswith("ERR:"):
            return AppendRequest(False, None, "|".join(parts)[:80])
    return AppendRequest(False, None, "no reply")


def queue_grew(request: AppendRequest, after: QueueRead | None) -> bool:
    """Success needs the accepted request and a read-back queue larger than before."""
    return (
        request.ok
        and request.before is not None
        and after is not None
        and (after.size > request.before)
    )


def plan_line(
    turn: int,
    wanted: bool,
    why: str,
    city: str | None,
    eta: int | None,
    mode: str,
    queue_size: int | None,
    walk: int | None = None,
) -> str:
    """The one structured line logged each turn."""
    return (
        f"settler_plan turn={turn} wanted={str(wanted).lower()} why={why or '-'} "
        f"city={city or '-'} eta={eta if eta is not None else '-'} "
        f"walk={walk if walk is not None else '-'} mode={mode} "
        f"queue={queue_size if queue_size is not None else '-'}"
    )
