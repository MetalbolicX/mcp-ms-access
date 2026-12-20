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

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T0 | - | parent inline, test-first | `98c71fd`, assess not due |
| T1 | S1, S2, S6 | worker, test-first; native review (Risk: item 3, DDL written to targets changes) | |
| T2 | S3, S4, S6 | worker, test-first; native review (Risk: item 1, VBA persistence) | |
| T3 | S5, S6 | worker, test-first; native review (Risk: item 2, privacy rule for diagnostics) | |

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
