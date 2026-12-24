# ODD Feature: Create and convert databases into new files

Branch `fix/new-database-files` from main `2f49687`.

## Specs

- S1: `create_access_database` and `convert_legacy_database` accept an output file that does not exist yet, only
  inside the allowed folders. They never replace an existing file. Confirmation is unchanged.

## Log

- L1 User: "Fix it and test the four similar places (recommended)". Of the four, only
  `convert_legacy_database` had the bug; `deploy_dev_copy`, the versioning imports and compare read existing files.
- L2 review-7cabb95626f599a1 approved `64e2e54`. Independent verify: S1 met, one blocker: both tools wrote into
  an NTFS data stream of an existing file (`file:stream`). Fixed in the shared `is_path_allowed`, which exports
  also use. JRO itself never overwrites an existing destination, so the check-then-write gap cannot lose data.
- Risk: item 2 (path guard, shared).
