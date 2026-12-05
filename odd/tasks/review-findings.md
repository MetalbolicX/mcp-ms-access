# ODD Feature: Fix native-review findings (trusted locations, tests, read-only guards)

Fix the non-blocking findings from the native reviews of the unpushed range (receipts in memory
topic `rdd/unpushed-range-slices` and `odd/tasks/tool-annotations.md` L13). Scope chosen by the
user: groups A (trusted-locations fixes), B (missing tests), C (read-only guard hardening); group D
(configure ordering) and the design notes are out. Branch `feat/review-findings` from
`feat/tool-annotations` (`9afd0af`).

## Specs

### A — trusted locations (`application/trusted_locations.py`, `backends/office_registry.py`)

- S1 Network gate: `check_path` treats a location as a network location when its normalized path is
  a UNC path (so `//server/share` and `\\server\share` are both network) or, on Windows, when its
  drive letter is a remote drive (`GetDriveTypeW` = `DRIVE_REMOTE`). A network location matches only
  when `AllowNetworkLocations` is on. Off Windows, or if the drive type cannot be read, a drive
  letter counts as local.
- S2 `%VAR%` follows Office: a stored `Path` is expanded only when the registry value is
  `REG_EXPAND_SZ`; a `REG_SZ` path is used literally (Office shows it as unavailable). The port
  reports the kind without breaking its `str | int` contract (a `str` subclass marks expandable
  strings). Source: L3.
- S3 Flags: a registry flag is on when it is a non-zero integer, or a string that parses as a
  non-zero integer; any other string (including `"0"`, `"false"`, `""`) is off.
- S4 File vs folder: `check_path` checks a path by its parent folder when the path names an
  existing file, or when its suffix (case-insensitive) is an Access file suffix (`.accdb`, `.mdb`,
  `.accde`, `.mde`, `.accdr`, `.laccdb`, `.ldb`), even if the file does not exist yet. Anything
  else is a folder.
- S5 `remove` resolves its input the same way `add` does (environment variables expanded, existing
  junctions/symlinks resolved, then normalized), so a folder added through an alias can be removed
  through that alias. Unchanged: only HKCU, the `ms-access-mcp` Description rule and `--force`.
- S6 `add` verifies its write: after writing `LocationN` it re-reads the key; if `Path` or
  `Description` is not what it wrote (another writer took the key), it picks the next free
  `LocationN` and writes again, at most 3 attempts, then fails with an error naming the keys it
  tried. It never reports success for an entry it did not verifiably write.
- S7 `detect_office_version` returns an `Err` (not an exception) when reading the Office keys fails
  with a permission or other OS error; the message names the probed key and the error. A missing
  key keeps its current "not found" `Err`. CLI and MCP callers therefore report a clean failure
  instead of a traceback.

### B — missing tests

- S8 The winreg port is exercised on Windows: a round trip in a scratch `HKCU\Software\ms-access-mcp-test\<uuid>`
  key writes str and int values, reads them back (types preserved, `REG_EXPAND_SZ` reported as
  expandable), deletes the key and cleans up even on failure.
- S9 `FakeRegistry.delete_key` behaves like `winreg.DeleteKey`: a missing key raises
  `FileNotFoundError`, a key with subkeys raises `OSError`; a test pins both.
- S10 Policy precedence is pinned: a policy `AllowNetworkLocations=0` overrides a user `=1`, and
  `check_path` can match a location from the HKLM and policy hives (the match reports its hive).
- S11 The annotation guard pins the exact set of READ_ONLY tool names (bidirectional), so a tool
  cannot gain or lose `read_only_hint=true` without a test change.

### C — read-only guard hardening

- S12 Every Access COM open starts a private Access instance (`DispatchEx`), never attaching to a
  running one, so a read-only open's `AutomationSecurity=3` cannot carry into another session. A
  read-only open still sets `AutomationSecurity=3` before `OpenCurrentDatabase`; a writable open
  does not touch `AutomationSecurity`. The per-adapter prior-value restore is removed.
- S13 The lazy-connect and reconnect path (`application/_adapter_lifecycle.py`) passes the same
  read intent as the first open: `readonly=<policy>` to adapters that declare
  `SUPPORTS_READONLY_CONNECT` (ODBC), and the COM read intent; a public-path test covers first
  connect and reconnect-after-disconnect for read and write use cases.
- S14 `open_session` falls back to the session's own `readonly` (the `DatabaseUseCases` policy)
  when no `com_read_only` is declared, instead of a literal `True`.
- S15 Docs: `docs/02-contracts.md` (MCP tool annotations) and `docs/03-safety-and-configuration.md`
  say that `open_form`/`close_form` open with startup and form event code disabled, and describe
  S1-S3 and S12 where the trusted-locations and COM behavior is documented.
- S16 No other behavior changes: tool names, descriptions, input schemas, annotations, confirm
  gates and results are unchanged; the unit suite stays green (baseline 2531 passed, 3 skipped).

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1, S2, S3, S4, S8, S9, S10 | worker A (trusted-locations check/list + port), test-first | — |
| T2 | S5, S6, S7 | worker A continued (add/remove/detect), after T1, test-first | — |
| T3 | S12 | worker C1 (COM backend), parallel with T1, test-first | — |
| T4 | S13, S14, S11 | worker C2 (lifecycle, session registry, annotation guard), parallel with T1/T3, test-first | — |
| T5 | S15 | inline docs | — |
| T6 | S1-S16 | gentle-ai-verify (Risk: item 2) + native review per commit | — |

Each task is its own commit, so each fits a native review. Risk: item 2 (trust and read-only guards).

## Log

- L1 (user, verbatim): "Lets work now on the findings for plan later"
- L2 (user decisions): scope "A. Trusted-locations fixes (Recommended)", "B. Missing tests
  (Recommended)", "C. Read-only guard hardening (Recommended)" (D not selected); `%VAR%`
  "Research first (Recommended)"; COM leak "Private Access instance per open (Recommended)".
- L3 Research (explorer task mx9uxmh4-1-a9pc): Office expands environment variables in a Trusted
  Location `Path` only when the value is `REG_EXPAND_SZ`; with `REG_SZ` the location "appears in the
  Trust Center, but it's unavailable and it's listed as a relative path that contains the environment
  variables" (https://learn.microsoft.com/en-us/previous-versions/office/office-2013-resource-kit/cc179039(v=office.15));
  Microsoft Q&A answer: use "Expandable String Value"
  (https://learn.microsoft.com/en-us/answers/questions/474854/add-trusted-location-via-reg-file-unsuccessfully).
  Current code expands every `Path` (`trusted_locations.py:91`) and the port drops the value kind
  (`office_registry.py:76-77`). Live probe not run (documented rule adopted).
- L4 Code map (same explorer): network gate `trusted_locations.py:160` tests the raw stored path for
  `\\` before normalization; `_flag` `:67-70` uses truthiness; `_folder_of` `:131-137` needs the file
  to exist; `remove_location` `:390-392` skips `_expand_vars`/resolve; `add_location` writes at `:369`
  without verifying; `WinRegistry.subkeys` catches only `FileNotFoundError` (`office_registry.py:59-70`);
  `FakeRegistry.delete_key` `tests/helpers/fake_registry.py:53-58`; Access COM uses `Dispatch`
  (`backends/access/__init__.py:151`), private instances elsewhere use `DispatchEx`
  (`backends/access/app_logic_session.py:27-29`); lifecycle reconnect `_adapter_lifecycle.py:51` passes
  no `readonly`; `_session_registry.py:49` falls back to `True`. 51 READ_ONLY tools (list in the
  explorer report).
- L5 Workers: T1 (task mx9wrmak-2-3t5m) +36 tests, S1-S4/S8-S10 pinned; behavior beyond the task list,
  both implied by specs: `AllowSubfolders` is parsed with the S3 flag rule, and a directory named
  like `x.mdb` is treated as a file path (S4 literal). T3 (task mx9wrmb3-3-tobd) `DispatchEx` in
  `AccessAdapter.connect`; `TestInstanceReuseLeak` replaced by `TestPrivateInstancePerOpen`;
  `tests/unit/test_dao_adapter.py` fake switched to `DispatchEx` with a `Dispatch` tripwire
  (parent-approved derived surface). Follow-up, out of scope: `backends/dispatcher.py:264`
  (`create_dao_database` fallback) still uses `Dispatch` and may attach to a running user instance
  before `Quit(2)`. T4 (task mx9x5nj3-4-hmpj): READ_ONLY dump = 51 names, pinned; S14 had no
  observable RED (the old literal equals today's default), so its tests pin the new derivation.
  Combined unit suite: 2585 passed, 3 skipped; ruff clean; pyright 0.
