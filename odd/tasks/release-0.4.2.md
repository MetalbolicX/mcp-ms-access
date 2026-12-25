# ODD Feature: Release 0.4.2

Security and bug-fix release with everything merged since `v0.4.1`. Branch `release/0.4.2` from main `2bdf8cb`.
The MCP SDK 2.4 upgrade and the DSN-less skill are not part of it.

## Specs

- S1: version `0.4.2` in `pyproject.toml` and `uv.lock`; `--version` and `serverInfo.version` follow it.
- S2: `CHANGELOG.md` has a `0.4.2` section; the user approves it before the tag.
- S3: `docs/release/0.4.2-report.md` with gates G1-G14 as in `docs/release/0.4.1-report.md`, plus G15: through the
  real MCP server, create `.accdb` and `.mdb` files, convert a Jet 3 file, refuse existing files, refuse
  `file:stream` paths for create, convert and every export format, and open with each `ACCESS_MCP_BACKEND` value.
- S6: G16, the linked-table tools through the real MCP server, with PostgreSQL and SQLite: create, list, read,
  refresh, upsert, unlink; a local table is refused and keeps its rows; no login in the file. The live
  linked-table suite runs with `ACCESS_MCP_TEST_PG_BIN` set.
- S4: gates use an isolated tool install; the user's global tool stays at 0.4.1 until the user agrees.
- S5: tag `v0.4.2` only with green gates, approved changelog and green GitHub CI on `main`.

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1, S2 | parent inline | `c085d3d` |
| T2 | S3, S4, S6 | worker (gates), parent checks | report commit |
| T3 | S5 | parent, after user approval | |

## Log

- L1 User: "Yes, prepare 0.4.2 (recommended)".
- L2 The first gate run was all green on `48f4ae3`, before the link fixes. User: "Yes, hold 0.4.2 for them
  (recommended)". Rebased on `99cc107`; every gate runs again.
- L3 User: `maintenance_compact_repair` is fixed "After 0.4.2 (recommended)"; listed as a known defect.
- L4 The second gate run was RED on `36168b4`: G16 found that the link tools failed through the server; reading a link
  without a login also froze it. Both fixed on main (`fa00e3f`, `2bdf8cb`). Rebased; every gate runs again.
- L5 User: `extract_schema` and `get_system_tables` are fixed "Right after 0.4.2 (recommended)"; known defects.
- L6 Third gate run on `7917838`: G1-G16 all green. User approved the final changelog ("Approve: merge, push, tag when
  all is green") and updating the global tool after the tag ("Yes, update it (recommended)").
- Risk: item 5 (release).
