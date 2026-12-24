# ODD Feature: Clear `com` export messages and leftover Excel staging files

Branch `fix/export-messages-and-staging` from main `dfa2d12` (v0.4.1).

## Specs

- S1: with `ACCESS_MCP_BACKEND=com`, csv, json and `generate_sql` return an error that names what is not
  supported and what to do. No adapter class names or Python errors. Nothing is written. xlsx on `com` and
  every other backend behave as before.
- S2: an Excel export first removes staging files left in the target folder by a killed export. Only
  regular files with the exact staging name (`.<target>.<uuid4 hex>.tmp.xlsx`) that have not changed for one
  hour, so an export running in another process is safe. A file that cannot be removed never fails the export.

## Log

- L1 User: "Lets work on the clearer message for CSV, etc. And the clean up of the temporary file"
- Risk: item 1 (deletes files in a user folder).
