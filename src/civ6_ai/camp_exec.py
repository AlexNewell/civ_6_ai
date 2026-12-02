"""Carrying out the role allocator's jobs (issue 448, slice 2): pure decisions for the military
handlers.

The allocator (`role_allocator.py`) says which unit does what. These functions are the weighing the
handlers need to do it, kept apart from the game calls so they can be tested on plain numbers:

- `team_verdict`: an attack judged with the damage the rest of the force adds and the cheap healing
  next to our city, not on the unit's own damage ratio alone (issue 450).
- `strike_order`: ranged units shoot first, melee units finish (focus fire).
- `choose_shot`: where a ranged unit shoots from, preferring a tile the guards cannot reach this
  turn, behind a screen (the owner's demonstration, issue 398: the Slinger one tile behind the
  Warrior, never hit).
- `commit_verdict`: when a force at the muster goes in. The force the allocator gave is the force
  there is: it goes in once everyone it gave has rallied, or earlier when the rallied units already
  meet the need. A short force still acts, it does not wait for units that will not come.
- `mission_phase`: gather, approach, assault, for the log line.

Every number is a weight in `ExecSettings`, not a filter.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

Tile = tuple[int, int]

GATHER, APPROACH, ASSAULT = "gather", "approach", "assault"


@dataclass(frozen=True)
class ExecSettings:
    """Weights of the handlers' execution of the plan."""

    # ----- attack scoring with the force's follow-up (issue 450) -----
    # Share of the follow-up damage (other units of the force that can still hit the same target
    # this turn, ones a step from range included) that counts toward a trade. Under 1: the support
    # may be refused a tile or miss. Seen live (STD_T1_03, 3a61269, T33): a Warrior's even trade
    # (dealt 18.9, taken 30.5) was never taken while a Slinger stood by.
    followup_credit: float = 0.8
    # Damage taken next to our own city is cheap: the unit heals there (the owner's demonstration,
    # issue 398: the Warrior went 84 to 32 and back to 92 beside the city). A trade within
    # `heal_radius` tiles of one of our cities counts its damage taken at this share.
    near_home_heal_factor: float = 0.5
    heal_radius: int = 2
    # Range of our ranged units, for a shot after one step. The units listed shoot from 1 tile
    # (Slinger); the rest from `ranged_range` (Archer 2).
    ranged_range: int = 2
    short_range_units: tuple[str, ...] = ("SLINGER",)
    # ----- shooting from a safe tile -----
    # A ranged shot after a step is taken when its net (gain for the damage and a kill, plus cover
    # from a friend beside the tile, less the expected damage back from guards that can reach the
    # tile times `shoot_risk_weight`) reaches this. The gains reuse `camp_attack_gain`,
    # `camp_kill_gain` and `camp_cover_gain` of the military settings.
    shoot_min_net: float = 0.5
    shoot_risk_weight: float = 5.0
    shoot_step_cost: float = 0.3  # Moving first costs a little: staying put is preferred on a tie.
    # ----- replanning inside the turn -----
    # Game reads (units and threats, two calls) one turn may spend on re-planning after an event
    # (the owner's design, issue 448: a read is 0.3 s of fixed overhead). Past the cap an event
    # still re-plans from what is known, without a read. One: PR 452 live (bcc4a8f, STD_T1_03, 40
    # turns) made 56 extra reads, 1.4 a turn, and the military handler cost 0.9 s a turn more
    # than main; a first reveal is what changes the plan, the next ones rarely do.
    replan_reads: int = 1
    # A move that ends with this many unread tiles within `reveal_radius` can reveal the map.
    reveal_radius: int = 2
    # Two unread tiles: a unit that ends beside one stray tile sees almost nothing new, and a read
    # for it was most of the extra reads of PR 452's live run.
    reveal_unknown: int = 2


# ----- the attack with the force's follow-up -----


def team_verdict(
    *,
    dealt: float,
    taken: float,
    hp_after: float,
    floor_hp: float,
    target_hp: float,
    followup: float,
    near_home: bool,
    ratio: float,
    variance: float,
    s: ExecSettings,
) -> tuple[bool, str]:
    """Is the attack worth it with the force behind it? `dealt` and `taken` are the attacker's own
    expected damage each way, `hp_after` its health after a high roll against it, `floor_hp` the
    least it may be left with, `followup` what the rest of the force adds to the same target.

    The unit's own damage plus the credited follow-up must kill the target, or beat `ratio` times
    the damage taken (a cost that is cut by `near_home_heal_factor` beside our city). A unit that
    could be left under the floor never goes, whatever the support."""
    if hp_after < floor_hp:
        return False, "would be left under the health floor on a bad roll"
    low = 1.0 - variance
    gain = dealt * low + s.followup_credit * followup * low
    if gain >= target_hp:
        return True, "own damage and the follow-up kill it"
    cost = taken * (1.0 + variance) * (s.near_home_heal_factor if near_home else 1.0)
    if gain >= ratio * cost:
        return True, (
            f"gain {gain:.0f} meets {ratio:g} x cost {cost:.0f}"
            + (" (cheap to heal here)" if near_home else "")
        )
    return False, f"gain {gain:.0f} is under {ratio:g} x cost {cost:.0f}"


def strike_order(units: Iterable[Any]) -> list[Any]:
    """Ranged first (they take nothing back and soften the target), then melee, the strongest
    first, unit id for the tie. A melee unit then judges its attack on the target as it is left."""
    return sorted(
        units,
        key=lambda u: (
            u.ranged_strength <= 0,
            -max(u.combat_strength, u.ranged_strength),
            u.unit_id,
        ),
    )


# ----- shooting from a safe tile -----


@dataclass(frozen=True)
class ShotOption:
    """One (tile, target) pair for a ranged unit."""

    tile: Tile
    target: Tile
    dealt_share: float  # Share of the target's remaining health the shot takes.
    kill: bool
    exposure: float  # Expected damage from hostiles that reach the tile, over the unit's health.
    screens: int  # Friendly soldiers beside the tile.
    moves: bool  # The unit steps to the tile first.


def shot_net(
    o: ShotOption, gain: float, kill_gain: float, cover_gain: float, s: ExecSettings
) -> float:
    return (
        gain * o.dealt_share
        + (kill_gain if o.kill else 0.0)
        + cover_gain * min(o.screens, 2)
        - s.shoot_risk_weight * o.exposure
        - (s.shoot_step_cost if o.moves else 0.0)
    )


def choose_shot(
    options: Sequence[ShotOption], gain: float, kill_gain: float, cover_gain: float, s: ExecSettings
) -> tuple[ShotOption | None, dict[str, float]]:
    """The best shot, or None when none reaches `shoot_min_net`. Returns every option's net for the
    log. Ties go to the safer tile, then the lower coordinates."""
    nets = {
        f"{o.tile[0]},{o.tile[1]}>{o.target[0]},{o.target[1]}": round(
            shot_net(o, gain, kill_gain, cover_gain, s), 2
        )
        for o in options
    }
    scored = [(shot_net(o, gain, kill_gain, cover_gain, s), o) for o in options]
    scored = [so for so in scored if so[0] >= s.shoot_min_net]
    if not scored:
        return None, nets
    best = max(scored, key=lambda so: (so[0], -so[1].exposure, -so[1].tile[0], -so[1].tile[1]))
    return best[1], nets


# ----- the muster and the phase -----


def commit_verdict(assigned: int, rallied: int, rallied_meet_need: bool) -> tuple[bool, str]:
    """Does the force go in? Everyone the allocator gave has rallied, or the rallied units already
    meet the camp's need. At least one unit must be there."""
    if rallied <= 0:
        return False, "nobody at the muster yet"
    if rallied_meet_need:
        return True, f"{rallied} rallied meet the need"
    if rallied >= assigned:
        return True, f"all {assigned} assigned units rallied: the short force goes in"
    return False, f"{rallied} of {assigned} rallied, waiting for the rest"


def mission_phase(committed: bool, in_contact: bool, rallied: int) -> str:
    if committed:
        return ASSAULT if in_contact else APPROACH
    return GATHER if rallied < 1 or not in_contact else ASSAULT


# ----- the log line -----


@dataclass
class CampLine:
    """One `camp_mission` line per camp with units on it this turn."""

    turn: int
    camp: Tile
    phase: str
    units: list[dict[str, Any]] = field(default_factory=list)
    muster: Tile | None = None
    need: dict[str, Any] | None = None  # The allocator's camp need.
    reason: str = ""
    healing: list[int] = field(default_factory=list)

    def row(self) -> dict[str, Any]:
        return {
            "turn": self.turn,
            "camp": list(self.camp),
            "phase": self.phase,
            "units": self.units,
            "muster": None if self.muster is None else list(self.muster),
            "need": self.need,
            "healing": sorted(self.healing),
            "reason": self.reason,
        }

    def text(self) -> str:
        return "camp_mission " + json.dumps(self.row(), sort_keys=True, separators=(",", ":"))
