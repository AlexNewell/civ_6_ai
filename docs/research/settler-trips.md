# Settler trips: estimate against the real trip

Slice 1 of epic #440. Offline measurement only: nothing in the bot changed. The tool is
`scripts/settler_trips.py`; its tests are `tests/test_settler_trips.py`.

## Question

The settle ranking (`travel_turn_cost`) and the choice of which city builds a settler (#430, #434)
both act on an estimate of how many turns a settler's trip takes. The estimate is the terrain walk.
Threat holds, escort gathers, flees and refused moves are not in it. How wrong is it, and why?

## Data

All archived bot runs that wrote a settle log (`<base>_settle.jsonl`, one decision per settler per
turn): 269 runs on the three standard saves STD_T1_01, STD_T1_03 and STD_T1_04, plus 3 trips on
STD_T1_02. They span many code versions, from the early opt-in tests to the PR 439 variants, so the
numbers describe the planner across that history, not one build. Runs of the same save with the same
code replay the same game, so a trip is counted once by (save, unit id, first decision turn,
outcome, founding site).

| | count |
|---|---|
| settler trips in the logs | 982 |
| founded where the settler stood (no walk, mostly the turn-1 capital) | 220 |
| repeats of an identical trip, dropped | 474 |
| distinct walking trips | 288 |
| founded | 194 |
| still walking at run end (censored) | 61 |
| lost (vanished) | 26 |
| captured | 5 |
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
(from `<base>_threatmap.jsonl` for that turn; available for 124 of the 194 founded trips). The
straight hex line is not the real path, so these are proxies.

## Results

Estimate against actual, founded trips:

| group | trips | estimate mean / median | actual mean / median | mean abs error | bias | within 1 turn |
|---|---|---|---|---|---|---|
| STD_T1_01 | 88 | 3.1 / 3 | 9.5 / 7 | 6.44 | +6.42 | 20% |
| STD_T1_02 | 3 | 2.0 / 2 | 3.3 / 3 | 1.33 | +1.33 | 67% |
| STD_T1_03 | 52 | 2.6 / 3 | 8.2 / 6 | 5.69 | +5.62 | 42% |
| STD_T1_04 | 51 | 6.3 / 6 | 13.4 / 12 | 7.49 | +7.10 | 16% |
| all | 194 | 3.8 / 3 | 10.1 / 8 | 6.44 | +6.30 | 26% |

The current error is about 6.4 turns on average, and nearly all of it is lateness: the estimate is
rarely too slow. Only a quarter of trips are within one turn.

Share of delay turns by cause (founded trips, positive causes only; "faster" turns saved are
shown apart):

| cause | STD_T1_01 | STD_T1_03 | STD_T1_04 | all |
|---|---|---|---|---|
| retarget | 23% | 14% | 29% | 23% |
| slower than estimated (plain move) | 23% | 6% | 24% | 19% |
| flee | 10% | 14% | 4% | 9% |
| refused move | 7% | 1% | 18% | 9% |
| escort_gather | 6% | 10% | 10% | 8% |
| hold: escort could not move | 2% | 17% | 6% | 7% |
| hold: waiting for an escort to join | 13% | 4% | 0% | 7% |
| escort_move (beyond the estimate) | 6% | 11% | 4% | 7% |
| hold: hostiles near the city | 0% | 21% | 0% | 5% |
| no_site (no acceptable site yet) | 9% | 0% | 0% | 4% |
| hold: every step refused, other holds, terrain step | 0-3% | 1% | 4% | 1% |

(-110 turns saved across all trips by settlers faster than their estimate.)

About 44% of the delay is the settler waiting or stepping back because of threat and escort rules
(holds, escort_gather, flee, escort_move). About 32% is the plan changing (retarget, 23%) or an
order being refused (9%). About 19% is plain walking that took longer than the terrain estimate,
often the walk to a threatened site after a hold, and 4% is waiting for a site to appear.

Against what the planner could see (error = actual minus estimate):

| signal | correlation with error | mean error by value |
|---|---|---|
| route threat on the straight route (heat) | r = +0.42 (n = 124) | none: +3.2; 1 to 29: +4.4; 30 or more: +11.3 |
| route threat within one tile of the route | r = +0.43 (n = 124) | |
| `path_threat` flag on the first target | r = +0.24 (n = 194) | false: +4.8; true: +9.2 |
| hostiles within 6 tiles at the first decision | r = +0.27 (n = 194) | 0: +5.4; 1: +6.2; 2: +4.9; 3 or more: +16.5 |
| an escort on the first decision | r = +0.07 (n = 194) | no: +5.9; yes: +7.2 |
| the estimate itself | r = -0.02 (n = 194) | |

Adding a constant (the median error) to every estimate lowers the in-sample mean absolute error from
6.44 to 5.04; adding the median error of each route-threat bucket gives 4.75. A constant helps
because the bias is large; the threat bucket adds a little, which shows the signals are real but
weak and that the error is heavy-tailed.

The worst trips (the script prints the 10 worst by run, unit and turns): STD_T1_01 unit 2228236
(estimate 4, took 61, 32 turns of no_site), STD_T1_01 unit 917513 (estimate 2, took 54, escort
waits, flees and 19 retargets), STD_T1_03 unit 983043 (estimate 2, took 45, hostiles near the city
and an escort that could not move). The pattern in the motivating case (PR 439, STD_T1_04) is the
same: an 8-turn estimate that was still walking 22 turns later.

Not founded: 61 trips were still walking at run end (mean 11.7 turns walked against a mean first
estimate of 4.7), 26 vanished and 5 were captured (mean 12 to 17 turns walked against estimates of
about 2.5). The error of the founded trips is therefore a floor.

## What slice 2 should use

Signals that predict delay, in order of how much they carry:

1. Threat on the route (threat-map heat on or near the route cells): the strongest signal. Routes
   with heat of 30 or more run about 8 turns later than routes with none. Use the real route cells
   from the movement service rather than a straight line, and a few turns of threat history.
2. Hostile units near at decision time, especially three or more (mean error +16.5), and hostiles
   near the city: they drive the long "stays inside" holds.
3. The `path_threat` flag: it roughly doubles the mean error (+4.8 to +9.2), and is already
   computed per candidate.
4. Escort state is a weak predictor on its own (r = +0.07), because an escort both fixes and causes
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

## Limits

- The runs mix many code versions; delay shares shift with the escort and hold rules in force when
  a run was made. A fit on this data should be re-checked on fresh runs of the current code.
- The retarget and "slower than estimated" shares depend on the attribution order described above.
- The threat map is logged only for some runs, and heat is a proxy for the route actually walked.
- Lost and captured settlers are told apart only when the bot log names the unit; most are listed
  as lost.

## Reproduce

    .venv/Scripts/python.exe scripts/settler_trips.py runs

(the folder holding the `*_settle.jsonl` files; its `archive/*/` subfolders are read too).
