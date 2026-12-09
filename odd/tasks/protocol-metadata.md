# ODD Feature: Protocol metadata (low-hanging MCP improvements)

Ship the cheap candidates from `docs/mcp-protocol-upgrades.md`: A1 server version and instructions,
B1 `structuredContent`, A4 display titles, F1/F2 protocol compatibility tests. Branch
`feat/protocol-metadata` from main `8e5ab33`.

## Specs

- S1 (A1): `build_server` constructs `MCPServer("ms-access", version=<installed package version>,
  instructions=INSTRUCTIONS)`. The version comes from `importlib.metadata.version("ms-access-mcp")`
  (currently `0.3.0`), never a hard-coded literal. The `initialize` result reports
  `serverInfo.version == "0.3.0"` and `instructions` equal to this text (approved L2, two claims
  corrected to match the code per the approved plan, L3):

  > Microsoft Access tools for local `.accdb`/`.mdb` databases (Windows only).
  > Read and inspect tools have no side effects. Tools that change a database, its schema or VBA require `confirm=true`; export tools write files without it. Every tool only touches databases and files inside the allowed folders.
  > Prefer the read-only tools first, and open a session when you make several calls against the same database.
  > The available tool set depends on the server profile (core, automation, analysis, ddl, maintenance, migration, versioning, or full for all of them).

  Before wiring it, each claim is checked against the code (confirm gate on every mutating tool,
  allowed-folder enforcement, session tools, profile names). A claim that is false is reported to the
  parent, never silently reworded or wired in false.
- S2 (B1): `to_mcp_result` (`mcp_tools/core.py`) also sets `structured_content=result`. For both
  success and `{success: false}` envelopes, `structuredContent` equals the parsed JSON of the single
  text block; the text block and `is_error` are unchanged.
- S3 (A4): every registered tool (131 across all profiles) gets a `title` derived from its name:
  split on `_`, capitalize each word, and uppercase every word in a fixed acronym set (`SQL`, `VBA`,
  `DDL`, plus any other acronym the 131 names contain). Examples: `execute_raw_sql` ->
  `Execute Raw SQL`, `versioning_export_schema_ddl` -> `Versioning Export Schema DDL`,
  `list_tables` -> `List Tables`. No per-tool override table. Tool names are unchanged. The 5 prompts
  get titles by the same rule.
- S4 (F1/F2): tests only. A client session negotiated through `initialize` (`2025-11-25`) and one
  through `server/discover` (`2026-07-28`) list the same tool names; a tool call result carries
  `resultType: "complete"` on the wire.
- S5 (docs): `docs/mcp-protocol-upgrades.md` marks A1, A2, A4, B1 and F1/F2 as applied and fixes the
  stale "nothing here is implemented" status; `docs/02-contracts.md` documents titles and
  `structuredContent`.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1 | test-first, one commit | `8f04daf` |
| T2 | S2 | test-first, one commit; native review (Risk: item 3, adds a field to consumed results) | `17dd997`, review-a998fc6d0a46de0a approved |
| T3 | S3 | test-first, one commit | `25847c0` |
| T4 | S4 | tests, one commit | `498958d` |
| T5 | S5 | docs, one commit | this commit |

## Log

- L1 (user, verbatim): "Lets start planning the low hanging fruit improvements to implement"
- L2 (user answers): scope = "A1 server version + instructions, B1 structuredContent on results, A4
  display titles, F1/F2 protocol compatibility tests"; titles = "Derived from names"; instructions =
  "I draft, you approve". Parent proposed the acronym-set rule (no per-tool overrides) and the
  instructions text above; user: "Yes, go". The plan said a false claim gets its wording fixed,
  not wired in false.
- L3 (worker claim check): "every mutating tool requires confirm=true" is false for export_data
  (`mcp_tools/core.py:470`) and versioning_export_object/_all/_schema_ddl (`mcp_tools/versioning.py:81,88,102`),
  which write files without `confirm` (output paths still guarded by the allowed folders); the
  profile list omitted `full` (`profiles.py:14`). Parent reworded line 2 and line 4 as quoted in
  S1. Session tools and allowed-folder enforcement confirmed (`application/database.py:140`).
  Acronym set chosen from the 131 names: SQL, VBA, DDL, ER, CLI (`dev` excluded, a clipping).
  `list_tables` (S3 example) is not a registered tool; asserted through `derive_title` only.
  The worker also flagged documentation_inspect as ADDITIVE without side effects; that label is
  intentional (scratch copy with include_app_logic=True, `docs/02-contracts.md`), not a defect.
- L4 Evidence: unit suite 2716 passed, 3 skipped; ruff check clean; pyright 0 errors. Pre-existing
  `ruff format` drift in `tests/unit/test_mcp_registry.py` (fails identically before this work).
  Native review of T2 `17dd997` (risk lens): review-a998fc6d0a46de0a approved and acknowledged.
  Advisory R1 (SUGGESTION): structured_content aliases the caller's dict, so a caller mutating it
  after building the result could diverge from the text block; no call site does today.
- L5 (user: "Do the native review"): whole branch `8e5ab33..22e9558` (12 files, 574 lines, assessed
  medium and not due) reviewed at the user's request, risk lens: review-4a85640626feda4c approved and
  acknowledged. One advisory, the same as T2's R1 (SUGGESTION, `mcp_tools/core.py:55`): use a
  defensive copy for `structured_content` (`json.loads(payload)` or `dict(result)`) so it cannot
  diverge from the text block.
