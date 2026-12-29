# ODD Feature: Every tool works through the real MCP server

Branch `fix/tools-through-server` from main `c67a818` (v0.4.2).

## Specs

- S1: a test calls every tool of the `full` profile through the MCP server on scratch copies, with valid arguments.
  A tool that raises, returns something that is not JSON, or fails with an internal Python error fails the test. A
  new tool without a case fails it too.
- S2: `extract_schema` and `get_system_tables` return their data (today: `TypeError`, not JSON serializable), and
  the output of `extract_schema` is accepted as it is by `upload_schema` and `transfer_data`.
- S3: `maintenance_compact_repair` compacts the database (today: `AccessAdapter` has no `compact_repair`). It works
  on a new file and replaces the original only after that file opens; a failure leaves the original untouched.
- S4: other tools that S1 finds broken are listed here first; the user decides what to fix in this branch.
- S5: versioning exports write the real text of reports, macros and queries (Access types: query 1, form 2, report 3,
  macro 4, module 5). An empty or failed export is an error and leaves an earlier file untouched; so is a name that
  does not exist. `versioning_export_all` lists every object and reports what it could not export; form and report
  code modules are not exported as standard modules. `versioning_export_schema_ddl` writes the tables and
  relationships. `versioning_import_all` restores what `versioning_export_all` wrote into an empty database.
- S6: `create_table` honours `primary_key`, also on several columns; `create_query` and `save_query` succeed when the
  query is created, and leave nothing behind when they fail; `create_relationship` works on such a table.
- S7: `get_migration_status` returns its data (dates as ISO text).
- S8: `maintenance_repair_with_access_cli` finds Access in the Click-to-Run folder (`root\Office16`) too.
- S9: a fix removes the strict xfail of its tool in `tests/helpers/every_tool_cases.py` and checks the real effect.

Out of scope here, after the DSN-less skill: form and report sections, report controls, `export_report_to_text`,
`import_report_from_text`, `get_control_event_procedures`, `vba_list_procedures`, `delete_module`, the bulk property
setters that report success for a failed change, `get_database_properties`.

## Tasks

| ID | Specs | Outcome | Commit |
| --- | --- | --- | --- |
| T1 | S1, S4 | the test, and the list of what fails | `88b3117` |
| T2 | S5, S9 | versioning exports and imports | `78a1029` |
| T3 | S2, S6, S7, S9 | tables, queries, serialization | `4b16d1e` |
| T4 | S3, S8, S9 | compact and repair | `53612ec`, `67157a6` |

## Log

- L1 User: "Right after 0.4.2 (recommended)" for `extract_schema` and `get_system_tables`, with "a test that calls
  every tool through the real server"; "After 0.4.2 (recommended)" for `maintenance_compact_repair`.
- L2 T1 result: 131 tools called; 28 fail and 5 report success without the effect. The parent reproduced a versioning
  export that replaced a good file with an empty one and reported success.
- L3 User: "Dangerous ones first, then the skill (recommended)": S2, S3 and S5-S8, released as 0.4.3.
- L4 Reviews approved, one per commit: review-86859b163cc00943 (`78a1029`), review-5b238177926479c4 (`4b16d1e`),
  review-29bba2f42e05868c (`53612ec`), review-bc80783dbf9a3f43 (`67157a6`).
- L5 Independent check at `67157a6`: S2, S3 and S5-S9 pass. Unit 3260 passed, 3 skipped; server test 118 passed,
  14 xfail; linked tables 12 passed. Not proven by it: a real failed object inside `versioning_export_all`, and
  compacting a password-protected database (covered by the live suite).
- Risk: item 1 (S3 replaces the user's database file; S5 overwrites exported files and imports objects).
