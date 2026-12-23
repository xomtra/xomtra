# Threat model of the spike

ADR 139, accepted 2026-12-22. It covers `spike/` only; the releases are described in
[docs/security.md](../docs/security.md). The controls marked *planned* come with the code
they protect and must be tested before real data is read.

## What is protected

1. Secrets: the token of the backup server, the account of the CMDB, keys of a model.
2. Data of the sources: host names, addresses, owners, job texts.
3. The sources themselves: xomtra never writes to them.
4. The public repository, its CI logs and its issues.

## Boundaries and controls

| Threat | Control | State |
|---|---|---|
| Internal data in the public repository | scan before the push and in CI; only synthetic data here | in place |
| Code of the spike in a release | test on images, workflows and imports | in place |
| Writing to a source | read only accounts; the connector only sends `GET` to a fixed list of paths | planned |
| A stolen token starts operations | an account that may only read the chosen reports, checked in a lab before real data | planned |
| Forged or damaged answers of a source | checked against a contract: an unknown column or a wrong type is refused, size and rows are limited | planned |
| The key of the model reaches another host, a log or a transcript | read from a file only its owner can read, one fixed address, no proxy, no redirect, errors without the text of the API | in place |
| A model spends more than allowed | one request for each booking and no silent repeat; an answer of another model or with another price stops the run | in place |
| Text of a source steers a model (prompt injection) | texts are data in marked fields, instructions come only from the server; no tool acts on them | planned |
| Access across the sources | a joined result needs access to both sources | planned |
| Secrets among the data | columns next to secrets are never read; a column without a confirmed meaning is shown to nobody | planned |
| Data kept too long | raw 30 days, cleaned 365 days, deleted after the spike (ADR 140) | planned |
| Mixing with a home installation | an installation of its own with its own lake, secrets and tokens, no public access | planned |

## Rules for changes

- A pull request with a secret, a network path, a role or untrusted text has the label
  `security` and negative tests written by another session (ADR 104).
- Real data is read only after ADR 138 to 141 are accepted, the lab checks have passed and
  the maintainer has agreed for each source. An open finding of high severity stops it.

Accepted for now: how a real model behaves with hostile texts of a source is not measured
yet (ADR 136). Until then only the evaluation harness may read such data, no other client.
