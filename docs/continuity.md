# Continuity runbook

What keeps xomtra releasable, signed and reachable when the maintainer is unavailable,
and what to do when a key, an account or a service is lost (ADR 103 point 8). This file
is public, so it names no secret, no person, no address of a machine and no concrete
place where a key is kept (only kinds of places, such as "offline"). The maintainer keeps that part in a private copy of the asset table
below, with one row per asset: where it is, its backup, who else can reach it and when it
expires.

Related runbooks: [releasing](releasing.md), the signing keys of the news feed
([xomtra/news `docs/keys.md`](https://github.com/xomtra/news/blob/main/docs/keys.md)),
its Worker ([`docs/worker.md`](https://github.com/xomtra/news/blob/main/docs/worker.md)),
the website ([xomtra/website `README.md`](https://github.com/xomtra/website#cloudflare)),
[security principles](security.md) and the [security policy](../SECURITY.md).

## 1. What runs without the maintainer

| Keeps working | Stops or degrades | When |
|---|---|---|
| Installations, published images and releases (immutable, pinned by digest) | no new release, no security fix | at once |
| Add-on store and `latest`/`beta` tags (they keep pointing to the last release) | – | – |
| Website and `news.xomtra.com` (Cloudflare Workers, no server to maintain) | – | – |
| The news feed | admins show "news are not current"; installations keep the last valid file and nothing else happens | 14 days after the last signature |
| Private vulnerability reporting, issues and discussions | no answer within the promised time | 7 days for security reports ([SECURITY.md](../SECURITY.md)), 48 working hours for issues during the beta |
| CI of `main`, Renovate pull requests | nothing is merged: every pull request needs the code owner's approval | at once |

xomtra never updates itself. An unavailable maintainer therefore cannot break an
installation; the risk is an unfixed vulnerability. Users who are unsure stay on their
pinned release and follow [SECURITY.md](../SECURITY.md).

### Planned absence (more than 7 days)

1. Sign a news file just before leaving (valid 14 days); say in it when releases resume.
   For an absence longer than 14 days, take the signing machine along and sign weekly,
   or accept that admins show "news are not current" until you are back.
2. Post the dates in Discussions (category Beta during the beta).
3. Skip the release train; merge nothing that would need a fix while away.
4. Check that no token or certificate in the private asset table expires during the
   absence.

### Unplanned absence

If the private part names a trusted person, it also says how they reach the material
they need for the steps below. That person is not an owner of the organisation, does not
develop, release or sign anything, and never receives a signing key or the recovery
codes of an owner account. They may only:

- post a short notice in Discussions and pin it;
- in a security emergency, ask GitHub to restrict the affected repository or ask
  Cloudflare to take a Worker down (see section 6).

## 2. Assets

| Asset | What it is for | When it is lost | When it leaks |
|---|---|---|---|
| GitHub organisation owner account (code owner) | approves and merges pull requests, signs and pushes release tags, owns rulesets, environments, secrets and packages | recovery codes or a second owner (section 4.1) | section 6 |
| Bot account `xomtra-bot` | opens pull requests of AI threads; Write only, no bypass | create a new account, give it Write | remove it from the organisation, revoke its tokens |
| SSH signing key of release tags | `release.yml` accepts only a tag that GitHub verifies | section 4.2 | section 4.2 |
| Container image signatures (cosign) | keyless: GitHub OIDC and Sigstore, no private key exists | – | – |
| News signing key `k1` | signs every news file | [keys.md](https://github.com/xomtra/news/blob/main/docs/keys.md) §4 | keys.md §4 |
| News backup key `k2` (offline) | revokes and replaces `k1` | keys.md §5 | keys.md §4, then §5 |
| Cloudflare account | DNS of `xomtra.com`, Worker of the website, Worker `xomtra-news`, D1, e-mail routing of the contacts | account recovery with the provider | section 6 |
| Domain `xomtra.com` | website, news feed, contact addresses | renew it; auto-renew and a valid payment method | lock the domain at the registrar |
| Contact mailboxes | `dev@`, `support@`, `info@xomtra.com` forward to the maintainer | fix the forwarding in Cloudflare | change the target mailbox password, check forwarding rules |
| CI and Worker secrets (section 5) | AI review, deployment of the news Worker, its statistics | create a new one | section 5 |

The private copy adds three columns: where the item is held, where its backup is, and
who besides the maintainer can reach it. Every row needs a backup that does not live on
the maintainer's everyday computer.

## 3. Release and security patch

Regular release: [releasing.md](releasing.md), weekly release train (ADR 103 point 5),
24 h on the canary before `stable`.

A **security patch** follows the same steps, with these differences:

1. While the issue is not public, the fix is a pull request inside the temporary private
   fork of a draft security advisory (Security › Advisories), never a public pull
   request.
2. That pull request is labelled `security` and has the checklist and an independent
   negative test ([development.md](development.md)). Its CHANGELOG fragment says what is
   fixed, not how to exploit it.
3. Release it as a patch (`X.Y.Z+1`) with the upgrade test and the 24 h on the canary,
   as any release (ADR 103 point 5).
4. Publish the advisory (request a CVE there), a `security` news item and, if users must
   act, a note on the website. Thank the reporter if they wish.

Tags are never moved or deleted after a release; a wrong release is fixed forward.

## 4. Recovery of keys and accounts

### 4.1 GitHub organisation

- Keep at least two ways into the owner account: the recovery codes offline and a second
  2FA method (security key or passkey). Organisation 2FA is required.
- The organisation should have a second owner account held as break-glass by the
  maintainer (no daily use, its own recovery codes kept apart from those of the first),
  so that the loss of one account does not lose the organisation. It is not the trusted
  person of section 1.
- If the only owner account is lost for good, GitHub Support can restore access only with
  proof of ownership; keep the recovery codes and the account's verified e-mail
  reachable.

### 4.2 Tag signing key

The SSH key that signs `vX.Y.Z` tags is registered as a signing key on the owner account.
The images are signed again by `release.yml` with cosign (keyless), which does not depend
on this key.

Lost or leaked:

1. Remove the key from the account (Settings › SSH and GPG keys).
2. Create a new key on the signing machine and register it as a *signing key*. Keep the
   backup signing key offline (ADR 103 point 8) in a place apart from the recovery codes
   of the owner accounts, so that one lost or leaked medium never exposes both.
3. Sign the next tag with the new key; `release.yml` only checks that GitHub verifies it.
4. If it leaked: check the tags of the repositories for tags you did not create. The tag
   ruleset lets only the organisation owner create, move or delete `v*` tags, so a leaked
   signing key alone cannot publish a release, as long as the same key is not also an
   SSH authentication key of that account (keep the two keys separate).

### 4.3 News keys

All steps are in [keys.md](https://github.com/xomtra/news/blob/main/docs/keys.md): `k1`
lost or leaked (§4: revoke with `k2`, new `k1`, xomtra release with the new pinned key),
`k2` lost (§5). Re-sign at least weekly (§3); the daily CI run of xomtra/news fails 4
days before the file expires.

## 5. Tokens and secrets

| Secret | Where | Scope | Rotate |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | xomtra/xomtra, Actions secret | AI review of pull requests | yearly or on suspicion; without it `ai-review` fails |
| `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` | xomtra/news, environment `production` | deploy the Worker `xomtra-news`, D1 migrations | yearly or on suspicion |
| `CF_ACCOUNT_ID`, `WAE_API_TOKEN` | Worker secrets of `xomtra-news` | read Analytics Engine (Account Analytics: Read only) | yearly or on suspicion |
| Workers Builds API token | Cloudflare account, website build | build and deploy the website from `main` | on suspicion: roll it in the Cloudflare dashboard, then trigger a build |
| Personal access tokens of the owner account | maintainer's computer | pushing tags and branches over HTTPS | at their expiry (set one) |

Rotation: create the new secret, put it in place, run the job that uses it, then revoke
the old one. Record the new expiry date in the private asset table.

## 6. Security incident in the project's own infrastructure

For a vulnerability in xomtra itself see [SECURITY.md](../SECURITY.md) and section 3.
This section is about a compromised account, key or service of the project.

1. **Contain:** revoke the leaked key or token (sections 4, 5); for an account, sign out
   all sessions, change the password, check 2FA methods, SSH and signing keys, personal
   access tokens and authorised OAuth apps.
2. **Check GitHub:** the organisation audit log; rulesets of `main` and of `v*` tags,
   CODEOWNERS, environments `release` and `production` and their reviewers; workflow
   changes on `main`; new tags, releases and package versions. If a workflow changed
   without review, rotate every secret that workflow could read (section 5).
3. **Check Cloudflare:** the account audit log, DNS records of `xomtra.com`, the
   deployments of both Workers, API tokens and e-mail routing rules.
4. **Users:** if a release, image or news file may have been tampered with, publish a
   GitHub security advisory and a `security` news item (signed with `k2` if `k1` is in
   doubt), and tell users how to verify (cosign, `SHA256SUMS`).
5. **Afterwards:** a short write-up (what, when, impact, fix) and an update of this
   runbook.

## 7. Restoring the website and the news service

Both are Cloudflare Workers built from their repositories; the repositories are the
source of truth. Nothing on them holds user data. Every step below needs the maintainer
(or the break-glass owner account): a revert is a pull request that needs the code
owner's approval, and a news deployment needs the approval of the environment
`production`. During an unplanned absence nobody else restores them; the trusted person
can only ask Cloudflare to take a Worker down (section 1).

**Website (xomtra/website).** A bad deployment: revert the pull request, or roll back
to the previous version in the Worker's deployments in the Cloudflare dashboard. Lost
setup: create the Worker from the repository with the build settings in its
[README](https://github.com/xomtra/website#cloudflare), set the custom domain, and check
`https://xomtra.com/` and one language page.

**News (xomtra/news).** A bad deployment: revert and let `deploy.yml` deploy `main`
again (the environment `production` needs the maintainer's approval). Lost setup: the
one-time steps in [worker.md](https://github.com/xomtra/news/blob/main/docs/worker.md)
(D1 database, Analytics Engine, Worker secrets, custom domain), then a manual run of
`deploy.yml`. Check `curl -sI https://news.xomtra.com/v1/feed.json` returns 200. Only the
daily counts in D1 are not in the repository; losing them loses statistics, never
something an installation needs. While the service is down, installations keep their
last valid news file.

## 8. Calendar

| When | What |
|---|---|
| Weekly | sign a news file; check the D1 roll-up (keys.md §3); release train |
| Monthly | expiry dates in the private asset table (tokens, domain, payment method) |
| Quarterly | recovery codes and the offline backups are readable; the break-glass owner account still signs in; the trusted person (if named) still has their contact routes |
| After each incident or change of an account | update this runbook and the private table |

## 9. Contacts

- Development: dev@xomtra.com
- Support and security reports when private vulnerability reporting is not possible:
  support@xomtra.com
- General: info@xomtra.com
