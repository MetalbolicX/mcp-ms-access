# MCP Protocol Upgrades — Candidate Improvements

Status: candidate list. Applied so far: A1, A2, A3, A4, B1, B2, C1, C3 (confirmation
prompt, migration input questions and documentation overwrite question), C4 (for
`transfer_data`), D1, D2, F3 and the F1/F2 compatibility check (marked
**Applied** below); C2 and C5 are documented **Not applicable** below; everything else is
still a candidate.

Written after upgrading the Python MCP SDK from `1.30.0` to `2.3.0` and reviewing the
protocol revisions `2025-11-25` and `2026-07-28`.

## Where the server stands today

| Surface | Current state | Evidence |
|---|---|---|
| SDK | `mcp 2.3.0` (Python SDK) | `pyproject.toml:9` |
| Negotiated protocol | `2025-11-25` | stdio `initialize` handshake |
| Modern protocol | `2026-07-28` supported by the SDK (`server/discover`), not yet negotiated by our clients | `mcp_types.version` |
| Tools | 21 core + profile-gated profiles, registered via `mcp.add_tool(fn, name=..., description=...)` | `mcp_tools/_registry.py:22` |
| Tool metadata | `annotations` and `title` on every tool (A2, A4); no tool `icons`; one shared `output_schema` (B2) | `mcp_tools/_registry.py` |
| Prompts | 5, registered via `mcp.add_prompt(Prompt(...))`; all share the three icons (A3) | `mcp_tools/prompts.py` |
| Resources | 3 read-only schema resource templates (`access://db/{path}/…`) in `core`/`full` (D1), with schema-change subscriptions (D2) and cache hints (F3); no static resources | `mcp_tools/resources.py`, `mcp_tools/_subscriptions.py`, `server.py` `build_server` |
| Server metadata | `serverInfo.version` from package metadata, an `instructions` text (A1) and `serverInfo.icons` (A3) | `server.py` `build_server`, `icons.py` |
| Client interaction | one `Context` parameter (`transfer_data`) used for progress, plus the confirm gate and missing-input/overwrite questions in registration wrappers on both protocol paths (`resolve`/`Elicit`); no `list_changed` (C5 not applicable) | `mcp_tools/migration.py` `transfer_data`, `mcp_tools/_progress.py`, `mcp_tools/_elicitation.py`, `mcp_tools/_questions.py` |

Protocol references: `2025-11-25` changelog (icons SEP-973, URL-mode elicitation
SEP-1036, sampling-with-tools SEP-1577, experimental tasks SEP-1686, JSON Schema
2020-12 SEP-1613) and `2026-07-28` changelog (stateless core SEP-2567, multi
round-trip requests SEP-2322, cache hints SEP-2549, extensions SEP-2133, header
routing SEP-2243, deprecations SEP-2577).

---

## A. Metadata and discoverability — cheap, no behavior change

### A1. Server version and instructions — **Applied**
Done in `server.py` (`INSTRUCTIONS`, `importlib.metadata` version); see `docs/02-contracts.md`.

`MCPServer("ms-access", lifespan=lifespan)` reports `serverInfo.version = ""`.
Passing `version=__version__` and a short `instructions=` string gives clients a
human-readable orientation of the tool surface ("read-only by default, write tools
require `confirm=true`").

SDK: `MCPServer(name, title=..., description=..., instructions=..., website_url=..., icons=..., version=...)`.

### A2. Tool annotations — **Applied**
Done with four presets in `mcp_tools/_registry.py`; see `docs/02-contracts.md`.

`mcp.add_tool` accepts `annotations=ToolAnnotations(...)` with
`read_only_hint`, `destructive_hint`, `idempotent_hint`, `open_world_hint`, `title`.
The codebase already splits read tools from write tools with a `confirm` gate
(`mcp_tools/core.py` module docstring), so the hints can be derived mechanically
from the existing registry instead of hand-maintained.

Value: clients can auto-approve read-only introspection calls and hold destructive
DDL/VBA/macro tools for explicit approval.

### A3. Icons — **Applied**
Done in `src/ms_access_mcp/icons.py`: the SVG plus the 48 px and 128 px PNG fallbacks
are loaded from the packaged assets at runtime and passed as base64 `data:` URIs to
`MCPServer(icons=...)` in `build_server` and to every `Prompt(icons=...)` in
`mcp_tools/prompts.py`; see "MCP icons" in `docs/02-contracts.md`. Tools carry no
icons, so `tools/list` is unchanged.

`2025-11-25` added icon metadata for tools, resources, resource templates and
prompts. `add_tool(icons=[Icon(src=..., mime_type=..., sizes=...)])`, `Prompt(icons=...)`,
`MCPServer(icons=...)`.

### A4. Titles — **Applied**
Derived from names with an acronym set (`derive_title`), tools and prompts.

`add_tool(title=...)` and `Prompt(title=...)` — separate from the machine name, which
this project treats as a contract (verbatim oracle names). No renaming, just a
display label.

---

## B. Structured results

### B1. `structuredContent` on the result envelope — **Applied**
Done in `to_mcp_result`; the matching `outputSchema` is B2 (applied below).

Every tool funnels through `to_mcp_result()` (`mcp_tools/core.py:33`), which
currently emits a single `TextContent` holding `json.dumps(result)`. Adding
`structured_content=result` to that `CallToolResult` gives clients a parsed
payload without changing the text block, so nothing regresses for text-only clients.

### B2. `outputSchema` via typed returns — **Applied**
Done in `mcp_tools/_registry.py`: one shared `ResultEnvelope` model attached as
`Annotated[CallToolResult, ResultEnvelope]` by `register_tools` for every tool of every
profile; see `docs/02-contracts.md`.

`add_tool(structured_output=True)` (or a typed return annotation) makes the SDK
publish a JSON Schema and structured output for the tool. The choice made here is the
shared envelope rather than per-tool schemas: `success` (boolean) is the only required
key, `data`/`rowcount`/`error` are optional and `additionalProperties: true` lets tools
with their own shapes (`get_er_diagram`, `analyze_query`) keep them. The SDK validates
`structuredContent` of successful calls against it and skips `isError` results, and
`tools/list` `inputSchema` is unchanged.

---

## C. Client interaction (new in `2025-11-25` and `2026-07-28`)

### C1. Elicitation for the `confirm` gate — **Applied**
Done in `mcp_tools/_elicitation.py` and one line of `mcp_tools/_registry.py`; see
"MCP confirm gate and elicitation" in `docs/02-contracts.md`.

Write tools required the caller to pass `confirm=true`. With `ctx.elicit()` the server
now asks the user directly when the call arrives without it. What was applied:

- **One central wrapper, no tool body touched.** `register_tools` registers
  `gate_confirm`'s wrapper instead of the bare function for every tool whose annotation
  is not `READ_ONLY` and whose signature takes `confirm`: 75 of the 131 tools of the
  `full` profile. Read-only tools that merely accept `confirm` (`get_er_diagram`,
  `is_connected`, `get_migration_status`, `get_forms`, …) never ask.
- **One required boolean.** The request carries `{"approve": boolean}`. The message
  names the display title and the database path and abbreviates the other arguments;
  credential-named values (`connection_string`, `connection_ref`, any key containing
  `password`/`pwd`/`secret`/`token`) are replaced, never echoed.
- **Three outcomes.** Accept + approve runs the tool once with `confirm=True`, and every
  later gate (write policy, `ACCESS_MCP_ENABLE_VBA_WRITES`,
  `ACCESS_MCP_ALLOW_DOC_WRITE`, allowed folders) still applies. Decline, cancel or
  accept without approval returns exactly
  `{"success": false, "error": "Cancelled by the user"}` (`isError: true`) without
  calling the body.
- **Falls back to today's behavior.** No declared elicitation capability, no request
  context, or a failed legacy `elicitation/create` leaves the call exactly as it was, so
  the caller gets the existing confirm error (never
  `MISSING_REQUIRED_CLIENT_CAPABILITY`). A modern `2026-07-28` client is now asked through
  C3 instead of falling back (the `NoBackChannelError` fallback is gone).
- **The published contract did not move.** The wrapper publishes the wrapped signature
  (the SDK reads `inspect.signature`, which follows `__wrapped__`, and its injected
  `ctx` is excluded by `skip_names`), so `tools/list` for the `full` profile is
  byte-identical to the pre-C1 baseline (`tests/unit/test_elicitation_confirm.py` pins
  the digest).
- **Verified through a real client.** An in-memory `mcp.client.Client` with an
  `elicitation_callback` drives the accept/decline/cancel/approve=false outcomes on both
  protocol paths; the capability is checked with `ctx.client_capabilities` before asking,
  and the legacy path keeps its 300 s deadline and single WARNING.

### C2. URL-mode elicitation for linked databases — **Not applicable**
`2025-11-25` added URL-mode elicitation (SEP-1036) for flows that must leave the
client — e.g. authorizing the MySQL/PostgreSQL side of a migration
(`backends/migration/`). `ctx.elicit_url(...)`.

Not applied, by decision. URL mode sends the user to a web page outside the client and
returns only whether they agreed to open it (`AcceptedUrlElicitation` carries no data,
`mcp/server/elicitation.py`); it exists for entering secrets or signing in where the
model cannot see them. It does not fit this server:

- **There is no page to send the user to.** The server runs over stdio only
  (`server.py`, `cli.py` `mcp`), and `tests/unit/test_architecture_boundaries.py`
  forbids web-server dependencies (starlette, uvicorn, fastapi). Collecting a password
  through URL mode would need a new local listener that writes the credential store, a
  separate security feature.
- **Credentials already stay out of the client.** Migration and linked-table tools resolve
  connections from named profiles server-side, hard-reject literal passwords in connection
  strings (`application/migration.py`, `application/database.py`), and tell the user to
  run `ms-access-mcp credentials profile set --name <name>` locally.
- **The modern protocol removes it.** `2026-07-28` defines no server-to-client requests, so
  `elicitation/create` in URL mode, `notifications/elicitation/complete` and
  `URLElicitationRequiredError` (`-32042`) are gone there (`mcp_types/methods.py`); a
  `Resolve` marker supports form mode only. Anything built now would work only for
  `2025-11-25` clients.

The only flow that fits without hosting a page is a link to the database vendor's own
documentation after an authentication error, which adds little over the existing CLI
advice. Revisit if the server gains an HTTP transport or an OAuth-based connection (for
example Azure AD for SQL Server).

### C3. Multi round-trip requests (MRTR, `2026-07-28`) — **Applied** (confirmation, migration questions, overwrite question)
Done in `mcp_tools/_elicitation.py` and `mcp_tools/_questions.py` (`Resolve`/`Elicit`; see
"MCP confirm gate and elicitation" and "MCP input questions (C3 follow-ups)" in
`docs/02-contracts.md`). SEP-2322 introduces `InputRequiredResult` /
`inputRequests` so a server can pause a tool call and resume it after the client supplies
input. The confirm gate now uses the SDK's `Resolve(fn)`/`Elicit(message, schema)`
resolver on both protocols: on `2026-07-28` the call returns `InputRequiredResult` with
the same `approve` question and resumes as if `confirm=True` when the client retries with
approval; on `2025-11-25` the resolver asks mid-call as before. The wrapper carries the
`Resolve` marker in its own `__annotations__` (the SDK reads the registered callable's
hints, not `__wrapped__`), and the registration wrappers preserve it. Decline, cancel or
approve=false still returns exactly `{"success": false, "error": "Cancelled by the
user"}` without calling the body; a client without elicitation capability still gets
today's confirm error. The 300 s deadline and single WARNING remain on the legacy path;
on `2026-07-28` the client decides when to answer and the SDK seals `requestState`
(600 s TTL), rejecting tampered or expired state. The full-profile `tools/list` digest is
unchanged.

C3 also covers the two follow-up flows (`odd/tasks/mrtr-questions.md` S1-S9):
`upload_schema` and `transfer_data` ask for a missing `target_type` (fixed choice of the
supported target types) and for a missing connection as a choice among saved profile names
(the answer becomes `connection_ref`; only names are shown, never connection strings, and no
profiles means today's `connection_string is required` error). `documentation_save` asks
`Overwrite <path>? (current file SHA-256 <full hex>)` when the destination exists and no
`overwrite` was supplied; it computes the destination SHA-256 for every question rendering
and on approval saves with `overwrite=True` plus that fingerprint. On `2026-07-28` the
fingerprint is part of the question message, so the SDK question digest pins it: a file
changed between the question and the retry changes the question and the old approval is
discarded and re-asked in a new `InputRequiredResult` round; a change after acceptance is
refused by the save service as today. On `2025-11-25` the one request keeps the fingerprint
locally and a change after the question is refused with today's stale-fingerprint error.
The doc-write switch and allowed folders are checked before asking,
so a call those checks would refuse never asks the overwrite question; decline, cancel,
approve=false and unknown choice values return the same `Cancelled by the user` envelope
without running the body, and missing capability, no request context or a failed legacy ask
falls back to today's exact error without `MISSING_REQUIRED_CLIENT_CAPABILITY`. When a
confirm prompt and these questions are both needed, `2026-07-28` batches the independent
resolvers into one `InputRequiredResult` round and `2025-11-25` asks them one after another;
one cancelled answer cancels the call. Every wrapper preserves all `Resolve` markers in the
registered callable's own `__annotations__`, so the full-profile `tools/list` digest stays
unchanged and no question parameter appears in any `inputSchema`.

### C4. Progress notifications — **Applied** (eight long-running tools)
Done for `transfer_data` in `mcp_tools/migration.py` through one shared helper,
`mcp_tools/_progress.py`; see "MCP progress notifications" in `docs/02-contracts.md`.

`ctx.report_progress(...)` is the practical replacement for the removed experimental
tasks API (see E1) until the tasks extension ships. What was applied:

- One helper for every future tool: `report_progress(ctx, progress, total, message)`
  and `progress_callback(ctx)` (returns `None` when nothing can be reported).
- The thread hop: sync tools run on an AnyIO worker thread
  (`anyio.to_thread.run_sync`, `mcp/server/mcpserver/utilities/func_metadata.py`
  `call_fn`), so the helper uses `anyio.from_thread.run(ctx.report_progress, ...)`,
  which is valid because `to_thread.run_sync` started that thread, and blocks until the
  notification is sent. Verified with a real in-memory client call, not by reasoning.
- `transfer_data` reports once per transferred table: 1-based, `total` = number of
  tables, message naming the table. The application layer takes a plain
  `on_progress: Callable[[int, int, str], None] | None` (default `None`), so it never
  imports MCP and its other callers are unchanged.
- Sending never fails the tool (S1), and no published contract changed (S3: the
  `Context` parameter is injected and excluded from `inputSchema`; `tools/list` is
  byte-identical).

Extended (`odd/tasks/more-progress.md`) with the same helper to `export_data`,
`maintenance_backup`, `maintenance_salvage_database`, `documentation_render`,
`documentation_save` and `documentation_inspect`; units and limits per tool are in
`docs/02-contracts.md`. Limits: `documentation_inspect` reports only the stages the
server process sees (its per-object loop runs in the child worker; no IPC was added),
and salvage reports each table after the DAO copy returns its report. An unknown
`total` (export with no adapter row count) is sent without `total`.

### C5. `list_changed` notifications — **Not applicable**
The tool, prompt and resource surface is fixed by `build_server(profile)` and never
changes while the server runs; operator switches refuse calls instead of hiding tools.
`listChanged` is `false` on `2025-11-25` and `true` on `2026-07-28` (derived by the SDK
from `subscriptions/listen`), and no change notice is ever sent. No code for C5.

---

## D. Resources

A read-only Access database is a natural resource, and resources are the surface that
supports caching, templating and subscription. D1 and D2 are applied; F3 is applied
under F below.

### D1. Static and templated resources — **Applied**
Three read-only templates in `mcp_tools/resources.py`, registered by `build_server`
wherever the core read tools are present (`core` and `full`): `access://db/{path}/tables`,
`access://db/{path}/tables/{table}` and `access://db/{path}/queries`. `{path}` and
`{table}` are RFC 3986 percent-encoded single segments (`quote(value, safe="")`), so a
Windows path (`:` and `\`) or a UNC path stays one segment, and the SDK's template
matcher decodes it once. Each body is the `{success, data, rowcount}` envelope of the
matching `get_tables`/`get_table_schema`/`get_queries` tool, produced by the same core
functions — same allowed-folder guard, read-only open, per-read session close. A failed
envelope is raised as `ResourceError`, so the client receives the tool's own error text.
Guard tests: `tests/unit/test_mcp_resources.py`. See "MCP resources" in
`docs/02-contracts.md`.

### D2. Schema resource subscriptions — **Applied**
Schema resource subscriptions are served on both protocol paths: legacy
`resources/subscribe`/`resources/unsubscribe` with per-client-connection state and
`notifications/resources/updated` on `2025-11-25`, and `subscriptions/listen` through
`Context.notify_resource_updated` on `2026-07-28`. Subscriptions are validated against
the three D1 templates without opening any database; only successful schema-changing
tool calls made through this server notify (including raw SQL only for DDL), and
changes made outside this server are not detected. Sending is best effort from the tool
worker thread and never changes the tool result. See "MCP resource subscriptions" in
`docs/02-contracts.md`; guard tests: `tests/unit/test_resource_subscriptions.py`.

---

## E. Long-running work — blocked upstream

### E1. Tasks: not adoptable yet
The experimental tasks API was **removed** in SDK 2.0 (it was `mcp.*.experimental`;
`mcp.server.experimental` no longer exists in 2.3.0). Tasks now live in the
`io.modelcontextprotocol/tasks` extension (SEP-2663, `tasks/get`, `tasks/update`,
`tasks/cancel`), and the Python SDK 2.3.0 does **not** implement it.

Action: do not design against tasks yet. Track the extension, and use C4
(progress notifications) meanwhile.

---

## F. Protocol modernization

### F1. `server/discover` and `2026-07-28` — **Checked**
`tests/unit/test_protocol_compat.py` pins the same tool list on both paths.

The SDK serves both revisions from one server: `2025-11-25` through the
`initialize` handshake and `2026-07-28` through the `server/discover` probe. Our
clients currently negotiate `2025-11-25`. Worth an explicit compatibility check
that both paths behave identically for a stdio leaf server.

### F2. `resultType` on results — **Checked**
The `2026-07-28` path carries `resultType: "complete"` (same test module); the
`2025-11-25` path omits it by design.

`2026-07-28` requires a `resultType` discriminator on results; the SDK emits it
automatically (`CallToolResult.result_type` defaults to `"complete"`). No work
beyond verifying that older clients ignore it.

### F3. Cache hints — **Applied**
`build_server` passes `MCPServer(cache_hints=...)` so `tools/list`, `prompts/list`,
`resources/list` and `resources/templates/list` carry `ttlMs=3600000` with `private`
scope, and `resources/read` carries `ttlMs=0` with `private` scope. Only the
`2026-07-28` path sees the fields; `2025-11-25` results are unchanged. See "MCP cache
hints" in `docs/02-contracts.md`; `tests/unit/test_cache_hints.py`.

### F4. Extensions framework
SEP-2133 lets a server publish a named bundle of methods. Useful only if another
MCP server needs to consume this one; not for a leaf server.

---

## G. Deprecated — do not adopt

| Feature | Status | Note |
|---|---|---|
| Sampling | Deprecated in `2026-07-28` (SEP-2577) | Even the tool-calling variant added in `2025-11-25` (SEP-1577) is on the way out; call LLM providers directly instead. |
| Roots | Deprecated in `2026-07-28` (SEP-2577) | Not used today; keep it that way. |
| Logging (`logging/setLevel`) | Deprecated in `2026-07-28` (SEP-2577) | Keep logging to stderr — the server deliberately avoids stdout. |
| Protocol-level sessions / `Mcp-Session-Id` | Removed in `2026-07-28` (SEP-2567) | HTTP-only concern; the stdio server never used it. Its own state must live behind server-minted handles, which is how the session registry already works. |
| Experimental tasks API | Removed in SDK 2.0 | See E1. |

---

## H. Applied in the SDK 2.x migration

| Change | Where |
|---|---|
| `FastMCP` → `MCPServer`, `mcp.server.fastmcp` → `mcp.server.mcpserver` | 10 modules under `src/ms_access_mcp/` |
| `mcp.server.fastmcp.prompts` → `mcp.server.mcpserver.prompts` | `mcp_tools/prompts.py:8-9` |
| `CallToolResult(isError=...)` → `is_error=...` (Python attribute; the JSON-RPC wire field stays `isError`) | `mcp_tools/core.py:50` and 14 test modules |
| `mcp.server.fastmcp` now raises `ModuleNotFoundError` by design | `mcp/server/fastmcp.py` in 2.3.0 |

Not changed, verified as compatible: `add_tool(fn, name=, description=)`,
`add_prompt(Prompt(...))`, `lifespan=`, `run()` with the stdio transport, and
returning a `CallToolResult` from a tool function.
