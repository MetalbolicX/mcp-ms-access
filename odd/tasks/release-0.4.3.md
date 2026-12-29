# ODD Feature: Release 0.4.3

Bug-fix release with everything merged since `v0.4.2`. Branch `release/0.4.3` from main `4782bb8`.
The MCP SDK 2.4 upgrade and the DSN-less skill are not part of it.

## Specs

- S1: version `0.4.3` in `pyproject.toml` and `uv.lock`; `--version` and `serverInfo.version` follow it.
- S2: `CHANGELOG.md` has a `0.4.3` section; the user approves it before the tag. Every statement in it is true.
- S3: `docs/release/0.4.3-report.md` with gates G1-G16 as in `docs/release/0.4.2-report.md`.
- S4: G17, with the isolated installed copy through the real MCP server: export all objects of a database, import them
  into an empty one and compare; a failed export keeps the earlier file; compact in all three modes, with the file
  open elsewhere, and with a password-protected database; repair with Access; `create_table` with a key on two
  columns; `create_query` with an `INNER JOIN`; `extract_schema`, `get_system_tables`, `get_migration_status`.
- S5: gates use an isolated tool install; the user's global tool stays at 0.4.2 until the user agrees.
- S6: tag `v0.4.3` only with green gates, approved changelog and green GitHub CI on `main`.

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1, S2 | parent inline | `dbd7fbd` |
| T2 | S3, S4, S5 | worker (gates), parent checks | `baa86e5` |
| T3 | S6 | parent, after user approval | |

## Log

- L1 User: "Dangerous ones first, then the skill (recommended)", released as 0.4.3; "Yes, merge and push
  (recommended)" for `fix/tools-through-server`.
- L2 User: "Approve: merge, push and tag when green (recommended)"; "Fix it in 0.4.3 first (recommended)" for the
  credentials file setting (`e0e49b0`); "Yes, update it (recommended)" for the installed tool.
- L3 Gates ran again on `e0e49b0`: all green.
- Risk: item 5 (release).
