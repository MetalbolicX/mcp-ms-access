# ODD Feature: Clear `com` export messages and leftover Excel staging files

Branch `fix/export-messages-and-staging` from main `dfa2d12` (v0.4.1).

## Specs

- S1: with `DatabaseUseCases(backend="com")`, csv, json and `generate_sql` return an error that names what is not
  supported and what to do. No adapter class names or Python errors. Nothing is written. xlsx on `com` and
  every other backend behave as before.
- S2: an Excel export first removes staging files left in the target folder by a killed export. Only
  regular files with the exact staging name (`.<target>.<uuid4 hex>.tmp.xlsx`) that have not changed for one
  hour, so an export running in another process is safe. A file that cannot be removed never fails the export.
- S3: opening a database and `transfer_data` follow `ACCESS_MCP_BACKEND` (`dao`, `odbc`; invalid is an error).
  `com` behaves like `auto`. An explicit `dao`/`odbc` wins. Unset changes nothing.

## Log

- L1 User: "Lets work on the clearer message for CSV, etc. And the clean up of the temporary file"
- Risk: item 1 (deletes files in a user folder).
- L2 The live check of `29d3afd` showed the setting was ignored on open: `DatabaseUseCases` passed an explicit
  "auto". User: "Make the setting work (recommended)"; for `com`, "Treat it like auto, and document it
  (recommended)". Risk item 3 (shared backend selection). Creating a database keeps using DAO.
- L3 review-40d0deca2efd2494 approved `29d3afd` + `a7ad164` (two suggestions, not applied: `unlink` never follows
  a link). Independent verify: S1-S3 met. Fixed from it: an export target named like a staging file is never
  swept, and an empty setting means `auto`. Older defect found: `create_access_database` path check.
