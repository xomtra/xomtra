# How xomtra is developed

xomtra is written largely with AI assistance and has one maintainer. These rules keep
the checks independent of whoever wrote the code (ADR 103).

## Every pull request

- **Definition of done.** The [PR template](../.github/pull_request_template.md) lists it:
  ADR status, CHANGELOG, tests (negative tests for security), upgrade note on schema
  changes, docs, size. The check `pr-rules` fails without the template's sections.
- **One work label:** `analyzy` (analyses and their usefulness), `gate-beta` (what the
  beta needs), `security`, `infra` (CI, packaging, docs). Until Gate β at least 3 of 5
  pull requests are `analyzy`. Renovate's `dependencies` updates are exempt.
- **Small.** Aim for fewer than 400 changed lines without tests; `pr-rules` warns above.
- **Independent review.** Until the AI review is turned on (below), the maintainer
  reviews every pull request against the security checklist.
- **AI review (optional).** With the repository secret `ANTHROPIC_API_KEY`, the check
  `ai-review` sends the diff to a model in a session of
  its own, never the session that wrote the code, with an adversarial brief. It posts one
  comment (updated on every push) with findings, the definition of done and, for
  `security`, the checklist below. A finding of high severity fails the check. The
  reviewer has no tools and runs no code of the pull request; the PR text is treated as
  untrusted. Pull requests from forks get no secrets in GitHub Actions, so they are not
  reviewed automatically and the check fails: the maintainer reviews them.
  Without the secret the check passes with a notice "AI review is off" and calls
  nothing. To turn it on, add the secret (Settings → Secrets and variables → Actions);
  optionally set the variables `XOMTRA_REVIEW_MODEL` (default `claude-haiku-5-5`: a
  different model than the one that writes the code, cheap enough for every push) and
  `XOMTRA_REVIEW_EFFORT` (default `high`).
- **Security checklist.** The maintainer's review before merge: of every pull request
  while the AI review is off, afterwards of those labelled `security`. The AI review
  runs on a small model, so it does not replace this review for `security`:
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
