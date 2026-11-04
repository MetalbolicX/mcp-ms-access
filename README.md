# MS Access MCP Server

Local stdio MCP server and CLI for Microsoft Access (Windows x64).

## Quick start

```bash
uv sync --extra dev
uv run ms-access-mcp --version
```

## Development

Fast local gate (mirrors CI): `uv run python scripts/qualify.py`.
Full 13-gate qualification (requires local MS Access): `uv run python scripts/step5_qualify.py`.

## Register with an agent harness

`ms-access-mcp configure <harness>` adds the stdio server under the name
`ms-access`, launched as `<absolute ms-access-mcp> mcp --profile core`.

| Harness | Command | Default target | User-level target |
|---|---|---|---|
| opencode | `configure opencode` | `./opencode.json` | `--global`: `~/.config/opencode/opencode.json` |
| Pi | `configure pi` | `./.pi/mcp.json` | `--global`: `~/.pi/agent/mcp.json` (`$PI_CODING_AGENT_DIR/mcp.json`) |
| Claude Code | `configure claude` | `./.mcp.json` (project scope) | `--global`: user scope; `--local`: local scope, both via `claude mcp add-json` |
| Codex | `configure codex` | user config only: `~/.codex/config.toml` (`$CODEX_HOME`) via `codex mcp add` | n/a |

Every target accepts `--remove`, `--force`, `--profile <name>`, repeatable
`--allow-dir <folder>`, and `--exe-path <path>` or `--python-mode`. Re-running
with the same entry changes nothing; a different existing `ms-access` entry
(including one that is not an object) is refused (exit 1) unless you pass
`--force`. Files are backed up as `<file>.bak-<timestamp>` before they are
replaced, and an unreadable config file or a harness CLI that cannot be launched
(or times out) exits 1 with one `Error:` line naming the file or command. A
missing `ms-access-mcp` executable exits 3. Pi reads the project file only after
you trust the project; run `pi mcp list` to check the connection. Claude Code's
user and local scopes live in `~/.claude.json`, which Claude Code rewrites while
it runs, so those scopes are changed only through the `claude` CLI (exit 3 if it
is not on PATH); `--force` removes the old entry before adding and restores it if
the add fails; an old entry whose `env` holds anything other than
`ACCESS_MCP_ALLOWED_DIRS` is never passed back on a command line. Check with
`claude mcp list`. Codex is changed only through its own CLI
(`codex mcp add` / `codex mcp remove`): `~/.codex/config.toml`
(`$CODEX_HOME/config.toml`) is read only to detect conflicts, and `codex mcp add`
replaces an existing entry in place, so `--force` never removes first. Check the
result with `codex mcp list`.

### Allowed folders per project

The server opens **no database until `ACCESS_MCP_ALLOWED_DIRS` is set**: the path
guard rejects every path when the variable is empty. `--allow-dir <folder>`
(repeatable) is how a registration sets it. Each folder is resolved to an
absolute path and written as one `;`-separated value in the harness's own
format — `environment` for opencode, `env` for the Pi and Claude Code JSON
entries, `--env ACCESS_MCP_ALLOWED_DIRS=<value>` for `codex mcp add`. Without the
flag the entry is written exactly as before (no `env`/`environment` key), so
earlier registrations keep matching. A folder that does not exist exits 1 with
an `Error:` naming it, and nothing is written; a registered entry whose allowed
folders differ from the requested ones is a conflict (exit 1) unless `--force`.

```powershell
ms-access-mcp configure pi --profile full --allow-dir .
```

That registers the server for this project with the project folder as its
allowed folder. Pi only loads a project's MCP configuration after you trust the
project, so approve the folder when Pi asks.

In project scope (no `--global`, not `--remove`) `configure pi` also enables the
Pi built-ins the server needs in `./.pi/settings.json`: it removes any
`-builtin:mcp` / `-builtin:codemode` entries from that project list, appends the
missing `+builtin:mcp` / `+builtin:codemode`, keeps every other key and entry,
backs the file up and replaces it atomically, and creates it when absent. An
already-enabled file is not written, and a malformed settings file exits 1
naming it without writing `.pi/mcp.json` either. That is what makes a project
work when your user-level Pi settings disable MCP; `--global` and `--remove`
never touch the project settings.

## Documentation

Engineering reference (as-built) lives under `docs/`:

| Document | Purpose |
|---|---|
| [Architecture](docs/01-architecture.md) | Layers, COM lifecycle, sessions, tool surface by profile |
| [Contracts](docs/02-contracts.md) | Result envelope, error hierarchy, authorization gates, limits |
| [Safety and configuration](docs/03-safety-and-configuration.md) | Environment variables, backend selection, crash-resilience model |
| [Query parameters](docs/query-parameters.md) | Parameter-binding contract for `query_data`, the CLI `query` command, and the MCP `query_data` tool: no-bind defaults, ODBC `?` binding, and the DAO rejection |
| [Access documentation workflows (implemented; ACE/DAO and ACE/ODBC qualified at fixture scope)](docs/specs/documentation-workflows.md) | deterministic database documentation workflows; linked-table isolation, engine-level read-only inspection open (DAO and ODBC), filtered inspection (DAO and ODBC), startup-code non-execution (including a startup-form embedded `OnLoad` macro), and the bounded-resource profile (byte caps plus the 120-second inspection deadline) are qualified at fixture scope. Legacy `.mdb` formats, a genuine `dbAttachedODBC` runtime link, an encrypted ODBC read-only reopen, and table data-macro execution (tripwire accept-blocked) remain unqualified. v2 adds an opt-in application-logic catalogue (VBA modules, forms/reports/macros, references, startup properties) with `include_app_logic` / `--include-app-logic`; raw source is a separate opt-in (`include_app_logic_source` / `--include-app-logic-source`), referenced by evidence ID and never inlined in Markdown, and is implemented at unit level with live runtime gates pending ([§8](docs/specs/documentation-workflows.md#8-v2-application-reverse-engineering-unit-implemented-runtime-gates-at-t9)) |

Operational how-to stays in this README. The crash-recovery specification is
`docs/specs/crash-recovery.md`; implementation history is in `plans/`.

## Upgrade notes

**`include_query_sql` now defaults to `false`** — a breaking change in emitted
documentation evidence. Saved-query SQL is no longer included in inspection
evidence unless a caller opts in via the CLI `--include-query-sql` flag or the
MCP `include_query_sql` argument; with the default, the query SQL fact is
recorded as `excluded` with no coverage penalty. Generic `get_queries` still
enumerates query definitions; only the emitted SQL fact is gated.

## Password-protected databases

The server resolves database passwords **server-side** so they never appear as MCP tool arguments or reach the LLM. Register a password once via the CLI, and all subsequent connections use it automatically.

### CLI usage

```bash
# Store credentials globally (user-level)
ms-access-mcp credentials set --db C:\path\to\database.accdb

# Store credentials alongside the database (local file)
ms-access-mcp credentials set --db C:\path\to\database.accdb --local

# List stored entries (passwords are never shown)
ms-access-mcp credentials list

# Remove an entry
ms-access-mcp credentials remove --db C:\path\to\database.accdb
```

### Credential file locations

| Scope | Path |
|-------|------|
| Global | ``%USERPROFILE%\.ms-access-mcp\credentials.json`` (Windows) |
| Global | ``~/.ms-access-mcp/credentials.json`` (POSIX) |
| Local | ``<db_dir>\.ms-access-mcp.json`` |

### Lookup order

1. **Local** (highest priority): ``<db_dir>/.ms-access-mcp.json``
2. **Global** (lowest priority): ``~/.ms-access-mcp/credentials.json``

A local entry shadows a global entry for the same database.

Local credential files are stored beside the database and can travel with folders that are backed up, shared, or synchronized. Prefer the global store unless local placement is intentional; ``ms-access-mcp doctor`` warns when its current working directory's local store falls beneath a recognized OneDrive or Dropbox root. Detection is heuristic and is not a guarantee that a store is outside synchronized storage.

### File format

```json
{
  "version": 1,
  "credentials": {
    "C:\\Users\\you\\databases\\app.accdb": "your_password"
  }
}
```

Paths are stored as normalized absolute paths. The global file location can be overridden with the ``ACCESS_MCP_CREDENTIALS_FILE`` environment variable.

### Security notes

- **Forbidden characters**: passwords containing ``;``, ``{``, or ``}`` are rejected by the CLI because ODBC connection strings use these as delimiters. Edit the JSON file directly if you must store such a password (at your own risk).
- **File permissions**: credential files are created with mode ``0o600`` (owner read/write only) on POSIX and a protected owner-only DACL on Windows (owner, SYSTEM, and Administrators). Files written before this hardening retain their old ACL; re-run ``ms-access-mcp credentials set`` once to re-harden them.
- **The MCP/LLM layer never sees passwords**: credentials are resolved inside the server process and passed directly to the database adapter; they never appear in tool-call results or error messages exposed to the LLM.

## External database credentials

The server also manages credentials for **external databases** accessed via migration tools (``upload_schema`` / ``transfer_data``) and linked-table tools (``create_linked_table`` / ``refresh_linked_table`` / ``upsert_linked_table``). Connection strings for these targets are stored in **named profiles** rather than passed as tool arguments.

### Profile flow

```bash
# Register a connection string under a profile name
ms-access-mcp credentials profile set --name prod_dw
# (prompts for the connection string twice, hidden via getpass)

# Use the profile in an MCP tool call
# upload_schema(..., connection_ref="prod_dw")
# create_linked_table(..., connect_ref="prod_dw")

# List profile names (values are never shown)
ms-access-mcp credentials profile list

# Remove a profile
ms-access-mcp credentials profile remove --name prod_dw
```

### Hard-reject rule

If an LLM attempts to pass a connection string **literal** containing a password (``PWD=``, ``Password=``, ``Jet OLEDB:Database Password=``) as a tool argument, the tool returns an error directing the user to the profile CLI. The literal is rejected at the **use-case layer** before any connector is invoked.

### Refresh semantics

When a linked table is refreshed, the full (unstripped) connection string is passed to the connector at refresh time so the re-authentication succeeds. After the refresh, the persisted ``Connect`` value is stripped of all password tokens so stored table definitions never retain credentials in plain text.

### Known limitation: SQL-text credential smuggling

SQL text sent via ``query_data`` / ``execute_raw_sql`` may legally embed credentials in ODBC connection strings embedded in SQL (e.g., ``OPENROWSET('MSDASQL', 'Driver={ODBC Driver 18};PWD=secret;', 'SELECT 1')``). The server cannot inspect or redact SQL text. Profiles exist so users **never need to** embed credentials in SQL — store them once via ``credentials profile set`` and reference by name instead.

### Profile file location

Profiles are stored in the same global credentials file as database passwords (``%USERPROFILE%\.ms-access-mcp\credentials.json``). There is no per-database local file for profiles — they are always global. The file format is version 2:

```json
{
  "version": 2,
  "credentials": {
    "C:\\path\\to\\app.accdb": "db_password"
  },
  "profiles": {
    "prod_dw": "Driver={ODBC Driver 18};Server=db.example.com;PWD=hunter2;"
  }
}
```

## Core tool parameter types

The `core` profile MCP tools expose **typed parameters** instead of an opaque `params` dict. Client code that calls core tools should pass individual named arguments (e.g. `sql="SELECT 1"`, `table="MyTable"`) rather than a `params={"sql": "..."}` dictionary. Write tools (`insert_data`, `update_data`, `delete_data`, `execute_raw_sql`, `create_query`, `set_query_sql`, `delete_query`, `save_query`) require `confirm=True` to execute — pass `confirm=False` explicitly for read-only operations. The wire request schema has changed; response payloads are byte-compatible with the previous implementation.

## VBA and macro write opt-in

VBA and macro code-object writes are disabled by default. Set `ACCESS_MCP_ENABLE_VBA_WRITES=1` in the server or CLI process environment to enable them; `1`, `true`, and `yes` are accepted case-insensitively. This additional opt-in reduces accidental code rewrites and is separate from the existing `confirm=True` and write-policy checks.

The opt-in gates only `set_vba_code`, `add_vba_procedure`, `vba_replace_procedure`, `create_module`, `rename_module`, `delete_module`, `create_macro`, `rename_macro`, `delete_macro`, and `set_control_event_procedure`. It does not gate `run_macro` or form/report design writes.

## Trusted Locations

Access only runs startup VBA and macros from folders it has been told to trust. `ms-access-mcp` can inspect that list, and — from the CLI only — trust the exact folder that holds your own front ends.

```bash
ms-access-mcp maintenance trusted-locations list
ms-access-mcp maintenance trusted-locations check "D:\work\henselmans\db"
ms-access-mcp maintenance trusted-locations add "D:\work\henselmans\db" --allow-subfolders --yes
ms-access-mcp maintenance trusted-locations remove "D:\work\henselmans\db" --yes
```

- `list` shows every location from HKCU, HKLM, and the policy hives, with `allow_network_locations` and `user_locations_disabled`.
- `check <path>` answers `is_trusted` plus the matching location; a file path is checked by its folder, matching ignores case, trailing slashes, and 8.3 short names, and a subfolder matches only when its parent allows subfolders.
- `add <path> [--allow-subfolders] --yes` writes `HKCU\Software\Microsoft\Office\<ver>\Access\Security\Trusted Locations\LocationN` (next free N) with `Path`, `AllowSubfolders`, `Description` `ms-access-mcp`, and `Date`.
- `remove <path> [--force] --yes` deletes this user's entry for that folder only when its `Description` is `ms-access-mcp`; anything else needs `--force`. HKLM and policy entries are never removed.

`add` and `remove` are **CLI-only on purpose**. The MCP maintenance profile exposes only `maintenance_trusted_locations_list` and `maintenance_trusted_locations_check`, so an agent can never widen macro trust. Both write commands require `--yes` and exit `2` without it, and both are refused off Windows.

`add` needs the folder to be absolute, existing, a directory, inside `ACCESS_MCP_ALLOWED_DIRS` (unset means no folder may be trusted), not a UNC path, not a drive root, not `%TEMP%`, not the user's Downloads folder or profile root, and not under a policy that disables user locations. Every refusal exits `1` with an `Error:` message and writes nothing. Trusting a folder that is already trusted is a no-op that names the existing entry.

`ms-access-mcp doctor` reports a `trusted_locations` check (Office version, number of locations, and a `WARNING:` when policy disables user locations), and `ms-access-mcp maintenance diagnose --db "<path>"` also reports whether that database's folder is trusted.

> **Security note:** Trusting a folder lets any code in files there run without a prompt. Only trust folders you control, and prefer the narrowest folder that holds your front end.

## Crash resilience

MS Access (ACE) uses write-behind caching with no write-ahead log. If the server process dies mid-write, committed pages may never be flushed, leaving stale `.ldb` lock files or a torn `.accdb`. The server installs multiple recovery rungs to bound data loss.

### Automatic session backup

When a **write-enabled** session opens a database, the server takes an automatic rolling snapshot (copy + SHA-256 manifest tagged `kind: "auto_session"`). On **clean close**, the snapshot is deleted automatically — zero user friction, no accumulation. On **crash/kill**, the snapshot survives; the next `open_database` of that file detects it and returns `crash_detected: true` with the backup path. The operator decides whether to restore.

Read-only sessions take no snapshot.

### Recovery ladder

| Rung | Tool / Mechanism | When it fires |
|------|-----------------|---------------|
| 1 | `.ldb`-aware open retry (≤3 × 250 ms backoff) | Lock signature + stale `.ldb`/`.laccdb` present |
| 2 | `compact_repair` (DAO `DBEngine.CompactDatabase`) | Rung 1 exhausted or non-lock open failure |
| 3 | `repair_with_access_cli` (`msaccess.exe /compact`) | DAO repair fails; Access CLI available |
| 4 | `salvage_database` (rename → fresh DB → row-by-row copy) | Catalog damaged; salvage readable tables |
| 5 | Restore from backup | All rungs failed |

**Honest limits**: ACE has no WAL. Recovery is repair/restore, never replay. Documentation must not claim otherwise.

### Chaos testing

The G13 harness (`scripts/g13_kill_mid_write.py`) runs N rounds of: spawn server → drive write workload → hard-kill (`TerminateProcess`) at a random phase → classify result. Run it locally on Windows with ACE:

```bash
python scripts/g13_kill_mid_write.py --rounds 20 --seed 1
```

The kill-mid-write harness is a local operator gate and requires Windows with ACE; CI runs the unit suite.
