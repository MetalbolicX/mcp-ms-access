# ODD Feature: Resource subscriptions and cache hints (D2, F3)

Tell clients when an `access://` schema resource changes, and how long list results stay fresh.
Branch `feat/subscriptions-cache` from main `f1238c2`.

## Specs

- S1 (user: "Only this server's own changes"): when a tool call made through this server changes a
  database's schema and succeeds, the server notifies subscribers of the affected resources for that
  database: `access://db/{path}/tables`, `access://db/{path}/queries`, and
  `access://db/{path}/tables/{table}` for each table it touched (same percent-encoding as D1). No file
  watching, no polling, no background timer.
- S2: which tools count as schema-changing is one explicit, closed set in one place (tables, columns,
  indexes, relationships, saved queries, imports of objects). Tools that run arbitrary SQL
  (`execute_raw_sql`, `execute_sql_script`) notify only when the statement is DDL (CREATE, ALTER,
  DROP). A guard test fails when a non-READ_ONLY tool is in neither the schema-changing set nor an
  explicit "does not change schema" set, so a new write tool cannot be left unclassified.
- S3: a failed or refused call (error envelope, confirm refused, cancelled by the user) sends nothing.
  Reads never notify. A client that did not subscribe receives nothing.
- S4: both protocol paths work: `resources/subscribe`/`resources/unsubscribe` with
  `notifications/resources/updated` on `2025-11-25`, and the `subscriptions/listen` route on
  `2026-07-28` (`Context.notify_resource_updated`). Subscribing to a URI outside the three templates
  is rejected with an error; subscribing never opens the database (no file access, no allowed-folder
  bypass). The server advertises the `resources.subscribe` capability.
- S5: notification sending is best effort, like C4 progress: a failure to send never changes the
  tool's result, and nothing is sent when there is no request context (CLI, direct calls).
- S6 (user: "1 hour", "No caching (0)"): `MCPServer(cache_hints=...)` gives `tools/list`,
  `prompts/list`, `resources/list` and `resources/templates/list` `ttl_ms=3600000` with private scope,
  and `resources/read` `ttl_ms=0` with private scope. Only clients on `2026-07-28` see the fields;
  results on `2025-11-25` are unchanged.
- S7: published contract unchanged: the full-profile `tools/list` digest over name, title,
  inputSchema, outputSchema and annotations stays
  `14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e`; C1 gate (75), C4 progress
  and icons behave as before.
- S8 (docs): `docs/02-contracts.md` describes subscriptions (which tools notify, which URIs, both
  protocol paths, what is not detected: changes made outside this server) and the cache hints;
  `docs/mcp-protocol-upgrades.md` marks D2 and F3 applied.

- S9 (review R1-path-attribution, user: "Fix first, then merge and push"): a schema-changing call
  without a `path` argument notifies every open database (each tracked session's path), never just
  the first one; a call with a `path` notifies only that database.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S6, S7 | worker, test-first, one commit (cache hints) | `51ac884`, review not due (medium, under budget) |
| T3 | S9 | parent inline, test-first, one commit; native review (Risk: item 4) | `b5e91ee`, review-edc07a2f9b3bf0b1 approved |
| T2 | S1-S5, S7, S8 | worker, test-first, one commit; native review (Risk: item 4, notifications from tool worker threads and per-session subscription state) | `df49b13`, review-4d78693c34eb498e approved |

## Log

- L1 (user, verbatim): "Go for resource subscripts and cache, what is it about?" Parent explained
  both. Answers: change source = "Only this server's own changes"; static lists = "1 hour"; schema
  reads = "No caching (0)".
- L2 SDK facts (parent, bounded read): low-level `Server(on_subscribe_resource=...,
  on_unsubscribe_resource=...)` registers `resources/subscribe` and `resources/unsubscribe`
  (`mcp/server/lowlevel/server.py:173-179, 466-467`); `Context.notify_resource_updated(uri)` publishes
  to `subscriptions/listen` subscribers, and older protocols use
  `ctx.session.send_resource_updated(uri)` (`mcp/server/mcpserver/context.py:148-156`);
  `MCPServer(cache_hints: Mapping[CacheableMethod, CacheHint])` (`mcpserver/server.py:183`),
  `CacheHint(ttl_ms, scope)` (`mcp/server/caching.py`), cacheable methods in
  `mcp_types.methods.CACHEABLE_METHODS`. Whether `MCPServer` exposes the subscribe handlers directly
  is not yet checked.
- L3 Evidence (worker + parent): MCPServer has no subscribe parameter; the legacy handlers are added
  on the low-level server (`add_request_handler`, `mcp/server/lowlevel/server.py:484`), which also
  advertises `resources.subscribe`; legacy subscriptions are keyed by the persistent `Connection`
  (the per-request `ServerSession` is a proxy); the modern path uses the SDK's `subscriptions/listen`
  bus. Wrapper `notify_schema_change` runs the tool, returns its result unchanged, and notifies only
  on a success envelope; send errors are swallowed. T1 RED `assert 0 == 3600000`; T2 RED `Method not
  found` on `resources/subscribe`; 50 subscription tests. Parent full suite (own --basetemp): 2929
  passed, 3 skipped; ruff clean; pyright 0. Docs for both parts committed with T2.
- L4 Reviews: `51ac884` assessed not due. `df49b13` review-4d78693c34eb498e (risk, escalated item 4)
  approved. Advisories: WARNING R1-path-attribution (`_subscriptions.py:341-347`): with no `path`
  argument the database is taken from the first tracked session in the global registry, which may not
  be the one the call changed when several are open (parent confirmed in the code). SUGGESTION
  R1-syntactic-subscribe: subscribing accepts any well-formed URI, including paths outside the allowed
  folders (by design, S4; reads still enforce the guard).
- L5 T3 (parent inline): `_database_paths` returns the explicit path, or every open session's path;
  the wrapper notifies the union. RED: with two open databases only one was notified. GREEN 52
  subscription tests; full suite (own --basetemp) 2931 passed, 3 skipped; ruff clean; pyright 0.
- L6 Native review of T3 `b5e91ee` (risk, escalated item 4): review-edc07a2f9b3bf0b1 approved. Advisory
  SUGGESTION R1-fanout-activity-oracle: a client that subscribed to the URI of a database it cannot
  read now also hears about unpathed changes to it (notices carry only the URI, no content; follows
  from the by-design syntactic subscribe). Merged to main and pushed per the user.
