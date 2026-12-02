# ADR 042: Correlations between entities

- **Status:** Implemented, 2026-11-23
- **Refined by:** ADR 062 (analysis methodology v2), ADR 064 (relations within one
  area), ADR 078 (analysis window sized by memory). The method as it runs today is
  described in [docs/setup/mcp-tools.md](../setup/mcp-tools.md) and
  [docs/analysis-evaluation.md](../analysis-evaluation.md).

## Decision

- **Grid.** Hourly UTC grid over an analysis window: the hourly mean of a measurement,
  the hourly increase of a counter (a negative jump is a reset and becomes a gap), and
  for binary and enum entities the share of the hour spent in a state. Gaps of up to
  3 hours are filled forward; series with too little coverage or no change are left out.
- **Residuals.** Each series is regressed on the hour of day and day of week (in local
  time, because of daylight saving) and optionally on the outdoor temperature; a
  centred 7-day moving average is removed, so slow trends do not correlate with each other.
- **Correlation.** Pearson correlation of the residuals of every pair over their common
  hours, with a lag of 0–24 hours and the best lag kept; effective n from the
  autocorrelation, Bonferroni over the lags and Benjamini–Hochberg (false discovery rate)
  over the pairs. Near-duplicate series form one group.
- **Findings.** Pairs above a strength and below a q-value threshold become findings,
  with flags for the same device and suspected duplicates instead of hiding them. A
  finding keeps a stable id and the time it was first detected, which the weekly
  summary uses for "new".
- **Roles.** The filter of hidden entities applies to both entities of a pair: a Reader
  does not see a finding whose other side is hidden.
- **Runs** daily after the entity profile, in the shared `hacore` package, so both
  editions use the same code.

## Alternatives

- pandas: `hacore` needs only numpy and DuckDB, so the light edition does not carry pandas.
- Correlation in SQL with a lagged self-join: far slower and heavier on memory than
  matrix multiplication.
- Statistics only, without state shares: binary sensors are the most common entities.
- A weekly run: the computation is cheap, and a daily run gives faster feedback.

## Reason

Deterministic results, the role filter applies to findings too, and the method is light
enough for home hardware.
