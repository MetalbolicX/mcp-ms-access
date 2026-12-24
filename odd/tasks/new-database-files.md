# ODD Feature: Create and convert databases into new files

Branch `fix/new-database-files` from main `2f49687`.

## Specs

- S1: `create_access_database` and `convert_legacy_database` accept an output file that does not exist yet, only
  inside the allowed folders. They never replace an existing file. Confirmation is unchanged.

## Log

- L1 User: "Fix it and test the four similar places (recommended)". Of the four, only
  `convert_legacy_database` had the bug; `deploy_dev_copy`, the versioning imports and compare read existing files.
- Risk: item 2 (path guard).
