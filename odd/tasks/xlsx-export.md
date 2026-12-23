# ODD Feature: Reliable xlsx export

Make the Access xlsx export work, or fail honestly, on Click-to-Run Office.
Branch `fix/xlsx-export` from main `ee16dbb`.

## Specs

- S1: find why `test_docmd_export_roundtrip` produces a 0-byte `.xlsx` while the export returns Ok, and
  why `test_docmd_export_custom_sheet_name` passes. The cause is observed live, not inferred, and fixed
  if it is in this project.
- S2: an xlsx export never reports success with a missing or empty file, whatever the cause: it returns
  an error that says the file is empty. Other export formats keep today's behavior.
- S3: `IisamProviderProbe` (`application/xlsx_capability.py`) also recognizes the Excel engine that
  Click-to-Run Office registers under
  `HKLM\SOFTWARE\Microsoft\Office\ClickToRun\REGISTRY\MACHINE\Software\Microsoft\Office\16.0\Access Connectivity Engine\Engines\Excel`.
  Applied only if S1 shows the export works reliably; otherwise the probe stays as it is and the
  reason is recorded.
- S4: unit tests pin S2 and S3 without Access; live tests run against copies of the Northwind fixture
  `tests/fixtures/test_db.accdb`, whose SHA-256 (`8e1cdd683fb9cc50...`) must not change.
- S5: `export_data` (all formats) and `generate_sql` accept an output file that does not exist yet inside
  an allowed folder; a path outside, through `..`, or in a missing folder stays refused with today's
  `Output path not allowed: <path>` and writes nothing.
- S6 (user: "Write the file with openpyxl (recommended)"): on every backend except `com`, xlsx export reads
  the rows through the current backend and writes the workbook with openpyxl, without opening Access. The
  sheet name, header row, row count and typed values (numbers, dates, booleans, empty cells) are right.
  Text that starts with `=` stays text and is never written as a formula. Without openpyxl the call
  returns a clear error that says how to install the optional `xlsx` extra and writes nothing. S2 and the
  staging rule apply. This replaces the SQL fallback, which never worked; it and the driver probe (S3) are
  removed if nothing else uses them.
- S7 (user: "Yes, fix it here (recommended)"): `generate_sql` works on the `odbc` backend (today:
  `asdict() should be called on dataclass instances`); `dao` output does not change.
- S8 (parent finding, follows S2): a query the backend reports as failed is an error in every export
  format and writes no file; it was exported as an empty file with success.
- S9 (user: "Installer includes it (recommended)"): `scripts/install.ps1` installs the `xlsx` extra.

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1-S4 | worker, live diagnosis then test-first; native review if due | `2c6b156` |
| T2 | S5 | parent inline, test-first; native review (Risk: item 2, folder guard) | `91687c4`, review-e501e6695b094470 approved, no findings |
| T3 | S6, S8 | worker, test-first; native review if due | `d840ad0` |
| T4 | S7 | worker, test-first, separate commit | `4ee1e1c` |
| T5 | S9 | parent inline, test-first | `4010999` |

## Log

- L1 User: "Do you remember that we have the nothwind db for work the testing?", then "go head" to: find
  the empty-file cause; report an error whenever the file is empty; teach the check about Click-to-Run
  Office only once the export works reliably.
- L2 Evidence: the 3 tests skip because the probe is False, not because `ACCESS_TEST_DB` is unset (the
  conftest falls back to the fixture). The engine key exists only in the Click-to-Run registry area;
  `ACEEXCL.DLL` is installed. With the probe forced True by an out-of-repo pytest plugin: custom sheet
  name passed, round trip failed `xlsx file is empty` (0 bytes) after an Ok result, SQL fallback is a
  placeholder that always skips. The probe is used at `application/db_export.py:153`.
- L3 S1 cause (worker, live, 3 of 3 runs): `AccessAdapter.export_table_to_xlsx` passes SpreadsheetType `14`
  to `DoCmd.TransferSpreadsheet`; Access rejects it (`A value you entered for the spreadsheettype argument
  is invalid.`, 4781), the backend swallows the error and returns 0, and `export_data` returns Ok. Both
  live tests pre-create a 0-byte target and export a table `Users` that Northwind does not have; the
  custom-sheet test only checks that the file exists. The sheet name is ignored. With type `10`, exporting
  `Customers` to a fresh path works (openpyxl: 1 sheet, 6 rows with header); to an existing 0-byte file it
  fails (`External table is not in the expected format.`). Fixture hash unchanged, no Access left running.
- L4 Parent decision: `tests/unit/test_backends_access.py` (pins type 14) and `tests/unit/test_database.py`
  (expects Ok with a 0-byte file) are added to T1's surfaces, because they pin the bug being fixed.
- L5 T1 `2c6b156`: type 10, sheet name passed, errors propagate, staged file checked then moved into place;
  a successful export replaces an existing workbook with all its sheets, like CSV/JSON. Parent: unit 3078
  passed / 3 skipped, live 3 passed / 1 placeholder skip, fixture hash unchanged.
- L6 Parent finding: `export_data` and `generate_sql` refused every new output file, in all formats
  (`application/database.py:1065,1397` used the folder check in must-exist mode; tests created the file
  first). Proved with a CSV export of a Northwind copy over ODBC. RED 4 new-file cases, GREEN.
- L7 Parent live check per backend: `com` xlsx to a new file OK (5 rows, sheet `Data`); `auto`/`dao` fail
  with DAO error 3251 `Operation is not supported for this type of object.` (also with direct
  `SELECT ... INTO [Excel 12.0 Xml;...]`, which leaves a junk file); `odbc` has no `execute_raw_sql`.
  `generate_sql` fails on `odbc`, works on `dao`. T1's live tests only covered Access, and S3 made the
  probe say yes, so the default backend moved from a clear "requires the access backend" error to 3251.
- L8 User decisions: default-backend xlsx "Write the file with openpyxl (recommended)" -> S6;
  `generate_sql` on odbc "Yes, fix it here (recommended)" -> S7.
- L9 T3/T4 (worker) plus parent corrections, each RED then GREEN: Decimal was written as text, now a number
  (NaN/infinity as text); DAO dates were ISO text, now real dates through `execute_query(native_dates=True)`,
  used only by xlsx (CSV, JSON and query results unchanged); time zones dropped; dates before 1899-12-30 as
  text; `QueryResult(success=False)` was ignored by the export (S8).
- L10 Live matrix on Northwind copies, always new files: auto/dao and odbc export csv, json, xlsx and SQL;
  com exports xlsx and returns errors for csv/json ("does not support query_data") and SQL (raw
  AttributeError text), as before. ODBC SQL: 8 tables, 6 primary keys, no foreign keys (the driver does not
  expose relationships here); dao SQL byte-identical. Missing table: error in every format, no file left.
  Unit 3107 passed / 3 skipped; live `test_export_xlsx.py` 6 passed, 0 skipped; fixture hash unchanged; no
  Access left running.
- L11 T5: Pester RED 19/1, GREEN 20/0; real `install.ps1 -NoRegister` run with isolated UV_TOOL_DIR and
  UV_TOOL_BIN_DIR installed openpyxl 3.1.5; the user's global tool (0.4.0) was not touched.
- L12 Native review of the whole range `bae55b3..0e5c820` (risk, escalated item 1): review-e34dbe0f45fadc67
  approved. SUGGESTION R1-odbc-gensql-backend-write (the ODBC adapter writes the SQL file without its own
  folder check; every product path goes through the facade guard first). SUGGESTION
  R1-xlsx-staging-leftover (a process killed mid-export can leave the hidden temporary workbook next to the
  target, inside a folder the caller allowed). Neither changed.
