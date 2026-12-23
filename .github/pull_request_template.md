## Summary

<!-- What changes and why, in a few sentences. Link the ADR or issue. -->

Label: <!-- one of: analyzy, gate-beta, security, infra (ADR 099 counts them), spike (ADR 137) -->

## External review

External review: <PR row> · required <levels> · done <levels with links>

<!-- MOST 1.5.0, 14.3 (ADR 124). The author proposes the row, the maintainer decides it
by the merge. Levels: A smaller model, B comparable model of the same provider, C comparable
model of another provider, D the maintainer (for a PR, D is the merge). The AI review of the
PR reviews the diff; it is not an external review of a decision. Rows:
- implements an accepted ADR within its scope: required AI review + D; add C when the PR
  adds a network path, a role or a source of secrets that the ADR does not describe.
  A deviation from the ADR needs a new version of the ADR first, not C on the PR.
- security fix or calculation fix without a decision (no new network path, role or secret,
  no change of method or thresholds): required AI review + D; with `security` also the
  checklist below and an independent negative test.
- R4, only security tests (no product code, no CI rules): required A + D.
- R0, update of an existing dependency (no major version, no new runtime dependency,
  no licence change): required AI review + D; supply-chain checks.
- would itself be an R2 decision (new component, network path, change of method):
  an ADR first, not this PR.
Example: "External review: implements ADR 124 · required AI review + D · done AI review
(comment below), D: merge". A test PR into the author's branch is not categorised. -->

## Definition of done

- [ ] ADR status updated (when this implements or changes an ADR), or not applicable
- [ ] CHANGELOG fragment `changelog.d/<PR>.<kind>.md` for a user-visible change, or not applicable
- [ ] Tests; for a security change also negative tests (the forbidden case is refused)
- [ ] Upgrade note when a database schema or a setting changes, or not applicable
- [ ] Affected docs updated (README, docs/, add-on DOCS.md)
- [ ] Smaller than about 400 changed lines without tests, or the reason under *Size exception*

## Security impact

<!-- "No" and why, or "Yes" and what changes for authentication, roles, secrets,
network or the audit. "Yes" needs the label `security`. -->

### Security checklist (the maintainer reviews it before merge: every PR while the AI review is off, otherwise label `security`)

- [ ] 1. When an identity, header or role is missing, it ends in a refusal (fail-closed).
- [ ] 2. The role is checked on the server for every new route, action and tool.
- [ ] 3. No secret was added to a service that does not need it (above all MCP).
- [ ] 4. No network egress or new port was added.
- [ ] 5. There is a negative test (a forbidden case returns a refusal).
- [ ] 6. The action is written to the audit, and nothing secret is logged.
- [ ] 7. The change is in CHANGELOG (Security) and in docs/security.md.
- [ ] Changes under `.github/workflows/`: no job outside its own workflow carries the name
  of a required check, and every `pr-rules` run is green (or no such change).

## Review rounds

Review rounds: 0

<!-- ADR 121: a round is a run of the AI review on a new head after the author's commit,
when the run before reported a finding of medium or high severity. A merge from the base
branch and a repeated run on the same head do not count. Budget: 3 rounds (2 below 100
added and changed lines without tests); after it, medium and low findings go to
*Review findings kept* instead of being fixed. A high finding is always fixed. -->

## Review findings kept

None.

<!-- Each medium or low finding of the review that is not fixed: the finding, why it is
kept (with the evidence its class needs, PRCAT 8), and the follow-up PR or issue. -->

## Size exception

None.

<!-- Over about 400 added and changed lines without tests and lock files: the number of
lines, why splitting would leave a broken or unsafe intermediate state, and which parts
the review must read together. Otherwise leave "None." (ADR 121). -->

## Risk evidence

Risk evidence: not a release

<!-- Only for the pull request of a release (ADR 144 point 8), one line. With code of the
migration phases M3, M4, M5 or M7 since the previous release:
"Risk evidence: <full commit SHA> · <link to its CI run> · <link to the pull request with
the negative tests of another session over the changed part>". The run holds the boundary
tests: test_authz_matrix_mcp.py, test_negative_read_only.py,
test_prompt_injection_structure.py, test_negative_prompt_injection.py. Otherwise:
"Risk evidence: no code of phases M3, M4, M5 or M7 since v<previous release>".
`pr-rules` fails a release without the line; the maintainer judges what it says. -->

## Tests

<!-- What ran, and what could not run here. -->
