Home Assistant add-on: the MCP server and the admin GUI run as their own users (uid
10003 and 10004, as in compose), every service reads only its own secrets, and the
services no longer inherit the container's environment (no `S6_KEEP_ENV`). The MCP
server gets neither the Supervisor's token nor the Postgres superuser password nor the
admin keys, and cannot read them from files or from other processes (ADR 107). The MCP
server refuses to start when it can read another service's secrets file.
