# ODD Feature: Ask the user when confirm is missing (C1 elicitation)

Let write tools ask the human through MCP elicitation instead of failing when `confirm` was not
passed. Branch `feat/elicitation-confirm` from main `0cacaf9`. Last of four features (B2, D1, C4,
C1; `odd/tasks/output-schema.md` L1).

## Specs

- S1 (user: "Ask only if confirm missing"): a call that passes `confirm=true` runs exactly as
  today, with no question asked.
- S2 (user: "All write tools"): the gate applies to every registered tool whose annotation is not
  `READ_ONLY` and that has a `confirm` parameter. Read-only tools that merely accept `confirm`
  (for example `get_er_diagram`, `is_connected`) never ask.
- S3: when such a tool is called without `confirm=true` and the client declared the elicitation
  capability, the server sends one elicitation whose message names the tool's display title, the
  database path when the call has one, and the call's other arguments (values abbreviated, and
  never a connection string, password or other credential value). Accept with approval -> the tool
  runs once as if `confirm=true` had been passed; every existing check after the gate still applies
  (write policy, `ACCESS_MCP_ENABLE_VBA_WRITES`, `ACCESS_MCP_ALLOW_DOC_WRITE`, allowed folders).
- S4: decline, cancel, or accept without approval -> the call returns
  `{"success": false, "error": "Cancelled by the user"}` (`isError: true`) and the tool body never
  runs.
- S5: when the client did not declare elicitation, there is no request context, or sending the
  elicitation fails, the tool runs unchanged with `confirm` as passed, so the caller gets exactly
  today's result (the existing confirm error). Nothing in this path asks or blocks.
- S6: the published contract is unchanged: every tool's `inputSchema`, `title`, `annotations` and
  `outputSchema` in `tools/list` stay byte-identical, and `confirm` keeps its current default.
- S7 (docs): `docs/02-contracts.md` and `docs/03-safety-and-configuration.md` describe the gate
  (which tools, the three outcomes, the fallback); `docs/mcp-protocol-upgrades.md` marks C1
  applied.

- S8 (review note 1): the elicitation has a deadline, `ELICITATION_TIMEOUT_SECONDS = 300` in
  `mcp_tools/_elicitation.py`. When the client has not answered by then, the gate stops waiting and
  takes the S5 fallback (the tool runs with `confirm` as passed, so the caller gets today's confirm
  error); the tool's worker thread is released.
- S9 (review note 2): the `path` argument in the elicitation message goes through the same
  credential screening as every other argument (a value matching `contains_credential` shows as
  `<redacted>`); an ordinary database path is still shown, abbreviated as before.
- S10 (review note 3): when the gate cannot ask because sending the elicitation failed or timed out,
  it logs one WARNING on the module logger naming the tool and the failure kind (exception type or
  "timeout"), never the argument values. A client that simply lacks the capability is not logged.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1-S7 | worker, test-first, one commit; native review (Risk: item 2) | `37cc117`, review-6ba9122483ad4817 approved |
| T2 | S8-S10 | worker, test-first, one commit; native review (Risk: item 2) | `3e2b6b8`, review-524443e13bff147a approved |

Risk: item 2 (changes how a safety gate is satisfied).

## Log

- L1 (user): C1 = "Ask only if confirm missing" (`odd/tasks/output-schema.md` L1). Scope = "All
  write tools". Parent design accepted with the scope answer: one central wrapper at registration;
  decline/cancel -> "Cancelled by the user"; no capability -> today's behavior.
- L2 Exploration facts (explore agent): `confirm` is enforced per tool (early returns in
  `mcp_tools/core.py:290`, `automation.py:800`, `:855`, `analysis.py:250`) and centrally by
  `WritePolicy.require_acknowledgment` (`safety.py:85-92`, ~26 call sites). SDK 2.3
  `async Context.elicit(message, schema)` (`mcp/server/mcpserver/context.py:196-226`) returns
  Accepted/Declined/Cancelled; it does not check the client capability itself; capability via
  `ctx.client_capabilities` (`context.py:326-333`, pattern in `resolve.py:684-688`). Sync tools run
  in a worker thread; `anyio.from_thread.run` reaches the loop (proved in C4,
  `mcp_tools/_progress.py`). The registry already rewrites each tool centrally
  (`attach_result_envelope`, `mcp_tools/_registry.py`) and SDK-injected `Context` params stay out
  of `inputSchema`.
- L3 Evidence (worker + parent): central wrapper `gate_confirm` in `mcp_tools/_elicitation.py`,
  applied by `register_tools` to non-READ_ONLY tools with a `confirm` parameter: 75 of 131 tools
  (110 take `confirm`, 35 of those are READ_ONLY). `tools/list` digest unchanged
  (`14c50dbd...0160e`). Route: capability check on `ctx.client_capabilities`, then
  `anyio.from_thread.run(ctx.elicit, message, ApprovalRequest)` with one required boolean `approve`;
  observed with a real in-memory client with an elicitation callback. Context still forwarded to
  `transfer_data` (C4 progress tests pass). Message redacts `connection_string`, `connection_ref`
  and keys containing password/pwd/secret/token at any depth, plus strings matching
  `contains_credential`; values cut at 60 chars. Known boundary: under the `2026-07-28` protocol the
  SDK has no server-to-client requests (`NoBackChannelError`), so those clients get today's confirm
  error (S5). Parent read the wrapper and the four outcomes. Unit 2796 passed, 3 skipped; ruff
  clean; pyright 0.
- L4 Native review of T1 `37cc117` (risk lens, escalated item 2; first attempt interrupted with no
  lineage, and the checkout had been switched to `main` from outside the session -- parent switched
  back, nothing lost): review-6ba9122483ad4817 approved and acknowledged. Parent reran the unit suite:
  2796 passed, 3 skipped; ruff clean; pyright 0. Advisories (follow-ups):
  WARNING R1-elicit-no-timeout (`_elicitation.py:121`): no deadline on the elicitation, so a client
  that declares the capability and never answers holds the tool's worker thread, where the baseline
  returned the confirm error at once.
  WARNING R1-path-redaction-gap (`_elicitation.py:159`): `path` is only abbreviated, not passed
  through `_sanitize`/`contains_credential` like the other arguments.
  SUGGESTION R1-silent-gate-degradation (`_elicitation.py:122-124`): elicitation failures are logged
  only at DEBUG.
- L5 (user): "Fix notes 1-3 first, then merge and push" -- S8-S10, task T2; then merge and push.
- L6 T2 evidence (worker, resumed after a session shutdown cancelled the first run at RED; parent
  reran the suite): deadline enforced loop-side (`_elicit_under_deadline`, `anyio.fail_after`, called
  through `anyio.from_thread.run`); RED was a 25 s hang on an unanswered elicitation. After a 0.2 s
  timeout the call returns the confirm error in under 5 s and a second approved call on the same
  client runs. `path` screened like other values. One WARNING per send failure/timeout with title and
  kind only. Unit 2804 passed, 3 skipped; ruff clean; pyright 0.
- L7 Native review of T2 `3e2b6b8` (risk lens, escalated item 2): review-524443e13bff147a approved
  and acknowledged, no findings. Merged to main and pushed per L5.
