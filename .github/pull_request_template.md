## Summary

<!-- What changes and why, in a few sentences. Link the ADR or issue. -->

Label: <!-- one of: analyzy, gate-beta, security, infra (ADR 099 counts them) -->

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

## Tests

<!-- What ran, and what could not run here. -->
