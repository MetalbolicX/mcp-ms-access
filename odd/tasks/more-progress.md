# ODD Feature: Progress reporting for the remaining long operations

Extend C4 progress (`odd/tasks/progress-notifications.md`, helper `mcp_tools/_progress.py`) to the
other long-running tools. Branch `feat/more-progress` from main `02825de`.

## Specs

- S1 (shared rules, every tool below): progress goes through the existing `progress_callback(ctx)`
  helper and a plain `on_progress` callback threaded into the application layer (no MCP import
  there), exactly as `transfer_data` does. Numbering is 1-based and monotonic; `total` is given when
  it is known before the loop starts and omitted otherwise. Calls without a progress token send
  nothing and behave exactly as today; a progress send failure never changes a result. Each tool's
  result envelope is unchanged.
- S2 `export_data`: one notification per exported batch of rows (at most one per 1000 rows, plus a
  final one), progress = rows written so far, total = row count when known, message
  `Exported <n> rows`.
- S3 `maintenance_backup`: progress over the bytes copied/hashed (at most about 20 notifications per
  file, plus a final one), total = file size in bytes; then one notification per pruned backup if
  pruning runs.
- S4 `maintenance_salvage_database`: one notification per table processed, total = number of
  tables, message naming the table.
- S5 documentation pipeline (`documentation_inspect`, `documentation_render`,
  `documentation_save`): one notification per object (table, query, form, report, module) or per
  output section where the loop runs in the server process. Where the work runs in a child worker
  process, report only what the server process can observe without new inter-process plumbing
  (for example one notification when each stage starts and finishes) and record that limit in the
  Log; do not add IPC for progress.
- S8 (user: "Fix it in this feature"): `maintenance_backup` and `maintenance_discard_dev_copy`
  return `backup_path`/`manifest_path` as strings, so the tools report their result instead of
  failing with `TypeError: Object of type WindowsPath is not JSON serializable` after the work is
  done.
- S6: the published contract is unchanged: `tools/list` digest
  `14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e` for the `full` profile, the C1
  gated set (75) and C4 behavior stay as they are.
- S7 (docs, parent): `docs/02-contracts.md` "MCP progress notifications" lists every tool that
  reports progress and its unit; `docs/mcp-protocol-upgrades.md` C4 lists them as applied.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1-S4, S6 | worker A (export, backup, salvage), test-first, one commit | `93b1220`, review-36ff2eb287ffb00b approved |
| T2 | S1, S5, S6 | worker B (documentation pipeline), test-first, one commit | `f9797d7`, review-ad1466294647e98b approved |
| T3 | S7 | parent, docs, one commit | this commit |
| T4 | S8 | parent inline, test-first, one commit | `008c877`, review not due (medium, under budget) |

Risk: item 4 (worker thread to event loop, reused helper); the C4 helper is unchanged.

## Log

- L1 (user, verbatim): "Go for the progress reporting" (remaining C4 candidates: export_data, the
  documentation pipeline, maintenance_backup, maintenance_salvage_database).
- L2 Earlier exploration (line numbers may have moved): export row loop
  `application/db_export.py:176-178`; backup sha256 chunk loop `application/maintenance.py:181-184`
  and prune loop `:214-225`; salvage per-table loop `application/maintenance.py:620-628`;
  documentation per-table inspect loop `documentation_inspect.py:803`, render loops
  `documentation_render.py:160,186,214,508`; documentation child worker
  `documentation_worker.py:288-293` via `documentation_runtime.py:230-248`.
- L3 T2 (worker B): render reports per section (plan built first, same Markdown bytes; it now
  evaluates the app-logic section before the others, so error order on malformed evidence could
  differ); save reports 2 stages; inspect reports 3 server-side stages, its per-object loop runs in
  the child worker (`documentation_worker.py:302` -> `documentation_inspect.py:803`), no IPC added.
- L4 T1 (worker A, resumed once with `application/database.py` added to its surfaces for the
  `DatabaseUseCases.export_data` hop): CSV every 1000 rows plus final, JSON/xlsx once; backup bytes
  (~20 steps) then prunes on one monotonic scale; salvage per table after the DAO copy returns
  (post-hoc, not live). `_progress.progress_callback` types `total` as a required int, so
  `core._progress_sink` routes an unknown total to `report_progress` (`_progress.py` unchanged).
  First round's RED was observed in memory against HEAD sources, not as a pytest run; the export
  tool tests in the second round had an observed pytest RED.
- L5 (user: "Fix it in this feature"): T4 `008c877`. The same raw-`Path` defect was also in
  `discard_dev_copy` (`application/maintenance.py:430`); fixed with its own test. RED for both:
  `TypeError: Object of type WindowsPath is not JSON serializable` (observed against the old file).
  Worker A's `_serializable_results` test shim removed.
- L6 Parent full suite over both parts: 2 failed, 2866 passed. `tests/unit/test_odbc_inspection_port.py` replaces
  `run_documentation_inspection` with fakes that pin its exact keyword arguments; T2 added
  `on_progress`, so the fakes raised inside the tool. Fakes updated to accept it, and the first
  pins `on_progress=None` for a direct call (no MCP context). Worker B had not run that module.
- L7 After the fake fix `0c05609`: unit 2868 passed, 3 skipped; ruff clean; pyright 0 (parent run).
  Native reviews per code commit (risk lens; the first attempt was interrupted with no lineage):
  `f9797d7` review-ad1466294647e98b approved, `93b1220` review-36ff2eb287ffb00b approved, both
  escalated item 4 and without findings; `008c877` assessed not due (medium, under budget).
