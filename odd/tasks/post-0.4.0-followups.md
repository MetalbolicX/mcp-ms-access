# ODD Feature: Post-0.4.0 follow-ups

Fix the integration failures found after 0.4.0: migration PrimaryKey index, form event procedures, documentation error messages.
Branch `chore/post-0.4.0-followups` from main `c3cf300` (tag `v0.4.0`). T0 `98c71fd`: CLI `--version` from package metadata (done).

## Specs

- S1 (user: "Fix it (recommended)", migration): a schema read through ODBC gives `TableSchema.primary_key`
  the primary key's column names (today `application/migration.py:333` uses index names, and ODBC never
  flags the primary index). The rendered DDL never emits a separate `CREATE INDEX` for the primary key,
  whatever the index is called (`PrimaryKey` on Access), so `upload_schema` to SQLite succeeds for the
  Northwind fixture (today: `sqlite3.OperationalError: index PrimaryKey already exists`, `5 table(s) failed
  to create: Customers, Employees, Orders, Shippers, Suppliers`). Other secondary index names emitted for a
  target are unique per target database where the target requires it (SQLite, PostgreSQL).
- S2: `upload_schema` reports each failed table with its error, not only its name
  (`application/migration.py:458-464`), with connection secrets stripped as elsewhere in migration errors.
- S3 (user: "Fix it (recommended)", form VBA): creating a first-time event procedure on a form control
  (plan 092 gate (c), `tests/integration/test_form_lifecycle.py:126-140`) persists. Live failure:
  `add_vba_procedure save module Form_GateForm failed: ... The object 'Form_GateForm' isn't open.`
  (`backends/access/vba.py:108`). Form and report class modules are saved through their form or report
  (design view, save on close); standard modules keep today's `DoCmd.Save` path (plan 109 contract).
- S4: the step that makes `set_control_event_procedure` return False is logged at WARNING with a reason
  that names the step, never argument values.
- S5 (user: "Allow these messages (recommended)", documentation errors): these documentation errors reach
  the caller with their text again, as project-authored diagnostics (`AuthoredDiagnostic`,
  `application/documentation.py:173-190`): "Path not allowed", "Unknown requested table name(s): <names>"
  (names are the caller's own request), and the driver refusal code of a wrong or missing database
  password (test expects `5003031`). Every other error keeps the class-name-only rule; no path outside the
  caller's request, no credential, no free exception text is added.
- S6: unit tests pin each fix without Access; the live checks (`test_migration_e2e.py` 5/5,
  `test_form_lifecycle.py`, the four documentation tests) are run by the parent afterwards.
- S7 (review R1-ERR-TEXT-PASSTHROUGH, user: "Also strip user and server names (recommended)"): migration
  error text that reaches the caller (`upload_schema` per-table reasons, `transfer_data`, every
  `_sanitize_error` call site) also strips user, server, host and database identity tokens
  (`UID=`, `User=`, `User ID=`, `Server=`, `Host=`, `Data Source=`, `Database=`, `DBQ=` and the like, any
  case), keeping the rest of the error's own words; passwords stay stripped.
- S8 (review R1-PK-NAME-HEURISTIC, user: "Leave it, document the limit"): document that ODBC extraction
  treats a unique index named `PrimaryKey` as the primary key, so a user index with that exact name on
  non-key columns would become the target's primary key.

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T0 | - | parent inline, test-first | `98c71fd`, assess not due |
| T1 | S1, S2, S6 | worker, test-first; native review (Risk: item 3, DDL written to targets changes) | `77c929f`, review-259b40c7bfdd377b approved |
| T2 | S3, S4, S6 | worker, test-first; native review (Risk: item 1, VBA persistence) | `472a5c8`, review-68cf1ac3dedbd91a approved |
| T4 | S7, S8 | worker (resumed T1), test-first; native review (Risk: item 2) | `14fba11`, review-23e82d0798306fb6 approved; `89f200b` advisories, assess not due |
| T3 | S5, S6 | worker, test-first; native review (Risk: item 2, privacy rule for diagnostics) | `20a0da9`, review-c498d5aaa3edb6b2 approved |

## Log

- L1 User request: "Lets work the follow-ups" (CLI `--version` from metadata; run the opt-in documentation
  suites; fix `test_migration_e2e` and `test_form_lifecycle`).
- L2 Opt-in documentation suites (`ACCESS_DOCUMENTATION_FIXTURES_TEST=1`, `ACCESS_STARTUP_CONTROL_TEST=1`):
  67 passed, 4 failed, all with the error text reduced to `AccessMcpError`:
  `test_documentation_deadline.py::test_disallowed_path_is_refused_inside_the_owned_child` (expects
  `Path not allowed`), `test_documentation_encrypted_reopen.py::test_encrypted_wrong_or_missing_password_fails_closed`
  (expects `5003031`), `test_documentation_pipeline_e2e.py::test_inspect_unknown_requested_name_is_a_hard_error`
  and `..._via_odbc_is_a_hard_error` (expect `Unknown requested table name(s): NoSuchTable`). Cause: the
  class-name-only diagnostic rule `0b76964` (2026-10-20, before v0.3.0); the worker error path is unchanged
  since v0.3.0. `test_export_xlsx.py` needs `ACCESS_TEST_DB` (not run).
- L3 Live DEBUG run: form `DoCmd.Save(5, "Form_GateForm")` fails "isn't open"; migration reads through the
  ODBC fallback (DAO path failed silently, `application/migration.py:286-287`) and fails with `index
  PrimaryKey already exists`. Explorer evidence: renderer phase 3 `backends/migration/__init__.py:134-150`
  skips an index only when its columns are within `table.primary_key`; ODBC `is_primary` is always False
  (`backends/odbc.py:318-336`).
- L4 Decisions: migration "Fix it (recommended)"; form VBA "Fix it (recommended)"; documentation errors
  "Allow these messages (recommended)".
- L5 T2: first pass skipped `DoCmd.Save` for every document module in the shared save helper; parent sent it
  back because direct `Form_`/`Report_` writes outside a design-view save would report success without
  persisting (plan-109 honesty). Final: `persist_with_owner=True` only from `set_control_event_procedure`
  (inside `_with_design_view(save_flag=1)`); every other write keeps the save attempt. 3 pins for direct
  writes RED then GREEN; 400 focused unit pass. Live: `test_form_lifecycle.py` 1 passed.
- L6 T3: `AuthoredMessageDiagnostic`; texts "Path not allowed", "Unknown requested table name(s):
  NoSuchTable" (only caller-requested exact-str names), "Database open refused: wrong or missing database
  password (driver refusal code 5003031|-1905)". 439 documentation unit pass. Live: deadline 4, encrypted
  reopen 6, pipeline 34 passed.
- L7 T1: ODBC primary key = index with `is_primary`, or unique index named `PrimaryKey` (case-insensitive);
  renderer skips the PK index by column equality and prefixes a colliding secondary index name with its
  table only on SQLite/PostgreSQL; no golden changed. First live run 3/5: transfer failed behind
  `[sanitized: transfer_data]`; a temporary out-of-repo pytest plugin showed `Selected backend does not
  support migration; missing: get_columns`. Product defect since `3fd2090` (transfer required the full
  extraction surface; DAO has no `get_columns`): transfer now requires only lifecycle + `execute_query`;
  `_sanitize_error` keeps the real text with `strip_password`. Unit 3060 passed / 3 skipped; ruff clean;
  pyright 0; live `test_migration_e2e.py` 5 passed; no MSACCESS.EXE left.
- L8 Review advisories: T3 WARNING R1-open-refusal-marker-scope (password marker and code matched anywhere
  in the raw message, which includes the caller's path: a misleading refusal, no disclosure). T2
  SUGGESTION R1-prefix-fallback-save-skip (name-prefix fallback when the component type is unreadable;
  not reachable live). T1 WARNING R1-ERR-TEXT-PASSTHROUGH (`_sanitize_error` now forwards real text with
  only passwords stripped, at every call site, so server/user/database names in driver errors reach the
  caller); WARNING R1-PK-NAME-HEURISTIC (a unique secondary index literally named `PrimaryKey` on
  non-key columns would become the target's primary key).
- L9 User decisions on T1 advisories: "Also strip user and server names (recommended)" -> S7; "Leave it,
  document the limit" -> S8; delivery "Merge and push after the fixes".
- L10 T4 `14fba11`: `_sanitize_migration_text` (password strip, identity values -> `***`, URL DSNs ->
  `scheme://***`) used by `_sanitize_error` and upload reasons; `errors.py` unchanged; docs
  `docs/02-contracts.md` "Migration behavior". RED 5 failed, GREEN; unit 3065 passed; live migration 5/5.
  review-23e82d0798306fb6 approved: WARNING R1-url-dsn-driver-suffix-gap, SUGGESTION
  R1-identity-key-list-coverage. Parent fixed both inline in `89f200b` (driver suffix `+name` in the URL
  scheme; keys DSN, FileDSN, DataSource, Servername, Address, Addr, WSID; docs list the covered forms and
  say other URL schemes are not recognized): RED then GREEN; unit 3066 passed / 3 skipped; assess not due.
  Merged to main and pushed per the user ("Merge and push after the fixes").
