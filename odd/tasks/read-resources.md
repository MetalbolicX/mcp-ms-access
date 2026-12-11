# ODD Feature: Read-only MCP resources for Access databases (D1)

Expose database schema as MCP resource templates so clients read tables, columns and queries without
spending tool calls. Branch `feat/read-resources`, stacked on `feat/output-schema` (`89435d7`).
Second of four features (B2, D1, C4, C1; `odd/tasks/output-schema.md` L1).

## Specs

- S1 (user: "Encoded file path"): resource URIs name a database by its file path, percent-encoded
  as one URI segment (RFC 3986 `quote(path, safe="")`, so `\`, `/`, `:` and spaces are encoded).
  Templates, all `application/json`:
  - `access://db/{path}/tables` -> list of tables (same data as the `get_tables` tool).
  - `access://db/{path}/tables/{table}` -> the table's columns/schema (same data as
    `get_table_schema`).
  - `access://db/{path}/queries` -> list of saved queries with their SQL (same data as
    `get_queries`).
  `{table}` is percent-encoded the same way. Each resource body is the same `{success, data,
  rowcount}` envelope JSON the matching tool returns.
- S2 (safety): every read goes through the same path checks as the tools (`is_path_allowed` via
  `DatabaseUseCases.open_database`, `ACCESS_MCP_ALLOWED_DIRS`). A path outside the allowed folders,
  a missing file or a non-Access file yields a resource read error carrying the tool's existing
  error message; it never opens the file. Databases are opened read-only (the read-only intent the
  read tools already use), and the session is closed after each read.
- S3: `resources/templates/list` lists exactly the three templates, with name, title, description
  and mime type, in every profile that already exposes the matching read tools (at least `core`
  and `full`). No static resources and no directory listing are added.
- S4 (docs): `docs/02-contracts.md` documents the URI scheme with an encoding example, the safety
  rules, and the profiles; `docs/mcp-protocol-upgrades.md` marks D1 applied.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1-S4 | worker, test-first, one commit; native review (Risk: item 2) | `d5bd970`, review-45f9966eef7aedd2 approved |

Risk: item 2 (a new read path into databases must keep the allowed-folder guard).

## Log

- L1 (user): D1 = "Encoded file path" (see `odd/tasks/output-schema.md` L1 for the full answer set).
- L2 Exploration facts (explore agent): SDK 2.3 `@server.resource(uri, name=, title=, description=,
  mime_type=)` makes a template when the URI has `{}` (`mcp/server/mcpserver/server.py:788-937`);
  sync handlers run in a worker thread (`resources/templates.py:229`). No database id exists:
  connections are names inside one use case (`application/database.py:273-280`). Read use cases:
  `get_tables` `database.py:310`, `get_table_schema` `:372`, `get_queries` `:445`; central path
  check `is_path_allowed` at `database.py:140`.
- L3 Evidence (worker + parent): the three read tools and the resources share one read path,
  `_read_use_case_envelope` in `mcp_tools/core.py` (fresh `_new_db(readonly=True)`, central
  `is_path_allowed`, session closed by `_close_per_call_sessions`). Templates exempt `path`/`table`
  from the SDK's `ResourceSecurity` absolute-path rejection (it refused every database path); the
  allowed-folder guard replaces it. The SDK decodes template parameters once
  (`mcp/shared/uri_template.py`), so handlers do not unquote again. Parent probes through the
  public client: empty path -> `Not connected` (fresh use case, no fallthrough to another
  connection); `%20` -> `Path not allowed:  `; `..%5C..%5CWindows%5Cwin.ini` -> `Path not allowed:
  ..\..\Windows\win.ini`. Unit 2746 passed, 3 skipped; ruff clean; pyright 0. Not covered: a
  real missing or non-Access file (needs Access COM).
- L4 Native review of T1 `d5bd970` (risk lens, escalated item 2; first attempt cancelled by a
  disconnect with no lineage, rerun): review-45f9966eef7aedd2 approved and acknowledged. Advisories
  (WARNING, informational): R1-empty-path-guard-skip (`mcp_tools/core.py:130`, an empty path skips
  `open_database`) -- not a change: the baseline `_open_or_err` also returned early on an empty path
  (`56b6f4a:src/ms_access_mcp/mcp_tools/core.py:80`), and no file is opened (`Not connected`, L3);
  R1-resource-security-exemption (`mcp_tools/resources.py:42`) -- keep the exemption scoped to these
  three templates and the allowed-folder guard on every open path.
