"""The game's own revealed map, read in one Lua call a turn (issue 466).

The exploration frontier (#462) counted "unknown" as tiles missing from the terrain cache, which is
written only by area reads around cities, sources, camps and scouts. Unread is not unrevealed: a
scout chased tiles behind mountains and open ocean it could never reveal (STD_T1_04 v2: 15 turns
flipping between two tiles), and the home region counted 400+ unknown beside the capital. The
game knows what our player has revealed; civ-mcp's overview already loops over every plot once a
turn for its explored-land count (`PlayersVisibility[id]:IsRevealed`). This read does the same loop
and returns, per map row, a run-length string over x of four classes:

    R revealed land, V revealed water, U unrevealed land, . unrevealed water (irrelevant: ships and
    coasts are not what a land scout is looking for, so it is never asked about)

e.g. `RMROW|12|3U5R2V60.` is 3 unrevealed land tiles, 5 revealed land, 2 revealed water and 60
unrevealed water in row 12. The reply is 46 short lines on a standard map and ends with its own
`RMDONE` line
(civ6-mcp's `execute_lua` strips `---END---`, so a reply without `RMDONE` is partial and is
dropped: the read fails closed and the caller keeps the terrain-cache behaviour).

Cost: one InGame call a turn, about 3,300 plots of Lua; the caller logs the time. Plot coordinates
are the game's, so nothing needs the plot index layout.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from civ_mcp.lua._helpers import SENTINEL

from civ6_ai.state.reader import hex_distance
from civ6_ai.terrain import neighbours

Tile = tuple[int, int]

REVEALED_MAP_LUA = (
    """
local pv = PlayersVisibility[Game.GetLocalPlayer()]
local w, h = Map.GetGridSize()
local ok = pcall(function()
    print("RMSIZE|" .. w .. "|" .. h)
    for y = 0, h - 1 do
        local out, last, run = {}, "", 0
        for x = 0, w - 1 do
            local c = "."
            if pv:IsRevealed(x, y) then
                c = Map.GetPlot(x, y):IsWater() and "V" or "R"
            elseif not Map.GetPlot(x, y):IsWater() then
                c = "U"
            end
            if c == last then
                run = run + 1
            else
                if run > 0 then out[#out + 1] = run .. last end
                last, run = c, 1
            end
        end
        out[#out + 1] = run .. last
        print("RMROW|" .. y .. "|" .. table.concat(out))
    end
end)
if ok then print("RMDONE") end
print("""
    f'"{SENTINEL}")\n'
)

_RUN = re.compile(r"(\d+)([RVU.])")


@dataclass
class RevealedMap:
    """What our player has revealed. Water that is unrevealed is not kept (see the module note)."""

    width: int
    height: int
    revealed_land: set[Tile] = field(default_factory=set)
    revealed_water: set[Tile] = field(default_factory=set)
    unrevealed_land: set[Tile] = field(default_factory=set)

    def revealed(self, x: int, y: int) -> bool:
        t = (x % self.width, y)
        return t in self.revealed_land or t in self.revealed_water

    def is_unrevealed_land(self, x: int, y: int) -> bool:
        return (x % self.width, y) in self.unrevealed_land

    def unrevealed_land_near(self, x: int, y: int, radius: int) -> list[Tile]:
        """Unrevealed land tiles within `radius` of (x, y), in tile order."""
        found = []
        for ty in range(max(0, y - radius), min(self.height, y + radius + 1)):
            for tx in range(x - radius - 1, x + radius + 2):
                t = (tx % self.width, ty)
                if t in self.unrevealed_land and hex_distance(x, y, tx, ty, self.width) <= radius:
                    found.append(t)
        return sorted(set(found))

    def touches_unrevealed_land(self, x: int, y: int) -> bool:
        """A neighbour of (x, y) is unrevealed land."""
        return any(
            n in self.unrevealed_land for n in neighbours(x, y, self.width) if n[1] < self.height
        )

    def counts(self) -> tuple[int, int]:
        """(revealed land, unrevealed land): the game's explored-land figure."""
        return len(self.revealed_land), len(self.unrevealed_land)


def parse_revealed_map(output: str) -> RevealedMap:
    """Parse the read. Raises ValueError unless it is complete: `RMDONE` present, the size line
    read and every row of the map present."""
    if "RMDONE" not in output.split():
        raise ValueError("revealed-map read incomplete: no end marker")
    size: tuple[int, int] | None = None
    rows: dict[int, str] = {}
    for line in output.splitlines():
        parts = line.strip().split("|")
        if parts[0] == "RMSIZE" and len(parts) >= 3:
            size = (int(parts[1]), int(parts[2]))
        elif parts[0] == "RMROW" and len(parts) >= 3:
            rows[int(parts[1])] = parts[2]
    if size is None or len(rows) != size[1]:
        raise ValueError("revealed-map read incomplete: size or rows missing")
    width, height = size
    rm = RevealedMap(width, height)
    target = {"R": rm.revealed_land, "V": rm.revealed_water, "U": rm.unrevealed_land}
    for y, text in rows.items():
        x = 0
        for count, kind in _RUN.findall(text):
            if kind in target:
                target[kind].update((x + i, y) for i in range(int(count)))
            x += int(count)
        if x != width:
            raise ValueError(f"revealed-map row {y} has {x} tiles, not {width}")
    return rm


async def read_revealed_map(game) -> tuple[RevealedMap, float]:
    """The map and the seconds the call took. `game` needs `execute_lua`."""
    start = time.perf_counter()
    reply = await game.execute_lua(REVEALED_MAP_LUA, "ingame")
    text = reply if isinstance(reply, str) else "\n".join(reply)
    return parse_revealed_map(text), time.perf_counter() - start
