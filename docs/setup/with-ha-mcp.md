# xomtra with ha-mcp

xomtra is the long memory and the analyst of your Home Assistant; it only reads. A
server such as [ha-mcp](https://github.com/homeassistant-ai/ha-mcp) or the
[built-in MCP server](https://www.home-assistant.io/integrations/mcp_server/) of Home
Assistant is the hands and eyes: the state of this moment, switching devices, editing
automations. Both can run in the same AI client at once; neither knows about the
other.

| Ask | Answered by |
| --- | --- |
| Is the garage door open? Turn off the lights downstairs. Fix this automation. | ha-mcp |
| How did the heating use change since last winter? Which sensors stopped reporting? What was unusual last week? | xomtra |
| Why is the bedroom cold today? | both: ha-mcp for now, xomtra for the usual week and the history |

What the other server says about ha-mcp is as of December 2026; check
[its documentation](https://github.com/homeassistant-ai/ha-mcp) for the current state.

## 1. Install both

1. Install xomtra and connect your AI client to it as usual: [add-on](home-assistant-addon.md)
   or [Docker Compose](docker.md) with [local access](local-access.md).
2. Install ha-mcp by its own guide (Home Assistant integration, app or Docker) and add
   it to the same client by its setup wizard. Nothing in xomtra changes for it.

Both servers then appear in the client side by side:

- **Claude Desktop:** the extension `xomtra.mcpb` from xomtra's admin pages, plus
  ha-mcp as its guide says.
- **Claude Code:** add each under its own name, for example

  ```bash
  claude mcp add --transport http xomtra https://<local-host>/mcp \
    --header "Authorization: Bearer xmt_..."
  # then ha-mcp by its setup wizard, under the name ha-mcp
  claude mcp list   # shows both
  ```

  The add-on's address is `http://<ha-host>:8000/mcp`.
- **claude.ai:** xomtra only with Docker Compose reachable from the internet
  ([Claude connector](claude-connector.md)); the xomtra add-on cannot be reached from
  claude.ai. ha-mcp has its own ways for remote access.

## 2. Tell them apart

- The client shows which server a tool belongs to. ha-mcp names its tools `ha_…`
  (for example `ha_get_state`, `ha_get_history`, `ha_call_service`). xomtra's tools are
  `search_catalog`, `describe_entity`, `get_timeseries`, `query_sql`, `get_findings`,
  `get_weekly_summary`, `list_views`, `whoami`, `server_info` and `ha_overview`, which
  despite its prefix is xomtra's: counts from the registries in xomtra's lake
  ([MCP tools](mcp-tools.md)).
- For more than the last days ask for xomtra explicitly at first ("in xomtra, …"):
  ha-mcp and the built-in server read history from Home Assistant, whose recorder keeps
  10 days of states by default, and have no analyses of their own.
- xomtra's values can be a few minutes old (the live stream is written every 5
  minutes); for the state of this moment the client should ask ha-mcp.
- Many tools fill the model's context. ha-mcp lists 87 tools; clients that load
  tools on demand (tool search) cope with that better. Switch off a server you do not
  need for a conversation.

## 3. What does not carry over

- **Read only is xomtra's alone.** xomtra has no tool that changes anything, but in
  the same conversation the model can still switch devices through ha-mcp. If you want
  a conversation that only reads, turn on ha-mcp's read-only mode, or switch ha-mcp off
  for it.
- **xomtra's roles and hiding stop at xomtra.** The role *Reader* does not see
  people, locations, cameras, locks, alarms and state attributes, but only in xomtra's
  tools ([MCP tools](mcp-tools.md#roles-and-policy)). ha-mcp shows what its Home
  Assistant user may see.
- **xomtra's answering guidelines** (for example no conclusions about a person's
  presence, sleep or health unless asked) come with xomtra's tool descriptions and
  results. They do not govern what the model does with ha-mcp.
- **Audit:** xomtra writes its own calls into its audit log. Calls to ha-mcp are not
  there.
- **Data:** what either server returns goes to the AI provider under your account. A
  token of xomtra (`xmt_…`) and a token of ha-mcp or Home Assistant are separate:
  revoking one does not revoke the other.

## 4. Load on Home Assistant

xomtra reads Home Assistant once into its own lake and answers from there, so AI
questions about history do not query the database of Home Assistant. Questions to
ha-mcp go to Home Assistant directly. The limits of xomtra itself are in
[known limitations](../known-limitations.md).
