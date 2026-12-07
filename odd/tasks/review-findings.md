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
  letter counts as local. Leading and trailing whitespace is ignored when deciding whether a path
  is a network path, so `" \\server\share"` is gated like `\\server\share` (L6 F1).
- S2 `%VAR%` follows Office: a stored `Path` is expanded only when the registry value is
  `REG_EXPAND_SZ`; a `REG_SZ` path is used literally (Office shows it as unavailable). The port
  reports the kind without breaking its `str | int` contract (a `str` subclass marks expandable
  strings). Source: L3. `add` refuses a folder whose path still contains a `%NAME%` token after
  expansion, since Office would treat that REG_SZ entry as unavailable (L6 F5).
- S3 Flags: a registry flag is on when it is a non-zero integer, or a string that is an ASCII
  decimal integer (optional sign, surrounding whitespace allowed) other than zero; any other string
  (including `"0"`, `"false"`, `""`, `"1_0"`, non-ASCII digits) is off (L6 F6).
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
  tried. It never reports success for an entry it did not verifiably write. It never deletes a key
  it lost; when a lost key still holds the requested `Path` (another writer changed only its
  `Description`), the result (Ok or Err) names that key so the user knows the folder is already
  trusted through it (L6 F3).
- S7 `detect_office_version` returns an `Err` (not an exception) when reading the Office keys fails
  with a permission or other OS error; the message names the probed key and the error. A missing
  key keeps its current "not found" `Err`. `list` and `check` likewise return an `Err` naming the
  key when reading a location's values fails (L6 F2). CLI and MCP callers therefore report a clean
  failure instead of a traceback.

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
| T7 | S1, S2, S3, S6, S7 | worker A: fixes for the T6 verifier findings (L6), test-first | — |
| T6 | S1-S16 | gentle-ai-verify (Risk: item 2) + native review per commit; re-verify S1-S3, S6, S7 after T7 | verify PASS (L6, L7); native review approved for all four slices (L8) |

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
- L6 T6 verifier (task mx9y4j4r-7-ma8f) on 6e08f38..0f88f61: S2-S5, S8-S16 PASS; unit 2597 passed,
  3 skipped; S16 0 diffs over 131 tools vs 9afd0af. F1 blocker: a stored UNC Path with leading
  whitespace bypasses the network gate (`ntpath.normpath` keeps it; `trusted_locations.py:196-204`,
  `:283`). F2 should-fix: an OSError from `values()` in `_read`/`_hkcu_entries` escapes from list and
  check. F3 should-fix: a Description-only race leaves a tried key holding our Path. F5 nit: a folder
  literally named `%NOPE%` is added as literal REG_SZ. F6 nit: `int()` accepts `"1_0"` and Unicode
  digits. Kept as is: F7 a directory named `x.mdb` is under-reported only (no over-report); F8 remove
  via a dangling junction alias is a reported no-op. Follow-ups: `Dispatch("Access.Application")` in
  `backends/dispatcher.py:264`, `doctor.py:76`, `doctor.py:233` (diagnostics). Specs S1, S2, S3,
  S6, S7 tightened accordingly; T7 added.
- L7 T7 `9d80321` closed F1-F3, F5, F6 (2613 passed). Re-verify (task mxbam8gj-2-xfic): S1, S2, S3,
  S6, S7, S16 PASS; no blockers. One correction batch: the T7 `%NAME%` refusal wrongly refused a
  folder like `50% off\100% done` (now only `%[A-Za-z0-9_-]+%`, the names `ntpath.expandvars`
  accepts); leading/trailing Unicode Cf/Cc/Zs characters are ignored for the network decision
  (zero-width space bypass, pre-existing); add's existing-entry check reads `AllowSubfolders` with
  the S3 flag rule. Unit 2619 passed, 3 skipped. Left as follow-ups: add/remove still let an
  OSError escape from `_hkcu_entries`/`_user_locations_disabled` (outside S7); a folder literally
  named `%%` is refused as missing (pre-existing `os.path.expandvars` behavior).
- L8 Native review, risk lens, contiguous slices, all approved and acknowledged:
  `9afd0af..6e08f38` (T1) `review-d5521879b46f2b33`; `6e08f38..c73b73a` (T3+T4)
  `review-d2b266b411d7e738`; `c73b73a..0f88f61` (T2+docs) `review-4909ee55d4493889`;
  `0f88f61..1dd34f0` (T7+correction) `review-0f38aa8a1b97a494`. Advisory follow-ups: restrictive
  flags such as `AllLocationsDisabled` stored as a non-numeric REG_SZ now read as off (baseline
  truthiness read them as on), a fail-open shift for out-of-domain values; a failed drive-type probe
  counts as local (S1 by design); `add`'s free-key scan and write still race before the re-read can
  detect it; `open_session`'s fallback relies on `DatabaseUseCases(readonly=True)` staying the default;
  add/remove OSError traceback.
