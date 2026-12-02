# ADR 099: Gate β and Gate 1.0, work in progress and cadence

- **Status:** Accepted, 2026-11-28
- **Replaces:** the single gate before the first public release. **Refined by:** ADR 079
  (conditions on the analyses), ADR 101 (upgrade test), ADR 103 (how the work is done).

## Context

One gate held conditions that no longer applied and one that could not be met without a
beta: a human panel rating the usefulness of findings needs beta testers, while the beta
was to come only after the gate. Work had also drifted away from the analyses, the top
priority.

## Decision

1. **Two gates.** Gate β opens a public beta, Gate 1.0 the release 1.0.
2. **Gate β:**
   1. a clean install of the add-on (amd64, aarch64) and of Docker Compose without manual
      steps, from download to the first answer in Claude Desktop in at most 15 minutes in
      local mode;
   2. false discovery rate of correlations at most 1.5 × q on synthetic data and on a
      cross-household null of public data; false anomalies on the null within the limits
      of ADR 079;
   3. analyses within the memory budget of ADR 078, no out-of-memory on a 4 GB host;
   4. findings ranked by R₀; a rulebook of actionability with a test for every rule and
      coverage of at least 70 % on public data;
   5. a green upgrade test N-1 → N (ADR 101);
   6. no open security finding of high severity, after independent negative tests of the
      security core;
   7. honest limits: the low-power indicator, a statement in the MCP tools that some
      anomalies are not reported and that small or incomplete installations get low
      confidence, *Known limitations* in the README and on the website.
3. **Gate 1.0:** structural false discovery rate and completeness of anomalies by ADR 079
   with thresholds frozen by pre-registration; usefulness by the pre-registered protocol
   (at least 200 human ratings from at least 3 raters, an agreement gate, NDCG@10 against
   R₀; if the model fails, 1.0 ships with R₀ and the result is published); a beta without
   blocking bugs for at least 2 weeks after the last minor release; backup and restore
   documented for both editions, a diagnostic bundle and a support channel.
4. **Work in progress until Gate β:** at least 3 of 5 pull requests go to analyses,
   evaluation or usefulness; security and admin get only fixes and gate items.
5. **Cadence in the beta:** at most one minor release a week plus patches, each with the
   upgrade test and an upgrade note.

## Alternatives

| Option | Why not |
|---|---|
| Keep the single gate | Some conditions were void and one impossible without a beta; the beta would slip without end. |
| A beta without a gate | Without the upgrade test and honest limits the first users' trust is at risk. |
| Usefulness as a beta condition | A circular dependency on raters from the beta. |

## Reason

Adoption needs users before the method is perfect, but with its limits stated honestly.
