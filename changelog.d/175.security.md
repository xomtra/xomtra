The MCP server can no longer write the lake, also without DuckDB's read-only mode: it
signs in to the DuckLake catalog as the role `ducklake_reader` (`SELECT` only) and, in
compose, to the object storage with an identity that may only read and list (ADR 107
point 2). The catalog owner's password and the write keys of the object storage are no
longer in its secrets file.
