# ODD Feature: MCP Tool Annotations (A2)

Publish MCP `ToolAnnotations` (`read_only_hint`, `destructive_hint`, `idempotent_hint`,
`open_world_hint`) for every registered tool so clients can tell introspection from destructive
writes. Advisory only: server-side `confirm` gates are unchanged. Branch `feat/tool-annotations`.
Source: item A2 of `docs/mcp-protocol-upgrades.md`.

## Specs

- S1 Every tool registered by any profile publishes `annotations` in `tools/list` with all four
  hints set explicitly (`read_only_hint`, `destructive_hint`, `idempotent_hint`,
  `open_world_hint`); none is left to the spec default. Verified through `build_server("full")` +
  `list_tools()`.
- S2 Annotations are required at registration: the `ToolRegistry` entry becomes
  `(fn, description, annotations)` (`mcp_tools/_registry.py`) and `register_tools` passes
  `annotations=` to `MCPServer.add_tool`. A tool cannot be registered without a classification.
- S3 Classification uses a small set of named presets shared by all modules (read-only, additive,
  overwrite, destructive, plus an external-network variant), not 132 hand-built objects.
- S4 Policy — user decision "Worst case (Recommended)": label by the most dangerous reachable
  behavior. A tool that can write, overwrite, delete, run user code or create files on any argument
  path or side effect is not read-only; overwrite or deletion on any path makes it destructive.
  Named cases: `export_data`, `generate_sql`, `versioning_export_*` overwrite their output file;
  `open_form`/`close_form` may fire form event code that writes; `documentation_inspect` writes a
  scratch copy when `include_app_logic=True`; `maintenance_backup` prunes old backups.
- S5 Policy — user decision "Network only (Recommended)": `open_world_hint` is true only for tools
  that reach another server (migration `upload_schema`/`transfer_data`; linked-table tools whose
  connect string targets a remote source). Local `.accdb`/`.mdb` files, the local filesystem and
  `msaccess.exe` are closed world.
- S6 Name-consistency guard: tools named `get_*`, `list_*`, `*_exists`, `is_connected` are
  read-only; tools named `delete_*`, `drop_*`, `remove_*`, `unlink_*`, `discard_*`, plus
  `execute_raw_sql`, `execute_sql_script`, `run_macro`, are destructive. A violation fails a test
  naming the tool.
- S7 Wire contract: the JSON-RPC `tools/list` result carries `annotations` with camelCase keys
  (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`).
- S8 Annotations change no behavior: tool names, descriptions, input schemas, `confirm` gates and
  results are unchanged; the existing unit suite (2437 passed, 3 skipped) stays green. The only
  intended behavior changes in this feature are S10 and S11.
- S10 (user decision "Fix the guard (Recommended)" for B1) On a read-only session, `query_data` and
  `analyze_query` (whenever it executes SQL) reject any statement that is not a read query before it
  reaches the database, with the error `Only SELECT queries are allowed on a read-only connection`,
  and the database is left unchanged. Accepted: a statement whose first keyword is `SELECT` (but not
  `SELECT ... INTO`), `TRANSFORM`, or `PARAMETERS ...;` followed by one of those. Read-only ODBC
  sessions also open the driver handle read-only. Existing SELECT behavior and results are
  unchanged.
- S11 (user decision "Fix the guard (Recommended)" for B2) When a read-only tool opens an Access
  database through COM, `AutomationSecurity` is set to `msoAutomationSecurityForceDisable` (3) before
  `OpenCurrentDatabase`, so AutoExec macros and startup-form code do not run. Writable sessions keep
  the current behavior (startup code still allowed); if an Access instance is reused across sessions,
  the setting never leaks from a read-only open into a writable one.
- S9 `docs/02-contracts.md` documents the annotation policy (S4, S5), the presets and where the
  classification lives.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T0 | — | prerequisite: commit the mcp SDK 2.x dependency migration separately on `main` (user OK, L5) | `fa12313`, `73fae2c` on `main` |
| T1 | S2, S3, S6, S7, S1 (core) | worker together with T2 (L6), test-first; Risk: item 2 | — |
| T2 | S1, S4, S5 | worker together with T1 (L6): classify analysis, automation, ddl, maintenance, migration, versioning, re-verifying each row against source | — |
| T3 | S9 | inline | `1a4aab8` (with T1, T2) |
| T5 | S10 | worker, parallel with T6 (disjoint surfaces), test-first; own commit; Risk: item 2 | `b603b67`; follow-up fix in T7 |
| T6 | S11 | worker, parallel with T5 (disjoint surfaces), test-first; own commit; Risk: item 2 | `6958687`; incomplete per L11, closed by T7 |
| T7 | S10, S11 | worker: cover core COM opens without overriding declared intent; strip BOM/zero-width before the SQL classifier; Risk: item 2 | `2f52321` |
| T4 | S1-S11 | gentle-ai-verify (Risk: item 2) + RDD assess on each commit; re-verify S4 after T5/T6 | verify PASS at `2f52321` (L12); native review `review-7cd4da288c620a1a` approved (L13) |

Commit order: T5, T6 (guards first, each truthful on its own), then T1-T3 (annotations).

Classification input: explorer draft table (task mx6vdkvs-2-o6d8) — 131 tools (`build_server("full")`), 12 ambiguous cases.
It is a draft, not ground truth: some columns are visibly shifted (e.g. `set_query_sql` and
maintenance tools marked open-world). T2 re-derives every row from source under S4/S5.

Out of scope (follow-ups): ~40 read-only tools carry an unused `confirm` parameter; display
titles (A4); structured output (B1/B2).

Risk: item 2 — a wrong `read_only_hint=true` on a writing tool lowers client-side approval.

## Log

- L1 (user, verbatim): "Lets plan first the A2"
- L2 (user decision, labeling policy): "Worst case (Recommended)"
- L3 (user decision, open world): "Network only (Recommended)"
- L5 (user, verbatim): "Yes commit first and them start T1". T0 committed `fa12313` (deps) and
  `73fae2c` (upgrade-candidates doc) on `main`; branch `feat/tool-annotations` created from it. Native
  review of T0 (risk item 5) stopped with `managed_assets_outdated`; the offered `gentle-ai sync --agent pi`
  fails with `sync Pi CodeGraph: Pi CodeGraph MCP capability probe failed: MCP tools/list: context
  deadline exceeded`. T0 review is blocked on that harness issue.
- L6 Design evidence: four modules re-wrap `_TOOLS` with `for _tool_name, (_tool, _description) in
  tuple(_TOOLS.items())` (`analysis.py:289`, `automation.py:1076`, `ddl.py:425`, `versioning.py:147`), and
  tests unpack `fn, _desc = <module>._TOOLS[...]` (`test_mcp_analysis.py`, `test_mcp_ddl.py`) and
  `for name, (fn, _) in _TOOLS.items()` (`test_mcp_automation.py`). The S2 3-tuple therefore touches
  all 7 modules at once, so T1 and T2 cannot land separately with a green suite: they run as one
  worker unit and one commit. Context backstop fired, so the unit is delegated.
- L7 T1+T2 worker (task mx6w8pg1-3-57bq): 131 tools labelled (51 READ_ONLY, 18 ADDITIVE, 30 OVERWRITE,
  27 DESTRUCTIVE, 5 networked); RED 5 failed/1 passed, GREEN; full unit suite 2446 passed / 3 skipped,
  ruff clean, pyright 0. The worker also edited `tests/unit/test_mcp_migration.py` (3-tuple unpacking
  only, outside its listed surfaces; parent checked the diff is unpacking only).
- L8 T4 verifier (task mx6wtbj8-4-xmbw): S1-S3, S5-S9 PASS; S8 shows 0 name/description/inputSchema diffs
  vs HEAD over 131 tools. S4 FAIL with two blockers, both pre-existing guard gaps under correct labels:
  B1 `query_data`/`analyze_query` READ_ONLY, but on the ODBC backend a readonly session opens a
  read-write handle (`backends/odbc.py:47-49`, no `readonly`) and raw SQL is not SELECT-checked
  (`application/database.py:610`); INSERT/UPDATE/DELETE/CREATE TABLE/SELECT INTO execute in-session and
  are rolled back at close (not durable). DAO fails closed. B2 every automation/versioning read tool
  opens COM with `OpenCurrentDatabase` without `AutomationSecurity=ForceDisable`
  (`backends/access/__init__.py:74-87`; only `documentation_app_logic.py:92` sets it), so startup
  code (AutoExec / startup form) can run in a trusted location; probe did not fire on this machine
  (default trust), macro-enabled probe inconclusive. Should-fix applied by parent:
  `maintenance_repair_with_access_cli` ADDITIVE -> OVERWRITE (fixed temp target overwritten,
  `application/maintenance.py:521`); `convert_legacy_database` ADDITIVE -> OVERWRITE (no dst guard,
  JRO behavior unverified; worst case). Kept: `maintenance_dev_copy_create` ADDITIVE, `connect_access`
  READ_ONLY (transient `.laccdb` lock only). B1/B2 need a user decision (fix the guard vs relabel).
- L9 (user decisions, verbatim): B1 "Fix the guard (Recommended)"; B2 "Fix the guard (Recommended)".
  Added S10, S11, T5, T6; S8 now names S10/S11 as the only intended behavior changes.
- L10 Commits: T5 `b603b67`, annotations T1-T3 `1a4aab8`, T6 `6958687`. T6 used option A (each tool
  passes `com_read_only`), because automation/versioning/maintenance write tools run on
  `readonly=True` sessions, so the session flag cannot distinguish read from write (worker evidence
  `mcp_tools/automation.py:81`, `versioning.py:36`, `maintenance.py:41-43`). Slice note: the branch
  carries 25 earlier unpushed `main` commits; the feature itself is 4 commits after `73fae2c`.
- L11 T4 re-verify (task mx6zec3r-8-hjr1): S8 PASS (0 diffs over 131 tools), S10 PASS (60+ adversarial
  inputs, zero writes accepted). S11/S4 FAIL: 11 READ_ONLY core tools call
  `DatabaseUseCases.open_database` with no `com_read_only_open`, so with `ACCESS_MCP_BACKEND=com` startup
  code still runs (`mcp_tools/core.py:69-115`, reproduced with a fake COM app). The verifier's suggested
  fix (unconditional wrap from `policy.readonly` inside `open_database`) is rejected: it would override
  the explicit `com_read_only=False` of write tools on `readonly=True` sessions (e.g. `run_macro`).
  Required: `open_database` supplies `policy.readonly` only when no intent is declared. Should-fix
  accepted: a leading BOM / zero-width space / NUL makes a legitimate SELECT rejected
  (`application/sql_builder.py:75`). Kept as is: `PARAMETERS into Long; SELECT ...` rejected (fail closed).
- L12 T4 final verify (task mx70kqm2-a-n64a) at `2f52321`: S4, S8, S10, S11 PASS. 10 of 11 READ_ONLY core
  tools force-disable on a COM open (`list_connections` opens nothing); all 83 non-READ_ONLY
  automation/versioning/maintenance tools declare `readonly=False` and get no ForceDisable, including
  lazy connect and reconnect; 36 adversarial SQL inputs, zero writes accepted; unit suite 2531 passed,
  3 skipped; ruff clean; pyright 0. Advisory: `open_form`/`close_form` (DESTRUCTIVE) declare read intent,
  so form event code no longer runs on their open (safe direction, behavior change).
- L13 Native review of `73fae2c..2f52321` (lenses risk, resilience, reliability; escalated item 2):
  approved and acknowledged, lineage `review-7cd4da288c620a1a`. Ten non-blocking advisory findings,
  kept as follow-ups (parent assessment in brackets):
  R1-export-tools-readonly-mislabel [disputed: both verifier passes traced `export_*_to_text` to
  returning text with only a `mkstemp` scratch file, `application/automation.py:611`,
  `backends/versioning.py:57-92`; the reviewer inferred a file write from the name];
  R1-name-guard-coverage-gap [valid: pin the READ_ONLY set as a closed list];
  R1-query-data-readonly-label [not reachable via MCP: the `query_data` tool always opens a read-only
  session, `mcp_tools/core.py:264`]; R3-1/R4-3 comment-prefixed SELECT rejected [valid, fail-closed;
  Jet rejects SQL comments anyway]; R3-2 `_adapter_lifecycle` intent path lacks a public test
  [valid]; R3-3/R4-1 prior AutomationSecurity remembered per adapter, so a surviving Access instance
  can keep ForceDisable into a new adapter's writable open [valid edge, abnormal-shutdown only; also
  verifier advisory]; R4-2 ODBC reconnect reopens the handle writable [valid, SQL guard still
  holds; also flagged by the T5 worker]; R3-4 `open_session` falls back to `readonly=True` [latent].
- L4 Baseline before this feature: mcp 2.3.0, unit suite 2437 passed / 3 skipped, ruff clean,
  pyright 0. SDK 2.3.0 `MCPServer.add_tool` accepts `annotations: ToolAnnotations | None`;
  `mcp.types.ToolAnnotations` fields: `title`, `read_only_hint`, `destructive_hint`,
  `idempotent_hint`, `open_world_hint`.
