# ODD Feature: configure MCP registration for Pi, Claude Code and Codex

Extend `configure` beyond opencode with `pi`, `claude` and `codex` targets.
Hybrid strategy (user decision L2): file transactions where the file is small and
ours to edit; the harness's own CLI where the harness owns the file.

## Specs

- S1 `configure pi` writes `mcpServers.ms-access = {"command": <exe>, "args": [...]}`
  into `.pi/mcp.json` under the CWD by default, or into the user file with
  `--global` (`$PI_CODING_AGENT_DIR/mcp.json`, else `~/.pi/agent/mcp.json`).
  Unrelated keys and servers survive; an existing file is backed up
  (`<name>.bak-<ts>`) and replaced atomically; missing parent directories are
  created. Source: Pi docs "Pi reads user-level servers from `~/.pi/agent/mcp.json`
  and project servers from `.pi/mcp.json`."
- S2 `configure claude` (no scope flag) writes the same transaction into
  `.mcp.json` under the CWD with entry `{"type": "stdio", "command": <exe>, "args": [...]}`.
- S3 `configure claude --global` (user scope) and `configure claude --local`
  (local scope) never write `~/.claude.json` directly: they run
  `claude mcp add-json -s user|local ms-access <json>` and, for removal,
  `claude mcp remove -s user|local ms-access`. The existing entry is read
  read-only from `$CLAUDE_CONFIG_DIR/.claude.json` (else `~/.claude.json`):
  top-level `mcpServers` for user, `projects[<cwd as posix>].mcpServers` for local.
  `--global` and `--local` are mutually exclusive. `claude` not on PATH -> exit 3.
- S4 `configure codex` targets the user config only (`$CODEX_HOME/config.toml`,
  else `~/.codex/config.toml`) through `codex mcp add ms-access -- <exe> <args...>`
  and `codex mcp remove ms-access`. The existing `[mcp_servers.ms-access]` is read
  read-only with `tomllib`. `codex` not on PATH -> exit 3. Malformed TOML -> exit 1,
  no CLI call.
- S5 Shared semantics for S1-S4: identical existing entry -> exit 0 no-op;
  differing entry -> exit 1 `conflict` and nothing written unless `--force`;
  `--remove` deletes only `ms-access` (absent -> exit 0 no-op); malformed JSON ->
  exit 1, nothing written; `--profile`, `--exe-path` and `--python-mode` behave as
  in `configure opencode`; executable not found -> exit 3, nothing written.
- S6 `configure opencode` behavior and output stay unchanged.
- S7 Help text, README and docs/02, docs/03 describe the new targets.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1, S5, S6 | inline, test-first | 14a9ac8 (done) |
| T2 | S2, S3, S5 | inline, test-first | f1081d0 (done) |
| T3 | S4, S5 | worker (context backstop), test-first | 1e52375 (done) |
| T4 | S7 | dropped: docs ship with each behavior commit | n/a |

## Follow-ups (native review, informational, not fixed here)

Review lineage `review-7cebfa485d12f8ad` (high tier, 4 lenses) returned `approved` with 18
non-blocking findings. Highest-value ones:

- `harness_config.py` `run_cli`: `subprocess.TimeoutExpired` is not caught, so a hung
  `claude`/`codex` surfaces a traceback instead of the `Error:` line and exit 1.
- `codex_existing` catches only `TOMLDecodeError`; `OSError` on the read path escapes.
- `same_entry` assumes the existing entry is a dict; a non-dict entry raises `TypeError`.
- `register_via_cli` with `--force` removes then adds; if the add fails, the old entry is gone.
- Claude local-scope key uses `Path.resolve().as_posix()`; a differing drive-letter case
  could miss the entry and skip conflict detection.
- Readability suggestions: duplicated error strings, helper duplication in tests.

## Log

- L1 (user, verbatim): "The current feature of this project CLI is to configure the MCP server for opencode AI harness. However, I want you to make a search to implement the MCP for other popular harnesses such as Codex, Claude code and Pi agent (now v1 has native mcp support). You can get the memories of the opencode"
- L2 (user decision): "Implement, my recommendation" — Pi and Claude project scope edit files
  directly; Claude user/local and Codex go through their native CLIs.
- L3 (evidence): sandboxed `CLAUDE_CONFIG_DIR` drill with claude 2.1.302:
  `add-json` on an existing name exits 1 ("already exists"); `-s local` stores under
  `projects["C:/..."]` (forward slashes); `-s project` writes `.mcp.json`; `remove`
  on a missing name exits 1. Codex `mcp add` silently replaces an existing entry and
  `mcp remove` of a missing name exits 0 (source `codex-rs/cli/src/mcp_cmd.rs`);
  `codex` is not installed locally, so Codex is verified only against a fake runner.
- L4 (decision): no external validator for Pi/Claude files: `pi mcp list` and
  `claude mcp list` connect to every server and fail on unrelated ones.
- L5 (evidence, T1): RED 13 failed (`invalid choice: 'pi'`), GREEN 14 passed;
  configure/surface suites 71 passed after pinning the new family member; ruff and
  pyright clean on changed files. Live: `configure pi --global --python-mode` with an
  isolated `PI_CODING_AGENT_DIR`, then `pi mcp list` -> "ms-access: connected, 21 tools", rc 0.
- L6 (evidence, T2): RED 16 errors (no `run_cli`), GREEN 39 passed; ruff and pyright
  clean. Live drill with real claude 2.1.302 and a sandboxed `CLAUDE_CONFIG_DIR`:
  user register rc0 -> rerun "already registered" rc0 -> other profile conflict rc1 ->
  `--force` rc0 -> `--local` rc0 (rerun no-op, so the projects key matches) -> project
  `.mcp.json` rc0 -> remove rc0 -> remove again "not registered" rc0;
  `claude mcp list` -> "ms-access ... Connected".
- L7 (evidence, T3, gentle-ai-worker + parent re-run): RED 12 failed (`invalid choice:
  'codex'`), GREEN 12 passed; configure suites 74 passed; ruff and pyright clean.
  Not verified live: codex is not installed, so only the fake runner proves the argv.
- L8 (close): full unit suite 2 failed / 2294 passed / 3 skipped. Both failures are
  `test_cli_configure.py::TestConfigureOpencodeS5CwdDefault` ("opencode debug config
  validation failed"): those tests run the real, unmocked `opencode` validator. They pass
  alone on HEAD (2 passed) and with every configure suite together (113 passed); the
  diff against main removes no opencode code (only one docstring line). Treated as the
  known environment-dependent flake in that file (plans 041/049), not fixed here.
  Native review: assess on main..HEAD -> reviewDue high_risk (process_boundary,
  subprocess in harness_config.py); inspect stopped with `managed_assets_outdated`,
  whose continuation `gentle-ai.exe sync --agent pi` changes the user's Pi install
  and needs the user's decision.
- L9 (close, review completed): codegraph 1.6.2 installed via scoop (main bucket, hash
  verified) plus a `shim.exe`-based `codegraph.exe` in ~/scoop/shims, because the release
  ships only a `.cmd` shim, which Go `exec` and Node `spawn` refuse. `gentle-ai sync --agent pi`
  then succeeded. Review lineage review-7cebfa485d12f8ad: 4 lenses, 10 files, 999 lines,
  state approved; acknowledgement burned authority. 18 informational findings recorded above.
