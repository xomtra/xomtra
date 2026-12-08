# Contributing

## Bugs, feedback and questions

- Bugs, installation problems and feedback on a finding: open an issue with one of the
  [forms](https://github.com/xomtra/xomtra/issues/new/choose). The repository is public:
  leave out IP addresses, hostnames, tokens and data of your Home Assistant.
- Security vulnerabilities: privately, see [SECURITY.md](SECURITY.md).
- Questions and ideas: [Discussions](https://github.com/xomtra/xomtra/discussions);
  support@xomtra.com when it cannot be public.

## Pull requests

- Work on a branch and open a pull request against `main`. `main` requires a PR, green CI,
  the maintainer's approval and linear history (squash merge; ADR 106); the required checks are listed in the ruleset of
  `main` (`lint`, `test`, `trivy`, `build`, `contract (HA current)`, the upgrade tests
  `upgrade (compose)` and `upgrade (add-on)` (ADR 101), and from ADR 103 on
  `authz-matrix`, `pr-rules`, `ai-review`). Fill in the PR template (definition of done, security
  impact) and add one work label; see [docs/development.md](docs/development.md).
- A red `main` stops merges: the next pull request is the fix.
- Add a fragment `changelog.d/<PR>.<kind>.md` for every user-visible change
  ([changelog.d](changelog.d/README.md)); only the release edits
  [CHANGELOG.md](CHANGELOG.md). Releases are cut by the maintainer, see
  [docs/releasing.md](docs/releasing.md).
- Run `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports && uv run pytest`
  before pushing.
- **Never commit installation-specific data**: IP addresses, hostnames, tenant/client IDs,
  secrets, entity IDs or exports from a real Home Assistant. Use `.env` files (ignored by git)
  and the `*.example` templates.
- **Contributor License Agreement:** before your first pull request is merged, sign the
  [CLA](CLA.md) once; the CLA Assistant bot asks for it in the pull request. You keep the
  copyright in your contribution and grant the maintainer a licence to use it, including
  under other licence terms in future versions. Released versions stay under the Apache
  License 2.0.

## Labels, review and releases

- **One work label per pull request:** `analyzy` (analyses and their usefulness),
  `gate-beta` (what the beta needs), `security`, `infra` (CI, packaging, docs). A docs
  change carries `infra`, or the work label of what it documents (as `gate-beta` for
  the beta's docs); topic labels such as `documentation` or `bug` may go next to it. Until Gate β at least 3 of 5 pull requests are
  `analyzy`, so a pull request of another kind may wait; security fixes and fixes of
  blocking bugs never wait.
- **Review.** The check `ai-review` reviews every pull request in a session of its own,
  never the one that wrote the code; a finding of high severity fails it. The maintainer
  reviews and merges every pull request. A pull request labelled `security` also needs
  the security checklist of the template and a negative test (a forbidden case is
  refused) written by someone other than the author. Details:
  [docs/development.md](docs/development.md).
- **Release train.** A release goes out once a week on a fixed day, through the `beta`
  channel with 24 hours on a canary installation before `stable`. A merged pull request
  ships with the next train; patch releases are only for security and blocking bugs
  ([docs/releasing.md](docs/releasing.md)).

## Decisions

Larger changes (a new component, network path, role, source of secrets, or a change of
an analysis method) need a decision first. Open an issue or a discussion before the
code; the maintainer records the decision as an ADR. The decisions so far:
[docs/adr/](docs/adr/README.md).

## Where to start

Issues labelled
[`good first issue`](https://github.com/xomtra/xomtra/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
are small, touch no sign-in, role or secret, and say which files they concern. Comment
on the issue before you start, so two people do not work on the same one. The
development environment is set up with `uv sync` ([README](README.md#quick-start-local-development)).

## Contacts

- Development: dev@xomtra.com
- Support: support@xomtra.com
- Everything else: info@xomtra.com
