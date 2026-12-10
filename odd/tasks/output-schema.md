# ODD Feature: Output schema for every tool (B2)

Publish one shared `outputSchema` for the result envelope on every tool, finishing the structured
output started by B1 (`odd/tasks/protocol-metadata.md`). Branch `feat/output-schema` from main
`c96da37`. First of four features in order B2, D1, C4, C1 (L1).

## Specs

- S1 (user: "One permissive envelope"): every registered tool (131 in the `full` profile) publishes
  the same `outputSchema` in `tools/list`: an object that requires `success` (boolean), allows
  optional `data` (any JSON), `rowcount` (integer) and `error` (string), and allows extra keys. No
  tool's output changes; `get_er_diagram` and `analyze_query` keep their own shapes and still pass.
- S2: a successful call's `structuredContent` still equals the envelope and validates against the
  schema; an error result (`isError: true`) is returned unchanged (the SDK skips validation for it).
  The single text block and `isError` stay exactly as today.
- S3: the schema is attached once, centrally (registry or one shared annotation), not by
  hand-editing a schema per tool; a guard test fails when a registered tool lacks it.
- S4 (docs): `docs/02-contracts.md` describes the output schema; `docs/mcp-protocol-upgrades.md`
  marks B2 applied.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1-S4 | worker, test-first, one commit; native review (Risk: item 3) | `c1f3fde`, review-28e17e0cedae71ec approved |

Risk: item 3 (adds `outputSchema` to the published tool contract; the SDK now validates successful
results, so a non-conforming success would become an error).

## Log

- L1 (user, verbatim): "Lets work on later candidates". Answers: candidates = "B2 output schemas,
  D1 read-only resources, C4 progress notifications, C1 elicitation confirm gate"; push main = "Push
  main now" (pushed `c96da37`); B2 = "One permissive envelope"; D1 = "Encoded file path"; C1 = "Ask
  only if confirm missing". Parent order: B2, D1, C4, C1, one feature each.
- L2 Exploration facts (explore agent): tools are annotated `-> CallToolResult`; SDK 2.3 then
  publishes no outputSchema and skips validation (`mcp/server/mcpserver/utilities/func_metadata.py:416-433`,
  `:204-208`). `Annotated[CallToolResult, Model]` yields a schema and validates non-error
  `structured_content` (`func_metadata.py:419-429`). Shape outliers: `get_er_diagram`
  (`mcp_tools/analysis.py:91-96`), `analyze_query` (`mcp_tools/analysis.py:135`).
- L3 Evidence (worker + parent): schema attached once in `_registry.py` (`ResultEnvelope`,
  `attach_result_envelope` rewrites each tool's return annotation to
  `Annotated[CallToolResult, ResultEnvelope]`; 131 tools, one distinct outputSchema, `required:
  ["success"]`, extra keys allowed, `rowcount`/`error` nullable). inputSchema of every tool unchanged
  (sha256 over all name/inputSchema pairs identical before and after). Parent made the model
  docstring client-facing because it is published as the schema `description`; internal notes moved
  to a comment. Unit 2729 passed, 3 skipped; ruff clean; pyright 0.
- L4 Native review of T1 `c1f3fde` (risk lens, escalated item 3): review-28e17e0cedae71ec approved
  and acknowledged. Advisories (SUGGESTION, follow-ups): R1 the registry mutates each tool's shared
  `__annotations__` in place for the process lifetime (`_registry.py:114-132`); R1
  `attach_result_envelope` silently skips a callable without `__annotations__` (`_registry.py:129-132`,
  unreachable on Python >= 3.10).
