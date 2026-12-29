# 03 — Safety and configuration (as-built)

> **As-built snapshot** at branch `docs/as-built-consolidation` (2026-10-08).
> Engineering reference for the safety and configuration model. Operational
> how-to (commands to type) stays in `README.md`; this document explains what
> is enforced, where, and why. Contract shapes are in `docs/02-contracts.md`.

## Configuration model

There is **no general configuration file**. Configuration is environment
variables + CLI flags + the two credential stores (below).

### Environment variables (complete inventory)

| Variable | Values / format | Default | Effect | Enforcement |
|---|---|---|---|---|
| `ACCESS_MCP_ALLOWED_DIRS` | `;`-separated absolute dirs (Windows) | set by `configure <harness> --allow-dir <folder>` for that harness; unset → the path guard rejects every path | Path allowlist for all database access | `safety.py:15,62`; `cli_format.py:11`; `server.py:17`; `cli.py` configure targets |
| `ACCESS_MCP_PROFILE` | one of 8 profile names | unset → `core` | Tool surface for MCP server / `mcp` subcommand | `profiles.py:84-95,130`; `cli.py:1479` |
| `ACCESS_MCP_BACKEND` | `auto \| odbc \| com \| dao` | `auto` | Backend used to open a database for the data and documentation tools and `transfer_data` (`extract_schema` picks its own backend; creating a database uses DAO); `--backend dao` or `odbc` wins over it. `com` behaves like `auto` there, because Access cannot serve those tools. Form, report, macro and VBA tools always use Access. An invalid value makes the open fail with the accepted list | `backends/__init__.py:80,121-181` |
| `ACCESS_MCP_ENABLE_VBA_WRITES` | `1 \| true \| yes` (casefolded) | unset → **off** | Opt-in gate for 10 VBA/macro write tools | `application/automation.py:68-76` |
| `ACCESS_MCP_CREDENTIALS_FILE` | filesystem path | unset → `%USERPROFILE%\.ms-access-mcp\credentials.json` | Overrides global credential store location | `credentials.py:13,260-276` |

### CLI global flags

`--db --backend --json --yes --allow-write` (`cli.py:40-46`). Profile
resolution precedence: explicit argument > `ACCESS_MCP_PROFILE` > `core`.

## Safety invariants

Four layered gates, each checked before a write executes (contract shapes in
`docs/02-contracts.md` § Authorization gates):

1. **Path guard** — `is_path_allowed` rejects UNC paths (`\\`, `//`) and
   anything outside `ACCESS_MCP_ALLOWED_DIRS` (`safety.py:11-65`).
2. **Write policy** — `WritePolicy` defaults to read-only;
   `require_acknowledgment(op, confirm)` blocks unconfirmed writes
   (`safety.py:76-97`).
3. **Tool-level confirm** — write cohort requires `confirm=True`
   (`mcp_tools/core.py:270-281`). A call that arrives without it can be confirmed by
   the human instead — see "MCP confirm gate and elicitation" below.
4. **VBA/macro opt-in** — environment flag, default off
   (`application/automation.py:68-76`).

The confirmation may also come from the human on the other end of the MCP connection
(C1, `mcp_tools/_elicitation.py`). It is still only **one** of the layered gates: for
every tool that is not `READ_ONLY` and takes `confirm` (75 of the 131 tools of the
`full` profile), a call without `confirm=true` sends one `elicitation/create` asking to
approve it. The message names the display title and the database path, abbreviates every
value, and replaces every credential-named value (`connection_string`,
`connection_ref`, anything containing `password`/`pwd`/`secret`/`token`) with
`<redacted>`; the `path` is screened the same way, so a credential-shaped path is
redacted too. Accept with approval then runs the tool once with `confirm=True`, so gates
1, 2 and 4 above still decide whether it may write. Decline, cancel or accept without
approval returns `{"success": false, "error": "Cancelled by the user"}` with
`isError: true` and never calls the tool body. Read-only tools that accept `confirm`
(`get_er_diagram`, `is_connected`, `get_migration_status`, …) never ask.

Nothing is ever asked when the client did not declare the elicitation capability, when
there is no request context, or when sending the request fails (a modern-protocol
client has no back-channel, which the SDK reports as `NoBackChannelError`): the call
then runs with `confirm` exactly as passed, so the caller sees today's confirm error.
The same fallback applies when the client declares the capability but never answers:
the wait is bounded by `ELICITATION_TIMEOUT_SECONDS` (300 s), after which the pending
`elicitation/create` is cancelled (the SDK sends its courtesy `notifications/cancelled`)
and the tool's worker thread returns, leaving the session usable for later calls. A
failed or timed-out send logs exactly one WARNING naming the tool and the failure kind
(exception class or `timeout`), never an argument value; a client without the
capability, and a decline or cancel, log nothing. The fallback can only ever leave the
old gate in place, never bypass it, and an approval never skips a later check.

Read-only sessions also refuse writes that arrive as SQL text. `query_data` and
`analyze_query` (when it executes) accept only a read query — a statement that
starts with `SELECT` (not `SELECT ... INTO`), `TRANSFORM`, or `PARAMETERS ...;`
followed by one of those — and reject anything else before it reaches the
database with `Only SELECT queries are allowed on a read-only connection`
(`application/sql_builder.py` `is_read_query`). Read-only ODBC sessions also open
the driver handle with `readonly=True` (`backends/odbc.py`).

Read-only opens through Access COM set `AutomationSecurity` to
`msoAutomationSecurityForceDisable` (3) before `OpenCurrentDatabase`, so AutoExec
macros and startup-form code do not run during a read, even when the database
sits in a trusted location. This covers MCP read tools in every profile that
open through Access. Write tools open exactly as
before, startup code included. Automation, versioning and maintenance tools
declare their own read intent (`com_read_only`) to the session registry, and a
declared intent always wins over the session's `readonly` flag
(`backends/access/__init__.py`). Every open starts a private Access instance
(`DispatchEx`) that is never shared with another session, so a read-only open's
setting cannot carry into a later write. The same private instance is used by
`doctor`'s Access probe and `--deep` check and by `create_dao_database`'s Access
fallback, so diagnostics never attach to, or `Quit()`, an Access window the user
already has open. `open_form` and `close_form` open their
session read-only, so neither startup code nor the form's own event code runs
when they open the database. A reconnect keeps the same read intent as the
first open, including the read-only ODBC handle.

SQL text arriving at a read query may start with a BOM, a zero-width space or
NUL; these are skipped before the statement is classified.

Honest boundaries of the model:

- Free **SQL text cannot be scrubbed** of credentials; compensated by the
  hard-reject rule (`credentials.py:401-412`; enforced
  `application/database.py:1077-1082`, `migration.py:194-199`).
- **No default row caps** on queries/exports and no connection-count cap —
  bounding is the caller's responsibility (`docs/02-contracts.md` § Limits).

## Trusted Locations (Access macro trust)

Access refuses to run startup VBA and macros from a folder it does not trust.
The server can report that state, and — **from the CLI only** — change this
user's own entries (`application/trusted_locations.py`, port
`backends/office_registry.py`, migration path
`odd/tasks/trusted-locations.md`).

- **Read surface** — `maintenance trusted-locations list|check` on the CLI and
  `maintenance_trusted_locations_list|check` over MCP. `list` reads HKCU, HKLM,
  and both policy hives; `check` answers `is_trusted` plus the matching entry.
- **Matching follows Office.** A UNC path (`\\server\share` or `//server/share`)
  or, on Windows, a mapped network drive is a network location and matches only
  when `AllowNetworkLocations` is on; a policy value overrides the user's.
  `%VAR%` in a stored path is expanded only when the value is `REG_EXPAND_SZ`;
  a `REG_SZ` path is taken literally, as Office does. Permissive flags such as
  `AllowSubfolders` and `AllowNetworkLocations` are on only for a non-zero
  number, so `"0"`, `"false"`, an empty value or a string that is not a number
  all read as off. The restrictive `AllLocationsDisabled` **fails closed**
  instead: absent is off, `0`/`"0"` is off, and every other stored value reads
  as on — including `1`/`"1"` and any string that is not an ASCII decimal
  integer (`"yes"`, `"on"`, `""`, `"1_0"`, `"1.5"`, `"0x1"`), because Office
  may still honour such a policy. The same rule drives `list`, `check` and
  `add`'s policy refusal. A path ending in an Access file suffix (`.accdb`,
  `.mdb`, `.accde`, `.mde`, `.accdr`, `.laccdb`, `.ldb`) is checked by its folder
  even before the file exists.
- **Registry errors are clean errors.** A Trusted Locations key that cannot
  be read is reported by all four commands — `list`, `check`, `add` and `remove`
  — as `Trusted Location unreadable: <hive>\<key> failed with <error>`, printed
  as `Error:` on stderr with exit `1`, never a traceback. `add` and `remove`
  write and delete nothing after such a read failure. Every registry call in
  `add`'s claim loop is guarded the same way: a failed `create_key` or
  `write_values` is reported as `Trusted Location write failed: <hive>\<key>
  failed with <error>` (the free-key scan, the read of a key another writer owns
  and the verifying re-read keep the `unreadable` wording), also as `Error:`
  with exit `1` and no traceback, and no further claim or write happens. A
  `remove` whose `delete_key` fails is reported the same way, as
  `Trusted Location delete failed: <hive>\<key> failed with <error>` — `Error:`
  on stderr, exit `1`, never a traceback — and the entry stays in the registry.
- **Write surface** — `maintenance trusted-locations add|remove`, CLI only, no
  MCP tool exists, and both require `--yes` (exit `2` without it, before any
  registry access). Writes and deletes are limited to HKCU; HKLM and policy
  entries are read-only and never removed.
- **`add` refusals** (exit `1`, `Error:` on stderr, nothing written): relative
  path, missing path, not a directory, UNC path, outside
  `ACCESS_MCP_ALLOWED_DIRS` or that variable unset, drive root, `%TEMP%`, the
  user's Downloads folder, the user profile root, a policy that disables
  user locations (`AllLocationsDisabled`), or a Trusted Locations key that
  cannot be read. Refusals happen before the first registry write, so a rejected
  folder never widens macro trust. An existing entry for the same folder is a
  no-op; a different `AllowSubfolders` is an error asking for `remove` first.
- **`remove` guards** — only this user's entry for exactly that folder is
  deleted, and only when its `Description` is `ms-access-mcp`; other entries
  need `--force`. No entry is a no-op that says so. `remove` expands `%VAR%`
  and resolves junctions the same way `add` does, so an entry added through an
  alias can be removed through it. An unreadable Trusted Locations key is a
  clean error too, and nothing is deleted.
- **`add` claims its key create-only, then verifies the write** — a `LocationN`
  name is claimed with `RegCreateKeyExW` and the returned disposition decides the
  outcome: only a key this call created (`REG_CREATED_NEW_KEY`) receives the
  values, so a key another writer took first (`REG_OPENED_EXISTING_KEY`) keeps
  its values byte-for-byte and `add` moves to the next free name without writing
  into it. After writing, `add` re-reads the entry; if another writer changed it,
  it claims again (at most three attempts) and never reports success for an entry
  it could not confirm. Claims are HKCU-only, like every other write. If
  `write_values` fails on the key that claim just created, `add` deletes that
  still-empty key once, best-effort, and reports the unchanged
  `Trusted Location write failed: <hive>\<key> failed with <error>` message; only
  when that delete fails too does the message end with
  `; the empty key <name> was left behind`. A key `add` did not create is never
  deleted, and nothing is deleted after a failed verifying re-read either,
  because by then the key holds values another writer may own.

> **Security note:** Trusting a folder lets any code in files there run
> without a prompt. That is why `add` and `remove` are CLI-only: an MCP agent
> can inspect trust but never widen it.

Off Windows the commands exit `1` with an `Error:` message; the underlying
services remain testable through the in-memory registry fake
(`tests/helpers/fake_registry.py`).

## Backend selection and capabilities

`BackendSelector` (`backends/__init__.py`) validates and normalizes
`ACCESS_MCP_BACKEND` (invalid values fail fast with the accepted list).
Capability model:

- `BackendCapabilities` flag set: read/write data, introspect schema, VBA,
  forms, reports, macros, compact, linked tables, import/export text
  (`backends/__init__.py:25-40`).
- Preset bundles: `SCHEMA_CAPS`, `DATA_READ_CAPS`, `DATA_WRITE_CAPS`,
  `VBA_CAPS`, `AUTOMATION_CAPS`, `MAINTENANCE_CAPS`.
- **COM-only capabilities** (VBA, forms, reports, macros, compact,
  import/export text) cannot be served by ODBC: requesting them under
  `ACCESS_MCP_BACKEND=odbc` raises `BackendCapabilityMismatchError`
  (`backends/__init__.py:143-183`).
- DAO constructability requires Windows + `win32com` (`:185-196`);
  otherwise `BackendUnavailableError`.

## Credentials and secret storage

Resolution contract (order, never-raises, hard-reject) is specified in
`docs/02-contracts.md` § Credentials contract. Storage security model:

- Store writes are **atomic** and hardened with a **NT DACL** restricting
  access (`credentials.py:52-98`).
- A **sync-root warning** fires when the store sits inside a synced folder
  (`credentials.py:157-170`).
- `resolve_password` / `resolve_profile` never raise and never log
  (`credentials.py:251-252,415-430`).
- Operational usage (CLI commands, file formats, lookup examples) →
  `README.md` § Password-protected databases, § External database
  credentials.

## Crash resilience model

Premise (from the approved spec `docs/specs/crash-recovery.md`, 2026-09-16):
ACE uses **write-behind caching with no write-ahead log** — sudden death can
leave unflushed pages, stale `.ldb` locks, orphaned COM processes, or torn
files. The goal is **detect → classify → recover or restore**, with data loss
bounded by the last backup; making ACE corruption-proof is an explicit
non-goal.

**Automatic pre-session snapshot invariants** (operator decision, in spec
§2.2 rung 5):

- Write-enabled session opens take a rolling snapshot (`kind: auto_session`,
  sha256 manifest; `application/session_backup.py`).
- Clean close deletes it automatically — no accumulation.
- Crash leaves it protected; the next `open_database` reports
  `crash_detected` with the backup path until the operator restores or
  dismisses (`application/database.py:133,182,187,229`).
- Read-only sessions take no snapshot; auto-snapshots do not count against
  manual-backup retention.

**Recovery ladder** (rungs execute only when the previous failed; operational
detail in the spec and `README.md` § Recovery ladder):

1. Reopen with retry (stale `.ldb` backoff) — automatic.
2. `compact_repair` (DAO `DBEngine.CompactDatabase`, confirm-gated): never opens the original with Access/DAO; copies it to a work file, compacts that to a second temporary file, verifies tables/row counts/links/saved queries and format version, then rechecks the original's exclusive availability and SHA-256 hash before an atomic replace (a very small check-to-replace window remains). Refuses a database open elsewhere or changed meanwhile, removes both temporary files and their `.laccdb`/`.ldb` files on every path, keeps passwords/encryption and refuses a changed header, and preserves properties/startup options/links/forms/VBA without running startup code. All three mode names use this DAO compact/rebuild because ACE DAO has no separate repair operation; the explicitly chosen ODBC backend keeps its refusal.
3. CLI escalation: `repair_with_access_cli` runs `msaccess.exe /compact` on a temporary copy (original untouched), finds Access in Program Files including Click-to-Run or via App Paths, verifies the new target exists, is non-empty and opens, and on timeout ends only the process it started.
4. Salvage: fresh file, row-by-row copy, original renamed
   `<name>.corrupt-<timestamp>.accdb`, per-table loss report.
5. Restore from the surviving auto-session backup.

**Verification**: chaos harness `scripts/g13_kill_mid_write.py` (real stdio
protocol, seeded kill phases, classification `CLEAN / LOCK_STALE /
REPAIRABLE / FATAL`, N=20 rounds); a recorded 20-round outcome matrix exists
(spec §2.4, 2026-10-10, seed `20261010`); graceful-shutdown gate
`scripts/g10_repeated_shutdown.py`.

## Diagnostics

`doctor` runs eight checks (`doctor.py`): package versions, Access COM probe,
ACE provider, DAO engine, ODBC driver, Trusted Locations, deep Access check,
temp dir writability. The `trusted_locations` check reports the Office version
and the number of trusted locations, and prefixes its message with `WARNING:`
when policy disables user locations; it always passes, and it reports
"not applicable" off Windows or when no Office settings exist, so a machine
without Access does not fail `doctor`. Output plain or `--json`; exit 0/1.
Deep probe requires `--deep` and an installed Access.

`maintenance diagnose` (CLI) and `maintenance_diagnose_environment` (MCP) run
the same shallow checks and, when given a database path, append a
`trusted_location` check reporting whether that database's folder is trusted.

## Distribution and client registration

- Installer `scripts/install.ps1`; portable zip build
  `scripts/build_portable.ps1` (plan 032 lineage).
- OpenCode client registration: `configure opencode` writes config with a
  timestamped backup (`opencode_config.py:173-307`; spec
  `openspec/specs/opencode-config`).
- Allowed folders: every `configure` target accepts repeated
  `--allow-dir <folder>`. Each folder is resolved to an absolute path and stored
  as the single value of `ACCESS_MCP_ALLOWED_DIRS` (`;`-joined) in the shape the
  harness reads: `environment` for the opencode entry, `env` for the Pi and
  Claude Code JSON entries (including Claude's `add-json` payload), and
  `--env ACCESS_MCP_ALLOWED_DIRS=<value>` for `codex mcp add`. Without the flag
  no `env`/`environment` key is written, so entries registered earlier keep
  matching. A folder that does not exist exits 1 naming it, with no write and no
  harness CLI call. Allowed folders take part in the conflict rule: an existing
  entry whose `env`/`environment` differs is refused unless `--force`; a compare
  only happens when the flag is given, so an entry carrying other env keys is
  neither matched nor clobbered by a plain re-run. The server opens no database
  until `ACCESS_MCP_ALLOWED_DIRS` is set, because
  `safety.allowed_dirs_from_env()` returns `[]` and `is_path_allowed` then
  rejects every path.
- Pi client registration: `configure pi` merges `mcpServers.ms-access` into
  `.pi/mcp.json` or, with `--global`, `~/.pi/agent/mcp.json`, reusing the same
  backup and atomic replace (`harness_config.py`). No external validator runs:
  `pi mcp list` connects every configured server and fails on unrelated ones.
- Pi project built-ins: project scope (no `--global`, not `--remove`) also
  ensures `./.pi/settings.json` carries `+builtin:mcp` and `+builtin:codemode` in
  its `extensions` list, because a `-builtin:<name>` entry in project settings
  overrides the user setting. It removes the `-builtin:mcp` / `-builtin:codemode`
  entries from that project list, appends the missing `+` entries, keeps every
  other key and entry, backs the file up and replaces it atomically, and creates
  it when absent; an already-enabled file is not written. stderr reports
  `Enabled Pi built-in MCP for this project in <path>` only when it wrote. The
  settings file is read before `.pi/mcp.json`, so a malformed or unreadable
  settings file exits 1 naming it and writes neither file. `--global` and
  `--remove` never touch it. Pi still loads a project's MCP servers only after
  the project is trusted.
- Claude Code client registration: `configure claude` uses the same
  transaction for project scope (`.mcp.json`). User (`--global`) and local
  (`--local`) scopes are never written directly: `~/.claude.json`
  (`$CLAUDE_CONFIG_DIR/.claude.json`) is read only to detect conflicts, and
  changes run through `claude mcp add-json` / `claude mcp remove`. Because
  `add-json` refuses an existing name, `--force` removes first and, if the add
  then fails, re-adds the previous entry with its exact JSON; the message says
  whether the entry was restored or is now missing (exit 1 either way) and
  keeps the restore attempt's own exit code and stderr. A previous entry whose
  `env` holds any key other than `ACCESS_MCP_ALLOWED_DIRS` (a folder path, not a
  secret) is never re-added on a command line, so secret values can never
  surface in a process listing; the message says it was not re-added. On
  Windows the local-scope `projects` key is matched case-insensitively.
- Codex client registration: `configure codex` has no scope flags. The user
  config `~/.codex/config.toml` (`$CODEX_HOME/config.toml`) is parsed read-only
  with `tomllib` to detect a conflicting `[mcp_servers.ms-access]`, and every
  change runs through `codex mcp add ms-access [--env K=V] -- <exe> <args...>`
  or `codex mcp remove ms-access`. `codex mcp add` replaces an existing name in
  place, so `--force` issues a single add and no remove. Malformed TOML exits 1
  without a CLI call; a missing `codex` exits 3. Allowed folders are compared
  against the entry's TOML `env` table.
- Unreadable harness configs and harness CLI launch failures: an `OSError`
  while reading `.claude.json`, `config.toml`, `.pi/mcp.json` or `.mcp.json`,
  and a `claude`/`codex` call that times out (120 s) or cannot be launched,
  exit 1 with one `Error:` line naming the file or command — no write and no
  traceback.

## Documentation split (dedupe map)

| Topic | Reference (this docs/ set) | Operational how-to |
|---|---|---|
| Architecture | `docs/01-architecture.md` | — |
| Envelope, errors, gates, limits | `docs/02-contracts.md` | — |
| Env vars, backend model, storage security, crash model | this document | `README.md` § Quick start, § Development |
| Credentials usage | `docs/02` § contract | `README.md` § Password-protected databases, § External database credentials |
| VBA opt-in | this document § Safety invariants | `README.md` § VBA and macro write opt-in |
| Crash recovery | this document § Crash resilience model | `README.md` § Crash resilience; spec `docs/specs/crash-recovery.md` |

## Claims not verified at snapshot time

1. `ACCESS_MCP_ALLOWED_DIRS` empty-value semantics (guard behavior when set
   but blank) not exercised.
2. Doctor check internals beyond names/signatures not reviewed.
3. g13 outcome-matrix rows beyond the header not read; classification counts
   not restated here.
4. Installer/portable scripts not read; distribution claims derive from
   script names and plan lineage only.

## Reading map

- Architecture → `docs/01-architecture.md`
- Contracts → `docs/02-contracts.md`
- Crash-recovery spec → `docs/specs/crash-recovery.md`
- Plans history → `plans/` (047 crash resilience, 032 portable zip, 106 VBA gate)
