# ODD Feature: per-project configure (allowed folder + Pi project MCP enabling)

Make `configure <harness>` produce a registration that can actually open databases, and
let `configure pi` work per project when the user's global Pi config disables MCP.
Workflow (user, L2): install once globally with the installer, then run the CLI per project.

## Specs

- S1 Every `configure` target (`opencode`, `pi`, `claude`, `codex`) accepts `--allow-dir <folder>`,
  repeatable. Each folder is resolved to an absolute path (`.` means the current directory).
  The registered entry then carries `ACCESS_MCP_ALLOWED_DIRS` set to those absolute paths joined
  with `;`, in the harness's own format: `env` for Pi and Claude JSON entries, `environment` for
  the opencode entry, `--env ACCESS_MCP_ALLOWED_DIRS=<value>` for `codex mcp add`.
- S2 A `--allow-dir` folder that does not exist ends with `Error:` naming the folder, exit 1,
  nothing written and no harness CLI call.
- S3 Without `--allow-dir`, every target writes exactly what it writes today (no `env` /
  `environment` key), so existing entries keep matching and S6 of multi-harness-configure holds.
- S4 Conflict rules include the allowed folders: an existing entry whose allowed folders differ
  from the requested ones is a conflict (exit 1) unless `--force`; identical is a no-op.
- S5 `configure pi` in project scope (no `--global`, not `--remove`) also ensures
  `<cwd>/.pi/settings.json` has `+builtin:mcp` and `+builtin:codemode` in its `extensions` list:
  it removes `-builtin:mcp` / `-builtin:codemode` entries from that project list, appends the
  missing `+` entries, keeps every other key and entry, backs the file up and replaces it
  atomically like the other writers, and creates it when absent. Already present: no write.
  stderr reports `Enabled Pi built-in MCP for this project in <path>` when it wrote.
  A malformed or unreadable `.pi/settings.json` ends with `Error:` naming it, exit 1, and
  `.pi/mcp.json` is not written either. `--global` and `--remove` never touch it.
- S6 The Claude `--force` restore guard (multi-harness-configure S13) blocks re-adding a previous
  entry whose `env` holds any key other than `ACCESS_MCP_ALLOWED_DIRS`; an entry whose `env`
  holds only that key (a folder path, not a secret) is restored as before.
- S7 Help text, README (`Register with an agent harness`, including that the server opens no
  database until `ACCESS_MCP_ALLOWED_DIRS` is set, and the Pi project-trust note) and
  docs/02, docs/03 describe the new option and the Pi settings behavior.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1-S7 | worker (context backstop), test-first | this commit (done) |

## Log

- L1 (user, verbatim): "Can automatic CLI be working (done)? Why, because I want to install on this windows machine the Ms Access MCP so that I can work on a personal database of strength training and nutrition. So, I will do some cleaning, manipulation and migrations using pi agent (gentle-shell)"
- L2 (user, verbatim): "I wanted the configuaration be local on each project, because I don't want to pollute the global pi config with a mcp servers that are not used" and "What do you suggest to extend the CLI? Doesn't pi work like opencode and the local opencode.json? The workflow I want is to manually execute the CLI and flag to make the configuaration. Previously the Ms Access MCP must be installed. We created the automatic installer so be used gloabally on a windows machine"
- L3 (user decision): "Yes, implement both" (`--allow-dir` on all targets, per-project Pi MCP enabling).
- L4 (evidence): `safety.allowed_dirs_from_env()` returns `[]` when unset and `is_path_allowed`
  returns False for an empty list, so every MCP tool rejects every path; neither
  `scripts/install.ps1` nor any configure target sets the variable; it is unset in the user and
  machine environment. `~/.pi/agent/settings.json` has `extensions: ["-builtin:mcp",
  "-builtin:codemode"]`; Pi docs (settings.md): "A `+builtin:<name>` or `-builtin:<name>` entry
  in project settings overrides the user setting." `ms-access-mcp doctor`: all checks pass.
- L6 (evidence, T1 worker): RED 24 failed / 91 passed (`unrecognized arguments: --allow-dir .`,
  settings and restore assertions), GREEN 163 passed across the configure suites; ruff and
  pyright clean. Parent live drill: scratch project with a copy of db/northwind.accdb,
  `configure pi --python-mode --profile full --allow-dir .` wrote `.pi/settings.json`
  (`+builtin:mcp`, `+builtin:codemode`) and an entry with `env.ACCESS_MCP_ALLOWED_DIRS`. Started
  over MCP stdio from that exact entry: without env `connect_access` -> "Path not allowed"; with
  the entry env -> success, 129 tools, `get_tables` returned real tables (`Categories`, ...).
  Accepted worker notes: opencode rewrites an identical entry as before (pre-existing); env is not
  merged on --force; `--remove` ignores --allow-dir; settings may be enabled before a later
  registration conflict exits 1 (harmless and idempotent).
- L7 (evidence, real setup at user path D:\JMS\henselmans\db): reinstalled the tool with
  `uv tool install --force --reinstall .` (0.2.0, doctor all checks passed); `configure pi
  --profile full --exe-path ... --allow-dir .` wrote `.pi/settings.json` (+builtin:mcp, codemode)
  and an entry with env ACCESS_MCP_ALLOWED_DIRS=D:\JMS\henselmans\db. Live MCP client against that
  exact entry: 129 tools; connect_access succeeded on Training.accdb and Diet.accdb; get_tables on
  the front-ends returned 0 tables because its contract excludes linked tables, while
  get_tables on Training_be.accdb -> 17 (diaries, exercises, prescriptions, ...) and
  Diet_be.accdb -> 13 (foods_effects, macronutrients, cardios, ...); get_linked_tables on the
  front-ends lists only MSys* system objects, so user tables live in the _be files.
- L5 (decision): S6 narrows multi-harness-configure S13 so the guard still blocks secrets but
  does not disable restore for every entry this feature now writes (a folder path is not secret).
