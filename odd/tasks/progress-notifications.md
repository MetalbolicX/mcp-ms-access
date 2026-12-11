# ODD Feature: Progress notifications for long operations (C4)

Report MCP progress from long-running tools so clients can show it. Branch
`feat/progress-notifications`, stacked on `feat/read-resources` (`21380e2`). Third of four
features (B2, D1, C4, C1; `odd/tasks/output-schema.md` L1).

## Specs

- S1: one shared helper reports progress from the synchronous tool code (tools run in a worker
  thread) to the client: it forwards `(progress, total, message)` to the request's
  `Context.report_progress` on the server's event loop and returns once it is sent. When the call
  carries no progress token, or there is no request context (CLI, direct calls, tests), it does
  nothing. A failure while sending progress never fails or changes the tool's result.
- S2: `transfer_data` (`mcp_tools/migration.py`) reports progress once per table it transfers,
  with `total` = number of tables and a message naming the table, using the per-table loop that
  already sets `job.progress` (`application/migration.py:577-579`, `:606`). Its result envelope is
  unchanged.
- S3: adding progress changes no published tool contract: every tool's `inputSchema`, `title`,
  `annotations` and `outputSchema` in `tools/list` stay byte-identical (the context parameter is not
  an argument). Calls without a progress token behave exactly as today.
- S4 (docs): `docs/02-contracts.md` says which tools report progress and that the rest do not;
  `docs/mcp-protocol-upgrades.md` marks C4 applied for `transfer_data`, listing the other candidates
  (export_data, documentation pipeline, maintenance_backup, salvage) as not done.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1-S4 | worker, test-first, one commit; native review (Risk: item 4) | `9a09836`, review-cfe39f6860e0bc75 approved |

Risk: item 4 (crossing from the worker thread to the event loop).

## Log

- L1 (user): C4 chosen among the later candidates (see `odd/tasks/output-schema.md` L1); parent
  scoped it to `transfer_data` first, the best fit with an existing per-table loop.
- L2 Exploration facts (explore agent): all tools are sync and run via `anyio.to_thread.run_sync`
  (`mcp/server/mcpserver/utilities/func_metadata.py:149-164`); a `Context`-annotated parameter is
  injected for sync tools too (`utilities/context_injection.py:14-39`, `tools/base.py:88-90`);
  `Context.report_progress` is async and a no-op without a progress token
  (`mcpserver/context.py:120-131`, `server/session.py:426-434`). No sync wrapper exists in the SDK;
  `anyio.from_thread.run` is the inferred route (not observed in SDK docs).
- L3 Evidence (worker + parent): helper `mcp_tools/_progress.py` crosses the worker thread to the
  loop with `anyio.from_thread.run(ctx.report_progress, ...)`, observed working from a real
  in-memory client call (sync tools run in `anyio.to_thread.run_sync`,
  `mcp/server/mcpserver/utilities/func_metadata.py:164`). No-op without context or
  `_meta.progressToken`; send failures swallowed. Numbering 1-based: progress 1..N, total N,
  message `Transferred <table> (<i>/<N>)`. `tools/list` digest of all 131 tools unchanged
  (`14c50dbd...0160e`). Parent fixed the B2 guard test `test_input_schema_matches_the_plain_argument_schema`
  to skip the SDK-injected Context parameter the same way `Tool.from_function` does. Unit 2763 passed,
  3 skipped; ruff clean; pyright 0.
- L4 Pre-existing defect found (not fixed, out of scope, reported to the user): `TransferDataParams`
  defaults `connection_string`/`connection_ref` to `""` (`models/migration.py:76-77`) and the tools
  forward both (`mcp_tools/migration.py:114-115`, `:167-168`), while
  `_resolve_connect_arg` treats both non-None as ambiguous (`application/migration.py:179`), so
  `transfer_data` and `upload_schema` refuse every call with "Ambiguous: both connection_ref and
  connection_string are set". C4 tests stub `_resolve_connect_arg`.
- L5 Native review of T1 `9a09836` (risk lens, escalated item 4): review-cfe39f6860e0bc75 approved
  and acknowledged, no findings.
- L6 (user: "Fix it next, before C1"): the L4 defect is fixed on `fix/migration-connection-ambiguity`:
  the two tools pass an unset connection field as `None`. Tests
  `tests/unit/test_migration_connection_resolution.py` (RED 8 failed / 4 passed on the old code,
  GREEN after); `test_mcp_migration.py` expectation updated from `""` to `None`. Unit 2775 passed,
  3 skipped.
- L7 Native review of the fix `12732e6` (risk lens, escalated item 2): review-c9ede9cec322f34a approved
  and acknowledged, no findings.
