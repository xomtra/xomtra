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
  `main` (`lint`, `test`, `trivy`, `build`, and from ADR 103 on `authz-matrix`,
  `pr-rules`, `ai-review`). Fill in the PR template (definition of done, security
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
