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
- S10 (review R1-overwrite-hash-disclosure, user: "Show a private code instead, then merge"): the
  overwrite question no longer shows the file's SHA-256. It shows a short code derived from the
  fingerprint with a secret key generated once per server run (HMAC-SHA-256), so the code changes when
  the file changes (the SDK still re-asks) but reveals nothing about the file's content and cannot be
  compared across runs. Approval still saves with the real fingerprint, recomputed and checked by the
  server, never taken from the client.

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1-S3, S6-S8 | worker, test-first, one commit; native review (Risk: item 2, credential profile names shown to the client) | `5c1b4e8`, review-f9b93d531295fa99 approved |
| T2 | S4-S8 | worker, test-first, one commit; native review (Risk: item 1, overwriting a file the user approved) | `9eabb56`, review-31607ef08d9c3fc3 approved |
| T4 | S10 | worker (resumed), test-first, one commit; native review (Risk: item 1) | `3aa71e6`, review-2f35fadefe3f125e approved |
| T3 | S9 | docs with each task | `9eabb56` |

## Log

- L1 User request: "Lets work on those C3" (after: "upload_schema and transfer_data could ask which
  database type and which saved connection to use, instead of failing. documentation_save could ask
  before overwriting an existing report.")
- L2 Decisions: connection question "Pick from saved profile names (recommended)"; overwrite "Overwrite
  only if unchanged since the question".
- L3 Evidence: overwrite errors `application/documentation_save.py:93-96` (`overwrite`,
  `expected_fingerprint`); `credentials.list_profiles()` at `credentials.py:496`; confirm gate on
  `Resolve`/`Elicit` in `mcp_tools/_elicitation.py` (feature `odd/tasks/mrtr-confirm.md`).
- L4 Evidence (worker + parent): shared helper `mcp_tools/_questions.py` (`with_questions` declares
  bindings, `apply_questions` adds hidden `Resolve` params at registration); `gate_confirm` now merges
  every inherited marker. Choices are enum string fields, re-validated server-side (unknown -> cancelled).
  Resolver order `question_target_type`, `question_connection_profile`, `ctx` (and `question_overwrite`,
  `ctx`): one `InputRequiredResult` round on `2026-07-28`, one after another on `2025-11-25`. T1 RED 30
  failed (`assert [] == ['target_type']`), GREEN 41; T2 RED 18 failed (`assert 0 == 1`), GREEN 29.
- L5 Parent finding before commit: the first T2 kept question-time fingerprints in a process-wide dict
  keyed by path, so overlapping calls on one path could swap fingerprints and overwrite a file changed
  after the approved question (breaks S5). Fixed statelessly: the question message carries the current
  file SHA-256, and the SDK discards an answer whose rendered question changed (`resolve.py:743-749`
  `_request_digest`, `resolve.py:605-613`), so a changed file is re-asked. Overlap test RED then GREEN
  (30 passed). Parent full suite (own --basetemp) 3020 passed, 3 skipped at `9eabb56`; `5c1b4e8` alone
  2990 passed, 3 skipped in a detached worktree with its own `src` on PYTHONPATH (checked by import
  path; the shared venv imports the main checkout otherwise); ruff clean; pyright 0.
- L6 Reviews: T1 `5c1b4e8` review-f9b93d531295fa99 approved (first attempt cancelled by an interruption
  before START; no lineage lost). Advisories: SUGGESTION R1-enum-metadata-only (enum lives in schema
  metadata; server re-validation is what rejects bad answers; a `Literal` field would not depend on it);
  SUGGESTION R1-profile-names-disclosure (profile names reach any eliciting client, accepted per S3).
  T2 `9eabb56` review-31607ef08d9c3fc3 approved. Advisories: WARNING R1-overwrite-hash-disclosure (the
  question shows the full SHA-256 of any existing file in the allowed doc-write folders before
  approval); SUGGESTION R1-overwrite-truthiness-parity (gate checks `overwrite is True`, the service
  checks truthiness; only reachable with non-boolean input outside the published schema).
- L7 User decision on R1-overwrite-hash-disclosure: "Show a private code instead, then merge" -> S10, T4.
- L8 T4: question shows `(file version <12 hex>)`, the first 48 bits of HMAC-SHA-256 over the file
  fingerprint with a per-process random key; approval still saves with the server-computed fingerprint.
  RED 6 failed (no version code), GREEN 31; parent full suite (own --basetemp) 3021 passed, 3 skipped;
  ruff clean; pyright 0. Review-2f35fadefe3f125e approved. Advisory SUGGESTION
  R1-residual-equality-oracle: within one run equal codes reveal byte-identical files (or a file reverted
  to earlier content); narrower than the old full hash and needed so a changed file is re-asked. Merged
  to main and pushed per the user.
