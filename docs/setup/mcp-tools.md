# Catalog, findings and MCP data tools (phases 1a.3, 1b)

The MCP server answers questions about the history of Home Assistant from the lake.
Every call passes a policy layer by the role of the caller in xomtra (page **Users** of
the admin GUI, ADR 097 B) and is audited.

## Tools

| Tool | What it does |
| --- | --- |
| `whoami` | identity and roles from the token (always allowed) |
| `search_catalog` | find entities by words, area/floor, domain or profile kind |
| `describe_entity` | metadata, 30-day profile, latest state, statistics metadata, drift |
| `list_views` | SQL views available to the caller, with columns |
| `get_timeseries` | values over time: raw state changes, or 5-minute/hourly/daily buckets (HA statistics when available) |
| `query_sql` | one read-only DuckDB `SELECT` over the views |
| `get_findings` | findings of the daily analysis with entity names; trivial ones hidden unless `include_flagged` |
| `get_weekly_summary` | one week: anomalies, change points, correlations new or gone since the week before |
| `get_brief` | spoken briefing for voice assistants: at most five short sentences on what is new in the last day or week, entity names only, no ids or tables |
| `server_info`, `ha_overview` | server version; counts of floors, areas, devices and entities per domain from the registries in the Data Lake (Admin) |

Views: `entities`, `states`, `statistics`, `statistics_meta`, `catalog_entity`,
`catalog_finding`, `catalog_finding_weekly`, `catalog_drift` (Admin only by default). Times are UTC; daily buckets of
`get_timeseries` use the effective time zone (ADR 108, [docker.md](docker.md#optional-settings-env)),
named in the answer as `timezone`.

## Voice briefing

`get_brief` (ADR 126 point H) answers "anything new in the house?" in a voice
assistant: `period` is `day` (last 24 hours, default) or `week`. It returns up to five
short English sentences in `speech` (the assistant says them in the user's language):
a count of the new unusual readings, lasting changes and patterns, up to three of
them by entity name and area, and a note when the last analysis is older than
36 hours. It reads only the views of the caller's role: without `catalog_finding` it
mentions no finding, entities hidden by the role never appear, and the findings it
names are read under the role's row limit (the counts cover all visible findings).
Values are spoken only for measurements. Remove the tool
from a role in the policy file to turn it off for that role. When the stored state
changes are older than their threshold (below), it adds a sentence on that too; the
warnings always fit into the five sentences.

## How current the data are

xomtra tells the assistant when the data an answer rests on may be out of date (ADR 135).
It reads five times through the caller's own views, so a role learns nothing about
entities or views it may not see. The one exception is the time of the last analysis
run: it comes from the run record of the lake, holds no entity, and is read only for a
role that may read `catalog_finding`:

| Part | Time | Out of date after | Needs the view |
| --- | --- | --- | --- |
| `statistics` | newest hourly statistic | 3 h 30 min | `statistics` |
| `states` | newest state change | 2 h while the statistics lag too, otherwise 12 h (a quiet home) | `states` |
| `analysis` | oldest last run of correlations and of anomalies with change points | 36 h | `catalog_finding` |
| `catalog` | newest catalog profile | 36 h | `catalog_entity` |
| `weekly` | newest weekly snapshot | 8 days | `catalog_finding_weekly` |

A result carries a top-level field `data_freshness` with `status` (`stale` or
`unknown`), the parts with their status and age (in hours up to 48 hours, then in whole days) and a
fixed sentence in `note`. `server_info` always carries it (also `ok`); a data tool only
when a part it relies on lags: `query_sql` states, statistics and analysis;
`get_timeseries` the source its values came from (states or statistics), only when the
period asked for ends after the last stored data; `get_findings` analysis; `get_weekly_summary` weekly, only for the
latest week; `search_catalog` and `describe_entity` catalog and states. `ha_overview`,
`whoami` and `list_views` carry none. A part with nothing yet (a new installation) reads
`not_yet` and gives no warning; a read that fails or takes over 2 seconds reads
`unknown` and never fails the tool. The times are cached for 60 seconds per role. The
field is a fact; the rule that tells the assistant to mention it is in the profile
([answer-profiles.md](../answer-profiles.md#data-freshness)).

A part whose time column the role may not see is left out like one whose view it may
not read. One part that cannot be read reads `unknown` and keeps the others; times only
in the future (a wrong clock) read `unknown` too. `get_brief` says when the age of the
states could not be checked. `weekly` is the newest weekly snapshot of the findings the
role sees: a role with no finding in the last snapshot reads it as older. `analysis`
reads `unknown` while one of its required parts has no run yet (after the upgrade to
this version, until the anomalies first run at night). In the same
way, a role that sees only entities that rarely change, and no statistics, reads its
states as out of date after 12 quiet hours although the rest of the house is current.
Statistics that cannot be read show as `unknown`; `get_brief` then says that it could
not check how current the data are.

Limit: once data flow again, the field disappears, although the hours of the outage
may be missing. The stream catches up from Home Assistant's history only as far as its
recorder still keeps it (10 days by default); beyond that, load the gap with
`xomtra-ingest backfill`.

## Catalog

The Dagster job `catalog_daily` (04:15 in the effective time zone) profiles every entity over
the last `XOMTRA_CATALOG_WINDOW_DAYS` (30) days into `catalog.entity` and appends the
changes against the previous profile to `catalog.drift`: new and removed entities, a
changed unit, device class, state class, area, name or kind, an entity that stopped or
resumed reporting, and a shift of the recent median outside the usual range.

Run it once right after deploying (the first run records no drift). On a new
installation it first runs the ingest sync (`xomtra-ingest sync`: registries,
statistics, SQLMesh `bronze → silver`), because before the first hourly ingest there is
no silver to profile. Until the first profile the MCP tools `search_catalog`,
`get_findings` and `describe_entity` say that the catalog is not built yet.

```sh
sudo docker compose exec dagster-daemon xomtra-ingest catalog
```

## Correlations (phase 1b.1)

After the profile, `catalog_daily` looks for entities that move together and writes the
strongest pairs to `catalog.finding` (view `catalog_finding`, `finding_type =
'correlation'`). The method comes from the prototype script `ha_correlations.py`:

1. An hourly grid over each window of `XOMTRA_CORRELATION_WINDOWS_DAYS` (default
   `[365, 30]`), with the longest window chosen by the memory budget (ADR 078, see
   below): hourly means of measurements and hourly increases of counters from the
   HA statistics, and for binary and enum entities the share of the hour spent in a
   state (`on`, or up to three most frequent states). Gaps of up to 3 hours are filled
   forward. A series needs at least 7 days of data, 70 % coverage of its own span (an
   entity added later still takes part) and a value that changes in at least 5 % of
   hours (nearly constant series correlate with anything) and data in the last 3 days
   of the window (statistics of removed entities stay in HA). Clocks such as an uptime
   (the hourly mean grows by the same step) are left out: they only correlate through
   common restarts. Entities labelled `xomtra_no_analysis` or `xomtra_no_ingest` in Home
   Assistant (on the entity or its device) are left out; see `ingest.md`.
2. Residuals after the hour of the day and the day of the week (in the effective time zone)
   and, if `XOMTRA_CORRELATION_OUTSIDE_TEMP` names an entity with hourly statistics or
   a `weather.*` entity (its `temperature` attribute), the outside temperature. A
   temperature covering less than 70 % of the window is not used (the run notes it);
   hours without it are left out of the analysis. Without it, everything that depends
   on the weather correlates with everything else. Their centred 7-day moving average
   is then subtracted (a high-pass filter), so slow trends such as growing memory,
   uptime or a filling disk do not correlate with each other.
3. Correlation of every pair with a lag of 0–24 hours (the best lag wins), on hours
   both series have (Pearson over those hours, residuals clipped to ±4 standard
   deviations so a few spikes cannot carry a pair). Significance (ADR 062,
   `XOMTRA_CORRELATION_METHOD=v2`, the default): `z = r / sd` with the variance of `r`
   under independence from the autocorrelations of both series (Bartlett/xDF); the
   p-value (`p_value`) of the pair's largest `|z|` over both directions and all lags
   comes from an empirical null of circularly shifted pairs (whole days, so the daily
   cycle stays aligned) with a generalised Pareto tail; Benjamini–Hochberg FDR over
   pairs (`q_value`). `v1` is the method of 0.3.0 (Bonferroni over lags).
4. Series with a lag-0 `|r| >= 0.95` form a group of near-duplicates (one quantity
   measured twice: % and MB, a phase and the total, a daily and a monthly counter).
5. Pairs with `|score| >= 0.3` and `q_value <= 0.01`, at most 100 per window. A relation
   between two groups is one row (its strongest pair; the other members are in
   `entity_group` and `related_group`), and every pair of entities appears once (the
   strongest direction, lag and metric). Pairs of one entity are skipped; `flags` marks
   `same_device` and `duplicate_suspect` (a pair inside one group), which are usually
   trivial and are ranked after the unflagged ones.
6. Structure of the significant relations (v2), also ranked after the unflagged ones:
   - `common_factor`: the relation disappears once the largest common components of
     all series are removed (Marchenko–Pastur edge, at most five), or the pair and at
     least two common neighbours fit one hidden driver (tetrad test: the occupancy of a
     room, one appliance seen by several sensors). An observed hub (a series that
     itself drives the others) is not a hidden driver: its relations stay direct.
     Three series sharing a driver cannot be told from direct relations by any test on
     the data alone.
   - `indirect`: a third significant series C explains the pair (partial correlation
     not significant, lags consistent along A → C → B); C is in `explained_by`.
   - `unstable`: in a window of at least 180 days the relation does not keep its sign
     and `|r| >= 0.2` in both halves.
   - `same_area` (ADR 064): both entities are in one Home Assistant area (the entity's
     area, else its device's). Motion, light and CO₂ of one room correlate through its
     occupancy; such a relation is explained, not a discovery. An entity without an
     area is matched by its id and name against the area ids, names and aliases
     (whole words, diacritics ignored, one area only). An entity with no area found
     gets no flag: its relations stay among the unflagged ones.
   - `house_context` (ADR 064): the relation is explained by a presence entity of the
     residents (`person.*`, `device_tracker.*`, `zone.*`, a `binary_sensor` with device
     class `presence`) in `explained_by`. A relation with a presence entity itself is
     direct and never `common_factor`.
   The analyses themselves know nothing about Home Assistant: `same_area` and
   `house_context` come from a context of groups (areas) and observed drivers
   (presence) that `hacore.areas` builds from the HA registries (`hacore.context`).
   The run logs the histogram of p- and q-values (no entity names) for the
   calibration of `q`.
   Every run records its **confidence** (ADR 067), returned by `get_findings` per
   window: `low` with fewer than 30 analysed series, less than 80 % of the analysed
   entities in an area, or without an analysed presence entity (person, device
   tracker, zone, presence sensor). The thresholds stay the same (false correlations of a small or
   poorly described home are strong ones with a cause the analysis cannot see, a
   stricter threshold does not remove them); a low-power run's correlations are
   hypotheses, and assigning areas in Home Assistant raises the confidence.
   - `dismissed` (ADR 060): an admin dismissed the pair (correlation) or the entity
     (anomaly, change point) on the admin *Overview* (findings); every type of finding can
     carry it, from the next run on, until undone.

Stored are at most `XOMTRA_CORRELATION_TOP` (100) findings per window: unflagged ones
first, then explained or unstable ones (`indirect`, `common_factor`, `same_area`,
`house_context`, `unstable`, ...), trivial ones (`duplicate_suspect`, `same_device`)
last, each part by `|r|`.

`entity_id` leads `related_entity_id` by `lag_hours`. `first_detected_at` stays from the
first run that found the pair; every run replaces the findings of its window. When a run
finds none of a type without a reason, the earlier ones stay for at most 7 days with
`stale: true` and `last_confirmed_at`, the last run that found them (ADR 165). A
correlation is a hint to look at, not a cause.

```sh
sudo docker compose exec dagster-daemon xomtra-ingest correlations
```

### Outside temperature history from Open-Meteo

A `weather.*` entity only has the history xomtra collected. With
`XOMTRA_OPEN_METEO_ENABLED=true`, `catalog_daily` first stores the hourly
`temperature_2m` of the [Open-Meteo historical archive](https://open-meteo.com/en/docs/historical-weather-api)
for the HA home location (from the HA configuration, rounded to two decimals, about
1 km) into `bronze.ext_outside_temperature`, for the longest correlation window, and
the correlations fill the hours the outside temperature entity lacks from it. The
archive lags a few days; the entity covers the recent hours. The ingest needs outbound
HTTPS to `archive-api.open-meteo.com`; a failed download is logged and the correlations
run without it. Open-Meteo is free for non-commercial use; check its terms otherwise.

```sh
sudo docker compose exec dagster-daemon xomtra-ingest outside-temperature
```

Example question for Claude: *"Use get_findings for the 365-day correlations and
explain the top five."*

### Window by the memory budget (ADR 078)

Memory of a correlation run grows with the window and with the number of series (above
about 1000 series the part that grows with the square of the series wins); the
retention does not matter. Before the run, `catalog_daily` counts the candidate series
cheaply and picks the long window:

- `XOMTRA_ANALYSIS_MEMORY_BUDGET` (default `auto`): `auto` is the smallest of 1 GiB
  (lite, add-on) or 2 GiB (full, compose), 25 % of the host's RAM and, in a container
  with a memory limit, that limit less a reserve (`XOMTRA_ANALYSIS_MEMORY_RESERVE`,
  1,536 MiB full, 832 MiB lite, measured in `docs/analysis-evaluation.md`); a size such
  as `3GiB` or `1536MiB` always wins. The DuckDB
  memory limit of the jobs is lowered the same way, with a warning in the log.
- `XOMTRA_ANALYSIS_WINDOW` (default `auto`; the admin page of the analysis parameters
  sets it too, and wins): `auto` takes the longest of 30, 60, 90, 120, 180, 270 and
  365 days whose measured peak (the table `CORRELATION_PEAK_MIB` in
  `hacore.analysis_window`, upper envelope over shorter windows, series rounded up to
  the next measured row) fits into 90 % of the budget. A number of days is used as it
  is, even above the budget.
- When not even 30 days fit, only the longest series are analysed (the largest measured
  number that fits, never more than 2000).
- The longest window of `XOMTRA_CORRELATION_WINDOWS_DAYS` is replaced by the chosen one
  (`auto` never goes beyond it); shorter windows stay, capped at the chosen one. Once
  the new windows are written, findings of windows no longer computed are removed.

The compose file passes both variables from `.env` (default `auto`). The add-on has
the option **Memory for the analysis** (`analysis_memory_budget`, empty = `auto`); its
window is set in the admin GUI. A size the analysis would refuse (below 128 MiB) makes
the add-on fall back to `auto` with a line in its log instead of stopping the worker.

The choice (`window_days`, `mode`, `series`, `max_series`, `series_dropped`,
`estimate_mib`, `budget_mib`, `over_safe_limit`, `reason`) is logged and stored with
each window's result (key `window`; in `worker.job_run`). A budget or window over the
safe limit (25 % of the RAM, or an estimate above 90 % of the budget) is allowed and
logged as a warning. The RAM is `MemTotal` of `/proc/meminfo`; a memory limit of the
container lowers the safe limit to that limit less the reserve (ADR 125).

| Series | 1 GiB budget | 2 GiB budget |
|---|---|---|
| up to 300 | 365 days | 365 days |
| 500 | 180 days | 365 days |
| 700 | 120 days | 365 days |
| 1000 | 60 days | 365 days |
| 1500 | 30 days, 1000 series | 270 days |
| 2000 | 30 days, 1000 series | 30 days, 1500 series |

The table is the start; the real nights correct it (ADR 078 points 4 and 6, in compose
since ADR 125). Every run stores its peak memory (`peak_rss_mib`),
and in `auto` the next night's window follows the past nights with the same budget:

- a peak above 90 % of the budget: one step shorter (say 180 → 120 days) the next night;
- 7 nights in a row on the same window under 60 % of the budget: one step longer, never
  beyond the table; otherwise the window stays, so it rises at most once in 7 days;
- a new budget or a switch from a fixed window starts from the table again.

In `auto` the worker stops the analysis process once its resident memory passes the
budget (it watches `VmRSS`; no `RLIMIT_AS`, which DuckDB's reserved address space would
trip). A fixed window runs without this limit, as it is, except when the stored
settings cannot be read: then the budget of the environment applies in both modes. A run that runs out of memory
(over the budget, `MemoryError`, killed like by the kernel's OOM killer, or DuckDB at its
own limit) records the step it was in (`phase`: `catalog`, `outside_temperature`,
`correlations`, `anomalies`), and that step is repeated once at once (ADR 164), with the
same window and another DuckDB limit: three quarters of it when the process was over its
limit (at least 512 MiB), half more when DuckDB itself ran out, but never above your own
setting. When no other limit can help, as in the add-on with its 512 MB, there is no
retry. The steps before it are not repeated; the retry is the run with the trigger
`retry-out-of-memory`. When the correlations end a night out of memory, the next night
starts one window step shorter, also with a fixed window; 30 days cannot get shorter.

When the entity profile (`catalog`) fails this way for good, the correlations and
anomalies use the stored one if it is at most 48 hours old (trigger `stored-catalog`), and
the night counts as failed. A step does not start with less than 2 GiB free on the disk of
the temporary files (`XOMTRA_DUCKDB_TEMP_DIR`, set in both editions), and may use at most
half of what is free. Every run also stores the peak of
each step (`phase_peak_rss_mib`, sampled every second).

In compose the Dagster job `catalog_daily` runs the same steps in a child process with
the same run history (`worker.job_run`, ADR 125): the child is stopped once it passes
the limit of the `dagster-daemon` container less `XOMTRA_JOB_MEMORY_RESERVE` (1,344 MiB),
not the budget, so running out of memory ends that run and not the daemon. Without a
container limit it is only measured. The Dagster run fails when the analysis fails;
the run history holds the reason, the step and the peaks.

When the retry fails too, the night stays failed and the findings of the last good
night stay. The next night starts two measured windows (30, 60, 90, 120, 180, 270, 365
days) shorter for every failed night in a row before it, counted from the window it
would choose: with 180 days, 90 days after one failed night and 30 days after two. In
`auto` a successful night below a window that ran out of memory never raises back to
that window within the history of 30 runs. When even
30 days run out of memory, the analysis fails every night; then, in this order:

1. look at the failed runs (`worker.job_run`, `error` and `peak_rss_mib`) and at the
   memory of the host or the add-on;
2. leave out entities that need no analysis (label `xomtra_no_analysis` in Home
   Assistant), which lowers the number of series;
3. the host or the add-on has less free memory than the budget: give it more memory,
   or set `XOMTRA_ANALYSIS_MEMORY_BUDGET` lower (say `512MiB`), so that 30 days keep
   fewer series (a larger budget would keep more and run out sooner);
4. report it to support@xomtra.com with the number of series and the run records
   (aggregate counts only, no entity names).

Every correlation run records how its window was chosen in `catalog.analysis_run`
(`window_mode`, `window_reason`, `series_dropped`; empty for runs before 0.13; a
shorter configured window has the reason `configured window`). `get_findings` returns
it as `windows`, one item per correlation window, longest first. When the longest window
is shorter than a year, or the budget left series out, the item has a `note` for the
assistant: it should name the window it reports and not say "over the last year". It
is an extension of the result, not a new tool.

## Anomalies and change points (phase 1b.2)

After the correlations, `catalog_daily` looks at every series of the same hourly grid
(same exclusions) one by one and writes to `catalog.finding`:

- `finding_type = 'anomaly'` (`window_days` = `XOMTRA_ANOMALY_RECENT_DAYS`, 7): hours
  of the last 7 days that are unusual for their hour of the week. The usual value is
  the median of the same local hour of the week over the 56 days before
  (`XOMTRA_ANOMALY_BASELINE_DAYS`; an hour of the week with fewer than 3 values uses
  the hour of the day). The deviation is scaled by the robust standard deviation
  (1.4826 × MAD) of that hour, shrunk towards the series' overall one. The level of
  the usual week then follows the last 14 days of the baseline (the median deviation
  of the series over them, ADR 117), so the end of a seasonal trend is not compared
  with its middle; the shape of the week stays that of the 56 days. The price: a
  deviation that has covered most of those 14 days (a stuck sensor, a heater or PV
  fault of two weeks and more) is part of the usual level and no longer an anomaly; a
  `change_point` reports it while it is less than 30 days old. Hours with
  `|z| >= 4` (`XOMTRA_ANOMALY_Z`) of the same sign form an episode (one normal hour in
  between is bridged); one finding per episode, at most 3 per series: `score` = peak z,
  `n_eff` = anomalous hours, `observed`/`expected` = mean value and usual value of
  those hours, `period_start`/`period_end` = the episode. A series needs 14 days of
  baseline, so binary and enum entities (from the state history) take part only once
  xomtra has collected that much.
- `finding_type = 'change_point'` (`window_days` = `XOMTRA_CHANGEPOINT_WINDOW_DAYS`,
  90): a lasting shift of the daily mean (local days). For every split in the last 30
  days (`XOMTRA_CHANGEPOINT_RECENT_DAYS`) with at least 14 days before and 7 after, the
  difference of the medians is scaled by the robust deviation of the days; the
  strongest split is reported when it reaches 3 (`XOMTRA_CHANGEPOINT_MIN_SHIFT`) and
  80 % of the days after lie beyond the median before. `period_start` = first day of
  the new level, `observed`/`expected` = median after/before, `n_eff` = days after.

Significance (ADR 062, `XOMTRA_ANOMALY_METHOD=v2`, the default). The rules above
propose candidates (episodes with a peak `|z| >= 3`; the strongest shift of each
series); whether they are reported depends on calibrated p-values and the
Benjamini–Hochberg FDR over all candidates of a type (`XOMTRA_ANOMALY_MAX_Q`, 0.05),
not on a fixed threshold per series:

- anomalies: the strength of an episode is its peak `|z|` (at most 50, `XOMTRA_ANOMALY_Z_CAP`) times the square
  root of its hours. The scale is never below the sensor's resolution (median step
  between its distinct values) nor below a quarter of the series' 99th percentile
  deviation in the baseline (ADR 066: an appliance that idles most hours is not scaled
  by its idle noise, so its ordinary use is not an anomaly); with the cap, a nearly constant sensor whose rare jumps
  reach a z of millions cannot own the tail of the pooled reference. Every baseline week is scored against the other baseline weeks; the strongest
  episode of each series and day (0 if none) forms the reference, pooled over series.
  `p_value` is the share of the reference at least as strong (generalised Pareto tail
  beyond it). Days after a detected change point of the series are left out of its
  reference. Discrete series (at most 10 distinct values) are scaled by Qn instead of
  MAD, which is 0 whenever most values are equal;
- change points: the largest difference of the mean daily level before and after a
  split, in long-run deviations of the series. Its null comes from 200 surrogates of
  the series without a change (AR(1) innovations of the days, permuted and filtered
  back), each judged like the series itself, with its own best split and deviation (ADR
  165), pooled over series with a generalised Pareto tail. A series needs 42 known days. A change is reported with
  `q <= 0.05`, a shift of at least 2 long-run deviations (`score`) and 80 % of the
  days after beyond the median before.

In a small installation the reference is small and the smallest possible p-value is
larger, so only strong anomalies pass. The run logs the histogram of p and q (no
entity names). `v1` keeps the fixed thresholds of 0.2.0 (`XOMTRA_ANOMALY_Z`,
`XOMTRA_CHANGEPOINT_MIN_SHIFT`).

Flags (the finding is kept but ranked last and hidden by `get_findings` by default):
`short` (an anomaly of one hour), `weather` (the outside temperature, when configured,
was itself unusual: mean `|z| >= 3` over the episode, or a shift of 3 at the same day),
`level_shift` (an anomaly after a change point of the same series: the level changed,
the hours are not unusual for the new one).

An anomaly that starts at or after a reported change point of the same series and
deviates in the direction of its shift is not reported at all (ADR 118): it is the same
event, which the user sees once, as the change point (e.g. the heating turned on in
autumn). Change points are reported only in the last 30 days, so the merge reaches
no further back; within them, a later deviation in the same direction (a second rise)
is part of the change point too. The run counts them
(`significance.anomaly.merged_into_change_point`). An
anomaly in the other direction stays, flagged `level_shift`.

```sh
sudo docker compose exec dagster-daemon xomtra-ingest anomalies
```

## Usefulness and ranking

A real and direct finding can still be trivial or of no use. Every finding gets
(ADR 062 point 9, ADR 068):

| Column | Meaning |
|---|---|
| `strength` | 0–1, the effect above its minimum: correlation (\|r\| − 0.3) / 0.7, anomaly (\|z\| − 3) / 7, change point (shift − 2) / 6 |
| `evidence` | 0–1 from `q_value` only: log(q* / q) / log(q* / q_min), q* = the target FDR of the type, q_min a constant of the method |
| `nontriviality` | 1 − the share of metadata a pair shares (area, device class, integration, device); 1 for one entity |
| `trivial_rule` | correlations only: T1 one device, T2 one quantity twice (lag 0, \|r\| ≥ 0.95), T3 a helper (template, derivative, utility meter …) and an entity of its family, T4 one device class twice in one area, T5 known physics of the rulebook (PV ↔ sun, battery ↔ grid, heat pump ↔ outside temperature), T6 one integration with the same outages |
| `action_category` | fault, savings, automation, behaviour, none, or unclassified, from the rulebook |
| `usefulness` | R0 = √(strength · evidence) |
| `rules_version`, `ranking_version` | version of the rulebook and of the ranking (`r0-<rules_version>`) |
| `analyzer`, `pack`, `pack_version`, `source_instance` | provenance (ADR 089): the analyzer that produced the finding (`correlations`, `anomalies`), the parameter pack (`home`) and its version, and the instance of the data source (`ha`); empty in findings written by earlier versions |

A trivial relation gets the flag `trivial`: it is kept, ranked last and hidden by
`get_findings` by default. Relations flagged `indirect` or `common_factor` are hidden
too, unless the admin setting *Indirect and common-factor relations*
(`XOMTRA_CORRELATION_STRUCTURE_DISPLAY`) says `lower` (shown after the unflagged
findings) or `show` (ranked among them). They keep their flags in every mode, so
evaluations still see them. Within each type and window the findings are ranked
unflagged first, then by `usefulness`; ties go to the higher priority of the rule, then
fault > savings > automation > behaviour. R0 stays the ranking until a model trained
on rated findings passes its gate (methodology 8.7); then `ranking_version` changes.

The rulebook is public: `packages/hacore/src/hacore/rules/actionability.toml`. It sorts
an entity into the first family that fits it (domain, device class, unit, platform,
words of its id and name in English, Czech, German or Dutch) and gives each family and
finding type a category and a priority 1–3. Entities that fit no family are `other`
and their findings `unclassified`; the share of classified findings is the rulebook's
coverage. Every family has examples checked in CI; a change of the file changes its
version.

## Weekly summary

The Dagster job `findings_weekly` (Monday 07:00 in the effective time zone) copies the
current findings to `catalog.finding_weekly` under the Monday of the week just ended
(`week_start`), keeping 104 weeks (`XOMTRA_FINDINGS_WEEKLY_KEEP_WEEKS`). The MCP tool
`get_weekly_summary` compares a snapshot with the one before: anomalies and change
points of that week, correlations that are new or gone, and counts per type. It is
rendered when read, under the caller's policy, so a role never sees entities it may
not see. A snapshot keeps the time zone its findings were computed in
([docker.md](docker.md#optional-settings-env), ADR 108). Create the first snapshot by
hand after deploying:

```sh
sudo docker compose exec dagster-daemon xomtra-ingest findings-weekly
```

Example questions: *"What did xomtra find last week?"*, *"Are there anomalies on the
heat pump in the last days?"* (`get_findings` with `entity_id`).

## Roles and policy

The built-in policy (`services/mcp-server/src/xomtra_mcp/policy.yaml`):

| Role | Tools | Views | Hidden entities | Hidden columns | Rows per call |
| --- | --- | --- | --- | --- | --- |
| `xomtra.Admin` | all | all | none | none | 10 000 |
| `xomtra.Reader` | catalog, data and findings tools | all but `catalog_drift` | `person.*`, `device_tracker.*`, `zone.*`, `camera.*`, `image.*`, `lock.*`, `alarm_control_panel.*`, `*_location` | `states.attributes` | 1 000 |
| no role | `whoami` only | – | – | – | – |

Hidden entities and columns are filtered inside the database (the views a caller can
query already exclude them; a finding is hidden when either of its entities is, and
hidden entities are removed from its group lists); asking
for a hidden entity directly is refused and audited as `denied`. State attributes are
hidden from Reader because they carry free text (media titles, addresses, coordinates,
e-mails) also outside the hidden domains.

**What the Reader does not see is set in the admin GUI** on the page *MCP roles ›
xomtra.Reader* (`/admin/roles/xomtra.Reader`, ADR 097): hidden domains, the location patterns, exceptions for single
entities (an exception wins over its domain), the state attributes, the views and the
rows per call. The table above is the default; a change applies within 30 seconds and is
kept with who made it, when and why. *Back to defaults* returns to the policy file.

The tools of each role and the role `xomtra.Admin` come from the policy file only. To
change them, mount your own file into the `mcp` and `admin` containers and set
`XOMTRA_POLICY_FILE` (the admin GUI reads its Reader part as the defaults of its page).

Assign the roles in Entra: **Enterprise applications → xomtra MCP → Users and groups**
(see [Entra app registration](entra-app-registration.md), step 6). A new role takes
effect after the user reconnects the connector in claude.ai.

## SQL

`query_sql` accepts one `SELECT` (CTEs and set operations included) over the view names
without a schema. Table functions, file paths, `ATTACH`, `SET`, `PRAGMA` and functions
that read files or run SQL from strings are refused. Behind that check the query runs
on a DuckDB connection with the lake attached read-only, external file and network
access disabled and the configuration locked, limited by `XOMTRA_QUERY_TIMEOUT_SECONDS`
(30 s), `XOMTRA_MCP_DUCKDB_MEMORY_LIMIT` and the role's row limit.

## Audit

Each tool call is one row in `audit.tool_call` (database `audit`): time, Entra object
id, username, roles, OAuth client, tool, arguments (SQL included), decision, outcome,
error, rows and duration. The MCP server's role `xomtra_audit` may only `INSERT`. The
same record is logged as a JSON line by the `xomtra.audit` logger. If the database
cannot store the record, the call fails instead of returning data.

Records are kept for `AUDIT_RETENTION_DAYS` (default 90, `0` keeps everything). Once a day
the MCP server calls `audit.purge_expired()`, a function owned by `postgres` that deletes
only records older than that; the retention is set when `migrate` runs, so change
it in `.env` and run `sudo docker compose up -d`.

```sh
sudo docker compose exec postgres psql -U postgres -d audit -c \
  "SELECT ts, username, tool, decision, outcome, row_count FROM audit.tool_call ORDER BY ts DESC LIMIT 20"
```

## Upgrade from 1a.2

1. Add `AUDIT_PG_PASSWORD` (e.g. `openssl rand -hex 32`) to `.env`; optionally
   `XOMTRA_TIMEZONE`, `XOMTRA_QUERY_TIMEOUT_SECONDS`, `XOMTRA_MCP_*` limits.
2. Copy the new `deploy/compose`, pin the new image digests, then
   `sudo docker compose pull && sudo docker compose up -d` (`postgres-init` creates the
   audit database and role).
3. Run the first catalog profile (above) and test the tools from claude.ai.
