# Changelog

All notable changes to `ms-access-mcp` are documented here. This project follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses version numbers
that follow the release tags.

## [Unreleased]

### Fixed

- Exporting an object with any of the versioning tools (or the form and report text
  tools) now writes the real Access text for queries, forms, reports, macros and VBA
  modules. Earlier builds used the wrong Access object types, so query, report and
  macro exports could be empty.
- An empty or failed export is now an error. It no longer replaces an existing
  exported file with an empty one. All exports write to a temporary file in the same
  folder, check it is complete, and only then replace the target file; no temporary
  file is left behind. Exporting a name that does not exist is also an error.
- A listing failure is now an error that names the table, relationship or object kind
  that could not be listed, and leaves earlier exported files untouched. A database
  with no relationships still exports successfully with an empty relationship file.
- Exported object names now use one reversible Windows-safe file name encoding, so
  names such as `A/B`, `A_B`, `A B`, `50% off?` and `CON` do not overwrite each other.
  Older exported file names without a `%XX` sequence still import under the same name
  as before.
- `versioning_export_all` now lists every object of each kind and reports the ones it
  could not export in new `failed` (per kind) and `errors` result fields. Form and
  report code modules are no longer exported as standard modules, so importing an
  export tree no longer fails on them.
- `versioning_export_schema_ddl` now writes the tables and relationships of the
  database to `schema/ddl_tables.sql` and `schema/ddl_relationships.sql`. Its
  `ddl_tables` and `ddl_relationships` result fields hold those file paths, as before.
- `versioning_import_all` restores what `versioning_export_all` wrote into an empty
  database, and `versioning_compare` reports no differences after that round trip
  without hiding real duplicate-line changes.
- Importing an object that fails is now an error (`versioning_import_object`), and it
  leaves any existing object with that name unchanged. Replacing a module's code is
  also rolled back when the replacement fails.
- If both the import and the rollback fail, the error now says the import failed, the
  previous version could not be restored, and the object may be damaged. The old text
  is saved to a file inside the allowed folders and its path is named in the error; if
  no allowed folder is available, the error says the backup could not be saved.
- Importing or exporting a report through the text tools now uses the same working
  versioning path as `versioning_export_object` / `versioning_import_object`.
- `create_table` now creates the requested primary key, including keys made of several
  columns in the order given. Unknown key columns return a clear error and leave no
  table behind. Tables without a key and AutoNumber tables keep their previous behavior.
- `create_query` and `save_query` no longer report an error after creating a query. They
  report success only when the query exists; invalid SQL or an
  existing name stays an error and leaves existing queries unchanged.
- A failure to list saved queries before `create_query` is now an error and creates
  nothing. A listing failure after the query was created says the query may have been
  created and could not be checked.
- `maintenance_compact_repair` now works through the MCP server and the CLI. The
  original is never opened by Access or DAO: it is copied to a uniquely named work file,
  which is compacted to a second temporary file and checked (table row counts, linked
  tables, saved queries and format version). Immediately before the atomic replace the
  original is checked again for exclusive availability and the same content hash as when
  it was copied; a database open elsewhere or changed meanwhile is refused and left
  alone. Any failure removes both temporary files and their lock files and leaves the
  original bytes untouched. A very small window remains between that last check and the
  atomic replace. The existing backup, confirmation and allowed-folder checks are kept;
  passwords, encryption, database properties, startup options, relationships, links,
  forms and VBA are preserved. Encrypted compaction no longer forces an old format
  version and refuses a changed header. `stats` reports `original_size` and
  `compacted_size`. All three mode names use DAO's `CompactDatabase`, which rebuilds and
  repairs in one pass (`RepairDatabase` is not supported by ACE DAO). The explicitly
  chosen ODBC backend keeps its clear refusal.
- `maintenance_repair_with_access_cli` now finds Access in the Click-to-Run
  `root\Office16` folder under both Program Files folders and from the `msaccess.exe`
  App Paths registry entry. It runs `msaccess.exe /compact` on a temporary copy so the
  original is never changed, uses a new unique target file, and reports success only
  when that target exists, is not empty and opens. A stale target from an earlier run is
  never accepted, and on timeout only the process it started is ended.
- `get_system_tables`, `extract_schema` and `get_migration_status` now return their data
  through the MCP server instead of failing with "not JSON serializable". Dates are
  returned as ISO 8601 text, and the schema returned by `extract_schema` can be passed
  as-is to `upload_schema` and `transfer_data`.

### Known issues

- An export made with 0.4.2 or earlier imports under a different name if the object's
  name contains `%` followed by two hexadecimal digits, such as `x%2Fy`. Export it again
  with this version first.
- `extract_schema` can return no relationships when the database engine does not allow
  reading them, so a migration based on it creates no foreign keys.
- `create_table` creates the automatic key of an AutoNumber column only when the column
  sets `is_autoincrement`. With only `"type": "AutoNumber"`, name the key in `primary_key`.
- Some form section, report section, report control and VBA procedure tools still fail,
  as do `rename_report`, `delete_report` and `delete_module`.

## [0.4.2] - 2026-12-25

A security and bug-fix release. **Updating is recommended for everyone:** earlier versions
can delete a normal table when asked to unlink it. If you set `ACCESS_MCP_BACKEND`, read
the note about it below first.

### Fixed

- **`unlink_table`, `upsert_linked_table` and `refresh_linked_table` only touch links.**
  `unlink_table` and `upsert_linked_table` deleted a normal table, with its data, when
  given its name. They now refuse and change nothing.
- `upsert_linked_table` keeps the old link until the new one works.
- Through the MCP server, creating and replacing links always failed with "Ambiguous: both
  connect_ref and connect_string are set", and so did refreshing one with a new
  connection. One connection field is now enough.
- `create_linked_table` failed with "Invalid argument" for ODBC links, such as SQL Server
  or PostgreSQL tables, and `get_linked_tables` listed Access system tables and missed
  ODBC links. Both now work.
- A query on a linked table that needs a login, such as a PostgreSQL or SQL Server table
  whose password is not saved, froze the server. It now returns an error that names the
  table. Read such tables in Access for now.
- Links work after the ODBC backend or migration was used in the same server session.
- Refreshing a hidden link keeps it hidden.
- `create_access_database` and `convert_legacy_database` refused every new file with a
  "path not allowed" error. They now create it, still only inside the allowed folders,
  and never replace an existing file.
- `ACCESS_MCP_BACKEND` was ignored when opening a database; only `transfer_data` used it. Data
  and documentation tools now follow `dao` and `odbc`, and an invalid value is an error
  that lists the choices. **If you have it set to `odbc`, those tools now use ODBC**,
  which cannot do everything DAO can, such as creating saved queries. `--backend dao` or
  `odbc` still wins.
- `ACCESS_MCP_BACKEND=com` now behaves like `auto` for `transfer_data` too, instead of failing:
  Access cannot serve the data tools. Form, report, macro and VBA tools always use Access.
- Python code that opens a database with `backend="com"` gets a clear error for CSV and
  JSON exports and `generate_sql`, rather than an internal one.
- Excel exports remove the hidden temporary files that an earlier, interrupted export
  left in the same folder, once they are an hour old.

### Security

- The linked-table tools leave no user name or password in the database file. Refreshing
  or replacing a link that was saved with its password removes it.
- Error messages remove a password in braces completely. One that contained `;` was
  removed only up to the `;`.
- File paths that point to a hidden data stream inside another file (`file.accdb:name`)
  are refused. In 0.4.1, exports could write hidden data into an existing file inside
  the allowed folders that way.

### Known issues

- `maintenance_compact_repair`, `extract_schema` and `get_system_tables` always fail when
  called through the MCP server. They change nothing. Fixes are planned next.

## [0.4.1] - 2026-12-23

A bug-fix release. Exports, migrations and form event procedures had failures that
0.4.0 reported as success or hid. Updating is recommended for everyone who uses them.

### Fixed

- **Exports to a new file.** `export_data` (CSV, JSON and Excel) and `generate_sql`
  refused every output file that did not exist yet with `Output path not allowed`.
  They now create it, still only inside the allowed folders.
- **Excel export.** It never worked: with Access it reported success and wrote
  nothing, and the other backends had no working route. It now works on `auto`,
  `dao`, `odbc` and `com`. On every backend except `com` it uses the optional
  `openpyxl` package (see Changed). Numbers, prices and dates keep their types,
  and text that starts with `=` stays text.
- **Failed exports.** Exporting a table or query that fails, such as a missing table,
  returns an error in every format instead of an empty file. A failed Excel export
  leaves an existing file as it was.
- **`generate_sql` on the `odbc` backend** failed with an internal error. It now writes
  tables, columns, types and primary keys. Foreign keys are left out when the driver
  does not expose them.
- **Migration.** `upload_schema` to SQLite or PostgreSQL failed for every table when
  the schema was read through ODBC (duplicate `PrimaryKey` index), and `transfer_data`
  failed on the default Windows backend.
- **Form event procedures.** `set_control_event_procedure` failed to save the code of a
  form control's new event procedure.
- **Documentation errors.** `documentation_inspect` again says why it refused a path,
  an unknown table or query name, or a wrong database password, instead of showing only
  an error class name.

### Changed

- The Windows installer (`scripts/install.ps1`) now includes `openpyxl`. If you install
  the package by hand and want Excel export, install the `xlsx` extra:
  `pip install "ms-access-mcp[xlsx]"`.
- A successful Excel export replaces the whole target workbook, including any other
  sheets in it, as CSV and JSON exports already did with their files.
- `upload_schema` and `transfer_data` report the real error for each failed table.
- `ms-access-mcp --version` reads the version from the installed package.

### Security

- Migration error messages mask user, server, host and database names, and database
  URLs, in addition to removing passwords.

## [0.4.0] - 2026-12-19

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
