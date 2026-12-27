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

## Tasks

| ID | Specs | Outcome | Commit |
| --- | --- | --- | --- |
| T1 | S1, S4 | the test, and the list of what fails | |
| T2 | S2 | serialization | |
| T3 | S3 | compact and repair | |

## Log

- L1 User: "Right after 0.4.2 (recommended)" for `extract_schema` and `get_system_tables`, with "a test that calls
  every tool through the real server"; "After 0.4.2 (recommended)" for `maintenance_compact_repair`.
- Risk: item 1 (S3 replaces the user's database file).
