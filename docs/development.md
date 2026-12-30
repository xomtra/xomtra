# How xomtra is developed

xomtra is written largely with AI assistance and has one maintainer. These rules keep
the checks independent of whoever wrote the code (ADR 103). The ADRs cited here are
listed in the [ADR index](adr/README.md).

## Every pull request

- **Definition of done.** The [PR template](../.github/pull_request_template.md) lists it:
  ADR status, CHANGELOG, tests (negative tests for security), upgrade note on schema
  changes, docs, size. The check `pr-rules` fails without the template's sections.
- **One work label:** `analyzy` (analyses and their usefulness), `gate-beta` (what the
  beta needs), `security`, `infra` (CI, packaging, docs), `spike` (code of a spike, below). Until Gate β at least 3 of 5
  pull requests are `analyzy`; `spike` is not counted. Renovate's `dependencies` updates (opened by Renovate) are exempt.
- **Results of the analyses.** The check `evaluation` compares the nightly analyses of the
  base branch and the pull request on fixed synthetic households
  ([how](analysis-evaluation.md#check-of-every-pull-request-evaluation)); a change of the
  files it lists also needs the label `analyzy`.
- **Small.** Aim for fewer than 400 added and changed lines without tests and lock files
  (deleted lines do not count). Above that, `pr-rules` fails unless the section *Size exception* of
  the description says why the change cannot be split; a given reason only warns.
  The check sees only that a reason is there; the reviewer and the maintainer judge it.
- **Review rounds.** The description carries the line `Review rounds: <n>`, and
  `pr-rules` fails without it. A round is a run of the AI review on a new head after the
  author's commit, when the run before reported a finding of medium or high severity; a
  merge from the base branch and a repeated run on the same head do not count. The
  budget is 3 rounds (2 below 100 lines without tests). After it, medium and low
  findings go to the section *Review findings kept* instead of being fixed; a high
  finding is always fixed. `pr-rules` warns when the reported number exceeds the budget.
  `ai-review` counts the rounds by this definition from the counts each of its runs
  leaves on its check run, shows them with the budget in its comment and says when the
  description gives another number; the count never changes the check's result.
- **External review.** The description carries the line
  `External review: <PR row> · required <levels> · done <levels with links>` (ADR 124,
  [MOST](https://github.com/xomtra/most) 1.5.0, 14.3). The author picks the row of the PR
  (implements an accepted ADR, a fix without a decision, only security tests, a dependency
  update) and the maintainer decides it by the merge; the template's comment lists the rows
  and their levels. A PR that adds a network path, a role or a source of secrets that its
  ADR does not describe also needs a review by a model of another provider, and a PR that
  would itself be a key decision (new component, network path, change of method) needs an
  ADR first. The AI review of the PR reviews the diff and does not count as an external
  review of a decision. `pr-rules` does not check this line.
- **Migration numbers.** Versioned migrations are numbered per component
  (`packages/hacore/src/hacore/migrations/<component>/NNNN_name.sql`). The maintainer's
  records hand each work session its number before it starts, so parallel pull requests
  do not pick the same one. `pr-rules` reads the base branch as it is at the time of the
  run and fails when a new migration reuses a number, leaves a gap, or when a migration
  of the base branch is removed or renamed. It runs again on every push, not when the
  base branch moves. It also runs when a review is submitted, so the maintainer's
  approval checks the numbers against the base branch at that moment; otherwise re-run
  the job or bring the branch up to date before merge. A collision that still slips
  through turns `main` red (the loader refuses duplicates and gaps). Tests find a
  migration by its name, not by its number. The lake's steps (`migrations/lake.py`)
  are a list in code, not numbered files, and are not checked here.
- **AI review.** The check `ai-review` sends the diff to a model in a session of its
  own, never the session that wrote the code, with an adversarial brief. It posts one
  comment (updated on every push) with findings, the definition of done, the checklist
  below and the tokens it used, and fails on a finding of high severity. Its brief asks
  it to say "no finding of high severity" in so many words when there is none, and to
  list what it suspects but cannot show from the diff under *To verify*, apart from the
  findings. *To verify* is advisory: it never fails the check, and the maintainer reads
  it like a finding. Adding or removing a label reviews the pull request again.
  - A draft is not sent to the model and its `ai-review` is red until it is marked ready
    for review: a skipped job would count as a passed check. The job asks the API whether
    the pull request is a draft when it runs. A review submitted on a draft leaves a red
    run of its own: re-run it once the pull request is ready.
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
    enough for every push; only Claude Haiku models are allowed, any other value fails
    the check without a request) and `XOMTRA_REVIEW_EFFORT` (default `high`). The log of
    each run shows the model, its tokens and the price, and of an API error the status,
    the type and known words such as "credit balance", never its text.
  - When the review cannot run (ADR 105):

    | Case | Ordinary pull request | Label `security`, changes to `.github/` or `scripts/`, or to sign-in, roles, tokens or secrets (below) |
    |---|---|---|
    | Finding of high severity | fails | fails |
    | No `ANTHROPIC_API_KEY`, a rejected key or request, an answer outside the schema, a refusal | fails | fails |
    | Spending limit or credit of the workspace reached, rate limit, error or overload of the API (after the SDK's retries) | **passes with a warning** | fails |
    | Timeout or no connection (a large diff could cause it on purpose) | fails | fails |
    | `XOMTRA_REVIEW_OFF=true` | passes with a notice | no effect: reviewed as usual (an outage fails); only `review-skip` for this one pull request (below) skips the review |

    The warning is in the log, the job summary and the review comment ("The AI review
    did not run"). The maintainer then adds a note to the pull request before merge, or
    re-runs the job when the API is back. The paths that make a pull request strict are
    in the script on the base branch (`CI_PATHS`, `SECURITY_PATHS`), read from the list
    of the pull request's files; when that list cannot be read, the pull request counts
    as strict. `SECURITY_PATHS` holds the code of sign-in, sessions, roles, tokens,
    secrets, the SQL guard and the proxy, not the whole admin GUI or MCP server: with
    those about four in five pull requests would be strict and an outage would stop
    nearly all of them.
  - A strict pull request has two independent readers at the same time (ADR 143): the
    answers of the model vary, and a second one found high findings the first had missed.
    A high finding of either fails the check; when one does not answer, the review did not
    run. An outage never passes a commit whose last review reported a high finding.
  - Only the variable `XOMTRA_REVIEW_OFF=true` turns the review off, never a deleted
    key, and only for ordinary pull requests; the maintainer then reviews them against
    the checklist. On a strict pull request (`security`, `.github/`, `scripts/`, the
    paths above) the global switch has no effect (MOST 6.4, ADR 134): the model reviews
    it as usual, and an outage of the API fails it; only `review-skip` for that one pull
    request, with the maintainer's approval after the full checklist, skips the review.
  - **The maintainer's decisions** (ADR 120, 121). Each finding has a class
    (confidentiality, integrity, authorization, secrets, availability, other). A high
    finding the maintainer decided otherwise on purpose stops failing the check with the
    label `risk-ack` and a maintainer comment with one line per finding: `/risk-ack <full
    head sha> <file> <class> <ADR-123 or https link>` (the comment of the review prints
    them). `review-skip` with `/review-skip <full head sha> <reason>` skips the review of
    one pull request. Both count only when the API shows the maintainer's account added
    the label and wrote the line, unedited, for the current head; anything else has no
    effect. Strict pull requests (below) also need the maintainer's approval of that
    commit after the checklist (part B), and a skip there passes 24 hours after it. A
    review by another account keeps the verdict of the latest run only when it was a
    full review by the model of this workflow on the head commit, never on a pull request
    that changes `.github/`; otherwise (also without any finished run) the check fails
    until the job of the last push or label change is re-run. Such a review never calls the
    model, so nobody outside can spend the budget of the review. The maintainer's review
    keeps the verdict of the model too (approval waits seconds, not minutes); it reviews
    again when the pull request changes `.github/` or its base branch ever changed, with
    `risk-ack` or `review-skip`, or when no finished review of the commit by the model
    exists. Either keeps a verdict only when nothing it depends on has changed: the head commit, the script, its brief and lock
    file, the model and effort, the title, description and labels, and the diff. A merge
    into `main` does not end it (ADR 143). Otherwise a red verdict
    stays red after the approval; a new commit or `risk-ack` changes it. A comment alone
    starts no run: write it first, then add the label or re-run the job. More than 5
    decisions in a calendar month: the brief or the reviewer changes.
- **Approval.** Pull requests from Claude sessions are opened by the account
  `xomtra-bot`; the maintainer approves every pull request as a code owner
  ([CODEOWNERS](../.github/CODEOWNERS)) before merge. A new push dismisses the approval.
  For `security` and for changes to `.github/` and `scripts/` the approval comes only
  after the checklist below.
- **Security checklist.** The maintainer reviews pull requests labelled `security`
  against it before merge (every pull request while the AI review is off):
  1. When an identity, header or role is missing, does it end in a refusal (fail-closed)?
  2. Is the role checked on the server for every new route, action and tool?
  3. Was no secret added to a service that does not need it (above all MCP)?
  4. Was no network egress or new port added?
  5. Is there a negative test (a forbidden case returns a refusal)?
  6. Is the action written to the audit, with nothing secret logged?
  7. Is the change in CHANGELOG (Security) and in docs/security.md?

  For every change under `.github/workflows/` (also without the label `security`), the
  maintainer also checks the job ids and names: no job outside its own workflow may
  carry the name of a required check (`lint`, `test`, `trivy`, `build`, `contract (...)`,
  `authz-matrix`, `upgrade (compose)`, `upgrade (add-on)`, `pr-rules`, `ai-review`,
  `leak-scan`; the ruleset of `main` is the list), that
  `pr-rules.yml` and `ai-review.yml` still run on every pull request, and that every run
  of `pr-rules` is green. `pr-rules` checks the names too, but a fake job named
  `pr-rules`, or a disabled `pr-rules.yml`, could hide its result ([security.md](security.md#10-supply-chain)).

## Nothing internal in the repository

The repository is public, and so is a branch from the moment it is pushed. Addresses,
host names and data of a real installation never go in, only placeholders: the
documentation ranges `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24` and
`2001:db8::/32`, and names under `example.org`. `scripts/leak_scan.py` checks it twice
(ADR 139): before the push, once turned on in the clone, and again as the check
`leak-scan` of the pull request.

```bash
git config core.hooksPath scripts/hooks
export XOMTRA_LEAK_DENYLIST_FILE=~/.config/xomtra/leak-denylist.txt
```

- The denylist, one string per line (`#` starts a comment), stays outside the repository; in CI it is the
  secret `XOMTRA_LEAK_DENYLIST`. Without it nothing passes: the scan ends as "not
  verified". A pull request from a fork gets no secret, so the maintainer checks it.
- It reads every new commit (lines, file names, message, author) and the title and text
  of the pull request. It names the commit, file, line and rule, never the text it found.
- A finding is fixed by rewriting the commit before the push. Once pushed, treat the
  value as public: change what can be changed and tell the maintainer.
- It finds what the list and the patterns describe. It does not see text in pictures or
  archives, and it does not recognise a real name that is not on the list.

## Code of a spike

`spike/` (ADR 137) is for experiments outside the releases: no image, add-on or release
archive contains it and nothing of the product imports it
(`scripts/tests/test_spike_not_released.py`). It may import `hacore` as a library, never
change it for its own needs.

## Pull requests labelled `security`

- Not merged without the maintainer's checklist; a postponed checklist means the pull
  request waits.
- When the AI review is not available (outage, or turned off): only with the full
  checklist and 24 hours between the checklist and the merge, and the review is run
  again once the check is back. For a new network path, a new role or a new kind of
  secret the maintainer decides on a longer wait, usually until the review is back.
- At least one negative test is written by someone other than the author of the code
  (another session or the maintainer). Example: the fail-closed gate of the AI review
  is tested independently in `scripts/tests/test_ai_review_negative.py`; gaps found
  that way stay as `xfail(strict=True)` until they are fixed.
- **Findings as xfail.** An open finding is a test marked
  `@pytest.mark.xfail(strict=True, raises=<its exception>, reason="N189-1 (low): …")`.
  pytest runs every xfail strict (`xfail_strict`), so the test turns red once the
  finding is fixed. `pr-rules` fails on an xfail marker the pull request adds or changes
  when it is not strict, its reason names no finding (`N…`, `F…`, `S…`), it has no
  `raises=` or expects any `Exception`, or it is the imperative `pytest.xfail()`; markers the pull request does
  not touch are not checked. The test pull request is merged into the author's branch
  right after its review. The fix removes the marker in the same commit and changes
  nothing else in the test; when the fix comes first, the author of the tests removes
  the marker. Only the author of the tests changes what a test expects (the maintainer
  decides when that session has ended). `pr-rules` warns when a pull request removes a
  marker and changes other lines of the same test file, and when GitHub gives no diff of
  a changed test file; the AI review and the maintainer then check the test diff.
- Tests written after the code are reviewed like code: do they test the requirement
  or only the implementation?
- A destructive change of a database schema (dropping or renaming) takes two steps over
  two minor releases: first stop using it, then remove it ([releasing](releasing.md)).

## The test suite in CI

CI runs the suite in parallel parts, the jobs `pytest (1)` to `pytest (4)`; the required
check `test` passes only when every part passed. `uv run pytest --shard 0/4` runs the first
part here, without `--shard` the whole suite runs. The image builds and upgrade tests start at
once, not after the tests; only the publishing of images on `main` waits for all of them.

## Fuzz tests of the SQL guard

`services/mcp-server/tests/test_fuzz_sqlguard.py` (ADR 103) generates queries, also broken
ones, and checks what the SQL guard lets through against DuckDB itself. CI tries the same
examples in every run. After an update of DuckDB or sqlglot, and after a change of the guard,
run it longer with new examples on your own machine (about 10 minutes):

    XOMTRA_FUZZ_EXAMPLES=30000 uv run pytest services/mcp-server/tests/test_fuzz_sqlguard.py

A failure prints the shortest query it found; in CI the query is left out, because the log
is public. Report it privately ([SECURITY.md](../SECURITY.md)), not in an issue or a pull
request.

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

## Continuity

What keeps the project releasable when the maintainer is unavailable, and how keys,
accounts and the web services are recovered: [continuity runbook](continuity.md).
