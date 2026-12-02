# ADR 102: Long memory and analyst next to ha-mcp; Apache 2.0 for good

- **Status:** Accepted, 2026-11-28
- **Confirms:** ADR 022 (Apache 2.0). Closes the proposal of a non-commercial licence (ADR 092, rejected).

## Decision

1. **Position.** xomtra is the long-term memory and analyst for AI over Home Assistant.
   It keeps years of history outside the recorder of Home Assistant, runs analyses on it
   and gives them to AI assistants over MCP, read only by design. It runs next to
   ha-mcp and the built-in MCP server of Home Assistant, which cover the current state and
   control. The docs show how to use xomtra and ha-mcp in one client.
2. **Out of scope:** tools that write to or control Home Assistant (never), managing the
   configuration of Home Assistant, rule-based real-time alerts. **In scope:** read-only
   outputs of the analyst into Home Assistant, such as the weekly summary and new findings
   as notifications.
3. **Apache 2.0 for good** for xomtra and a future shared core. Paid services, if any,
   will be services or separate products, not a change of the licence of existing code.
   The contributor licence agreement (ADR 074) stays.

## Alternatives

| Option | Why not |
|---|---|
| "A safer replacement for ha-mcp" | ha-mcp has a read-only mode, sign-in and far wider adoption; the claim would not hold. |
| Own control or real-time alerts | Direct competition with a larger project and a break of "read only by design". |
| Non-commercial licence with a commercial licence on top | A switch after a community forms would damage trust; it slows adoption and contributions. |

## Reason

"Analyst next to ha-mcp" is a free and defensible position, and users of ha-mcp are the
best audience. Apache 2.0 fits the goal of adoption and removes uncertainty before the beta.
