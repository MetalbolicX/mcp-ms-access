# ODD Feature: Apply the open review suggestions (B1 aliasing, B2 annotation mutation)

Branch `fix/review-suggestions` from main `eff7a23`.

## Specs

- S1 (advisory R1-structured-content-aliasing, `odd/tasks/protocol-metadata.md` L4/L5):
  `to_mcp_result` (`mcp_tools/core.py`) publishes a `structuredContent` that is an independent copy
  equal to the parsed JSON of the text block. Mutating the caller's dict after the call changes
  neither the text block nor `structuredContent`. Text block, `isError` and the equality with the
  text block stay as today.
- S2 (advisories R1-envelope-annotation-mutation and R1-envelope-silent-skip,
  `odd/tasks/output-schema.md` L4): registering tools never mutates a tool function's
  `__annotations__` (or the dict it shares with `functools.wraps` inner functions); after
  `build_server(...)`, each `_TOOLS` function's `__annotations__["return"]` is what the module
  declared. A callable the registry cannot attach the result schema to makes registration fail
  loudly instead of publishing the tool without an `outputSchema`.
- S3: the published contract is unchanged: the `tools/list` digest over name, title, inputSchema,
  outputSchema and annotations for the `full` profile stays
  `14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e`; the C1 confirm gate (75 gated
  tools, context forwarding to `transfer_data`) and C4 progress behave exactly as before.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1 | parent inline, test-first, one commit | `ead85ae` |
| T2 | S2-S3 | worker, test-first, one commit; native review (Risk: item 3, shared registration code) | `ad2fbb3`; T1+T2 reviewed together: review-61c0403a539e45c3 approved |

## Log

- L1 (user, verbatim): "Do the review suggestions" (the two listed: structured result shares one
  object with the text block; registration edits each tool function's annotations in place).
- L2 T1 (parent inline): `structured_content=json.loads(payload)`; RED: the structured copy picked up
  a later edit of the caller's dict; GREEN with 56 focused tests.
- L3 T2 evidence (worker; parent reran the suite): `attach_result_envelope` returns a per-tool
  pass-through callable with `__signature__` = the tool's signature with only the return annotation
  replaced, and a fresh `__annotations__` holding only an injected context name (`functools.wraps`
  would otherwise share the original dict); `inspect.signature` honors `__signature__` before
  unwrapping. Raises `ValueError` when no signature can be read. `gate_confirm` re-attaches the
  prepared signature. RED: 131 tools had their declared return annotation rewritten. Digest
  `14c50dbd...0160e` unchanged, C1 gated set 75, C4 progress green. Unit 2810 passed, 3 skipped;
  ruff clean; pyright 0. `tests/unit/test_mcp_registry.py` keeps its pre-existing format drift.
- L4 Native review of `ed2c8ef..ad2fbb3` (T1 and T2 together, risk lens, escalated item 3):
  review-61c0403a539e45c3 approved and acknowledged, no findings.
