# Settle-site score weights against founded cities (issue 432)

Question: do the site-score weights (food 2, production 2, luxury 4, strategic 3, defence 1, fresh
water +5, coast +3) predict how well a founded city does, and should overlap with our other cities
and distance from the capital cost points? The base weights were copied from civ6-mcp's site
ranking, never checked against outcomes. Issue 324 logged overlap and capital distance at weight 0.

Reproduce: `python scripts/fit_site_weights.py <runs dirs>` (the fit),
`python scripts/replay_site_weights.py <runs dirs>` (the replay).

## Data

- Source: archived bot runs, `<base>.jsonl` (per-turn `city_yields`), `<base>_events.jsonl`
  (`city_gained`) and `<base>_settle.jsonl` (candidate breakdowns, logged since PR 339).
- Saves: STD_T1_01, STD_T1_03, STD_T1_04 (the only saves with breakdown logs).
- 283 runs have a settle log; 164 of them have breakdowns and a founded city that joins; 55 of those
  also record `city_yields` (logged from about 2026-11-23).
- Each founded city (capital excluded: city 1, or any city gained on turn 1 to 2) is joined to the
  candidate at its tile in the latest settle decision before founding. 401 city foundings join.
- Many runs replay the same game. The unit of independence is one founding: the key is (save,
  founding turn, site). Per key, the run with the longest yield record is kept. That leaves **90
  distinct founded cities** (STD_T1_04: 48, STD_T1_03: 29, STD_T1_01: 13) from about 71 distinct games.
- Only cities with a complete yield window enter a fit. Runs are 90 turns (a few longer), so late
  foundings have no 30-turn window: **24 cities with 20 turns, 15 with 30 turns, 3 with 60 turns**
  (the 60-turn fit is not attempted). The 20- and 30-turn samples overlap heavily; they are one sample
  seen twice, not two.

## Method

- Outcome: sum of food + production + science + culture + gold over turns founding+1 to
  founding+N, from `city_yields`. Production is also fitted alone, since it is the yield a young
  city turns into units and buildings and is not the same currency as the rest. The other yields
  are summed unweighted; there is no data-backed exchange rate between them.
- Normalising the founding turn: the founding turn is a control column in the model (later cities
  have a later era, but also fewer turns of growth in some windows). A ratio to the capital's yields
  was not used: the capital differs per save and adds noise.
- Features: the raw component values in the log: food, production, luxuries, strategics, defence,
  water grade (fresh 2, coast 1), overlap (shared radius-3 tiles), and capital gap = |distance -
  ideal 6|. Ring yields and centre resource read 0 in every log (`enrich_site` is not called live), so
  they cannot be fitted.
- Fit: ridge regression on standardised features, strength 10 (pure Python, no new dependency),
  with a bootstrap over cities (1000 resamples) for the 95% interval. A second, short model (food,
  production, overlap, capital gap) is fitted too, as 8 features on 15 to 24 cities is
  more than the data can carry.
- Mapping into the score scale: each coefficient divided by the food coefficient, times the food
  weight (2). So a score weight of 2 for production means "a production point is worth the same
  realised yield as a food point". The interval is the bootstrap interval of that ratio.

## Results

20-turn window, total yields, n = 24, full model (yield per raw unit over the 20 turns; score weight
on the food-weight-2 scale):

| component   | yield/unit | 95% interval    | score weight | interval        | today |
|-------------|-----------:|-----------------|-------------:|-----------------|------:|
| food        |       1.01 | 0.40 to 1.88    |    (2.0)     |                 |   2.0 |
| production  |       0.67 | -0.91 to 1.42   |        1.3   | -3.4 to 2.7     |   2.0 |
| luxuries    |      13.7  | 3.0 to 19.3     |       27     | 7 to 65         |   4.0 |
| strategics  |     -12.1  | -39.6 to 4.3    |      -24     | -125 to 9       |   3.0 |
| defence     |      -4.7  | -9.6 to 0.4     |       -9     | -43 to 0.7      |   1.0 |
| water grade |      23.0  | -2.3 to 34.1    |       46     | -4 to 103       | 5 / 3 |
| overlap     |      -0.98 | -3.2 to 1.7     |       -1.9   | -7.7 to 3.6     |   0   |
| capital gap |      12.2  | -8.5 to 22.9    |       24     | -17 to 66       |   0   |

30-turn window, n = 15, full model: food 2.1 (0.8 to 3.8, the only sign-stable total-yield
coefficient); production 1.0 (-2.7 to 3.4); overlap +0.1 (-4.0 to 4.2); capital gap 11.3 (-9.5 to
26.5); luxuries 25 (-3 to 45); defence -12 (-22 to 1.4). Short model (food, production, overlap, gap):
food 3.3 (1.5 to 5.2), production -0.3 (-4.7 to 3.5), overlap +0.3 (-5.0 to 7.0), gap 6.9 (-28 to 31).

Short model at 20 turns, n = 24: food 1.7 (0.9 to 2.8), production 0.2 (-1.5 to 1.3), overlap -0.4
(-3.7 to 3.6), gap 11.5 (-6.8 to 26.2).

Production alone, 20 turns, n = 24: production 1.0 per point (0.3 to 1.3, sign-stable), defence +2.9
(1.5 to 4.1, sign-stable: hills), water grade -4.7 (-12 to -1), food ~0, overlap -0.4 (-0.9 to 0.3).

### What the numbers say

- **Food predicts total yield and is the only base component that does so robustly** (positive at
  both windows and in both models). A food point on the site is worth about 1 to 3 realised yield
  points over 20 to 30 turns.
- **Production predicts production, not the total.** Each site production point returns about 1.0
  to 1.4 production per city over the window; its effect on the total is indistinguishable from
  zero. This does not show production should be weighted lower: the total mixes yields with no
  agreed exchange rate. It also does not show it should be weighted higher.
- **Luxuries** have a positive, sign-stable coefficient at 20 turns only (and positive but not
  stable at 30). Luxuries range 0 to 4 in these samples, so this rests on a handful of cities, and
  amenity value is not in the yield sum. Not enough to move 4 to 27.
- **Defence, strategics, water** are not stable across windows or models (defence is positive for
  production, negative for the total: terrain that is hills and forest). Left alone.
- **Overlap leans the expected way at 20 turns and not at 30.** Full model -0.98 per tile (-1.9 score points
  on the food-2 scale); short model -0.4 (-0.5). Its interval includes 0 everywhere. Cities with any
  overlap averaged 283 total yield over 20 turns against 397 without it (21 of 24 cities
  overlap, so the comparison group is 3 cities). The fit also misses the cost on the other side:
  shared tiles are worked by one city, so the older city loses what the younger one gains. That is
  not visible in a founded city's own yields.
- **Capital distance is not estimable.** Capital gap takes the value 2 for 19 of 24 cities (the
  bot places the second and third city 4 tiles from the capital) and 5 for 3 more. The coefficient
  is positive, the opposite of the hypothesis, with an interval spanning 0 (-17 to 66 score points).
  It confounds with the site's food (a city further out has more unclaimed land) and with the
  founding turn.

## Caveats

- 15 to 24 cities, three saves, one map type, one bot version mix. Intervals are wide and the
  bootstrap understates the uncertainty (cities of one game are not independent: they share a capital,
  neighbours and the tech pace). The 20- and 30-turn rows are the same cities.
- Realised yields depend on what the bot built, so a site's outcome is partly the bot's own play.
- The fit sees only the foundings the bot chose. Sites it never picked (including the ones the
  weights would pick instead) have no outcome. The data is selected, so a feature that is rarely
  varied (capital gap) cannot be fitted.
- Yields do not include the cost to the other cities (shared tiles), loyalty, or defence.
- Ring yields, the centre resource and district potential are not live in the scan, so they are
  not fitted and stay at weight 0.

## Recommended weights

Changed only where the data supports it. Here that is nothing among the base weights, and two small
conservative values for the logged-only factors.

| weight                   | before | after | basis |
|--------------------------|-------:|------:|-------|
| food, production, luxury, strategic, defence, fresh water, coast | 2, 2, 4, 3, 1, 5, 3 | unchanged | no coefficient moved with a stable interval against food; luxuries lean high but on a handful of cities |
| `overlap_penalty`        | 0 | 1.0 per shared tile | point estimates -0.5 to -1.9 at 20 turns, interval spans 0; 1.0 sits inside; Ostia case (9 tiles) costs 9 |
| `capital_distance_weight`| 0 | 1.0 per tile off the ideal 6 | **not supported by the data** (wrong sign, not estimable); set small from the Ostia case (distance 4, 2 off ideal = -2) because the owner approved it and the cost is a tie-break at this size |
| ring, water grade, centre resource | 0 | 0 | not computed live |

Also wired in this change: the logged breakdown total is now what the choice uses (`site_score` =
`breakdown_total`), so the two weights take effect; before this the weights were logged but the
choice used `score_site`. The old set is `SettlingSettings.legacy_site_weights()` for A/B runs.

## Replay on the saved settle logs

`scripts/replay_site_weights.py` re-weights every candidate's logged raw components and compares
the best non-rejected pick (loyalty, travel and fog penalties kept as logged). Of 4,940 logged
decisions, 311 pick a different site (they repeat per turn and across repeated runs); collapsed to
(save, cities owned, old pick, new pick) that is **38 situations**: STD_T1_01 6, STD_T1_03 8,
STD_T1_04 24 (the script prints the list; the PR carries it). The Ostia decision (STD_T1_04
turn 18, site (65,18)) does not change: it scores 144 net against 59 for the next site, and the new
weights take it to 133. The changes are later decisions, mostly a nearby site swapped for one a
tile or two away that overlaps less.

The replay only re-ranks the saved candidate lists. It cannot say whether the new pick would have
done better, and it does not add candidates that fell below the minimum score under the new
weights. That is what the live check is for.

## Live check

90 turns on STD_T1_01, STD_T1_03, STD_T1_04 against the main baselines: mean realised yield per
founded city over its first 30 turns higher, cities at T60 not fewer, mean score within -3%,
guardrails not worse. If it fails, `legacy_site_weights()` restores the old values.
