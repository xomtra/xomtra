# Evaluating the analyses

The analyses are evaluated before any change reaches a release (ADR 062 point 8), in
three layers:

1. **Synthetic households** with known truth: small ones in the tests of every pull
   request (**correlations** only), and the comparison with the base branch below.
2. **Public datasets** without known truth, nightly (`validation.yml`): the
   cross-household null for correlations, the false alarm rate and the recall of
   planted episodes for anomalies, and the benchmark.
3. **Opt-in metrics from beta installations.** Planned, not implemented: there is no
   job and no code for it yet.

The usefulness of findings (how they are ranked) is evaluated separately, by rating, as
preregistered in [`evaluation/usefulness-prereg.md`](evaluation/usefulness-prereg.md)
(see *Usefulness*). Every number on this page was measured, and the run that produced
it is named in *Results*. Planned work is marked as planned.

## Check of every pull request (`evaluation`)

The check `evaluation` (ADR 134) runs the nightly job (catalog profile, correlations of
every window, anomalies and change points, weekly snapshot) with its default settings on
seven fixed synthetic households (two of them also a week and an hour before, on the same
stored results), once with the code of the base branch and once with the pull request, and
compares every row of the result tables and the statistics the tasks report.

- **Same results: green.** Identifiers, texts, flags, ranks and counts are exact (except
  `method` and `pack_version`, which describe the release), floating point is compared
  within the tolerance of `scripts/evaluation_criteria.toml`. This is the
  output-equivalence test of a refactoring or a faster calculation. A new column or a new
  statistic is only a notice.
- **Other results: red**, unless the pull request carries the record of a measurement that
  covers every difference (*Changing the results on purpose*). The check is a required one.
- **From the base branch:** the inputs, the runner, the comparison and the criteria. A
  pull request that changes them is judged by the old ones, so a new tolerance is merged
  before the change that needs it.
- **Repeatable:** both versions run twice and have to repeat their own results to the last
  digit.
- **On main** the check runs after every merge and compares the commit with the one before
  it, because two pull requests can differ only together.
- **Apart:** the code of the pull request runs in a job of its own, which gets the inputs
  but not the results of the base branch, and without a cache.
- **Label:** `pr-rules` fails when a file listed under `paths` in the criteria changes
  without the label `analyzy`. The check itself does not depend on the list.

What it does not see: the SQLMesh models that build silver from bronze (the inputs are
silver tables; `services/ingest/tests/test_transform.py` tests the models), and an
internal limit no household comes near, unless it is one of those whose value is
compared (`LIMITS` in the runner, such as the cap of 2,000 series), and findings a user
dismissed. It runs the defaults
of the full edition only, not those of the lite one. Equal results on this set are
evidence, not proof, that a change is harmless elsewhere.

It guards against mistakes, not against a hostile pull request: the code of the pull
request writes its own output, and a pull request can change the workflow. Those changes
are for the maintainer's review (`.github/CODEOWNERS`).

```sh
uv run python scripts/evaluation_run.py build --out inputs
uv run python scripts/evaluation_run.py run --inputs inputs --out base.json
# switch to the other version, run again into head.json, then
python3 scripts/evaluation.py base.json head.json
```

### Changing the results on purpose

ADR 145, ADR 157 and ADR 163. The limits were fixed before any change was measured. They are in
`scripts/evaluation_criteria.toml`, and another limit is a pull request of its own, merged
first, with its own ADR.

1. Finish the pull request, changelog included, and merge `main` into it if the
   calculation changed there. After the measurement only the record may change.
2. Run the workflow *Evaluation measurement* from `main` with the number of the pull
   request and its full commit. A trial (other households) proves nothing and does not
   count. A commit is measured once, a pull request at most three times, and a failed
   measurement counts; then the change goes back to its design. A new pull request of the
   same branch goes on counting, unless the one before was merged. A branch of another name
   starts again: the maintainer sees that in the review, not the check (ADR 163). A run
   that broke down can be started again with *Re-run failed jobs*; *Re-run all jobs*
   starts with the plan, which refuses a commit that has shown a result. One whose result failed cannot become a
   record, and a successful run is not started again: its record would lose its validity.
3. Save `result.json` of the artifact `evaluation-result`, unchanged, as
   `docs/evaluation/results/<run>.json` (the job `measurement-result` also prints it, with
   its SHA-256; the file has no newline at the end), and name the run, all attempts by the number of
   their run and the outcome in *Results of changes* below.

The measurement runs the nightly job of the base branch, of the pull request and of the
reference commit (the first one with this check) on synthetic households with known truth:

| What | Households | Condition |
|---|---|---|
| correlations, each default window (365 and 30 days) on its own | 200 (5 archetypes × 40, 100 series, 90 days) | `fdr_strict` at most 1.5 %; against the base branch, upper bound of the 95 % interval of the worsening: `fdr_gate` 0.5 points, `recall_strong` 1, `recall` 2, `direct_overflagged` 1, `lag_error` 1, `score_error` 0.005; against the reference commit the same, but `fdr_gate` 1 and `recall` 4 |
| anomalies and change points | 400 (5 archetypes × 4 seasons × 20), without and with planted events | false anomalies per 100 series-weeks: at most 1.5, upper bound 2.0; each archetype and season on its own: above 2 it must not be worse than the base branch, and never above 3; recall of events of at least 6 deviations at most 5 points lower |
| correlations on public data (IDEAL, layer 2 below), each window | 20 mixed households, 3 channels per home, 90 days | findings between two homes: `fdr_strict` and `fdr_gate` at most 1.5 %, none with a context flag; reported only, until a trial shows that they tell a target q of 0.05 from the default |

`score_error` is the mean distance of the score from the planted strength, `lag_error` the
share of planted relations reported more than an hour off. The interval resamples whole
households.

An archetype and season above 2 is worse when its rate or its number of false anomalies grew
against the base branch, however little: both versions are measured on the same households
in the same run, and nothing is rounded. One between 2 and 3 that did not get worse is a
warning of the run. It is named with both values in *Results of changes* and is a debt to
settle before the analyses leave the beta (ADR 163).

The check then asks three things, with the code of the base branch:

- **Is every difference covered?** (`evaluation_cover.py`) Measured columns by the metrics
  above; derived ones (usefulness, rank, triviality, `same_area`, …) by computing them again
  from the measured ones with the formulas of the base branch; counts, snapshot and stored
  times by comparing them with the rows. Anything else, a changed formula too, stays red.
- **Is the record genuine?** (`evaluation_record.py`) The file equals the artifact of a
  successful run of that workflow on `main`, for this pull request and these criteria.
- **Is it about this code?** Since the measured commit nothing changed but the record and
  what `main` changed outside the calculation (`paths` and `repeat_after` in the criteria,
  with all source of `hacore` and `xomtra_ingest`). Otherwise it is measured again, so a
  measured pull request is merged before others that change this source. Two of them are
  merged one after the other, the second one measured after the first is in `main`.

An answer of GitHub that is refused or not whole and an artifact that is missing or expired
fail the check; the number of attempts is never estimated. Start the failed job again.

A record next to equal results is checked, too. A revert of a measured change is a change
to measure: it keeps the old record and adds its own.

The run on `main` after the merge accepts the same record. The artifact is kept for 90
days, so the pull request is merged within that time.

Another default setting of the correlations or another correlation method stays red until
the limits on public data count for both windows (`measure.public` in the criteria, ADR 145
point 16). The check knows a method by its name in the findings: other code under the same
name is judged by the synthetic households alone, so the review of the diff asks for a new
name.

### Results of changes

None yet.

## Synthetic households (`hacore.synthetic`)

A structural causal model of a home generates hourly series exactly as the analyses
see them (`correlations.Grid`):

- **Hidden drivers:** outside temperature (yearly and daily cycle plus AR(1) weather,
  five climates), sunshine (astronomical clear sky times Markov clouds), occupancy of
  the home (five personas: worker, home office, shift, family, retired) and of each
  room.
- **Sensors:** room temperature, humidity, CO₂, motion, light, door; fridge, washing
  machine, heat pump, house power and energy counter, PV, battery and grid power.
- **Planted relations** of known strength (|r| 0.2-0.8) and lag (0-24 h): direct pairs,
  chains A -> C -> B and hidden common drivers. Power users get mostly lag-0
  automations.
- **Unrelated sensors** with their own daily cycle (true negatives).
- **Defects:** quantisation, missing hours, outage blocks, outage of a whole room,
  duplicated entities (one sensor through two integrations).
- **Events** (optional): spikes, drop-outs, drifts and level shifts with their
  intervals, for the anomaly and change point evaluation.

Archetypes: `apartment`, `house_heat_pump`, `house_pv_battery`, `power_user`,
`minimalist`. Every seed draws its own climate, persona and parameters, so results
describe a distribution of homes, not one home. The parameter ranges are expert
estimates. Calibrating them from public data is planned; no job does it yet, and only
IDEAL and REFIT are in `datasets.json`. A real installation is never a source of
parameters (see *Lessons from installations*).

Every pair of series has a truth class: `duplicate`, `direct`, `indirect` (through a
third series), `common` (hidden driver), `weather` (only outside temperature or
sunshine in common) or `unrelated`.

## Metrics

`hacore.synthetic.evaluate` evaluates the correlations. The generator can plant events
for anomalies and change points, but no metric uses them yet: anomalies are measured
on public data (see *Public datasets*).

```bash
uv run python -m hacore.synthetic.evaluate --sizes 10,100,1000 --seeds 4 --days 90
```

| Metric | Meaning |
|---|---|
| `fdr_strict` | findings between unrelated series / findings |
| `fdr` | as above plus indirect and common relations without the flag `indirect` / `common_factor` (Gate 1c criterion 6) |
| `recall_strong` | planted direct relations with \|r\| >= 0.5 found |
| `recall` | all planted direct relations found |
| `duplicates_flagged` | duplicate pairs found that carry `duplicate_suspect` |
| `structure_flagged` | found planted chains and hidden drivers with at least four observed children that carry `indirect` / `common_factor` (reported) |
| `structure_strong_flagged` | the same for strong structures, every link or loading >= 0.5 (Gate 1c: >= 80 %) |
| `structure_unidentifiable` | found pairs of hidden drivers with only three observed children: no observational test can tell them from direct relations |
| `direct_overflagged` | planted direct relations found but flagged `indirect` / `common_factor` |
| `fdr_all` | `fdr` over all findings, `same_area` ones included and not excused by the flag |
| `same_area_share` | findings flagged `same_area` |
| `area_coverage` | room sensors whose area the analysis knows (HA area or name); `fdr_pooled_incomplete_areas` is the gate FDR of households below 90 % |
| `occupancy_common_share` | findings caused only by the occupancy of the home or a room (local hidden drivers) |

Each metric is reported per archetype and size and as the 90th percentile over the
households of a cell. `--method v1` evaluates the method of 0.3.0 for comparison.
`--area-coverage` (share of rooms with an HA area) and `--descriptive-names` (share of
the other rooms whose entities are named after the room) fix the area scenario; by
default every household draws its own.

## Gate 1c criterion 6 (ADR 062, ADR 064, ADR 065)

The thresholds, as the development plan states them: in **every archetype** and at the
**90th percentile over households**, for 10, 100 and 1,000 series, the false discovery
rate of correlations is at most **1.5 × the target q** (q = 0.01 by default, so 0.015),
and so is the rate on the cross-household null of public data; false anomalies and
change points are at most 1.5 × their target rate; event-based recall is at least 90 %
for planted relations with |r| >= 0.5 and planted episodes with z >= 6; at least 80 % of
strong structures are flagged; one run of 1,000 series × 365 days on arm64 takes at most 5
minutes and 1 GB RSS, and 1,000 series × 90 days at most 12 s (ADR 065). How many
households per cell decide the gate, and with which interval, is not yet fixed: today
4 households per cell are reported as point estimates and 90th percentiles. The
definitions:

- **FDR** over findings without the flag `same_area`: relations between entities in
  one Home Assistant area (motion, light and CO₂ of one room) are explained, not false;
  they are left out of both the numerator and the denominator. The report gives the FDR
  with them too, and separately for households with incomplete areas.
- **Strong structures flagged >= 80 %:** planted chains A -> C -> B and hidden drivers
  with at least four observed children, every link or loading >= 0.5. The share over
  all structures, weak ones (links 0.2-0.5) included, is reported: the tetrad test
  needs the neighbours' correlations well above their noise, so weak hidden drivers
  are a statistical limit of the test, not a failure of the gate. A hidden driver of
  three series is not identifiable from observational data (a one-factor model with
  three indicators is just identified: no tetrad constrains it), so it is reported
  apart (`structure_unidentifiable`) and not counted. `same_area` relations do not
  count as found structures.
- **Whole-home presence** (one person in a small home: kitchen motion and bedroom CO₂):
  relations between areas that an observed presence entity (`person.*`,
  `device_tracker.*`, a presence or occupancy sensor) explains are flagged
  `house_context` and treated like `same_area` (ADR 064 addendum). Without any
  presence entity the analysis cannot tell them apart; the FDR of such households
  (archetype `minimalist`) is reported as a known limit of the data, not counted
  against the gate.
- Planted direct relations must not be flagged (`direct_overflagged`).

## Gate β point 2: false anomalies on synthetic households

`hacore.synthetic.anomaly_eval` runs the anomalies and change points through the
same function as the nightly analysis (`hacore.anomalies.detect`, default
`AnomalyParams`) on households of the five archetypes, starting
in four seasons (January, April, July, October), each once without inserted events and
once with them:

- **False anomalies:** on the households without events every reported anomaly counts
  as false. The rate is per 100 series-weeks of the **scanned** window: a run reports
  anomalies of the last `recent_days` (7) only, so one household of 100 series gives
  100 series-weeks per night (ADR 079; the cross-household null below counts the same
  way). The rate over the whole grid of about 13 weeks is reported beside it and is
  about 13 times lower; so are the rates without findings flagged `weather`, per
  season, per archetype and per archetype x season cell, and a 95 % interval of the
  pooled rate from 2000 bootstrap resamples of whole households (the cluster: the
  series of one household share its weather and its people).
- **Recall of inserted events:** spikes, dropouts and drifts that end inside the scanned
  week (an anomaly on the series overlapping the event) and level shifts that start
  inside the 30-day change-point window (a change point on the series in the
  direction of the shift, within 7 days of the start). As in the null, only reported
  findings count (anomalies of the scanned week, change points of the change-point
  window). An event on a series the cleaning drops counts as missed; the false rate
  counts only the series the cleaning keeps, as the nightly run does. The recall is
  not netted against the null: a false anomaly that happens to overlap an event counts
  as found. At about 1 false anomaly per 100 series-weeks and events of hours to days,
  this adds well under a percentage point. The recall is reported per kind and size
  (level shifts of 1-3 and 3-5 deviations, the other events below and from 6), with
  and without the weather rule below.
- **Where the recall is lost (`loss_by_size`):** for each kind and size, where the
  planted events of the scanned window end: `found` (by an anomaly),
  `found_by_change_point` (ADR 118), or the first step that loses them: `dropped` (the
  cleaning dropped the series), `no_candidate` (no episode with a peak |z| of at least
  3 overlapping it, or not among the 3 strongest of its series; for a level shift no
  change point near its start in its direction with the effect it needs), `p` (p above
  `max_q`), `bh` (p at most `max_q`, q above it: lost to Benjamini-Hochberg), `weather`
  (the rule below), `top` (outside the top N of the run) and `merged` (merged into a
  change point that does not report it); `inconsistent` would mean this report and the
  recall disagree (a test on small households of two archetypes in every season holds
  it at 0; the nightly report shows it if a larger run ever finds one). With several candidates the one that got
  furthest counts. It comes from one more detection with q up to 1, without the weather
  rule and the top N: candidates, p and q do not depend on these (the anomalies take the
  change points the run reports, as the run does), and a test holds what it keeps equal
  to the run's findings. It changes no default and is not a condition of
  the gate; it is the evidence for the method of the recall of strong events (Gate 1.0).
- **False anomalies by the outside temperature (`null_by_outside_deviation`):** the
  false anomalies and the scanned series-weeks split by how far the outside temperature
  was from its usual hour of the week over the baseline (|z| below 1, 1-2, 2-3, from 3;
  `unknown` without an outside temperature), with the rate in each bin, pooled and per
  archetype x season cell (`per_100_by_cell_and_outside_deviation`). An anomaly counts
  by the absolute value of the mean z over its episode (`unknown` when no hour of it is
  known), the deviation its `weather` flag uses (a test holds
  them equal), a scanned hour by its own. It changes no default and is not a condition
  of the gate; it shows how much of the false rate the weather explains, the evidence
  for the baseline adjusted for the outside temperature (Gate 1.0).
- **Weather rule (ADR 079):** the synthetic indoor climate follows the outside
  temperature, and so does a real one: a warm or cold spell moves many indoor series a
  little at once. A significant finding flagged `weather` is therefore reported only
  with a stronger effect: an anomaly with a peak |z| of at least
  `weather_min_effect_z` = 6 (others 3), a change point with a shift of at least
  `weather_min_shift_lr` = 3 long-run deviations (others 2). The rule is applied after
  Benjamini-Hochberg, so it only removes findings; the run counts them
  (`significance.*.weather_held`). The values were chosen on the exploratory households
  (seeds 0-9, 200 households): the rate fell from 1.95 to 1.23 per 100 scanned
  series-weeks (interval 0.87-1.60), the worst cell from 7.34 to 3.11, and no event of
  at least 6 deviations was lost (a peak of 5 lowers the rate to 1.62 only, 7 to 1.13
  with the same recall).
- **Level of the last 14 days (ADR 117):** the first preregistered measurement (seeds
  100-119, below) failed in one cell: the house with PV and a battery, whose scanned
  week is the end of March (3.17 > 3). The usual week was the median of 56 days, so a
  series with a seasonal trend (indoor temperatures, PV power) ended the trend above
  it, and the reference (each baseline week against the others) did not see that,
  because its weeks have neighbours on both sides. Since then the shape of the usual
  week still comes from the 56 days, but its level is moved by the median deviation of
  the series over the last 14 baseline days before the scored hours (`level_days`),
  the same for the reference weeks: at most 14 days and at least a week before the
  held-out week (the second-oldest has one week), the oldest one the 14 days after it. On the
  exploratory households (seeds 0-9) the rate fell from 1.23 to 0.76 (interval
  0.52-1.04), the worst cell from 3.11 to 2.51 (house_heat_pump, start of October),
  one cell above 2 instead of six. Of the events of at least 6 deviations one drift of
  32 was lost (3 points); dropouts kept their recall and spikes gained 2 points. The
  14 days were chosen on a first version that left the oldest reference week unleveled
  (14 days 0.67, 7 days 0.64, 28 days 0.64: the length hardly matters): 7 days lost 8
  points of the dropouts of at least 6 deviations, 28 days follow a trend more slowly,
  so the middle one; leveling that week too, as the rule says, costs a little of the gain (0.76) and was kept because the
  reference must treat every week as the scored one is treated.
- **What the level gives up:** a deviation that has lasted through the last 14
  baseline days, such as a heater or PV fault that began three weeks earlier, is part
  of the level, so the anomalies no longer report it. Such a lasting shift is the work
  of the change points, which look 30 days back and report it (tested); a shift older
  than 30 days is reported by neither, a known limit. The cross-household null
  (`hacore.public.crosshouse`, a development tool) measures with the same level. This is not the adjustment for the
  outside temperature, which remains a condition of Gate 1.0.
- **Anomalies after a change point (ADR 118):** the repeated measurement (seeds
  120-139) failed in the house with a heat pump at the start of October (4.41 > 3):
  the heating turns on, and half of its false anomalies come after a change point of
  the same series that already reports it. An anomaly that starts at or after a
  reported change point of the same series and deviates in the direction of its shift
  is merged into it (`anomalies_after_change_point = False`, after Benjamini-Hochberg
  like the weather rule; `significance.anomaly.merged_into_change_point`). In the
  evaluation a spike, dropout or drift therefore also counts as found by a change point
  of its series (a level shift as before), for every compared variant alike, when:
  the change point shifts in the event's direction (a dropout goes towards zero); it
  starts at most a day before the earlier of the event's start and the last split a
  change point can have, and at the latest at the event's end; and the same household
  without the inserted events has no change point there (so an unrelated change point
  finds nothing, in either direction). The last split is 7 days before the end of the
  data, as a split needs 7 days after it; for an event of the scanned week that is the
  start of the week, so a drift starting late in the week may be found by a change
  point several days before it. The window was chosen on the exploratory households
  (seeds 0-9), like the merge: there the change point of a drift came 35 hours before
  its start, the household without events had no change point in any of these
  windows, and no credit was refused. The rate fell from 0.76 to 0.69
  (interval 0.48-0.95), the worst cell from 2.51 to 1.61, no cell above 2, with no
  recall lost: the merge removed 25 anomalies of the households with events (14 of at
  least 6 deviations) and 13 of those without; it hid the anomaly of 4 drifts of at
  least 6 deviations, and their change points report all 4. Without the change-point
  credit (an event found only by an anomaly overlapping it), the merge would lose 4 of
  the 32 drifts of at least 6 deviations (12.5 points), although they are reported.
- **What the merge gives up:** a later deviation in the direction of a change point,
  however large, is reported only as that change point while it is less than 30 days
  old (a second rise after the heating turned on). The owner kept the merge without a
  bound on size (2026-12-01); telling such a deviation apart from the change point
  comes with the baseline adjusted for the outside temperature, a condition of Gate
  1.0. The gate report counts the anomalies the merge removed and the events it hid.
- **Cells and the week they report:** a cell is labelled by the start of its data; a
  run reports the last of its 91 days. The cell 2025-01-06 reports 2025-03-31 to
  04-06 (the end of the heating season), 04-07 the start of July, 07-07 the start of
  October (the start of the heating season), 10-06 the start of January (deep winter).
  The false anomalies of the method so far gather at the turns of the seasons, not in
  deep winter. The evaluation reports the week of every label
  (`scanned_week_by_start`) and, per cell, the share of its false anomalies in its 3
  households with the most (`top3_household_share_by_cell`): the series of a household
  share its weather and its people, so a cell made by a few households is not the
  method in general.

```sh
uv run python -m hacore.synthetic.anomaly_eval --seeds 5 --series 100 --jobs 4
```

### Preregistration of the gate measurement (ADR 079)

Fixed before the measurement, on the commit that adds this section; any change after it
needs a new preregistration with new seeds.

**Result of the first measurement (2026-12-01, seeds 100-119, commit `793efed`):
failed** in condition 3: house_pv_battery x 2025-01-06 (week 2025-03-31 to 04-06) at
3.17. Pooled 0.88 (interval 0.70-1.09), no recall lost by the weather rule. The remedy
is ADR 117 (the level of the last 14 days, above); the measurement is repeated as
preregistered below with the seeds 120-139. Conditions 1-4 and the consent for cells
above 2 are unchanged; condition 5 is new, fixed by ADR 117 before the run. If the
repeated run fails a condition again, the thresholds stay: the remedy is another ADR
and new seeds.

**Result of the second measurement (2026-12-01, seeds 120-139, commit `a7131a1`):
failed** in condition 3: house_heat_pump x 2025-07-07 (week 2025-09-29 to 10-05, the
start of the heating season) at 4.41. Pooled 0.70 (interval 0.50-0.92), the cell of
the first failure at 1.36, recall lost by the weather rule 0 and by the level 1.4
points. The remedy is ADR 118 (anomalies after a change point, above); the measurement
is repeated as preregistered below with the seeds 140-159. Conditions 1-5 and the
consent for cells above 2 are unchanged; condition 6 and the recall counted from the
change points are new, fixed by ADR 118 before the run. If this run fails as well, the
thresholds stay and the owner decides between the temperature adjustment before the
beta and a postponement (a new ADR).

**Result of the third measurement (2026-12-01, seeds 140-159, commit `2ab394c`):
passed with the owner's consent.** All six conditions hold:
- pooled 0.66 per 100 scanned series-weeks (interval 0.47-0.85);
- worst cell 2.35 (condition 3: at most 3);
- recall lost by the weather rule 0, by the level 1.0 points and by the merge 0.

One cell was above 2, so the gate needed the consent preregistered above for cells
above 2 but at most 3 (the job ended with exit code 3): house_heat_pump x 2025-07-07
(week 2025-09-29 to 10-05, the start of the heating season) at 2.35, 79 % of its false
anomalies in 3 of its 20 households. The owner gave the consent on 2026-12-01 (recorded
with ADR 118 in the project's decisions); the limits box of the admin says that more
anomalies are false when the heating season starts or ends. The cell of the first
failure (house_pv_battery, end of March) was at 0.81. Of the inserted events of at least
6 deviations, the merge removed the anomaly of none in this run (`hidden_by_merge_6sd`
empty; on the exploratory seeds 0-9 it was 4 drifts, all reported by a change point);
this measures the inserted events only, not every later deviation the merge can hide
(see what the merge gives up, above). False change points:
0.18 per 100 counted series (`null_change_points_per_100_series`, change points looked
for over the last 30 days of each series). Gate β point 2 is met.

- **Households:** the five archetypes x four seasons (starts 2025-01-06, -04-07,
  -07-07, -10-06) x seeds 140-159 (ADR 118; earlier runs 100-119 and 120-139): 400
  households of 100 series, 20 per cell, default `AnomalyParams` (the weather rule, the
  level and the merge into change points above included), each once without and once
  with inserted events. Seeds 0-9 were used to choose the weather rule, the level, the
  merge and the change-point window of the recall and are not reused.
- **Run:** once, by the manual job `anomalies-gate` of the validation workflow
  (`--seeds 20 --first-seed 140 --jobs 4 --check`, ADR 118; the earlier runs used
  `--first-seed 100` and `120`); its job summary is the gate report. Seeds 0-19
  (exploration: 0-9 chose the weather rule, the level, the merge and the recall window,
  0-19 diagnosed the failed cells) and 100-139 (the failed runs) are not reused. The run starts only
  after the owner accepted ADR 118 and its change is merged: the acceptance fixes
  condition 6 and the recall above before the measurement.
- **Conditions (all must hold):**
  1. false anomalies at most **1.5** per 100 scanned series-weeks, pooled;
  2. the upper bound of its 95 % household bootstrap interval at most **2**;
  3. no archetype x season cell above **3**;
  4. the weather rule costs at most **5 percentage points** of recall of the events of
     at least 6 deviations (the largest loss over the kinds, rule against no rule on the
     same households);
  5. the level of the last 14 days (ADR 117) costs at most **5 percentage points** of
     the same recall (level against the whole-baseline median on the same households).
  6. the merge into change points (ADR 118) costs at most **5 percentage points** of
     the same recall (merge against `anomalies_after_change_point = True` on the same
     households).

  Recall counts a spike, dropout or drift as found also by a change point of its
  series in the window above, unless the same household without events has one there
  (ADR 118). An event of at least 6 deviations whose anomaly the merge removed and no
  change point reports is a loss of condition 6, so condition 6 is the limit of the
  events the merge hides.
- **Cells above 2** (but at most 3): the gate report lists them
  (`cells_above_consent`) and the job ends with exit code 3 (red) instead of 0; they
  pass only with the owner's consent written in the gate report, and the limits box of the admin says that the anomalies are less reliable
  around the change of the heating season.
- **Reported, not conditions:** the rate without `weather` findings, over the whole
  grid, per season and archetype, the change points of the null households (also per 100
  counted series), the recall per kind and size (with and without the level, with and
  without the merge), the anomalies the merge removed (`merged_into_change_points`: with
  and without events, all and of at least 6 deviations), the events of at least 6
  deviations whose anomaly it removed and of those the ones a change point reports
  (`hidden_by_merge_6sd`, `hidden_by_merge_6sd_reported_by_change_point`), the
  change-point credits refused as unrelated, the week each cell reports and the share of
  each cell's false anomalies in its 3 households with the most. The gate report names
  every cell by its label and its reported week.
- **If a condition fails,** Gate β point 2 fails; the remedy is decided separately (a
  new ADR, e.g. the baseline adjusted for temperature planned before Gate 1.0) and
  measured with new seeds.

## Gate β point 3: memory of the whole nightly job (ADR 125)

Gate β point 3 (ADR 125 point 6, changing ADR 099): the analyses stay within the memory
budget of ADR 078 without running out of memory, measured with the **whole nightly job**
`catalog_daily` (profile, outside temperature, correlations, anomalies), not the
correlations alone: the **add-on** on a 4 GB host and **compose with its default
limits** on an 8 GB host, over the synthetic household `power_user` (1,000 series, 365
days of history), three consecutive runs per edition. The workflow
`.github/workflows/gate-beta-memory.yml` (`scripts/ci/gate-beta-memory.sh`) runs it on
the images of a commit, on demand.

- **Emulated host.** Every container of the edition runs under one cgroup without swap:
  compose 8,192 MiB less 512 MiB for the operating system (7,680 MiB), the add-on
  4,096 MiB less 1,024 MiB for Home Assistant OS, the Supervisor and Core (3,072 MiB).
  The containers see a `/proc/meminfo` of the host (MemTotal 7,800 and 3,800 MiB, as
  machines sold as 8 and 4 GB show), so the automatic budget of ADR 078 is the one a
  real host gets. Compose keeps its own limits inside (`mem_limit` = `memswap_limit`,
  Dagster 3 GB in the first two runs below, 3,584 MiB since). The fake Home Assistant
  (`testing/xomtra_testing/replay_ha.py`) runs outside the host.
- **Runs.** After the history is loaded (sync, backfill of 365 days, transformation),
  the Dagster daemon starts afresh; then `ingest_hourly`, and three times
  `catalog_daily` followed by `ingest_hourly`, back to back on the same data (no day
  passes between the runs, so the growth of the lake over nights is not part of it).
  Compose launches the jobs through the
  daemon's queue, as its schedules do; the add-on runs them with the worker's scheduler
  (`xomtra-ingest job`), next to the running worker.
- **Pass.** Every night succeeds at the first attempt: no failed or retried run, no
  analysis process stopped for memory, no kill by the kernel's OOM killer anywhere on
  the host (`memory.events`), no restarted container.
- **Reserves (ADR 125 point 7c).** Sampled every 2 s: the anonymous memory of the
  container that runs the analysis while idle and during `ingest_hourly`, and during the
  nightly job less its largest process (the analysis). The reserve the measurement
  implies is the peak + 25 %, next to the provisional ones (compose 1,024 MiB for the
  budget and the DuckDB limit, 512 MiB for the child process of the Dagster job; add-on
  512 MiB, which applies only where the add-on has a container limit). An MCP query is
  not part of it: in compose the MCP server is a container of its own, outside the
  Dagster limit. Sampling can miss a spike shorter than 2 s; the OOM counters cannot.

### Results (2026-12-07)

Three complete runs of the workflow, GitHub-hosted `ubuntu-26.04`, cgroup v2 with
systemd: 47904861226 and 47909416348 on the commit of xomtra#263 (product code of main
d7395a3, with the isolated Dagster job of xomtra#256, Dagster limit 3 GB), and
47915737969 on xomtra#276 (Dagster limit 3,584 MiB). The history was written straight
into bronze (7.87 million states of 1,001 entities over 365 days,
`scripts/ci/gate_beta_memory_load.py`); loading took 300-400 s. **Both editions pass in
every run**: all nine nights per edition succeeded at the first attempt, no OOM event or
kill on the host or in any container, no restart.

| Edition (host) | Window (days, mode) | Budget MiB | Analysis peak MiB | Job container MiB | Host MiB | Night s |
|---|---|---|---|---|---|---|
| add-on (4 GB) | 30 auto | 950 | 650-685 | 1,648-1,698 | 1,648-1,698 | 16-23 |
| compose (8 GB) | 270 auto | 1,950 | 1,384-1,441 | 1,691-2,068 | 3,409-3,852 | 61-77 |

Budget = 25 % of MemTotal in both editions (the edition default and the container limit
less the reserve are higher). On the add-on host the 1,000 series fit only the 30-day
window; compose analyses 270 days, the longest window its budget allows.

Memory outside the analysis (anonymous memory, the highest of the three runs) and the
reserve it implies (peak + 25 %, ADR 125 point 7c):

| | add-on | compose |
|---|---|---|
| idle | 341 MiB | 419 MiB |
| `ingest_hourly` | 492 MiB | 1,184 MiB |
| rest of the container during the nightly job | 621 MiB | 1,028 MiB |
| implied reserve of the budget and the DuckDB limit | 777 MiB (provisional 512) | 1,480 MiB (provisional 1,024) |
| implied reserve of the child process of the Dagster job | n/a | 1,285 MiB (provisional 512) |

The peaks outside the analysis vary from run to run (`ingest_hourly` in compose 1,000,
1,115 and 1,184 MiB), so the reserve takes the highest. Every provisional reserve is
below what was measured. The defaults are therefore the implied reserves rounded up to
64 MiB: `XOMTRA_ANALYSIS_MEMORY_RESERVE` full 1,536 MiB, lite 832 MiB,
`XOMTRA_JOB_MEMORY_RESERVE` 1,344 MiB. So that the budget's windows and the DuckDB
limit of 2 GB stay as they were (ADR 125 point 3), the default limit of the Dagster
daemon rises from 3 GB to 3,584 MiB (decision of the owner, 2026-12-07): 3,584 less
1,536 leaves 2,048 MiB for the budget and DuckDB, and the child of the nightly job may
grow to 2,240 MiB against the measured 1,441 MiB. The third run, with 3,584 MiB, had
the same windows and no OOM; the host peaked at 3.9 GB of the 7.5 GiB cgroup. Not
measured: an MCP query inside the add-on (the add-on has no container limit of its own,
so its reserve does not apply there today) and the growth of the lake over real nights.

### New measurement after ADR 164: criteria (written before the first run)

A large installation ran out of memory although the point above had passed: the measured
household had 7.9 million states in a year, far fewer than a large installation writes.
The point is therefore measured again, on the code with both parts of ADR 164, with the
same emulated hosts, images, three nights and OOM counters, and with these loads:

- **Load a (new), the size of a large installation:** 2,400 entities; 870 series with
  hourly statistics over 90 days (`power_user`), 1,130 more sensors with 24 million numeric
  states in the last 30 days, most of them from a few sensors, and 200 binary and 200 select
  entities with 36 million states in 90 days. About 1,270 series in the correlations.
  SeaweedFS in compose, the local disk in the add-on.
- **Load b (as before):** 1,000 series over 365 days, the longest window.
- **Growth:** one night of load a with twice the added states. Recorded, no verdict.

**Pass**, for each edition on its own: in all three nights of both loads (since the
amendment below: all eight nights of load a, all three of load b)

- everything under *Pass* above holds, so a repeated step fails the point;
- every step was done in that run: a fresh entity profile, the outside temperature, the
  correlations and the anomalies;
- the analysis peaked at no more than 90 % of the limit its process is stopped at
  (compose: the container's limit less `XOMTRA_JOB_MEMORY_RESERVE`; add-on: its budget).

The outside temperature comes from the public Open-Meteo archive. A night in which the
archive was not reachable counts as not measured, and the run of that load is repeated.
After a failure at most two fixes are allowed, each followed by a new measurement of every
load; then the owner decides. If the add-on fails load a, the point is not met, and only a
new decision of the owner can set a smaller supported size.

**First run (2026-12-25, `fe44066`):** every night met the criteria above, but in compose
with load a the peak climbed (1,334 / 1,620 / 1,895 MiB), and three nights cannot tell a
climb from chance.

**Amendment after the first run (2026-12-25):** load a runs eight nights instead of three,
and each of them must meet the criteria. This is stricter than the rule above: nothing that
fails under it can pass now, and the first three nights of every run are still judged by it.

**Result (2026-12-25, `69e882b`): the point is met for both editions.** Every night
succeeded without an OOM kill or a repeated step. An earlier run on `5c64123` had the same
outcome in every night; its report still expected three nights of load a and named only
that, so the run was repeated with the corrected report. A third run of the same measurement
(`6950ad1`) passed as well. All three are in the table.

| Edition | Load | Nights | Peak, `5c64123` (MiB) | Peak, `69e882b` (MiB) | Peak, `6950ad1` (MiB) | Allowed (MiB) | Window (days) |
|---|---|---|---|---|---|---|---|
| add-on | a | 8 | 806–831 | 828–833 | 776–836 | 855 | 30 |
| add-on | b | 3 | 669–695 | 660–697 | 685–698 | 855 | 30 |
| compose | a | 8 | 1,598–1,897 | 1,399–1,870 | 1,415–1,916 | 2,016 | 30 |
| compose | b | 3 | 1,431–1,467 | 1,423–1,453 | 1,415–1,455 | 2,016 | 270 |
| add-on | growth | 1 | 838 | 841 | 843 | no verdict | 30 |
| compose | growth | 1 | 2,003 | 1,980 | 2,022 | no verdict | 30 |

- The peak does not climb: in compose the eight nights on `69e882b` were 1,710, 1,858,
  1,676, 1,399, 1,701, 1,661, 1,867 and 1,870 MiB. It varies by up to 500 MiB on the same
  data, in the correlations and the anomalies; the cause was not examined.
- The margin of the add-on is small (19 MiB below the 90 %), but steady. With twice the
  states the add-on stayed at the same peak; compose reached the 90 % and once passed it by
  6 MiB, still under the 2,240 MiB at which the process is stopped.
- Outside the criteria, with load a: the rest of the container took up to 907 MiB in the
  add-on and 1,239 MiB in compose during a night, sampled every two seconds. With the margin
  of 25 % that is a reserve of 1,134 and 1,549 MiB, more than the defaults (832 and
  1,536 MiB; the job's own 1,344 MiB). The add-on has no container limit, so its reserve
  does not apply there; on the emulated 4 GB host the budget and that rest together are
  1,857 of 3,072 MiB. In compose the peaks do not coincide: the whole container stayed at
  2,638 of 3,584 MiB or less. The defaults are left as they are; changing them needs a
  decision of its own.

### DuckDB limit of the nightly analysis on IDEAL (2026-12-24, ADR 164)

The nightly analysis gives DuckDB 1 GiB instead of 2 GB and computes the entity profile
for one eighth of the entities at a time. The results must not depend on the limit.
Checked on the IDEAL hourly readings (all 8,076 channels as entities, the last 270 days
of every home shifted by whole weeks to one calendar, 1,332 of them as statistics) in a
local lake, with the steps catalog, correlations (270 and 30 days) and anomalies; code of
xomtra#427 at commit `74e9350`, `main` at `a92f701`.

| Compared | Catalog | Findings (193) |
|---|---|---|
| new code, 2 GB and 1 GiB | identical in every column, percentiles included | identical |
| new code, 1 GiB and 512 MiB | identical in every column | identical |
| `main` at 2 GB and new code at 1 GiB | exact columns identical; percentiles differ by up to 5.6 % of the value range, more than 1 % in up to 43 of 8,076 entities per column; `range_shift` differs in 12 | identical |
| `main` at 2 GB, three runs | exact columns identical; percentiles differ by up to 4.4 %, more than 1 % in up to 66 entities per column; `range_shift` differs in 9 to 14 | identical |

The percentiles come from `approx_quantile`, whose result depends on the order in which
DuckDB reads the rows. That is the difference between `main` and the new code, and `main`
has it between two of its own runs. `range_shift` is derived from these percentiles, so
it can change from night to night for entities at the threshold. This is an older
property of the profile that ADR 164 does not change.

Peak of the process: 1,400 MiB on `main` with 2 GB, 1,089 MiB with the new code and
1 GiB.

## Public datasets: cross-household null (layer 2, `hacore.public`)

Real data have no known truth, but series of *different* homes cannot be related.
`hacore.public.crosshouse` builds mixed households from the homes of a public dataset:
a few channels per home, every home shifted by whole weeks onto one calendar, with real
start dates at least 28 days apart (no shared weather or dates, same day of the week).
Every correlation finding between homes is false.

- **IDEAL** (Edinburgh DataShare, CC BY 4.0, 255 UK homes): the hourly readings
  (`auxiliarydata/hourly_readings`, about 160 MB of a 6.4 GB archive) are fetched with
  HTTP range requests (`python -m hacore.public.fetch ideal <dir>`). The hash of the
  archive's member list (names, sizes, CRC-32) is pinned in `datasets.json`, and every
  member's CRC-32 is checked. Room sensors carry their room, which becomes the area of
  the channel, so `same_area` applies inside a home and must never appear between homes.
- **REFIT** (University of Strathclyde, CC BY 4.0): the download is behind a browser
  challenge, so it is run by hand (`--dataset refit --archive <7z>`). Its archive hash
  in `datasets.json` is still `null`; it is pinned after the first manual download.
  REFIT has no anomaly annotations, so anomaly recall is measured with episodes planted
  into real series (semi-synthetic), not against labels.

Reported, summed over the runs: `fdr_all`, `fdr_gate` (without `same_area` /
`house_context`), `fdr_default_view` (unflagged findings only), `fdr_strict` (= fdr_all:
a pair between homes is unrelated by any reading), the number of null pairs tested,
`cross_per_1000_pairs`, `context_share` and `cross_context` (must be 0). With one
channel per home (`--channels 1`) every pair is null: `null_runs_with_findings` estimates
the familywise error rate. Anomalies: findings per 100 series-weeks of the scanned week
without planted events (ADR 079; until 0.13 the denominator was the whole grid, and the
rate over it is still reported as `anomalies_per_100_series_weeks_of_grid`), then the recall of planted episodes of 4, 6 and 8 robust deviations (3-12 hours),
split into heavy-tailed series (appliances that are idle most hours) and regular ones
(`recall_by_shape`), and the findings that appear elsewhere only after planting. The
diagnostics give the share of planted episodes among the candidates, their median p and
peak |z|, and the quantiles of the pooled reference.

```sh
uv run python -m hacore.public.fetch ideal /tmp/ideal
uv run python -m hacore.public.crosshouse --dataset ideal --data /tmp/ideal --runs 20 --channels 3
```

The output starts with a manifest (code version, commit, dataset hash, houses, parameters,
seeds, the command that reproduces it). The nightly workflow `validation.yml` runs it,
together with the benchmark (`python -m hacore.synthetic.benchmark`, 1000 series x 90 and
365 days on amd64 and arm64), and prints only aggregate metrics.

### False change points on real levels (ADR 165)

`hacore.public.change_null` builds homes of 455 series from the daily means of random
IDEAL channels, each over 150 days with its **weeks in a random order**: the levels and
their spread are real, a lasting change is not, so every change point is false. The
synthetic homes cannot show this, because the permutation test assumes the same AR(1)
model that generates them.

The criteria are merged before the change of the calculation they judge, in
[`evaluation/change-points-criteria.toml`](evaluation/change-points-criteria.toml): at
most **2 false change points per home** on average with 90 days of history (40 homes,
seeds 4000-4039). With 60 and 45 days the number is reported without a limit:
the nightly analysis looks for change points in 90 days, shorter histories are only those
of a new installation or a new entity.

**The limit was raised after a measurement.** It was first set to 1, from 0.81 on 16
homes. On the 40 homes the corrected calculation of ADR 165 gave 1.23, so it did not meet
that limit, and the maintainer raised it to 2 (2026-12-25), the limit the correction had
been designed with. The table shows that measurement, on seeds 3000-3039. It is not a
confirmation, so the decisive measurement used the new seeds 4000-4039: the corrected
calculation was not run on them before the criteria were merged. The rule set in advance:
above the limit on these seeds the pull request is not merged, and neither the limit nor the
seeds change without a new decision of the maintainer recorded here.

Days without a reading are left out and the known days joined, so a week of the
measurement can span a gap. A home uses 21 whole weeks (147 days) of the 150.

Seeds 3000-3039, before the criteria were merged:

| Days of history | False per home, at commit `943435a` | Corrected calculation |
|---|---|---|
| 90 | 6.35 (**not met**) | 1.23 |
| 60 | 11.5 | 1.20 |
| 45 | 22.6 | 2.10 |

**The decisive measurement,** seeds 4000-4039, run once with the corrected calculation
(2026-12-28):

| Days of history | False per home, before | Corrected calculation |
|---|---|---|
| 90 | 5.95 | **1.03** (41 in 40 homes, limit 2: met) |
| 60 | 10.2 | 1.18 |
| 45 | 22.5 | 2.05 |

The nightly workflow runs it with `--check`, which fails above the limit or when no series
was tested.

```sh
uv run python -m hacore.public.change_null --data /tmp/ideal \
  --criteria docs/evaluation/change-points-criteria.toml
```

### False and lost correlations (ADR 165)

The criteria of the corrected correlations are in
[`evaluation/correlations-criteria.toml`](evaluation/correlations-criteria.toml) and are
merged before the change they judge. `hacore.public.correlation_null` measures them:

- **Pairs between houses.** A home of 16 channels from each of several IDEAL houses. Two
  houses share neither the weather nor the dates, so an accepted pair of channels of two
  houses is false. Their share of all accepted pairs must be **at most 2 %** and not above
  the share before the change.
- **The first hundred.** 24 synthetic homes of 460 series, like a large installation, with
  known truth. **At least 90 %** of the true relations among the first 100 findings before
  the change must stay accepted. How many of the 100 stay the same is only reported: the
  corrected calculation accepts more pairs, so stronger ones take the places.
- **Time and memory** (`hacore.synthetic.benchmark`, `hacore.synthetic.memory`): 1,000
  series x 365 days in 5 minutes on 4 cores and with at most 1 GiB for the step, 2,000
  series x 30 days with at most 512 MiB. The author of the change runs both and puts the
  numbers into the pull request; `correlation_null` does not check them.

When a criterion of the houses, of time or of memory is not met, the pull request is not
merged; the first hundred then goes to the maintainer. The corrected calculation is not run
on these seeds before the criteria are merged. The calculation before the change:

| | Accepted | False | Share |
|---|---|---|---|
| Houses, 30 days, seeds 5000-5019 | 7,804 | 181 | 2.3 % |
| Houses, 90 days, seeds 5100-5111 | 6,819 | 99 | 1.5 % |
| First hundred, seeds 5200-5223 | 1,941 shown | 61 | 3.1 % |

```sh
criteria=docs/evaluation/correlations-criteria.toml
# on the version before the change
uv run python -m hacore.public.correlation_null houses --data /tmp/ideal \
  --criteria $criteria --write houses.json
uv run python -m hacore.public.correlation_null hundred --criteria $criteria --write hundred.json
# on the changed version
uv run python -m hacore.public.correlation_null houses --data /tmp/ideal \
  --criteria $criteria --against houses.json
uv run python -m hacore.public.correlation_null hundred --criteria $criteria --against hundred.json
```

A result keeps the criteria it was measured with and is refused with any others.

## History of the nightly runs (ADR 165)

`catalog.analysis_run` holds only the last run. `catalog.analysis_history` keeps one row for
every finished run of the last 90 days: the window and thresholds, how much was tested and
accepted (before the limit of stored findings), the smallest q-value and the fit of the null
distribution. It holds counts only, no entity names. A run without enough data leaves no row.

`catalog.analysis_guard` keeps the usual number of accepted findings (the median of the last 7
runs) and since when the runs accept at most a tenth of it. Deleting old rows does not lose it.
The *Overview* of the admin GUI warns when the last run accepted at most a tenth of it. The
warning ends when a run accepts more again, or when an administrator confirms that the new
number is right; the next run then takes it as the usual one.

**A zero without a reason.** When a run accepts nothing although the full reference (the
last 7 runs of the same version, window and thresholds) says it should, the earlier
findings of that type and window stay for at most 7 days after the last run that found
them, marked `stale = true` with `last_confirmed_at`. After that they are no longer shown
as current findings, even when no further run finishes. The weekly snapshots are history: a
finding kept in some week stays in the snapshot of that week with its marks. Findings of an entity that is no longer analysed are not
kept. With fewer findings than usual but not zero the new ones replace the earlier ones as
always. Kept findings never enter a calculation: the anomalies use the level shifts of the
same run only.

## Low-power indicator (ADR 067)

On the synthetic households, a stricter threshold did not lower the gate FDR of small
installations: their false findings are strong relations with a cause the analysis
cannot see, and a stricter q or |r| removed mostly true ones. A complete context
(areas and a presence entity) did lower it. A correlation run therefore keeps its
thresholds and reports `confidence: low` (`hacore.confidence`) with fewer than 30
analysed series, less than 80 % of the analysed entities in an area, or without an
analysed presence entity (person, device tracker, zone, presence sensor; ADR 099:
whether someone is at home drives most relations, and xomtra does not estimate the
occupancy); readers treat its findings as hypotheses, and the admin GUI lists the
entities without an area. The
evaluation reports the gate FDR of households with incomplete areas separately
(`fdr_pooled_incomplete_areas`).

## Usefulness (ADR 062 point 9, ADR 068, ADR 069)

Statistical correctness does not say whether a finding is worth reading. Findings are
ranked by R0 = √(strength · evidence) with the actionability rulebook
(`hacore/rules/actionability.toml`) until a learned ranking proves better. The test is
preregistered in [`evaluation/usefulness-prereg.md`](evaluation/usefulness-prereg.md),
version 2:

- **Sample:** a stratified sample of about 1,000 findings from IDEAL houses split
  60/20/20 into calibration, validation and test, with a human sample of 100 + 100 drawn
  inside validation and test (job `usefulness-sample`, manual).
- **Gate:** AI raters may stand in for people only if Krippendorff's α between the AI
  consensus and the human consensus has a 95 % lower bound ≥ 0.60.
- **Primary endpoint:** NDCG@10 per test household from the AI consensus, counted only
  when the gate holds; the model must beat R0 with a lower bound > 0.
- **Required human pool:** in 15 test houses the panel rates the union of the top 10 of
  the model, R0 and a random order; the model must be non-inferior (point estimate ≥ 0,
  lower bound > −0.05). Otherwise releases keep R0.
- The test set is rated by another model than the one whose ratings the ranking learns
  from, and AI raters never see strength, evidence, q, scores or an order.

No rating has been collected yet, so there is no usefulness result.

## Results

Synthetic households (layer 1), gate FDR (without `same_area` / `house_context`) and
the share of strong structures flagged (Gate 1c: >= 80 %), 4 households per cell,
90 days, method v2, commit `45d1dc2` (0.6.1), run on 2026-11-26. Cells of 10 series are
not in this run.

Complete areas and a presence entity in every household
(`uv run python -m hacore.synthetic.evaluate --sizes 100,1000 --seeds 4 --days 90
--area-coverage 1 --descriptive-names 1 --presence 1`):

| Archetype | Series | Gate findings | Gate FDR | Gate FDR p90 | `fdr_all` | Strong structures flagged (found) | `occupancy_common_share` | `house_context_share` |
|---|---|---|---|---|---|---|---|---|
| apartment | 100 | 212 | 0.028 | 0.063 | 0.29 | 0.50 (2) | 0.89 | 0.011 |
| apartment | 1000 | 18,255 | 0.001 | 0.002 | 0.07 | 0.94 (78) | 0.97 | 0.004 |
| house_heat_pump | 100 | 156 | 0.051 | 0.103 | 0.30 | 0.87 (15) | 0.83 | 0.000 |
| house_heat_pump | 1000 | 12,027 | 0.003 | 0.004 | 0.08 | 0.73 (49) | 0.96 | 0.000 |
| house_pv_battery | 100 | 161 | 0.068 | 0.112 | 0.27 | 0.70 (10) | 0.79 | 0.035 |
| house_pv_battery | 1000 | 8,720 | 0.005 | 0.006 | 0.10 | 0.88 (74) | 0.94 | 0.008 |
| minimalist | 100 | 77 | 0.117 | 0.211 | 0.63 | 0.67 (3) | 0.60 | 0.000 |
| minimalist | 1000 | 716 | 0.021 | 0.031 | 0.63 | 0.91 (56) | 0.64 | 0.000 |
| power_user | 100 | 192 | 0.021 | 0.052 | 0.24 | 0.96 (23) | 0.68 | 0.015 |
| power_user | 1000 | 7,985 | 0.015 | 0.017 | 0.10 | 0.79 (141) | 0.91 | 0.005 |

In every cell: recall of strong direct relations 1.0, `direct_overflagged` 0,
`fdr_strict` <= 0.002, duplicates flagged 100 %. Against the gate: the gate FDR is above
0.015 in every cell of 100 series and in minimalist and power_user (90th percentile) at
1,000 series; strong structures are below 80 % in five cells, three of them with 2-10
structures. Run time of these cells was measured on a different machine than the
benchmark below and only compares cells.

**Occupancy is the gap.** 60-97 % of the findings are caused only by the occupancy of
the home or a room (`occupancy_common_share`), yet only 0-3.5 % carry `house_context`,
although every household here has a presence entity: most are explained by
`same_area`, the rest stay in the FDR. Occupancy without an observed presence entity is
the main source of explainable findings that the context does not catch.

Areas drawn per household (the default: some rooms without an area, some entities not
named after their room; `uv run python -m hacore.synthetic.evaluate --sizes 100,1000
--seeds 4 --days 90`):

| Archetype | Series | Area coverage (mean) | Gate FDR | Gate FDR p90 | Gate FDR, households below 90 % coverage |
|---|---|---|---|---|---|
| apartment | 100 | 0.96 | 0.045 | 0.076 | 0.077 |
| apartment | 1000 | 0.91 | 0.007 | 0.010 | 0.010 |
| house_heat_pump | 100 | 0.88 | 0.108 | 0.128 | 0.121 |
| house_heat_pump | 1000 | 0.86 | 0.015 | 0.020 | 0.020 |
| house_pv_battery | 100 | 0.82 | 0.144 | 0.158 | 0.153 |
| house_pv_battery | 1000 | 0.83 | 0.025 | 0.030 | 0.028 |
| minimalist | 100 | 0.92 | 0.333 | 0.587 | 0.545 |
| minimalist | 1000 | 0.92 | 0.266 | 0.476 | 0.476 |
| power_user | 100 | 0.86 | 0.075 | 0.146 | 0.133 |
| power_user | 1000 | 0.89 | 0.026 | 0.035 | 0.034 |

With incomplete areas the gate FDR rises in every cell; minimalist reaches 0.27-0.33.
This is what the low-power indicator announces.

Public data (layer 2), nightly run
[45806040259](https://github.com/xomtra/xomtra/actions/runs/45806040259) on 2026-11-26,
commit `0670ead`, hacore 0.5.1, IDEAL member list `b2de5006…`, 20 runs × 90 days:

| Cross-household null | 3 channels per house | 1 channel per house |
|---|---|---|
| houses / series per run (mean) | 19.9 / 59.9 | 20.2 / 20.2 |
| null pairs tested | 34,191 | 3,893 |
| findings / between homes | 276 / 2 | 0 / 0 |
| `fdr_all` / `fdr_gate` / `fdr_default_view` | 0.0072 / 0.0076 / 0 | – |
| `cross_context` (must be 0) | 0 | 0 |
| runs with any finding (FWER) | – | 0 of 20 |
| anomalies per 100 series-weeks of the whole grid (before ADR 079) | 0.56 | 0.60 |
| recall of planted episodes, 4 / 6 / 8 SD | 0.12 / 0.44 / 0.77 | 0.11 / 0.50 / 0.71 |
| recall, heavy-tailed / regular series | 0.33 / 0.47 | 0.28 / 0.48 |

Before the tail floor (ADR 066) the recall of planted episodes on IDEAL was 0 at 4, 6
and 8 SD (3 channels per house).

Benchmark, synthetic household of 1,001 series, same run (single process):

| Runner | Days | Correlations | Anomalies and change points | Peak RSS |
|---|---|---|---|---|
| ubuntu-26.04 (amd64) | 90 | 11.9 s | 7.2 s | 594 MiB |
| ubuntu-26.04-arm (arm64) | 90 | 11.1 s | 5.9 s | 591 MiB |
| ubuntu-26.04 (amd64) | 365 | 41.0 s | 11.0 s | 1,688 MiB |
| ubuntu-26.04-arm (arm64) | 365 | 37.0 s | 7.9 s | 1,686 MiB |

The target for 1,000 series × 90 days is 12 s (ADR 065). Hosted runners vary: the run of
2026-11-25 ([45672813889](https://github.com/xomtra/xomtra/actions/runs/45672813889))
measured 10.9 s (amd64) and 11.4 s (arm64) for the same case.

**Gate 1c criterion 6 on these runs:** met on the cross-household null of IDEAL (gate
FDR 0.0076 <= 0.015; REFIT not run), for recall of strong direct relations (1.0),
`direct_overflagged` (0), 1,000 series × 90 days (11.1-11.9 s) and the 5-minute limit
for 365 days. Not met: the synthetic gate FDR at 100 series in every archetype and at
1,000 series in minimalist and power_user, strong structures in five cells, recall of
planted anomaly episodes at 6 SD (0.44-0.50 < 0.90) and memory for 365 days (1,686 MiB >
1 GB). The target rate for false anomalies is not stated as a number, so that condition
cannot be checked yet.

Usefulness frame on IDEAL (same run 45672813889, rulebook 1.0.1): 35,960 findings in
the frame (32,388 of them correlations), 1,000 drawn, 100 + 100 for people; 91.9 % of
the findings fall into a rule family and 2.7 % are trivial.

## Lessons from installations

Two defects passed layer 1 and were found only on real data:

- **Constant and quantised sensors (fixed in 0.4.1).** A series with almost no change
  had a robust scale near 0 and anomaly z values in the millions; a few such series owned
  the tail of the pooled reference, so nothing else could pass. Fix: the scale is at
  least the sensor's resolution and |z| is capped at 50 in the episode statistic.
- **Appliances that are idle most hours (ADR 066).** The robust scale was the idle
  noise, every normal switch-on hit the cap, and planted episodes could not stand out:
  recall on IDEAL was 0. Fix: the scale is at least the series' 99th percentile
  absolute deviation / 4.

Two more came from the diagnostics of one real installation:

- Metrics over all findings can differ from what the user sees. Findings flagged
  `house_context` appeared among all findings but none reached the stored top 100,
  until 0.4.1 ordered the flagged tiers correctly.
- Grid cleaning dropped most presence entities, so the context had fewer drivers than
  the installation has.

Aggregate diagnostics of real installations are evidence of defects and become
regression scenarios; they are never a source of generator parameters or thresholds.

**Planned** (not implemented):

- generator scenarios for constant or quantised sensors and for appliances idle most
  hours;
- `null_tail_share`: the share of the pooled anomaly reference's tail held by the top
  few series;
- metrics over the stored top N (100) besides all findings;
- the number of presence drivers that survive grid cleaning in the report;
- calibration of the generator's parameter ranges from public data;
- REFIT archive hash in `datasets.json`.
