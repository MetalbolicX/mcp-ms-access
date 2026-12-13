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
| T1 | S1 | worker, test-first, one commit | |
| T2 | S2-S3 | worker, test-first, one commit; native review (Risk: item 3, shared registration code) | |

## Log

- L1 (user, verbatim): "Do the review suggestions" (the two listed: structured result shares one
  object with the text block; registration edits each tool function's annotations in place).
