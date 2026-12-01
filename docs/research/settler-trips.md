# Settler trips: estimate against the real trip

Slice 1 of epic #440. Offline measurement only: nothing in the bot changed. The tool is
`scripts/settler_trips.py`; its tests are `tests/test_settler_trips.py`.

## Question

The settle ranking (`travel_turn_cost`) and the choice of which city builds a settler (#430, #434)
both act on an estimate of how many turns a settler's trip takes. The estimate is the terrain walk.
Threat holds, escort gathers, flees and refused moves are not in it. How wrong is it, and why?

## Data

All archived bot runs that wrote a settle log (`<base>_settle.jsonl`, one decision per settler per
turn): 271 runs on the three standard saves STD_T1_01, STD_T1_03 and STD_T1_04, plus 3 trips on
STD_T1_02. They span many code versions, from the early opt-in tests to the PR 439 variants, so the
numbers describe the planner across that history, not one build. Runs of the same save with the same
code replay the same game, so a trip is counted once by (save, unit id, first decision turn,
outcome, founding site and the whole turn-by-turn trajectory).

| | count |
|---|---|
| settler trips in the logs | 988 |
| founded where the settler stood (no walk, mostly the turn-1 capital) | 222 |
| repeats of an identical trip, dropped | 427 |
| distinct walking trips | 339 |
| founded | 231 |
| still walking at run end (censored) | 70 |
| lost (vanished) | 21 |
| captured | 15 |
| disbanded | 2 |

Only founded trips go into the error figures. Censored, lost, captured and disbanded trips are
reported apart (they are mostly the worst cases, so the error figures understate the problem).

## Method

A trip starts at the settler's first decision that has a target. The first estimate is the `turns`
of that target's candidate. Actual trip turns are the found turn minus the first decision turn.
Error is actual minus the first estimate (positive means slower).

Each decision turn is put in one category from its action and reason: walk, escort_move,
escort_gather, flee, refused move (an error result, or "move refused"), terrain step ("the long move
was refused"), a hold by reason, or no_site. The extra turns are then attributed:

- The first `estimate` walking turns on the final target are the expected walk and cost nothing.
- A walking turn after that is "slower than estimated" (plain move), or an escort_move or terrain
  step excess.
- A walking turn spent on a target that was later dropped is a retarget cost.
- hold, escort_gather, flee, refused and no_site turns count under their own name.
- A settler faster than its estimate gets a negative "faster than estimated" entry.

What the planner could see at the first decision: the `path_threat` flag of the target, the count of
hostiles within 6 tiles (the logged threats), whether the first action was an escort action, and the
threat-map heat on the straight route from the settler to the target, and within one tile of it
(from `<base>_threatmap.jsonl` for that turn; available for 158 of the 231 founded trips). The
straight hex line is not the real path, so these are proxies. Distances and the line use the
repo's own wrap-aware helpers (x wraps at the 74-column standard map width).

## Results

Estimate against actual, founded trips:

| group | trips | estimate mean / median | actual mean / median | mean abs error | bias | within 1 turn |
|---|---|---|---|---|---|---|
| STD_T1_01 | 99 | 3.2 / 3 | 9.5 / 7 | 6.25 | +6.23 | 18% |
| STD_T1_02 | 3 | 2.0 / 2 | 3.3 / 3 | 1.33 | +1.33 | 67% |
| STD_T1_03 | 56 | 2.6 / 3 | 9.0 / 6 | 6.50 | +6.43 | 39% |
| STD_T1_04 | 73 | 6.1 / 6 | 13.7 / 12 | 7.90 | +7.60 | 15% |
| all | 231 | 4.0 / 3 | 10.6 / 8 | 6.77 | +6.65 | 23% |

The current error is about 6.8 turns on average, and nearly all of it is lateness: the estimate is
rarely too slow. Under a quarter of trips are within one turn.

Share of delay turns by cause (founded trips, positive causes only; "faster" turns saved are
shown apart):

| cause | STD_T1_01 | STD_T1_03 | STD_T1_04 | all |
|---|---|---|---|---|
| retarget | 35% | 22% | 48% | 37% |
| escort_gather | 8% | 9% | 13% | 10% |
| slower than estimated (plain move) | 14% | 3% | 7% | 9% |
| refused move | 6% | 1% | 13% | 8% |
| flee | 9% | 12% | 3% | 7% |
| no decision logged (turns with no settle decision, e.g. no moves left) | 5% | 5% | 7% | 6% |
| hold: escort could not move | 2% | 15% | 5% | 6% |
| hold: waiting for an escort to join | 10% | 4% | 1% | 5% |
| hold: hostiles near the city | 0% | 21% | 0% | 4% |
| no_site (no acceptable site yet) | 7% | 1% | 0% | 3% |
| escort_move (beyond the estimate) | 4% | 5% | 0% | 3% |
| hold: every step refused, other holds, terrain step | 0% | 1% | 2% | 1% |

(-292 turns saved across all trips by settlers faster than their estimate.)

About 36% of the delay is the settler waiting or stepping back because of threat and escort rules
(holds, escort_gather, flee, escort_move). About 45% is the plan changing (retarget, 37%) or an
order being refused (8%). About 9% is plain walking that took longer than the terrain estimate, 6%
is turns with no settle decision logged (each decision stands for its own turn, and the turns until
the next one are charged to that cause), and 3% is waiting for a site to appear. A flee or a refused flee is not a target change: its target is
a retreat tile, so a settler that flees and then resumes its site has not retargeted. A settler that founds at a
site other than its last target has retargeted (the founding decision adds no turn). A trip that
targets A, then B, then A again is charged the walking turns before its last switch as retarget
cost.

Against what the planner could see (error = actual minus estimate):

| signal | correlation with error | mean error by value |
|---|---|---|
| route threat on the straight route (heat) | r = +0.47 (n = 158) | none: +3.0; 1 to 29: +4.8; 30 or more: +12.6 |
| route threat within one tile of the route | r = +0.49 (n = 158) | |
| `path_threat` flag on the first target | r = +0.23 (n = 231) | false: +5.3; true: +9.6 |
| hostiles within 6 tiles at the first decision | r = +0.29 (n = 231) | 0: +5.8; 1: +6.2; 2: +5.1; 3 or more: +17.7 |
| an escort on the first decision | r = +0.04 (n = 231) | no: +6.5; yes: +7.2 |
| the estimate itself | r = -0.04 (n = 231) | |

Adding a constant (the median error) to every estimate lowers the in-sample mean absolute error from
6.77 to 5.15; adding the median error of each route-threat bucket gives 4.58. A constant helps
because the bias is large; the threat bucket adds a little, which shows the signals are real but
weak and that the error is heavy-tailed.

The worst trips (the script prints the 10 worst by run, unit and turns): STD_T1_01 unit 2228236
(estimate 4, took 61, 32 turns of no_site), STD_T1_01 unit 917513 (estimate 2, took 54, escort
waits, flees and 19 retargets), STD_T1_03 unit 983043 (estimate 2, took 45, hostiles near the city
and an escort that could not move). The pattern in the motivating case (PR 439, STD_T1_04) is the
same: an 8-turn estimate that was still walking 22 turns later.

Not founded: 70 trips were still walking at run end (mean 11.6 turns walked against a mean first
estimate of 4.6), 21 vanished and 15 were captured (mean 12 to 14 turns walked against estimates of
about 2.5). The error of the founded trips is therefore a floor.

## What slice 2 should use

Signals that predict delay, in order of how much they carry:

1. Threat on the route (threat-map heat on or near the route cells): the strongest signal. Routes
   with heat of 30 or more run about 9 turns later than routes with none. Use the real route cells
   from the movement service rather than a straight line, and a few turns of threat history.
2. Hostile units near at decision time, especially three or more (mean error +17.7), and hostiles
   near the city: they drive the long "stays inside" holds.
3. The `path_threat` flag: it roughly doubles the mean error (+5.3 to +9.6), and is already
   computed per candidate.
4. Escort state is a weak predictor on its own (r = +0.04), because an escort both fixes and causes
   delay. Model it through its outcomes (escort could not move, waiting for the escort to join)
   instead of its presence.

Modelling notes:

- The error is mostly a positive bias with a heavy tail. Start with expected trips = walk plus a
  threat-scaled expected delay, not a multiplier on the walk (the estimate has no correlation with
  the error).
- Retargets are the largest single cause. They come from site rankings that shift while the settler
  walks; a model of trip time should also use how stable the target has been, or the settle ranking
  should keep a committed target longer. That is a behaviour change, so it belongs to slice 3.
- Fit and score on trips de-duplicated as here; hold out one save to check it transfers.
- Report censored trips in the gate: they are the worst cases and are missing from the error.

## Slice 2: the trip model

Expected trip turns = walk + delay, in `expected_trip_turns` (`civ6_ai.movement`), tunables in
`MovementSettings` (`trip_delay_*`). The delay is a base offset, plus a bump when the route's
threat-map value reaches 30, plus optional per-hostile and path_threat terms:

| tunable | value | meaning |
|---|---|---|
| `trip_delay_base` | 3.0 | turns added to any trip that has a walk |
| `trip_delay_heat` | 9.0 | more turns when route heat is at least `trip_heat_at` (30) |
| `trip_delay_hostile` | 0.0 | per hostile within 6 tiles (cap 3); fitted 0 |
| `trip_delay_path` | 0.0 | when `path_threat` is set; fitted 0 |

Route heat is the highest threat-map value on the straight route from the settler to the site (the
fit read the dumped heat the same way; values under the dump's floor of 0.5 read as 0). At decision
time the settling policy reads `threat_at` on `straight_line` tiles from the movement service.

Fit: `settler_trips.py --fit runs` (on the slice-1 trips as merged to main) minimises the mean
absolute error by coordinate descent on a half-turn grid, on the 158 founded trips that have a
threat reading (STD_T1_01 27, STD_T1_02 3, STD_T1_03 55, STD_T1_04 73). Mean absolute error in
turns, the walk estimate alone being 6.83 on the same trips:

| form | fitted on all | in sample | fit A, score B | fit B, score A | held-out mean |
|---|---|---|---|---|---|
| offset only | base 5 | 5.23 | 5.24 | 5.23 | 5.23 |
| offset + hot route | base 3, heat 9 | 4.49 | 4.30 | 4.73 | 4.52 |
| + hostiles + path_threat | base 3, heat 9, hostile 0, path 0 | 4.49 | 4.30 | 4.73 | 4.52 |

Halves alternate down the trips ordered by save, turn and unit. Leaving one save out (the model
fitted on the others), offset + hot route scores STD_T1_01 2.70 (walk estimate alone 5.19),
STD_T1_04 5.44 (7.90), STD_T1_03 6.55 (6.51) and STD_T1_02 4.67 (1.33, 3 trips). So the gain is
real on two saves, absent on STD_T1_03 and negative on the 3-trip save.

Honest reading: the model removes most of the bias and cuts the error by about a third (6.83 to
4.5 held out). Hostile units and path_threat add nothing once heat and the offset are in, so their
weights are 0. The model does not predict which trips go badly wrong (retargets, no_site waits, a
lost settler): the error stays heavy-tailed, and censored, lost and captured trips are outside the
fit. The offset says "trips run late", not why. A wide cut in error needs a model of retargets and
holds as they happen (slice 3), not a function of the first decision.

Live, flag off, 90 turns (STD_T1_01, STD_T1_03, STD_T1_04; 13 founded trips): the walk estimate
scores MAE 2.31 (bias +2.15), the logged `expected_turns` MAE 2.08 (bias -0.38).

Use: each settle candidate logs `route_heat` and `expected_turns` beside `turns`. The ranking uses
`turns` unless `use_expected_trip_turns` is set (off by default; it exists for the live A/B of
slice 3, switch `expected_trips`). The script scores logged `expected_turns` against real trips
(the "Logged expected_turns" section of its report), so the live check measures the gate directly.

## Limits

- The runs mix many code versions; delay shares shift with the escort and hold rules in force when
  a run was made. A fit on this data should be re-checked on fresh runs of the current code.
- The retarget and "slower than estimated" shares depend on the attribution order described above.
- The threat map is logged only for some runs, and heat is a proxy for the route actually walked.
- A settler counts as captured only when a `military_capture` record for a settler matches its last
  turn and position (the record has no unit id); otherwise it is listed as lost.

## Reproduce

    .venv/Scripts/python.exe scripts/settler_trips.py runs
    .venv/Scripts/python.exe scripts/settler_trips.py --fit runs

(the folder holding the `*_settle.jsonl` files; its `archive/*/` subfolders are read too).
