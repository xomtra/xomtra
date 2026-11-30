Docker (compose) and Home Assistant add-on: nothing to do. On the first start of this
version `secrets-init` (compose) or the add-on generates the password of the new
Postgres role `ducklake_reader` (and, in compose, a read-only key pair of the object
storage), creates the role with `SELECT` on the DuckLake catalog and gives it to the
MCP server. Stored secrets stay as they were; only new lines are added.

Rollback to the previous version: install it as usual. It gives the MCP server the
catalog owner's credentials again and ignores the new role and keys, which stay unused
(the role can be dropped with `DROP ROLE ducklake_reader` after `REVOKE`; it does no
harm).
