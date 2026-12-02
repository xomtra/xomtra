# ADR 074: Contributor licence agreement

- **Status:** Implemented, 2026-11-26
- **See also:** [CLA.md](../../CLA.md), [CONTRIBUTING.md](../../CONTRIBUTING.md), ADR 102

## Context

xomtra is licensed under Apache 2.0 (ADR 022, confirmed by ADR 102) and has one copyright
holder. Without an agreement, any future change of the terms for new versions (for
example for a paid service) would need the consent of every contributor. Released
versions stay under Apache 2.0 for good: the licence cannot be revoked.

## Decision

1. Outside contributors sign the [CLA](../../CLA.md) once: a licence to their
   contribution with the right to sublicense it under any terms, including proprietary
   ones, and a patent licence. The author keeps the copyright; nothing is transferred.
2. Signing is handled by CLA Assistant (cla-assistant.io, a GitHub App): it asks on the
   first pull request, keeps the signatures outside the repository and reports the status
   check `license/cla`. No new workflow and no token with write access to the repository.
3. The maintainer and dependency bots are exempt (an allowlist in CLA Assistant).
4. `CONTRIBUTING.md` points to the CLA.

## Consequences

One more click for a first contribution, which is acceptable. ADR 102 later fixed
Apache 2.0 for the existing code, so the CLA matters only for future services or products.
