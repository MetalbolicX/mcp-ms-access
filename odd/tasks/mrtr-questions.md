# ODD Feature: Migration and documentation-overwrite questions (C3 follow-ups)

Ask the user for missing migration inputs and before overwriting a documentation report, on both protocols.
Branch `feat/mrtr-questions` from main `ba8a67c`.

## Specs

- S1 (user: "Lets work on those C3"): `upload_schema` and `transfer_data` ask instead of failing when
  an input is missing, on both protocols (same mechanism as the confirmation prompt: `Resolve`/`Elicit`,
  `2025-11-25` mid-call with the 300 s deadline, `2026-07-28` `InputRequiredResult` then retry).
  Today's errors: `"target_type is required"` and `"connection_string is required"`
  (`mcp_tools/migration.py:106,109,161,164`).
- S2: missing `target_type` -> one question offering the supported target types as a fixed choice list.
- S3 (user: "Pick from saved profile names (recommended)"): no `connection_string` and no
  `connection_ref` -> one question offering the saved profile names (`credentials.list_profiles()`); the
  answer becomes `connection_ref`. Only profile names are shown, never connection strings or any
  credential. No profiles saved -> no question, today's error. A literal connection string is never asked
  for.
- S4: `documentation_save` with an existing destination and no `overwrite` -> one question naming the
  destination path ("Overwrite <path>?").
- S5 (user: "Overwrite only if unchanged since the question"): when the server asks, it computes the
  destination SHA-256 at question time; approval saves with `overwrite=True` and that fingerprint, so a
  file that changed before the write is refused exactly as today. `ACCESS_MCP_ALLOW_DOC_WRITE`, the
  allowed folders and every other check still apply.
- S6: outcomes. Decline / cancel / no approval -> exactly `{"success": false, "error": "Cancelled by
  the user"}` (`isError: true`) without running the body. No elicitation capability, no request context,
  or a failed ask -> no question and today's exact error. Inputs already given -> no question.
- S7: these questions combine with the confirmation prompt: when both are needed, `2026-07-28` asks all
  of them in one `InputRequiredResult` round (the SDK batches independent resolvers) and `2025-11-25`
  asks them one after another; one cancelled answer cancels the call.
- S8: published contract unchanged: `tools/list` for the `full` profile keeps digest
  `14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e`; no question parameter appears in any
  `inputSchema`.
- S9: docs: `docs/02-contracts.md`, `docs/mcp-protocol-upgrades.md` (C3 now covers these flows).

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1-S3, S6-S8 | worker, test-first, one commit; native review (Risk: item 2, credential profile names shown to the client) | |
| T2 | S4-S8 | worker, test-first, one commit; native review (Risk: item 1, overwriting a file the user approved) | |
| T3 | S9 | docs with each task | |

## Log

- L1 User request: "Lets work on those C3" (after: "upload_schema and transfer_data could ask which
  database type and which saved connection to use, instead of failing. documentation_save could ask
  before overwriting an existing report.")
- L2 Decisions: connection question "Pick from saved profile names (recommended)"; overwrite "Overwrite
  only if unchanged since the question".
- L3 Evidence: overwrite errors `application/documentation_save.py:93-96` (`overwrite`,
  `expected_fingerprint`); `credentials.list_profiles()` at `credentials.py:496`; confirm gate on
  `Resolve`/`Elicit` in `mcp_tools/_elicitation.py` (feature `odd/tasks/mrtr-confirm.md`).
