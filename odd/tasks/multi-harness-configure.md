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
| T1 | S1, S5, S6 | inline, test-first | pending |
| T2 | S2, S3, S5 | inline, test-first | pending |
| T3 | S4, S5 | inline, test-first | pending |
| T4 | S7 | inline | pending |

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
