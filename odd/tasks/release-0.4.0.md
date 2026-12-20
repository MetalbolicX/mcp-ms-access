# ODD Feature: Release 0.4.0

Prepare the 0.4.0 release candidate: version bump, changelog, qualification report.
Branch `release/0.4.0` from main `55dfa82`; previous release tag `v0.3.0`.

## Specs

- S1 (user: "Prepare the 0.4.0 release (recommended)"): the package version is `0.4.0` everywhere it is
  stated: `pyproject.toml`, the CLI `--version` text (`src/ms_access_mcp/cli.py:2414`, today a hard-coded
  `ms-access-mcp 0.3.0`) and its test (`tests/unit/test_cli_basic.py:45`), and the project entry in
  `uv.lock` if it records the version. `serverInfo.version` already comes from package metadata.
- S2: `CHANGELOG.md` (new) with a `0.4.0` section covering the commits since `v0.3.0`, grouped as Added /
  Changed / Fixed / Security, written for users of the server (what they see or must do), not commit by
  commit; it names the dependency upgrade (MCP SDK 1.30 -> 2.3) and anything a user must change. The
  user approves the text before release.
- S3: `docs/release/0.4.0-report.md` following the 0.3.0 report's gate matrix (G1-G13). Gates runnable
  here are run and recorded with evidence; gates that need Microsoft Access, an installed tool or a real
  MCP client are marked PENDING (operator) with the exact command from the 0.3.0 report. Nothing is
  marked GREEN without observed evidence.
- S4: no push, tag or publish; the user decides those after the operator gates.

## Tasks

| ID | Specs | Route | Commit |
| --- | --- | --- | --- |
| T1 | S1-S3 | worker, one commit per deliverable (version bump, changelog, report) | `c544629`, `74654c9`, `e697e88`; review-fbb4836d699b8887 approved |
| T2 | S2, S4 | user approves changelog; operator gates; user decides tag/push | changelog approved; gates `4ea7fb3`; merged to main, not tagged or pushed |

## Log

- L1 User request: "So, what is next?" then chose "Prepare the 0.4.0 release (recommended)".
- L2 Evidence: 86 commits since `v0.3.0`; version literals at `pyproject.toml:3`, `cli.py:2414`,
  `test_cli_basic.py:45`; previous reports `docs/release/0.1.0..0.3.0-report.md`; Access COM integration
  tests cannot run in the agent sandbox (segfault), so G5-G7, G9-G11 need the operator.
- Risk: item 5 (release).
- L3 T1 (worker): RED `assert 'ms-access-mcp 0.4.0' in 'ms-access-mcp 0.3.0'`, GREEN; `uv.lock` project
  version line updated only. `.venv` metadata still says 0.3.0 until `uv sync` (serverInfo.version reads
  metadata). Gates here: G2 lint/types green (pre-existing `ruff format` drift in `cli.py`), G3 3023
  passed / 3 skipped, G12 core 21 / full 131 PASS, G13 119 passed; G1, G4-G11 pending operator. Parent
  spot-checked changelog claims (discard tool name, resultType, ODBC readonly, progressToken).
- L4 Native review (readability, escalated item 5): review-fbb4836d699b8887 approved. WARNING R2-001
  G2 labeled GREEN despite the format drift -> label reworded. SUGGESTION R2-002 CLI `--version` is
  hard-coded (derive from package metadata like serverInfo.version) -> not done, release scope.
- L5 User: "Work on item 2" (run the nine operator gates). Parent ran `uv sync --locked --all-extras`:
  installed metadata now `0.4.0`, all six optional packages kept. Global tool before the gates:
  `ms-access-mcp v0.3.0` in `C:\Users\MetalbolicX\AppData\Roaming\uv\tools`. User: "Yes, install
  the candidate globally" for G1/G11 (roll back by reinstalling from tag `v0.3.0`).
- L6 Operator gates (worker, 2026-12-18): G1, G4, G6-G11 GREEN; G5 green per file with the two pre-existing
  0.3.0 reds (`test_migration_e2e` 4 failed/1 passed, `test_form_lifecycle` 1 failed); no orphan
  MSACCESS.EXE; global tool 0.3.0 -> 0.4.0; fixture hash unchanged. Parent checks: G7 `success` means the
  compile command was accepted (by design, `step5_qualify.py:161`, same as 0.3.0); stdio smoke checks a
  fixed list of 20 core tools by name (21 total); 9 documentation/export integration files are opt-in
  (`ACCESS_DOCUMENTATION_FIXTURES_TEST=1`) and were not run, as in 0.3.0 - both noted in the report.
  Verdict GREEN for the release candidate.
- L7 User: "1. Approve and merge to main" -> CHANGELOG.md approved as written; release/0.4.0 merged into
  main locally. No tag and no push (not requested).
