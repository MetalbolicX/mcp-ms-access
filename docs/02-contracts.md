# 02 — Contracts (as-built)

> **As-built snapshot** of the contracts surface (updated 2026-10-08: DAO
> error unification on `fix/dao-error-unification`, operation-path typing on
> `fix/db-op-error-typing`). Describes what
> the code enforces today, with file references. Architecture context lives in
> `docs/01-architecture.md`.

## Result envelope

Kernel result type (`errors.py:37-87`): `Ok(data=None, rowcount=0)` and
`Err(message)` frozen dataclasses sharing `map/bind/fold`; `Result = Ok | Err`
with `ok()/err()` helpers.

| Surface | Rendering | Evidence |
|---|---|---|
| MCP tool | Single `TextContent` with `json.dumps(dict)`; the same dict as `structuredContent`; `is_error = not success` (wire field `isError`). Values that are not plain JSON are converted at this one boundary only: dates and datetimes become ISO 8601 text, dataclasses become their field mapping, and pydantic models become their JSON-mode dump, so plain JSON results stay byte-identical | `mcp_tools/core.py` `to_mcp_result` |
| MCP dict shape | Ok → `{"success": true, "data", "rowcount"}`; Err → `{"success": false, "error"}` | `core.py:54-59` |
| MCP `outputSchema` | One shared, permissive envelope on every tool (131 in the `full` profile): `success` (boolean) required, optional `data` (any JSON), `rowcount` (integer or null, default null), `error` (string or null, default null), `additionalProperties: true` so per-tool shapes still validate; declared once and attached at registration by a per-tool callable, never by editing a tool function | `mcp_tools/_registry.py` `ResultEnvelope` + `attach_result_envelope` in `register_tools` |
| CLI | Same dict shape (JSON or human mode); `format_result` returns exit code 0 (Ok) / 1 (Err) | `cli_format.py:17-42` |

### CLI exit codes

| Code | Meaning | Evidence |
|---|---|---|
| 0 | Ok; also bare `ms-access-mcp` prints help | `cli_format.py:23-42`; `cli.py:1954-1957` |
| 1 | Err envelope; `mcp` with unknown profile; doctor failure | `server.py:149-157`; `doctor.py:425-435` |
| 2 | Missing required arguments; credentials/profile set validation; missing `--yes` for destructive or trust-changing commands (`compact-repair`, `dev-copy-deploy`, `recover`, `trusted-locations add|remove`) | `cli.py:58,94,1031,1018-1055,1134,1148` |

## Error hierarchy and scrubbing

`AccessMcpError` (`errors.py:90-131`) with five subclasses:

| Exception | Trigger | Evidence |
|---|---|---|
| `BackendUnavailableError` | DAO requested off-Windows; COM on Linux; connector lacks migration support | `backends/__init__.py:156,174`; `application/migration.py:54,69,81` |
| `BackendCapabilityMismatchError` | `ACCESS_MCP_BACKEND=odbc` vs COM-only capability; ODBC unsupported ops (incl. `execute_raw_sql`, `execute_script`) | `backends/__init__.py:147,183`; `odbc.py:344-473,526,531` |
| `DaoOperationError` | DAO operation failures raised by the DAO backend at five sites (connect-path and query/mutation paths) with scrubbed messages; typed catch in the adapter lifecycle and the kernel `operation_error` envelope helper yield `Err("DAO operation failed: …")` | `errors.py:102,134-140`; `dao.py:143,178,431,480,851`; `_adapter_lifecycle.py:76-78`; `database.py:48` |
| `AccessObjectNotFoundError` | `"{kind} '{name}' not found"` | `errors.py:112`; `object_kinds.py:214-218` |
| `AccessBackendError` | `"{op} '{name}' failed: {detail}"` | `errors.py:122` |

Backend exceptions surface as `Err(f"Backend unavailable: {e}")` through the
adapter lifecycle (`application/_adapter_lifecycle.py:70-81`); `DaoOperationError`
is the typed exception and yields `Err("DAO operation failed: …")` (`:76-78`).
On the operation path, every application module routes generic handlers
through the kernel helper `operation_error` (`errors.py:134-140`;
`database.py` keeps `_operation_error` as a kernel alias at `:48`): typed
DAO failures are labeled `DAO operation failed:` and **all operation
envelopes are scrubbed at the boundary** — password hygiene no longer
depends on each backend remembering to scrub at raise time. Rewired
2026-10-08 (`fix-kernel-operation-error`): database, versioning, automation,
maintenance, migration, db_admin, db_export. Preserved complex blocks
(reported, not force-rewired): migration transfer job-state updates,
maintenance process-kill/recovery aggregation, analysis structured result
payloads.

**Password scrubbing guarantee.** `strip_password` removes `PWD=`,
`Password=`, `Jet OLEDB:Database Password=` (case-insensitive) and trailing
`;` (`errors.py:10-31`). Applied at DAO/ODBC error boundaries, connect
failures, linked-table and doctor paths (representative: `dao.py:480,851`;
`odbc.py:124,144`; `application/database.py:48-52,212-216`).
**Known hole:** free SQL text cannot be scrubbed (`README.md:104`) — see the
credentials hard-reject rule below.

## Authorization gates

Write safety is layered (checked before any write executes):

1. **Path guard** — `is_path_allowed` rejects UNC (`\\`, `//`) and paths
   outside `ACCESS_MCP_ALLOWED_DIRS` (`safety.py:11-78`).
2. **Write policy** — `WritePolicy` defaults `readonly=True`;
   `require_acknowledgment(op, confirm=False)` returns an error string unless
   `confirm` (`safety.py:77-97`). Checked by every write use case
   (`application/database.py:501-1000` passim; `automation.py:64-66`).
3. **Tool-level confirm** — write cohort tools take `confirm: bool = False`;
   `execute_raw_sql` with `confirm=False` fails immediately with
   `"write policy blocks this; pass confirm=True and enable writes"`
   (`mcp_tools/core.py:270-281`; use case `application/database.py:614-617`).
   The ODBC backend hard-refuses raw SQL regardless (`odbc.py:523-526`).
4. **VBA/macro opt-in** — `ACCESS_MCP_ENABLE_VBA_WRITES` must casefold to
   `1|true|yes` (`application/automation.py:68-76`), default off. Gates 10
   tools (set_vba_code, add/replace_vba_procedure, create/rename/delete_module,
   create/rename/delete_macro, set_control_event_procedure). Does **not** gate
   `run_macro` or form/report design writes.

## Limits and budgets

| Limit | Value | Evidence |
|---|---|---|
| Profile tool budget | 8 profiles must register ≥1 tool; **core ≤ 30** (hard fail); cross-profile warnings | `scripts/tool_budget.py:12,56-87` |
| COM dispatch timeout | 120 s per call (`TimeoutError`) | `backends/dispatcher.py:43,101` |
| Dispatcher shutdown | 15 s join; 5/10 s tasklist/taskkill subprocess timeouts | `dispatcher.py:272,286,305` |
| Query row cap | **None by default** — `limit: int \| None = None`; DAO rewrites `SELECT … TOP {n}` and slices results | `application/database.py:573`; `dao.py:352-362,392-393` |
| Export caps | Sheet name ≤ 31 chars; guarded out-path; **no row cap** | `database.py:1006,1021` |
| Connections | No count cap; reopening disconnects the previous handle | `database.py:108,132-140` |

Session semantics: `connect_access` persists until `disconnect_access`;
other core tools open per-call sessions closed by decorator
(`mcp_tools/core.py:73-97,115-119`).

### Private Access instance

Every `Access.Application` activation goes through
`win32com.client.DispatchEx`, never `Dispatch`: the adapter's open
(`backends/access/__init__.py:153`), doctor's `access_com` probe and `--deep`
check (`doctor.py:78,237`), and the `create_dao_database` fallback taken when
DAO is unavailable (`backends/dispatcher.py:265`). Each call therefore starts
its own instance instead of attaching to a window the user already has open, so
the doctor probe never `Quit()`s the user's Access and the create fallback never
closes the user's database. Plain `Dispatch` stays only for
`DAO.DBEngine.120` and `ADODB.Connection`, which have no window to share.

## CLI command catalogue

`build_parser` (`cli.py:1826-1860`) registers 22 command families. Global
flags: `--db --backend --json --yes --allow-write` (`cli.py:40-46`).

Every `configure` target accepts repeatable `--allow-dir <folder>`. Folders are
resolved to absolute paths and stored as the single `ACCESS_MCP_ALLOWED_DIRS`
value (`;`-joined) in the harness's own shape: `env` for Pi and Claude Code JSON
entries, `environment` for the opencode entry, `--env
ACCESS_MCP_ALLOWED_DIRS=<value>` for `codex mcp add`. This is the only way the
registration satisfies the path guard: the server opens no database until the
variable is set (`safety.allowed_dirs_from_env()` returns `[]`). Without the flag
no `env`/`environment` key is written, so entries registered before the option
existed keep matching. A folder that does not exist exits 1 naming it, with no
write and no harness CLI call. The requested folders join the conflict rule:
differing ones are refused (exit 1) unless `--force`, identical ones are a no-op.
`configure pi` in project scope also writes `+builtin:mcp` and `+builtin:codemode`
into `./.pi/settings.json` (`harness_config.enable_pi_builtins`), because a
`-builtin:<name>` entry there overrides the user's Pi settings.

| Command | Purpose |
|---|---|
| `doctor` | Diagnostics (`--json/--deep`) |
| `configure opencode` | Register/remove opencode client config (`--allow-dir` → entry `environment`) |
| `configure pi` | Register/remove Pi `mcp.json` entry (`--allow-dir` → entry `env`; project scope enables `.pi/settings.json` built-ins) |
| `configure claude` | Register/remove Claude Code entry (project `.mcp.json`; user/local via `claude` CLI; `--allow-dir` → entry `env`) |
| `configure codex` | Register/remove Codex entry (user config only, via `codex mcp add`/`remove`; `--allow-dir` → `--env ACCESS_MCP_ALLOWED_DIRS=<value>`) |
| `credentials` | set/list/remove db passwords; profile set/list/remove connection refs |
| `db` | open/close/list/active connections |
| `tables` `schema` `indexes` `relationships` `stats` `props` | Introspection |
| `queries` `query` | Query CRUD; SELECT with `--param/--limit` |
| `insert` `update` `delete` | Data mutations |
| `ddl` | create/alter/drop table, indexes, relationships |
| `export` | csv/json/xlsx export |
| `links` | Linked tables listing |
| `automation` | forms / reports / macros / vba |
| `versioning` | export/import objects, compare, schema DDL |
| `maintenance` | backup, dev-copy pipeline, compact-repair (safe verified copy; `--yes` required), diagnose, recover, trusted-locations (list/check MCP + CLI; add/remove CLI only, `--yes` required) |
| `mcp` | stdio server with `--profile` |

## MCP tool parameter conventions

- Core tools are **individually typed** (no params dict; `core.py:1-9,9-10`);
  automation-profile tools use `params: dict` + `confirm`
  (`mcp_tools/automation.py:329-333`).
- Database reference is `path: str` (absolute `.accdb`/`.mdb`); the use-case
  layer adds `connection_name="default"`. Linked tables use `connect_ref`;
  migration tools use `connection_ref` (`database.py:573,1094-1122`;
  `migration.py:181+`).
- Representative shapes (`core.py:245-420`):
  - `query_data(path, sql, params: list | None, limit)`
  - `insert_data(path, table, data: dict, confirm)`
  - `update_data(..., where: str | None = None)` — WHERE clause **without**
    the `WHERE` keyword
  - `export_data(path, source, out, format ∈ {csv,json,xlsx}, sheet_name="Sheet1")`
    — xlsx writes to a fresh temporary file beside `out`, verifies the result is
    non-empty, then replaces `out` only on success; a missing or 0-byte result
    returns an error ending `file is empty or missing: <out>` and a failed export
    leaves an existing target (and its other sheets) untouched on failure. On
    success an existing workbook is replaced wholesale by the new single-sheet
    workbook; `sheet_name` is used as the worksheet name. The Access (`com`) route
    uses `DoCmd.TransferSpreadsheet`; every other backend runs the same quoted
    `SELECT` row source as CSV/JSON and streams the workbook with openpyxl in
    write-only mode (optional `xlsx` extra). Without openpyxl the call returns an
    error naming the `xlsx` extra and how to install it, before creating any file.
    Numbers (including `Decimal`, so Currency columns can be summed), dates/times,
    booleans and empty cells keep their workbook types; non-finite numbers, `bytes`
    and any type openpyxl cannot bind are written as text via `str()` (matching CSV
    and JSON's `default=str`), and so are dates before 1899-12-30, which Excel cannot
    show. Time zones are dropped. Excel itself keeps 15 significant digits. Text starting with `=` is
    stored as text, never as a formula. Characters illegal in xlsx return an error
    and clean the staging file instead of leaving a partial workbook; more than
    the 1,048,576-row worksheet limit (header included) returns a clear error.
    Each xlsx export first removes staging files a killed export left in the target
    folder: only the exact `.<name>.<uuid4 hex>.tmp.xlsx` names, unchanged for an hour.
    A `DatabaseUseCases(backend="com")` caller gets an error for csv, json and
    `generate_sql` that names the backends that support them.

## Maintenance compact and repair

- `maintenance_compact_repair` (MCP) and `maintenance compact-repair` (CLI) accept the
  mode names `compact`, `repair` and `compact_and_repair` and keep the result fields
  `path`, `mode`, `output_path` (still `null`) and `stats` (`original_size` and
  `compacted_size` in bytes). They keep the existing pre-flight backup, confirmation and
  allowed-folder checks.
- DAO's `CompactDatabase` is the only compact/repair operation supported by the ACE DAO
  engine (`RepairDatabase` reports that it is not supported for this type of object). It
  rebuilds and repairs in one pass, so all three mode names run the same safe operation;
  the help and tool text say so plainly.
- The original is never opened by Access or DAO and is never written to except by the
  final atomic replace. The tool copies it to a uniquely named work file in the same
  folder, compacts that work copy to a second temporary file, and checks the result
  against the work copy (local table row counts, linked tables, saved queries and format
  version).
- Immediately before the replace the original is checked again: it must not be open
  elsewhere and its SHA-256 hash must still match the copied content. If it is open or
  changed, the tool refuses with a clear message and leaves it alone. A very small
  window remains between this final check and the atomic replace: the file is locked
  while its content is checked, and released just before the replace. Any failure (including a failed replace) leaves the original untouched and
  removes both temporary files and any `.laccdb`/`.ldb` lock files belonging to them.
- A database held open by another process or by the server's own cached connection is
  refused with a clear message before anything changes, and a new session works on the
  new file afterwards. Passwords and encryption are preserved (or an encrypted database
  is refused before changes when its password cannot be preserved safely); encrypted
  compaction passes no fixed format version and refuses a changed header. A password is
  never written to an error or result.
- Database properties, startup options, relationships, links, forms and VBA survive the
  round trip without running startup code. The explicitly chosen ODBC backend keeps its
  clear refusal.
- `maintenance_repair_with_access_cli` finds `msaccess.exe` in Program Files (including
  the Click-to-Run `root\Office16` folder) under both Program Files folders, the
  `msaccess.exe` App Paths registry entry and PATH. It runs `/compact` on a temporary
  copy, never changes the original, uses a new unique target name, and reports success
  only when that target exists, is non-empty and opens. On timeout it ends only the
  process it started.

## Versioning exports, imports and schema DDL

The versioning tools keep a text copy of the database's forms, reports, macros,
queries and standard VBA modules, and write table and relationship DDL.

- `versioning_export_object` writes the real Access text for forms, reports,
  macros, queries and standard modules. A missing name, an empty export or a
  failed export returns an error and leaves any earlier exported file with the
  same name untouched. The file is written to a temporary file in the same folder,
  checked, then moved into place; no temporary file is left behind.
- `versioning_export_all` writes the same files under `forms/`, `reports/`,
  `macros/`, `queries/` and `modules/`. It lists every exported object in
  `exported`, and reports failures in `failed` (the object names per kind) and
  `errors` (one message per failure). Form and report code modules are not
  exported as standard modules. Writing UTF-16 files with a BOM is unchanged.
  All exports use the same temporary-file-then-replace write.
- A listing failure while exporting an object tree or schema DDL returns an error
  naming the kind that could not be listed and leaves earlier exported files
  untouched. A database with no relationships is still a successful export with an
  empty relationships file.
- Exported object names use a reversible Windows-safe encoding: characters Windows
  allows stay as they are, while forbidden characters and `%` become `%XX`, with
  trailing dots or spaces and reserved device names handled too. `import_all` and
  `compare` decode the names. Older exported file names without a valid `%XX`
  sequence still import under the same name as before.
- `versioning_export_schema_ddl` writes `schema/ddl_tables.sql` and
  `schema/ddl_relationships.sql`. The result fields `ddl_tables` and
  `ddl_relationships` hold those file paths, and `tables_exported` /
  `relationships_exported` count what was written.
- `versioning_import_all` restores an export tree into an empty database;
  `versioning_compare` reports no new, missing or changed objects after that round
  trip, normalizing only metadata Access regenerates on import (form/report
  checksums and the duplicate `NoSaveCTIWhenDisabled` property line, and a query's
  `PublishToWeb` marker).
- `versioning_import_object` returns an error when Access cannot import the file.
  A failed import leaves an existing object with that name as it was; replacing an
  existing module's code is rolled back if the replacement fails.
- If restoring the old object also fails, the error says the import failed, the
  previous version could not be restored, and the object may be damaged. The old text
  is saved to a file inside the allowed folders and that path is named in the error;
  if there is no allowed folder, the error says the backup could not be saved.
- The form and report text export/import tools use the same versioning path.

## Tables, saved queries and migration results

- `create_table` creates the requested primary key, including a key of several
  columns in the order given (column `primary_key: true` flags or a `primary_key`
  list of column names). Unknown key columns return an error before any table is
  created. Tables without a requested key and AutoNumber tables behave as before.
- `create_query` and `save_query` report success only when the saved query exists.
  Access may reformat its SQL. Invalid SQL and an existing name are errors, and a failed
  call leaves existing queries unchanged and creates nothing new. `save_query` with
  `overwrite=true` updates the existing query.
- `get_system_tables`, `extract_schema` and `get_migration_status` return JSON data
  through the MCP server. Migration timestamps are ISO 8601 text, and the schema
  returned by `extract_schema` can be passed as-is to `upload_schema` and
  `transfer_data`.

## MCP tool annotations

Every tool publishes MCP `ToolAnnotations` in `tools/list` with all four hints
set explicitly (`readOnlyHint`, `destructiveHint`, `idempotentHint`,
`openWorldHint` on the wire). Clients use them to decide what to auto-approve.
They are **advisory**: the `confirm` gates and write policy above still decide
what runs.

Each `_TOOLS` entry is `(fn, description, annotations)`, so a tool cannot be
registered without a classification (`mcp_tools/_registry.py`). The vocabulary
is four presets plus one modifier:

| Preset | read-only | destructive | idempotent | Used for |
|---|---|---|---|---|
| `READ_ONLY` | yes | no | yes | introspection, SELECT, probes, session-only tools |
| `ADDITIVE` | no | no | no | create/insert/add without overwriting |
| `OVERWRITE` | no | yes | yes | set/rename/save, file exports that truncate |
| `DESTRUCTIVE` | no | yes | no | delete/drop, arbitrary SQL, macros, form events, backup pruning |
| `networked(preset)` | — | — | — | same preset with `openWorldHint: true` |

Policy:

- **Worst case.** A tool is labelled by the most dangerous behavior reachable
  on any argument path or side effect. So `export_data`, `generate_sql` and
  `versioning_export_*` are `OVERWRITE` (they truncate their output file);
  `open_form`/`close_form` are `DESTRUCTIVE` (form event code may write; they
  open their session read-only, so startup and form event code are disabled on
  that open, and the label stays as the conservative worst case);
  `documentation_inspect` is `ADDITIVE` (scratch copy with
  `include_app_logic=True`); `maintenance_backup` is `DESTRUCTIVE` (prunes old
  backups).
- **Open world means network only.** Only tools that can reach another server
  are `networked`: `create_linked_table`, `refresh_linked_table`,
  `upsert_linked_table`, `upload_schema`, `transfer_data`. Local `.accdb`/`.mdb`
  files, the local filesystem and `msaccess.exe` are closed world.

Guard tests (`tests/unit/test_mcp_annotations.py`) enumerate the `full` profile
through `build_server` + `list_tools` and fail when a tool lacks a hint, when
the open-world set changes, or when a name contradicts its label (`get`/`list`
tokens, `*_exists` and `is_connected` must be read-only; `delete`, `drop`,
`remove`, `unlink`, `discard`, `execute_raw_sql`, `execute_sql_script` and
`run_macro` must be destructive).

## MCP display titles and server metadata

Every tool and prompt publishes a `title` derived from its name
(`derive_title` in `mcp_tools/_registry.py`): split on `_`, capitalize each
word, and uppercase the words in `ACRONYMS` (`SQL`, `VBA`, `DDL`, `ER`, `CLI`).
So `execute_raw_sql` shows as "Execute Raw SQL". There is no per-tool override;
the name stays the contract and the title is display only. A new acronym in a
tool name goes into `ACRONYMS` (`tests/unit/test_tool_titles.py` pins the rule
for every tool in the `full` profile).

`initialize` reports `serverInfo.version` from the installed package metadata
(`importlib.metadata.version("ms-access-mcp")`) and the `INSTRUCTIONS` text in
`server.py`: what the server is for, the `confirm` gate, the allowed folders,
sessions and profiles (`tests/unit/test_server_metadata.py`).

### MCP icons

The server and all 5 prompts publish the same three icons in this order (`icons.py`
`load_icons()`):

| Order | Packaged file | `src` data URI | `mimeType` | `sizes` |
|---|---|---|---|---|
| 1 | `icon.svg` | `data:image/svg+xml;base64,...` | `image/svg+xml` | `["any"]` |
| 2 | `icon-48.png` | `data:image/png;base64,...` | `image/png` | `["48x48"]` |
| 3 | `icon-128.png` | `data:image/png;base64,...` | `image/png` | `["128x128"]` |

The SVG is the scalable primary icon; the two PNGs are the fixed-size fallback. The
assets live in `src/ms_access_mcp/assets/` and are read at runtime with
`importlib.resources.files("ms_access_mcp") / "assets"` and encoded as base64 data
URIs by `icons.py`; no base64 is pasted into source. Hatchling packages
`src/ms_access_mcp`, so the three files ship in the wheel and loading works from an
installed package, not only the source tree (`odd/tasks/icons.md` S1, S4).

`build_server` passes `icons=load_icons()` to `MCPServer`, so `initialize` reports
them on `serverInfo.icons`; `register_prompts` passes the same list to every
`Prompt(icons=...)`, so `prompts/list` reports them on every prompt. Tools carry no
icons, so the `full`-profile `tools/list` digest
`14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e` is unchanged
(S2).

Safety (`tests/unit/test_icons.py`, S3): the packaged SVG parses as well-formed XML
and has no `<script`, no `on*=` event attribute, no `href`/`xlink:href`, no
`<foreignObject` and no external URL; each PNG starts with the PNG signature and its
`IHDR` width/height match its declared size. The same tests drive a real in-memory
legacy client to compare `initialize` `serverInfo.icons` and every `prompts/list`
entry against the packaged file bytes and to assert tools publish no icons.

### MCP output schema

Every registered tool publishes the same `outputSchema` (spec B2/S1): one object with
`success` (boolean) as its only `required` key, optional `data` (any JSON value),
`rowcount` (integer or `null`, default `null`) and `error` (string or `null`, default
`null`), and `additionalProperties: true` so a tool with its own result shape
(`get_er_diagram` → `nodes`/`edges`/`node_count`/`edge_count`, `analyze_query` →
`statement_type`/`complexity`/`timing`/…) still validates.

The schema is declared once: `ResultEnvelope` (`mcp_tools/_registry.py`) and the return
annotation `Annotated[CallToolResult, ResultEnvelope]`, applied by
`attach_result_envelope` inside `register_tools` for every tool of every profile. No tool
signature carries the annotation by hand, so a new tool inherits the schema from its
`_TOOLS`/`_DOCUMENTATION_TOOLS` entry. Registration registers each tool through its own
pass-through callable whose `__signature__` is the tool's own signature with only the
return annotation replaced (`inspect.signature` reads `__signature__` before it follows
`__wrapped__`). No tool function is edited: a declared tool's `__annotations__` — the same
dict `functools.wraps` shares with the wrappers the profile modules decorate their tools
with — stays exactly as the module wrote it, so two servers built in one process publish
an identical `tools/list`. A callable the registry cannot read a signature for makes
registration raise, rather than publishing the tool without an `outputSchema`.

The SDK derives the published schema from that annotation and now **validates
`structuredContent` of successful results** against it
(`mcp/server/mcpserver/utilities/func_metadata.py`); an `isError` result is returned
unchanged, so the single text block, `isError` and the error envelope are exactly as
before B2. Argument schemas, titles and annotations are unaffected (`tools/list`
`inputSchema` for all 131 tools is byte-identical to the pre-B2 baseline).

Guard tests: `tests/unit/test_output_schema.py` (shared schema on every tool, only
`success` required, extra keys allowed, success/envelope equality through a real
`tools/call`, error result unchanged, the two shape outliers validating, argument schema
unchanged, no declared annotation mutated, two servers publishing the same `tools/list`)
and `tests/unit/test_mcp_registry.py` (one central attachment, no annotation mutation,
idempotent, and a loud failure for a callable that cannot carry the schema).

## MCP resources

Three **resource templates** publish read-only schema, so a client can cache a schema
read instead of spending a tool call (`mcp_tools/resources.py`, D1). They are
registered by `build_server` exactly where the matching read tools are present —
`core` and `full` — and no other profile publishes a resource; there are no static
resources and no directory listing (`tests/unit/test_mcp_resources.py`).

| URI template | Body (JSON) | Same data as |
|---|---|---|
| `access://db/{path}/tables` | `{success, data, rowcount}` — user tables | `get_tables` |
| `access://db/{path}/tables/{table}` | `{success, data, rowcount}` — one table's columns | `get_table_schema` |
| `access://db/{path}/queries` | `{success, data, rowcount}` — saved queries with SQL | `get_queries` |

`mimeType` is `application/json` and every template publishes a `name`
(`database_tables`, `database_table_schema`, `database_queries`) and a `title`
derived by the same `derive_title` rule as tools and prompts.

**URI scheme.** `{path}` is the absolute database file path and `{table}` the table
name, each percent-encoded as **one** URI segment with RFC 3986 `quote(value, safe="")`,
so `\`, `/`, `:` and spaces are all encoded and an encoded value never contains a raw
`/`. Worked example — `access://db/C%3A%5Cdata%5CMy%20Db.accdb/tables`:

```text
C:\data\My Db.accdb  ->  quote(path, safe="")  ->  C%3A%5Cdata%5CMy%20Db.accdb
access://db/C%3A%5Cdata%5CMy%20Db.accdb/tables
```

A UNC path encodes the same way (`\\server\share\My Db.accdb` →
`%5C%5Cserver%5Cshare%5CMy%20Db.accdb`). The SDK's template matcher
(`mcp/shared/uri_template.py`) decodes each extracted value exactly once; the handlers
therefore do **not** decode again, which would corrupt a file name that legitimately
contains a `%xx` sequence (`My Db%41.accdb` → `%2541`, not `A`).

**Safety.** A resource read uses no database path of its own: it calls the same core
functions as the tools (`read_tables_envelope`, `read_table_schema_envelope`,
`read_queries_envelope` in `mcp_tools/core.py`), so the allowed-folder guard
(`is_path_allowed` inside `DatabaseUseCases.open_database`, `ACCESS_MCP_ALLOWED_DIRS`)
applies unchanged, the open is read-only (the same read-only intent the read tools use),
and the per-call session is closed before the read returns. A path outside the allowed
folders — or a UNC/network path, which the guard always refuses — a missing file and a
non-Access file all fail before any open, with the tool's own error text. `{path}` and
`{table}` are exempt from the SDK's default `ResourceSecurity` path checks (which reject
absolute paths outright and would refuse every real database path); the allowed-folder
guard inside the use case is the check that matters.

**Errors.** A successful read returns the tool's envelope JSON verbatim. A failed read
raises `ResourceError` with the envelope's `error` text, which the SDK surfaces to the
client as a `-32603` protocol error whose message is that text — the same message a
`tools/call` would return in its envelope.

### MCP resource subscriptions

The three `access://` resources notify subscribers when a tool call **made through
this server** changes the database schema and succeeds (S1-S5, `mcp_tools/_subscriptions.py`,
`tests/unit/test_resource_subscriptions.py`). No file watching, polling or background
timer exists: changes made outside this server (another process, the Access UI or a
direct file edit) are not detected and send no notification.

**Protocol paths.** Both negotiated paths subscribe to the same three templates:

- `2025-11-25` (`initialize`): `resources/subscribe` and `resources/unsubscribe` are
  served on the low-level server and the server advertises `resources.subscribe`.
  Subscriptions are tracked per legacy client connection (SDK 2.3's `ServerSession` is a
  per-request proxy, so the persistent `Connection` is the session identity) and only
  that subscriber receives `notifications/resources/updated`.
- `2026-07-28` (`server/discover`): `subscriptions/listen` is served by the SDK's
  `InMemorySubscriptionBus`; `Context.notify_resource_updated(uri)` publishes to it and
  each listen stream receives only its requested `resourceSubscriptions` URIs.

**Subscription validation.** A URI must match one of the three templates above with
non-empty `{path}` (and `{table}`) segments. Any other URI — including an empty path or
an extra segment — is rejected with `INVALID_PARAMS` (`Unsupported resource URI: <uri>`)
on both paths. Validation is purely syntactic: subscribing **never opens the database**
and never applies the allowed-folder guard (a syntactically valid URI for a path outside
`ACCESS_MCP_ALLOWED_DIRS` is accepted; reading it later still fails the guard).

**When notifications are sent.** Only after a successful envelope (`success: true` and
not `isError`). A failed call, a confirm refusal, a user cancellation, an error
envelope, a read tool and a data-only write all send nothing. Sending is best effort
from the tool's worker thread (`anyio.from_thread.run`, like progress): a missing request
context (direct/CLI call) or any send failure leaves the tool result byte-identical.

**Which tools notify and which URIs.** Every non-`READ_ONLY` tool is in one closed,
explicit classification in `mcp_tools/_subscriptions.py` (`SCHEMA_CHANGING_TOOLS` or
`NON_SCHEMA_CHANGING_TOOLS`); a guard test fails when a tool is in neither. The database
path comes from the call's `path` argument (or the active tracked connection when there
is no path; `create_access_database` uses `params.path` when supplied).

| Tool group | Notified URIs |
|---|---|
| `create_table`, `alter_table`, `delete_table`, `create_index`, `drop_index`, `create_relationship`, `create_linked_table`, `refresh_linked_table`, `unlink_table`, `upsert_linked_table` | `tables` plus `tables/{table}` for each table named in `params` (`source_table`/`dest_table` for a relationship; the linked table `name`) |
| `delete_relationship` (no table argument) | `tables` only |
| `create_query`, `set_query_sql`, `delete_query`, `save_query` | `queries` |
| `execute_raw_sql`, `execute_sql_script` | `tables` only when the SQL contains a `CREATE`, `ALTER` or `DROP` statement; `SELECT`/`INSERT`/`UPDATE`/`DELETE` notify nothing. The affected table is unknown from DDL text, so only the list resource is notified |
| `versioning_import_object` with `kind=query`, `versioning_import_all` | `queries` |
| `import_form_from_text`, `import_report_from_text` | none (imported objects have no `access://` resource) |
| `create_access_database`, `maintenance_salvage_database` | `tables` and `queries` (whole database surface) |
| All other non-`READ_ONLY` tools (`insert_data`, `update_data`, `delete_data`, `export_data`; automation form/report/macro/VBA writes; maintenance backup/dev-copy/compact/repair/convert; `set_database_property`; versioning exports; `generate_sql`, documentation tools; `upload_schema`, `transfer_data`) | none — explicit `NON_SCHEMA_CHANGING_TOOLS` |

The same percent-encoding as D1 (`quote(value, safe="")`) builds every notified URI.

### MCP cache hints

`build_server` passes `MCPServer(cache_hints=...)` (`server.py`) with the approved
freshness hints (S6, `tests/unit/test_cache_hints.py`):

| Method | `ttlMs` | `cacheScope` |
|---|---|---|
| `tools/list`, `prompts/list`, `resources/list`, `resources/templates/list` | `3600000` (1 hour) | `private` |
| `resources/read` | `0` (no caching) | `private` |

Only clients on `2026-07-28` see `ttlMs`/`cacheScope` in those results; the
`2025-11-25` path omits both fields and its results are unchanged. The `full`-profile
`tools/list` digest stays `14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e`.

## MCP progress notifications

Eight long-running tools report progress (C4 and `odd/tasks/more-progress.md`). Every
other tool reports none — no `Context` parameter, no `notifications/progress`. Numbering is
1-based and monotonic; `total` is sent when it is known before the work starts.

| Tool | Reported | Granularity |
|---|---|---|
| `transfer_data` | yes (C4/S2) | one notification per transferred table, 1-based, `total` = number of tables, message naming the table (e.g. `Transferred Order Details (3/3)`) |
| `export_data` | yes | rows written: CSV and non-Access xlsx stream every 1000 rows plus the final count, JSON and Access-xlsx once at the end; `total` = row count when the adapter reports one, otherwise omitted; message `Exported <n> rows`; a 0-row export sends nothing |
| `maintenance_backup` | yes | bytes hashed over the copied file (about 20 steps plus the final), `total` = file size; then one per pruned backup on the same scale (`total` = size + pruned count); messages `Backed up <n> of <size> bytes`, `Pruned backup <name> (<i>/<n>)` |
| `maintenance_salvage_database` | yes | one per table as its report comes back from the DAO copy (not live within a table), `total` = number of tables, message `Salvaged table <name> (<i>/<n>)` |
| `documentation_render` | yes | one per output section (8 to 11 depending on options), message `Rendered the <section> section (<i>/<n>)` |
| `documentation_save` | yes | two stages: destination validated, report written atomically (`total` = 2) |
| `documentation_inspect` | yes | three stages the server process observes (`total` = 3): Access baseline captured, owned worker ran and was reaped, evidence decoded. The per-object loop runs in the child worker process and reports nothing; no inter-process channel exists for progress |
| all others | no | — |

A caller asks for progress by sending `params._meta.progressToken` on the
`tools/call` (the SDK's in-process client does it with
`call_tool(..., meta={"progressToken": ...}, progress_callback=...)`). Without a token
no notification is sent and the result envelope of every tool is exactly what it was
before C4; `transfer_data`'s `{success, data: {success, job_id}, rowcount}` shape is
identical with and without progress.

The reporting itself is one shared helper, `mcp_tools/_progress.py`:
`report_progress(ctx, progress, total, message)` sends, and `progress_callback(ctx)`
returns the plain `Callable[[int, int, str], None] | None` a tool hands to the
application layer. The mechanism: our tool functions are synchronous, so the SDK runs
them on an AnyIO worker thread (`anyio.to_thread.run_sync` in
`mcp/server/mcpserver/utilities/func_metadata.py` `call_fn`), while
`Context.report_progress` is a coroutine on the event loop; the helper crosses back
with `anyio.from_thread.run`, which works precisely because `to_thread.run_sync`
started that thread, and it returns once the notification has been sent.

Sending is **best effort** (S1) and can never fail or change a tool result: no context
(CLI, direct calls, tests), no progress token, a caller thread that AnyIO does not own,
or an error raised while sending all leave the result untouched. The application layer
stays MCP-free: `MigrationUseCases.transfer_data` takes an optional
`on_progress: Callable[[int, int, str], None]` and calls it once per transferred table
inside the per-table loop that already sets `job.progress`; callers that omit it behave
exactly as before.

The `Context` parameter is injected by the SDK (`find_context_parameter`) and excluded
from the published argument schema (`skip_names` in `func_metadata`), so no tool
contract moves: `inputSchema`, `title`, `annotations` and `outputSchema` for every tool
of the `full` profile are byte-identical to the pre-C4 baseline
(`tests/unit/test_progress_notifications.py` pins the digest).

## MCP confirm gate and elicitation

Every tool whose annotation is not `READ_ONLY` and whose signature takes `confirm` is
registered through one wrapper for the `confirm` gate (`gate_confirm` in
`mcp_tools/_elicitation.py`, applied by `register_tools`), so no tool body, write
policy or environment gate changed. On the `full` profile that is **75 of 131 tools**
(`tests/unit/test_elicitation_confirm.py` derives the set from the registry).
Read-only tools that merely accept `confirm` (`get_er_diagram`, `is_connected`,
`get_migration_status`, `get_forms`, …) are not gated and never ask.

The gate works on both protocol paths: on `2025-11-25` it sends one `elicitation/create`
mid-call; on `2026-07-28` the call returns `InputRequiredResult` carrying the same question
and resumes as if `confirm=True` when the client retries with approval.

| Call | Outcome |
|---|---|
| `confirm=true` | runs exactly as before; no question is asked |
| no `confirm=true`, client declared elicitation, user approves | one question (`elicitation/create` on `2025-11-25`, `InputRequiredResult` then client retry on `2026-07-28`), then the tool runs **once** with `confirm=True`; write policy, `ACCESS_MCP_ENABLE_VBA_WRITES`, `ACCESS_MCP_ALLOW_DOC_WRITE` and the allowed folders still decide |
| no `confirm=true`, decline / cancel / accept without approval | `{"success": false, "error": "Cancelled by the user"}` with `isError: true`; the tool body never runs |
| no `confirm=true`, no declared capability, no request context, or a failed ask | no question; the resolver returns a plain fallback value (never `MISSING_REQUIRED_CLIENT_CAPABILITY`), so the tool runs with `confirm` as passed and the caller gets exactly today's confirm error |
| no `confirm=true`, `2026-07-28` client declared elicitation but its answer fails (its elicitation callback returns an error on the retry) | no fallback: the first round already returned `InputRequiredResult`, and the SDK client raises before retrying, so the call ends with that client-side error, neither today's confirm error nor the cancelled envelope. The tool body never runs |
| no `confirm=true`, legacy client never answers | the same fallback once `ELICITATION_TIMEOUT_SECONDS` (300 s) elapses: the pending request is cancelled, the tool's worker thread is released, and the caller gets today's confirm error |
| no `confirm=true`, modern client decides when to answer | the SDK seals `requestState` (600 s TTL) and rejects tampered or expired state with JSON-RPC `INVALID_PARAMS` (`Invalid or expired requestState`); the tool body never runs |

The question carries a single required boolean, `approve`. Its message names the tool's
display title (`derive_title`) and, when the call has one, the `path`, and abbreviates
the other arguments. No credential value is ever rendered: `connection_string` and
`connection_ref` values, any key containing `password`, `pwd`, `secret` or `token`
(at any nesting depth), and any string `ms_access_mcp.credentials.contains_credential`
recognises are replaced with `<redacted>` - the `path` value goes through the same
screening, so a credential-shaped path is redacted while an ordinary path is still
shown, abbreviated like every other value.

The gate is best-effort by design (fail toward the existing behavior): the resolver
checks `ctx.client_capabilities` itself before asking, so a client without the capability
never reaches the SDK capability error. It runs on the event loop before the tool body:
on the legacy path it awaits `ctx.elicit` inside an
`anyio.fail_after(ELICITATION_TIMEOUT_SECONDS)` scope (300 s), and any failure or timeout
leaves the call untouched. Cancelling the awaited request is safe: the SDK writes the
courtesy `notifications/cancelled` and drops its waiter, so the same session serves later
calls normally. A failed or timed-out legacy send logs exactly one WARNING on
`ms_access_mcp.mcp_tools._elicitation` naming the tool title and the failure kind (the
exception class name, or `timeout`), never an argument value; a client that merely lacks
the capability, and a decline or cancel, log nothing. On `2026-07-28` the resolver returns
the SDK `Elicit` marker instead, so the client decides when to answer and no server-side
deadline applies; the SDK's `RequestStateBoundary` seals `requestState` (600 s TTL) and
rejects tampered or expired state. C3 also covers the migration input questions and the
documentation overwrite question below.

The wrapper carries the SDK `Resolve(...)` marker on its injected `ctx` parameter in the
registered callable's own `__annotations__` (`mcp/server/mcpserver/resolve.py:210`; not
`__wrapped__`), and the registration wrappers (`attach_result_envelope`, `gate_confirm`,
`notify_schema_change`) preserve that marker. The SDK discovers the resolver from the
wrapper itself, runs it before the body, and excludes both `ctx` and the resolved
parameter from `inputSchema` (`mcp/server/mcpserver/tools/base.py:99-106`), so every
tool's `inputSchema`, `title`, `annotations` and `outputSchema` stay byte-identical:
`tests/unit/test_elicitation_confirm.py` pins the `full`-profile `tools/list` digest and
keeps `tests/unit/test_output_schema.py` unchanged. Guard tests cover both protocol
paths through a real in-memory `mcp.client.Client`
(`tests/unit/test_confirm_input_required.py` plus the C1 tests), including accepted,
declined/cancelled, fallback (missing capability and failing legacy request), legacy
deadline timeout, tampered/expired `requestState`, read-only, path-screening and
message-redaction paths, and `transfer_data`'s progress notifications (C4) through the
wrapper.

### MCP input questions (C3 follow-ups)

Three tools ask for a missing input instead of failing, through the same `Resolve`/`Elicit`
mechanism as the confirm gate (`mcp_tools/_questions.py`; specs `odd/tasks/mrtr-questions.md`
S1-S9). The question parameters are hidden resolved parameters: they never appear in any
`inputSchema`, and the `full`-profile `tools/list` digest stays
`14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e`. Module-level tool
functions keep their declared signatures and `__annotations__`; the questions are declared
with `with_questions` and wrapped at registration by `apply_questions`, and
`attach_result_envelope`, `gate_confirm` and `notify_schema_change` preserve every
`Resolve` marker in the registered callable's own annotations (`resolve.py:220`). The
confirm gate's resolver excludes the other resolved parameters from its by-name arguments.

| Tool | Missing input / condition | Question | Approved result |
|---|---|---|---|
| `upload_schema`, `transfer_data` | `target_type` absent or empty | choice among the supported target types (`postgres`, `mysql`, `sqlite`, `sqlserver`) | `params.target_type` is filled and the body runs once |
| `upload_schema`, `transfer_data` | no `connection_string` and no `connection_ref` | choice among `credentials.list_profiles()` names only, listed in the message and enum | `params.connection_ref` is the chosen name; no connection string is asked for or shown; no profiles -> no question and today's `connection_string is required` error |
| `documentation_save` | destination is an existing file, no `overwrite`, no `expected_fingerprint` | `Overwrite <path>? (file version <12-hex code>)` with a required boolean `approve` | `overwrite=True` and `expected_fingerprint` set to the real destination SHA-256 computed for that question (`DocumentationSaveService.fingerprint`); the body saves once and a file changed since approval is refused with today's stale-fingerprint error |

Choice answers publish a constrained `enum` string schema, the answer model enforces the
choices itself (a dynamic `Literal` field) and the resolver re-validates server-side; an
unknown value is treated as no approval. The overwrite question is skipped when the call
would be refused anyway: `ACCESS_MCP_ALLOW_DOC_WRITE` disabled, destination outside the
allowed folders, a database suffix, a non-file destination, or missing destination. Inputs
already given (`target_type`/connection present, any truthy `overwrite` value the save
service treats as overwrite set, `expected_fingerprint` given, destination missing) ask
nothing. The overwrite question shows the destination path
and a short private version code, never the file's content SHA-256: the code is the first
12 hex chars of `HMAC-SHA-256(key, fingerprint)` with a random 32-byte key generated once at
module load (`secrets.token_bytes(32)`), so it changes when the file changes but reveals no
content hash and cannot be compared across runs. Profile questions carry profile names
only, never a connection string or other credential.

Outcomes are S6's: decline, cancel, approve=false or an unknown choice returns exactly
`{"success": false, "error": "Cancelled by the user"}` (`isError: true`) and the body never
runs. A client without the form elicitation capability, no request context, or a failed or
timed-out legacy ask (same 300 s `ELICITATION_TIMEOUT_SECONDS` deadline and single WARNING
as the confirm gate) asks nothing (never `MISSING_REQUIRED_CLIENT_CAPABILITY`) and returns
today's exact error. On `2025-11-25` questions are asked mid-call one after another; on
`2026-07-28` the SDK batches independent resolvers (confirm plus questions) into one
`InputRequiredResult` round, and one cancelled answer cancels the call. The overwrite
question has no server-side cache: every round recomputes the current fingerprint and puts
its private version code in the question message, so the SDK's question digest
(`resolve.py` `_render_request` and `_request_digest`) pins it. On `2026-07-28` a file
changed between the question and the retry makes the question differ, so the SDK discards
the old answer and re-asks in a new `InputRequiredResult` round (the stale approval can
never apply to the new content); on `2025-11-25` the one request keeps that fingerprint in
the resolver's local scope, and a file changed after the question is refused by the save
service with today's stale-fingerprint error. Approval always saves with the real
fingerprint the server computed in that round, never a value taken from the client. Guard
tests: `tests/unit/test_migration_questions.py` and `tests/unit/test_overwrite_question.py`
drive both protocols through a real in-memory client.

## Migration behavior

- **ODBC primary-key heuristic.** ODBC schema extraction treats a unique index
  named `PrimaryKey` (case-insensitive, from the `SQLStatistics` fallback) as
  the table's primary key, alongside `SQLPrimaryKeys` entries flagged
  `is_primary`. A user-created unique index with that exact name on non-key
  columns would therefore become the target's primary key; rename it before
  migrating.
- **Error sanitization.** `upload_schema` per-table reasons and `transfer_data`
  errors keep the driver error text, with password tokens removed and
  connection identity values (`UID`, `User`, `User ID`, `Username`, `Server`,
  `Servername`, `Host`, `Data Source`/`DataSource`, `Database`, `DBQ`,
  `Initial Catalog`, `DSN`, `FileDSN`, `Address`, `Addr`, `WSID`, `Port`, and
  the rest of a `postgres(ql)`, `mysql`, `mariadb`, `sqlserver`, `mssql` or
  `sqlite` URL, including a driver suffix such as `postgresql+psycopg2://`)
  replaced with `***` (`application/migration.py`). Other URL schemes are not
  recognized.

## Credentials contract

- **Password resolution** (`credentials.py:244-278`): local
  `<db_dir>/.ms-access-mcp.json` first, then global
  (`ACCESS_MCP_CREDENTIALS_FILE` override, else
  `%USERPROFILE%\.ms-access-mcp\credentials.json`). Returns `""` if absent;
  never raises, never logs.
- **Named connection profiles** (`resolve_profile`, `:415-430`): global file
  only; `None` if missing; never raises.
- **Hard-reject rule** — SQL text matching `PWD=`, `Password=`,
  `Jet OLEDB:Database Password=` is rejected, never executed: linked tables
  (`database.py:1094-1100`), migration (`migration.py:194-199`); ambiguous
  ref+string is rejected (`migration.py:181-185`); unknown profile yields Err
  with remediation (`migration.py:187-193`).
- **Storage guarantees**: atomic writes with NT DACL hardening
  (`credentials.py:52-98`); sync-root warning (`:157-170`).

## Claims not verified at snapshot time

1. Argparse usage errors exiting with code 2 is standard behavior, not
   observed in source (`SystemExit` path).
2. ~~Kernel `errors.DaoOperationError` appears dead~~ — **resolved
   2026-10-08** (`fix/dao-error-unification` + `fix/db-op-error-typing`):
   the kernel class is now the single `DaoOperationError`, raised by the DAO
   backend, typed-caught in `_adapter_lifecycle.py:76-78`, and typed-labeled
   on the operation path via `database.py` `_operation_error` (`:47-52`).
3. Exact per-profile tool counts require building the server
   (`tool_budget.py` execution out of scope for this snapshot).
4. `_classify_object_failure` not-found condition only partially reviewed
   (`object_kinds.py:207-218`).
5. ~~CLI `mcp --profile` help lists 5 values while validation accepts 8 —
   help-text drift~~ — **resolved 2026-10-08** (`fix/cli-profile-help`):
   the help derives its valid-values sentence from `PROFILES`
   (`cli.py:1471`), pinned by a parser-surface contract test. Validation
   ownership stays server-side by design (no `choices=` added, exit codes
   unchanged).

## Reading map

- Architecture → `docs/01-architecture.md`
- Safety and configuration model → `docs/03-safety-and-configuration.md`
- Operational quick start and credentials usage → `README.md`
- Error-contract defect history → `plans/` (plans 010, 017)
