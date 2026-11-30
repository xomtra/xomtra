Home Assistant add-on: nothing to do. On the first start of this version the add-on
moves the MCP server's OAuth state from `/data/home/fastmcp` to `/data/mcp/fastmcp`,
gives `/data/mcp` and `/data/admin` to the new users and makes the directories of the
lake writable for the group `xomtra` (setgid, mode 2775), so that the admin GUI can
still wipe the lake.

Rollback to the previous version: install it as usual (restore the backup taken before
the update, or reinstall the previous version). It runs every service as `xomtra` again
and reads the secrets from `/data/secrets.env`, which this version keeps unchanged. MCP
clients that signed in with Home Assistant (OAuth) may have to connect again, because
the previous version does not find its state in `/data/mcp`; personal tokens keep
working.
