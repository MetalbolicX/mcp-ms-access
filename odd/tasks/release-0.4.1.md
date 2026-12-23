# ODD Feature: Release 0.4.1

Bug-fix release with everything merged since `v0.4.0`.
Branch `release/0.4.1` from main `dcc7f23`.

## Specs

- S1: version `0.4.1` in `pyproject.toml` and `uv.lock`; `--version` and `serverInfo.version` follow the
  package metadata.
- S2: `CHANGELOG.md` has a `0.4.1` section for users; the user approves it before the tag. `0.4.0` gets its
  release date.
- S3: `docs/release/0.4.1-report.md` with the G1-G13 gates of `docs/release/0.4.0-report.md`, plus G14: every
  export (csv, json, xlsx, SQL) on every backend, always to a new file. Nothing is GREEN without observed
  output. The documentation suites run with their flags on.
- S4: the gates use an isolated tool install (`UV_TOOL_DIR`, `UV_TOOL_BIN_DIR`); the user's global tool
  stays at 0.4.0 until the user agrees to replace it.
- S5: tag `v0.4.1` (annotated) and push only after the gates are green and the user approves the changelog.

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1, S2 | parent inline | `bb34c2f` |
| T2 | S3, S4 | worker (gates), parent checks | report commit; fixes `a29e72f`, `c512b94` |
| T3 | S5 | parent, after user approval | |

## Log

- L1 User: "merge and push and help to release v0.4.1". Merged and pushed `dcc7f23`.
- Risk: item 5 (release).
- L2 Gates (worker, isolated install, global tool stayed 0.4.0): 13 of 14 green; G5 one failure in
  `test_migration_sqlite.py`, a stale fake after `77c929f` (`a29e72f`, 9/9). GitHub CI failed on pushed
  `dcc7f23`: openpyxl missing from the `dev` extra (`c512b94`; clean-environment CI steps green). The parent
  had not run that integration file after `77c929f`, nor a clean environment before pushing. From now on:
  tag only after GitHub CI is green on `main`.
- L3 Native review of the release branch (readability, escalated item 5): review-3ddaf25c42d4fb78 approved;
  wording and comment suggestions only (R2-001..R2-005), not applied.
- L4 User: changelog "Approve: merge, push, tag when CI is green"; global tool "Yes, update it
  (recommended)" after the tag.
