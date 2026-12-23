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

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1-S4 | worker, live diagnosis then test-first; native review if due | |

## Log

- L1 User: "Do you remember that we have the nothwind db for work the testing?", then "go head" to: find
  the empty-file cause; report an error whenever the file is empty; teach the check about Click-to-Run
  Office only once the export works reliably.
- L2 Evidence: the 3 tests skip because the probe is False, not because `ACCESS_TEST_DB` is unset (the
  conftest falls back to the fixture). The engine key exists only in the Click-to-Run registry area;
  `ACEEXCL.DLL` is installed. With the probe forced True by an out-of-repo pytest plugin: custom sheet
  name passed, round trip failed `xlsx file is empty` (0 bytes) after an Ok result, SQL fallback is a
  placeholder that always skips. The probe is used at `application/db_export.py:153`.
