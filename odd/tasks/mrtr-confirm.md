# ODD Feature: Confirmation prompt on both protocols (C3), list_changed not applicable (C5)

Rebuild the C1 approval question on the SDK's multi round-trip mechanism so it also works on `2026-07-28`.
Branch `feat/mrtr-confirm` from main `26adc63`.

## Specs

- S1 (user: "Confirmation prompt on both protocols (recommended)"): a non-READ_ONLY tool called
  without `confirm` by a client that declared the elicitation capability gets the same approval
  question on both protocols. On `2026-07-28` the call returns `InputRequiredResult` with the
  question and runs as if `confirm=True` when the client retries with approval. On `2025-11-25`
  the question is sent mid-call, as today.
- S2: outcomes stay exactly as in C1. Decline, cancel, or accept without approval returns exactly
  `{"success": false, "error": "Cancelled by the user"}` (`isError: true`) without calling the body.
  Approval only replaces `confirm`; every later gate (write policy, `ACCESS_MCP_ENABLE_VBA_WRITES`,
  `ACCESS_MCP_ALLOW_DOC_WRITE`, allowed folders) still applies.
- S3: the question is asked only when `confirm` is missing (C1 decision "Ask only if confirm
  missing"); `confirm=True` runs with no question, and the same tools as C1 are covered.
- S4: fallback. A client without the elicitation capability, or any failure to ask, gets today's
  confirm error, never `MISSING_REQUIRED_CLIENT_CAPABILITY` or another protocol error.
- S5: the question text, argument redaction and path screening are unchanged from C1.
- S6: the `2025-11-25` 300 s deadline and its single WARNING (tool title + failure kind only) stay.
  On `2026-07-28` the client decides when to answer; the SDK seals `requestState` (600 s TTL) and
  rejects tampered or expired state. Document both.
- S7: published contract unchanged. `tools/list` for the `full` profile keeps digest
  `14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e`; the question parameter never
  appears in any `inputSchema`. The registration wrappers (`attach_result_envelope`, `gate_confirm`,
  `notify_schema_change`) must keep the marker visible to the SDK, which reads the registered
  callable's own type hints (`mcp/server/mcpserver/resolve.py:210`), not `__wrapped__`.
- S8 (user: "Document as not applicable (recommended)"): C5 is not applicable. The tool, prompt and
  resource surface is fixed by `build_server(profile)` and never changes while the server runs;
  operator switches refuse calls instead of hiding tools. `listChanged` is `false` on `2025-11-25`
  and `true` on `2026-07-28` (derived by the SDK from `subscriptions/listen`), and no change notice
  is ever sent. No code for C5.
- S9: docs: `docs/02-contracts.md`, `docs/mcp-protocol-upgrades.md` (C3 applied for the confirmation
  prompt, other C3 flows not done; C5 not applicable).

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1-S7 | worker, test-first, one commit; native review (Risk: item 2, the confirm safety gate) | `ef363d1`, review-af8e76734ff0a6a5 approved |
| T2 | S8, S9 | with T1's docs; C5 docs-only | `ef363d1` |

## Log

- L1 User request: "Lets plan to work on multi steps requests and tool list"
- L2 Decisions: multi-step scope "Confirmation prompt on both protocols (recommended)" (migration
  questions and documentation overwrite question not selected); tool list "Document as not
  applicable (recommended)".
- L3 Evidence (explorer + parent spot check): `Resolve`/`Elicit` at `resolve.py:102,108`; resolvers run
  on the event loop before the body (`tools/base.py:170-176`); resolved parameters are skipped from
  `inputSchema` (`tools/base.py:99-106`, `func_metadata.py:330-336`); missing capability raises
  `MISSING_REQUIRED_CLIENT_CAPABILITY` (`resolve.py:673-707`), so the resolver must check
  `ctx.client_capabilities` and return a plain value to fall back; decline via the
  `ElicitationResult` union form; `requestState` sealed by `RequestStateBoundary`
  (`request_state.py:246-360`, TTL 600 s). Today on `2026-07-28` the C1 gate falls back because
  `elicitation/create` raises `NoBackChannelError` (`_elicitation.py:151-154`). Surface never changes
  after `build_server` (only `add_tool` at `_registry.py:190`; no `notify_*_changed` anywhere).
- L4 Evidence (worker + parent): the gated wrapper's injected `ctx` carries
  `Annotated[<ElicitationResult union> | Context | None, Resolve(resolver)]`; `attach_result_envelope`
  and `notify_schema_change` copy the marker into their own `__annotations__` (`resolve_marker_annotations`).
  The resolver records the real `Context` in a ContextVar because the SDK overwrites `ctx` with the
  outcome; the SDK wraps plain resolver values as accepted (`resolve.py:655`), so no-question calls keep
  `confirm` as passed and still get the real context; resolvers run sequentially in the request task
  (`resolve.py:503`). Old in-body `anyio.from_thread.run` path removed; legacy deadline now bounds the
  async resolver. Changed test: `test_modern_client_without_a_back_channel_falls_back` became
  `test_modern_client_is_asked_through_input_required`. RED `assert 0 == 1` (approve did not run the body
  on 2026-07-28); GREEN 18 new tests, focused 158; parent full suite (own --basetemp) 2949 passed,
  3 skipped; ruff clean; pyright 0. Known limit: on 2026-07-28 a client that declares elicitation but
  whose callback returns an error makes the SDK client raise before retrying; no server fallback there.
- L5 Native review of `ef363d1` (risk, escalated item 2) stopped `managed_assets_outdated`. With the
  user's OK the offered `gentle-ai.exe sync --agent pi` ran and failed: `sync Pi CodeGraph: Pi CodeGraph
  MCP capability probe failed: MCP tools/list: context deadline exceeded`; re-inspect still stops with
  the same reason. No review receipt yet.
- L6 Second sync (user: "Retry the sync once more") exited 0 ("no managed sync actions needed"); START
  then refused `lenses-invalid` (no lineage) with a ~720-character lenses reason, accepted with a shorter
  one. Native review of `e68c264..c7e05dc` (risk, escalated item 2): review-af8e76734ff0a6a5 approved.
  Advisory WARNING R1-modern-callback-error-no-fallback: the 2026-07-28 callback-error case was only in
  this log, while `docs/02-contracts.md` presented every failed ask as falling back; fixed by adding that
  row to the confirm outcomes table (docs-only).
