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
| Writing to a source | the connector of the backup server only sends `GET` to a fixed list of paths | in place |
| Writing to the database of a source | a read only session, and an account that owns something, may create something or may change a row is refused before the first row. Not seen: a function with the rights of its owner or with a connection of its own (`dblink`), the next value of a sequence the account may use, a granted right to change a setting of the server or a large object | in place |
| Writing to the backup server with its account | a read only account, checked in a lab before real data | planned |
| The token reaches another host or a log | HTTPS with a verified certificate and no switch to turn it off, no redirect, no proxy, no token in an error | in place |
| A stolen token starts operations | an account that may only read the chosen reports, checked in a lab before real data | planned |
| Forged or damaged answers of a source | checked against a contract: a missing column or a wrong type refuses the whole pull, an unknown column is dropped and reported; size, time and rows are limited | in place |
| Rows come or go while the pages are read, so that one is missed and looks deleted | the server says nothing that ties two pages to one run of the report. The pages overlap by up to 100 rows in the order of the key, and one that starts behind the last row, or a count that falls by more than the overlap, refuses the pull, so a row that is there the whole time is never missed, and each row is as the server had it at one moment of the pull. Not seen: a server that orders only the rows of each page, which gives every row as long as nothing changes, but may lose one that way when others go (the check in the lab looks for it); one wrong count that is too low by the overlap at most, which looks like rows that went and may leave out up to 100 at the end; the rows together are of no single moment, and one that comes or changes during the pull may arrive so only with the next one; only the daily run stores what a pull gives | partly: tested on synthetic data, the check against a real server has to be repeated |
| A report changed on the server | the connector takes only a signed list and compares the fingerprint of the SQL with it, before and after the pull; an older list is refused by its number; no other part of its definition may change during the pull (its rows may, see above). Not seen: a change undone before the end, a result the server kept from an earlier run | partly |
| A report approved for its SQL reads something else | the database, the parameters, the plan of the query and the inputs of the page join the fingerprint before real data, when the lab has shown what a server returns; until then only a change during the pull is seen | planned |
| The account of the connector changes reports | an account without that right, checked in a lab before real data | planned |
| The key of the model reaches another host, a log or a transcript | read from a file only its owner can read, one fixed address, no proxy, no redirect, errors without the text of the API | in place |
| Text of a source steers a model (prompt injection) | fields with texts are listed in each answer, instructions come only from the server; no tool acts on them | in place, not measured with a model |
| An answer carries data out: a text of a source asks for a link or a picture with an outside address | nothing of the spike shows an answer or loads an address from it, and DuckDB with the settings of the server opens none; a test with a model that obeys and a listener as the address gets no request, also over a lake with DuckLake and with the extension for HTTP already loaded. A client that shows Markdown would load it, so none may read real data yet | in place on synthetic data |
| A model uses a tool or a view of another branch of the evaluation | the branches are roles of the server, which enforces them; the harness compares the tools and views before a run and passes on no other name. `branches.yaml` is in no release and gives nobody a role. Of what a tool reads the harness sees only the views of `query_sql` and of the tool that lists them; that a branch stayed the same during a run is for the runner to check | partly |
| Requests to a paid model pass the budget | the highest price is booked in a locked file before a request is sent, one request for each booking and no silent repeat; an answer of another model or with another price stops the run, so does a missing or damaged file. A mark next to it, or in another folder, shows a file that went back to an older copy. Not seen: both brought back together, such as with the whole machine; the limit set on the key at the provider is the last stop | partly |
| A paid run in GitHub Actions is started by somebody else, twice, or shows its key or its questions | started by hand from `main` only, one at a time, a second attempt does not start; the owner approves each run in the protected environment, and a run nobody approved ends; one step has the key, the token may only read the repository; the log has totals only and the record is encrypted. The rules of the environment are settings of GitHub, which no test here can see | in place, settings to be checked in a run without `pay` before the secrets are stored |
| The run of E-HA sends real data of a home without a consent, or shows them, the questions or a password | only on the computer of the owner: it refuses to run in a CI, without the consent in a file, with another set or another copy than the published ones, and with a file that lies in a git repository or that others can read; it reads a copy without what every branch hides, opened only to read, under the roles A0 and A2; errors give a place, a number or a kind, never a value, a name or a path; only totals are shown | tested with a fake model and the synthetic home; whether the file of the consent is honest is not checked |
| Access across the sources | a joined result needs access to both sources, checked in the role and again in the tool | in place |
| The password of a database reaches another host | TLS with a verified certificate and name, only SCRAM, no setting from the environment weakens it | in place |
| Secrets among the data | a column next to a secret is dropped when a report is read, and never asked of a database | in place |
| A column nobody understands is shown | a column without a confirmed meaning is shown to nobody; the views of the server have only confirmed columns that are no personal data | in place |
| Data kept too long | raw 30 days, cleaned 365 days, from the tables and the files (ADR 140) | partly: the daily run (`daily.py`) deletes before it pulls, and also what nobody lists any more; an event that is older when it is pulled does not reach the cleaned rows, and a pull is written to no file of its own. Not covered: with too little memory the engine moves rows of a large pull to its folder for temporary files (`.tmp`), where they stay readable after the process is killed and the daily run does not delete them; before real data that folder needs a fixed place that is emptied before each run. Not seen: bytes of old values, such as the lowest and the highest of a column, that stay in the file of a local catalog and that no query returns; only the rehearsal on synthetic data starts the run |
| Another process on the machine reaches a server of the rehearsal | a fake of the API and a PostgreSQL listen only on 127.0.0.1 while it runs, with TLS, a password made for the run (the token of the fake is no secret) and synthetic data; the rehearsal takes no address of a real source | in place |
| Data left after the spike | the whole lake is deleted within 30 days of the decision (ADR 140) | planned |
| Mixing with a home installation | an installation of its own with its own lake, secrets and tokens, no public access | planned |

## Rules for changes

- A pull request with a secret, a network path, a role or untrusted text has the label
  `security` and negative tests written by another session (ADR 104).
- Real data is read only after ADR 138 to 141 are accepted, the lab checks have passed and
  the maintainer has agreed for each source. An open finding of high severity stops it.

Accepted for now: how a real model behaves with hostile texts of a source is not measured
yet (ADR 136). Until then only the evaluation harness may read such data, no other client.
