# How xomtra is developed

xomtra is written largely with AI assistance and has one maintainer. These rules keep
the checks independent of whoever wrote the code (ADR 103). The ADRs cited here are kept
in the maintainer's project records for now and come to `docs/adr/` around the beta.

## Every pull request

- **Definition of done.** The [PR template](../.github/pull_request_template.md) lists it:
  ADR status, CHANGELOG, tests (negative tests for security), upgrade note on schema
  changes, docs, size. The check `pr-rules` fails without the template's sections.
- **One work label:** `analyzy` (analyses and their usefulness), `gate-beta` (what the
  beta needs), `security`, `infra` (CI, packaging, docs). Until Gate β at least 3 of 5
  pull requests are `analyzy`. Renovate's `dependencies` updates (opened by Renovate) are exempt.
- **Small.** Aim for fewer than 400 changed lines without tests; `pr-rules` warns above.
- **AI review.** The check `ai-review` sends the diff to a model in a session of its
  own, never the session that wrote the code, with an adversarial brief. It posts one
  comment (updated on every push) with findings, the definition of done, the checklist
  below and the tokens it used, and fails on a finding of high severity.
  - The reviewer has no tools and runs no code of the pull request; the PR text is
    treated as untrusted. The script comes from the base branch, so a pull request
    cannot change the check that reviews it. Pull requests from forks get no secrets in
    GitHub Actions, so the check fails for them and the maintainer reviews them.
  - Its limit: the author writes the text the model reads, and a small model can be
    talked out of a finding. The check catches mistakes; it is no gate against an
    author who wants to get past it. That is why `security` stays with the maintainer.
    The same holds for the workflow files: GitHub runs a pull request's own version of
    `.github/workflows/`, so a pull request that changes them can change its checks.
    The maintainer reviews every change under `.github/` (CODEOWNERS) before merge.
  - Settings (Settings → Secrets and variables → Actions): the secret
    `ANTHROPIC_API_KEY`; the variables `XOMTRA_REVIEW_MODEL` (default
    `claude-haiku-5-5`: a different model than the one that writes the code, cheap
    enough for every push; other models may hand a declined review to a fallback model
    of the API, which the comment names) and `XOMTRA_REVIEW_EFFORT` (default `high`).
  - Fail-closed: without the key the check fails. Only the variable
    `XOMTRA_REVIEW_OFF=true` turns the review off; the check then passes with a notice
    and the maintainer reviews every pull request against the checklist.
- **Security checklist.** The maintainer reviews pull requests labelled `security`
  against it before merge (every pull request while the AI review is off):
  1. When an identity, header or role is missing, does it end in a refusal (fail-closed)?
  2. Is the role checked on the server for every new route, action and tool?
  3. Was no secret added to a service that does not need it (above all MCP)?
  4. Was no network egress or new port added?
  5. Is there a negative test (a forbidden case returns a refusal)?
  6. Is the action written to the audit, with nothing secret logged?
  7. Is the change in CHANGELOG (Security) and in docs/security.md?

## Authorization matrix

`authz-matrix` (CI) checks every route of the admin GUI and every MCP tool against every
role and against missing or forged headers, cookies and tokens:

- `services/mcp-server/tests/test_authz_matrix_admin.py`: the routes behind the role gate
  with the roles that may use them, and the routes outside it with the reason. Sign-in
  with sessions and the add-on behind Home Assistant Ingress.
- `services/mcp-server/tests/test_authz_matrix_mcp.py`: the MCP tools with the roles
  that may list and call them (with the audit decision), and the HTTP endpoint against
  missing, forged, revoked and expired tokens.

A new route or tool fails the matrix until it is added to the table with the roles that
may use it. Change the table and the code in the same pull request.

## A red `main` stops merges

When CI on `main` fails, nothing else is merged until `main` is green again: the next
pull request is the fix (or the revert of the change that broke it). A red `main` hides
the next failure and blocks releases, which are cut only from a green commit
([releasing](releasing.md)). A flaky test is made reliable in that fix, not re-run
until green.

## Releases

Once a week on a fixed day, through the `beta` channel with 24 hours on a canary
installation before `stable`; patches only for security and blocking bugs. See
[releasing](releasing.md).
