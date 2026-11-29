# Changelog fragments

Every pull request with a user-visible change adds one file here instead of editing
[CHANGELOG.md](../CHANGELOG.md), so parallel pull requests do not conflict (ADR 105):

    changelog.d/<number of the pull request>.<kind>.md

`<kind>` is the heading of the entry in CHANGELOG.md:

| Kind | Heading |
|---|---|
| `upgrade` | Upgrade notes (what to do before or after the upgrade; a schema change recommends a backup) |
| `added` | Added |
| `changed` | Changed |
| `deprecated` | Deprecated |
| `removed` | Removed |
| `fixed` | Fixed |
| `security` | Security |

A file holds one or more entries, as list items (`- ...`) or one paragraph, in English,
without the number of the pull request (the release adds it). A change of two kinds gets
two files, for example `123.changed.md` and `123.upgrade.md`.

`scripts/release.py prepare X.Y.Z` merges the fragments under the headings of the
release, removes them and fails on a file with another name; a pre-release leaves them
here and shows them in its release notes. Only the release pull request (branch
`release-X.Y.Z`) edits CHANGELOG.md; the check `pr-rules` fails other pull requests that
do, and warns when product code changes without a fragment.
