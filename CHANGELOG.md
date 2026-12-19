# Changelog

All notable changes to `ms-access-mcp` are documented here. This project follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses version numbers
that follow the release tags.

## [0.4.0] - unreleased

This release upgrades the MCP SDK and adds the protocol features it enables, plus
safety hardening for read-only sessions and Trusted Locations.

### Added

- **Tool metadata for MCP clients**: every tool now publishes MCP `ToolAnnotations`
  (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) from a fixed
  set of presets, a display `title` derived from its name, and one shared
  `outputSchema` (the `{success, data, rowcount, error}` result envelope). Every
  result also carries `structuredContent` as a parsed copy of the JSON text block, so
  clients can read results without parsing text. Argument schemas and tool names are
  unchanged.
- **Server metadata**: `initialize` now reports `serverInfo.version` from the installed
  package metadata and a short `instructions` text describing the server, the `confirm`
  gate, allowed folders, sessions and profiles. The server and all prompts publish an
  SVG icon with 48 px and 128 px PNG fallbacks.
- **Cache hints**: on `2026-07-28`, `tools/list`, `prompts/list`, `resources/list` and
  `resources/templates/list` carry `ttlMs=3600000` with `private` scope, and
  `resources/read` carries `ttlMs=0` with `private` scope.
- **Read-only `access://` resources**: `access://db/{path}/tables`,
  `access://db/{path}/tables/{table}` and `access://db/{path}/queries` return the same
  JSON envelopes as `get_tables`, `get_table_schema` and `get_queries` in the `core`
  and `full` profiles. Subscriptions are supported on both protocol paths: legacy
  `resources/subscribe`/`unsubscribe` with `notifications/resources/updated`, and
  `subscriptions/listen` on `2026-07-28`. Only successful schema-changing tool calls
  made through this server notify subscribers.
- **Progress notifications** for long-running tools: `transfer_data`, `export_data`,
  `maintenance_backup`, `maintenance_salvage_database`, `documentation_inspect`,
  `documentation_render` and `documentation_save`. Progress is sent only when the
  caller supplies `params._meta.progressToken`; sending never changes a result.
- **Confirmation prompt**: a write tool called without `confirm=true` now asks the user
  to approve through MCP elicitation instead of failing immediately. On `2025-11-25`
  the server sends `elicitation/create` mid-call; on `2026-07-28` the call returns
  `InputRequiredResult` and resumes with approval. Declining, cancelling or accepting
  without approval returns `{"success": false, "error": "Cancelled by the user"}`
  (`isError: true`) without running the tool. Every write-policy, VBA, doc-write and
  allowed-folder gate still applies after approval.
- **Input questions**: `upload_schema` and `transfer_data` ask for a missing
  `target_type` and for a saved connection profile (profile names only, never
  connection strings). `documentation_save` asks before overwriting an existing report,
  showing the destination path and a short private version code; a file that changes
  before approval is refused and re-asked. Clients without elicitation capability, with
  no request context, or whose legacy ask fails keep the previous error behavior
  (never `MISSING_REQUIRED_CLIENT_CAPABILITY`).

### Changed

- **MCP SDK upgraded from 1.30 to 2.3**. The server supports protocol revisions
  `2025-11-25` (through `initialize`) and `2026-07-28` (through `server/discover`).
  Clients that negotiate `2025-11-25` keep their existing results; the new cache hints
  and `resultType` field appear only on `2026-07-28`.
- **Read-only sessions are enforced more strictly**:
  - Access COM read opens set `AutomationSecurity` to ForceDisable before opening, so
    AutoExec macros and startup-form code do not run during reads (including
    `open_form`/`close_form` and CLI reads without `--allow-write`).
  - `query_data` and `analyze_query` on a read-only session reject non-read SQL with
    `Only SELECT queries are allowed on a read-only connection`; a leading BOM,
    zero-width space or NUL is skipped before classification.
  - Read-only ODBC sessions open the driver handle with `readonly=True`.
  - A reconnect keeps the session's original read intent.
- **Private Access instances**: every Access application activation uses
  `DispatchEx`, including `doctor` probes and the `create_dao_database` Access fallback,
  so the server never attaches to, or quits, an Access window you already have open and
  a read-only setting cannot carry into another session.
- **Trusted Locations matching follows Office rules**: network locations require
  `AllowNetworkLocations`; `%VAR%` expands only in `REG_EXPAND_SZ` values; permissive
  flags are on only for a non-zero number; `AllLocationsDisabled` fails closed for any
  other stored value. `remove` resolves aliases and junctions like `add`.
- Clients that already pass `confirm=true` and all required arguments see no behavior
  change. URL-mode elicitation (C2) and `list_changed` notifications (C5) are not
  applicable to this stdio server.

### Fixed

- `upload_schema` and `transfer_data` no longer report `Ambiguous` when one of
  `connection_string` / `connection_ref` is unset; the unset field is passed as `None`.
- `maintenance_backup` and `maintenance_discard_dev_copy` return their paths
  (`backup_path`, `manifest_path`, `dev_path`) as strings instead of `Path` objects,
  so the tools report their result instead of failing with a JSON serialization error
  after the work is done.
- A schema-changing call that names no database path now notifies every open database's
  subscribers instead of only one.
- Trusted Locations read/write/delete failures are clean errors (`Error:` on stderr,
  exit 1) with no traceback; `add` claims a key create-only, verifies the write and
  deletes a key it created only when writing its values fails.
- The overwrite question shows a private version code instead of the file's content
  SHA-256, and choice answers are validated against the offered choices.

### Security

- Read-only Access COM opens disable startup code, and all read-only SQL paths reject
  writes that arrive as SQL text.
- Every Access session and diagnostic probe uses a private Access instance, preventing
  a read-only setting from leaking into a later write session or closing a user's
  Access window.
- **Trusted Locations writes remain CLI-only and HKCU-only** (`--yes` required);
  `add` refuses UNC paths, drive roots, `%TEMP%`, Downloads, profile roots, paths
  outside `ACCESS_MCP_ALLOWED_DIRS` and policy-disabled states, and writes with an
  unreadable or unconfirmable registry key fail closed.
