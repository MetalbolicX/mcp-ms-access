# ODD Feature: Trusted-locations hardening follow-ups

Close the safety follow-ups left by `odd/tasks/review-findings.md` (L7, L8): add/remove registry
read errors, fail-open restrictive flag, the add free-key race, and the remaining shared-instance
`Dispatch("Access.Application")` calls. Branch `feat/trusted-locations-hardening` from main `e8420e0`.

## Specs

- S1 (follow-up 1, recorded verbatim in review-findings L7/L8: "add/remove still let an OSError
  escape from `_hkcu_entries`/`_user_locations_disabled`"; "add/remove OSError traceback"):
  `trusted-locations add` and `trusted-locations remove` report a registry key that cannot be read
  exactly like `list`/`check` already do: an `Err` whose message is
  `Trusted Location unreadable: <hive>\<key> failed with <error>` (the existing `_unreadable`
  wording), printed by the CLI as `Error: <message>` on stderr, exit 1, no `Traceback`. No registry
  write or delete happens after such a read failure. This includes every registry call inside
  `add`'s claim loop (`create_key`, the read of a key another writer owns, `write_values`, and the
  verifying re-read): an `OSError` there is an `Err` naming the key and the error, never a
  traceback (L3).
- S2 (follow-up 2, verbatim L8: "restrictive flags such as `AllLocationsDisabled` stored as a
  non-numeric REG_SZ now read as off (baseline truthiness read them as on), a fail-open shift for
  out-of-domain values"): a restrictive flag fails closed. `AllLocationsDisabled` whose value is a
  string that is not an ASCII decimal integer (S3 pattern of review-findings) reads as ON, both in
  `list`/`check` (`_read`) and in `add`'s policy refusal (`_user_locations_disabled`). Permissive
  flags (`AllowNetworkLocations`, `AllowSubfolders`) keep reading out-of-domain strings as OFF
  (already fail-closed). Numeric strings and DWORDs keep their current meaning (`"0"` off, `"1"` on).
- S3 (follow-up 3, verbatim L8: "`add`'s free-key scan and write still race before the re-read can
  detect it"): `add` claims a `LocationN` key create-only. The registry port gains an operation
  that creates a key and reports whether it was newly created (Windows: `RegCreateKeyExW`
  disposition `REG_CREATED_NEW_KEY` vs `REG_OPENED_EXISTING_KEY`); `add` writes values only into a
  key it created itself, and when the key already existed (another writer took it) it moves to the
  next free key without touching that key's values. The existing re-read verification and the
  `_MAX_WRITE_ATTEMPTS` refusal message (S6 of review-findings) stay. HKCU-only writes stay enforced.
- S4 (follow-up 5, verbatim L6: "Follow-ups: `Dispatch(\"Access.Application\")` in
  `backends/dispatcher.py:264`, `doctor.py:76`, `doctor.py:233` (diagnostics)"): those three call
  sites start a private Access instance (`win32com.client.DispatchEx("Access.Application")`), the
  same mechanism `AccessAdapter.connect` uses since `1a3e905`, so they never attach to, and the
  doctor probe never `Quit()`s, an Access window the user already has open. Their existing
  behavior (fallback create, probe pass/fail, deep check) is otherwise unchanged.
- S5: `docs/03-safety-and-configuration.md` (trusted-locations section, flag rule, write
  verification) and `README.md` trusted-locations text describe S1-S3; S4 is noted where the
  private instance is documented.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1, S2, S5 (S1/S2 docs) | worker A, test-first | `e8959a0` |
| T2 | S3, S5 (S3 docs) | worker A after T1 (same files), test-first | `8c94a03` |
| T3 | S4, S5 (S4 note) | worker B, parallel with T1/T2 (disjoint files), test-first | `21dcade`, refs `d5d596f` |
| T5 | S1 (claim loop, L3) | worker A, test-first | `8202f64` |
| T4 | S1-S5 | gentle-ai-verify (Risk: items 2 and 4) + native review per commit | reviews done (L3, L4); verify PASS S1-S5 (L5) |

Each task is its own commit. Risk: item 2 (trust guard), item 4 (registry write race).

## Log

- L1 (user, verbatim answers): merge "Merge and delete branches (Recommended)"; next work "1+2:
  OSError traceback + fail-open REG_SZ flag (Recommended)", "3: add free-key race", "5: private
  instance in dispatcher/doctor". Not selected: follow-up 4 (folder literally named `%%`).
- L2 Explorer map (task mxcqy8pi-1-icuu): `_hkcu_entries` trusted_locations.py:358,
  `_user_locations_disabled` :369, callers add :494/:501, remove :572; `_flag` :90-101 (non-numeric
  -> False :97); `_next_free_key` :374, `_write_verified` :394-417; `WinRegistry.write_values`
  office_registry.py:95-98 uses open-or-create `CreateKeyEx`, no disposition. Private instance:
  `DispatchEx` in `backends/access/__init__.py:153`. Tests: test_trusted_locations_service.py
  `TestFlagValues` :827, `TestAddVerifiesWrite` :1020; test_cli_trusted_locations.py :76/:94;
  test_dispatcher.py :342/:361; test_doctor.py :130/:142/:366-455; test_error_scrubbing.py :101/:105.
  Baseline: 2619 passed, 3 skipped. CI: `uv run pytest tests/unit/ -q`, `ruff check .`, `pyright`,
  `python scripts/tool_budget.py`.
- L3 Native reviews: T1 `e8959a0` review-b1af2c2849b66dc0, T2 `8c94a03` review-ee44e0da257cfff7,
  T3 `21dcade` review-5a964d53bc0438ee, all approved and acknowledged. T2 advisories R1 and R4-002
  (WARNING, `trusted_locations.py:459`): the claim-lost branch reads another writer's key with no
  OSError guard, so an unreadable rival key escapes `add` as a traceback; R3 (create_key failure
  branch untested), R4-001 (WinDLL prototypes rebuilt per call). Decision: S1 extended to the claim
  loop, T5 added. T3 advisory R3-001: `docs/02-contracts.md` cites pre-edit line numbers (fixed in
  `d5d596f`).
- L4 T5 `8202f64` review-de21c6331164ddb2 approved and acknowledged; 2671 passed, 3 skipped. Advisory
  follow-ups (non-blocking): R3-001 the free-key-scan failure test cannot tell its new guard apart
  from the earlier user-key read (assert the subkeys call sequence); R4-001 a write failure after a
  successful claim leaves an empty `LocationN` key behind (best-effort delete of the just-created
  key). Also open: `remove`'s `delete_key` OSError still escapes as a traceback (outside S1).
  T4 independent verifier (task mxcu08di-6-0yz5) timed out after 30 min waiting on an unanswered
  "Allow access outside the session worktree?" prompt; no verdict was produced, so S1-S5 have no
  independent verification yet. Parent gates on `8202f64`: unit 2671 passed, 3 skipped; ruff,
  pyright, tool budget pass; opt-in live registry tests 2 passed with no scratch key left;
  zero `Dispatch("Access.Application")` left in `src/`.
- L5 (user): "Rerun the independent check of all five specs now that you're here" (approved its
  scratch prompt); merge "After the check passes (Recommended)"; follow-ups "remove's delete_key
  traceback", "Clean up empty key after a failed write", "Tighten the scan-failure test".
  Verifier rerun (task mxd9nj9y-7-3sgl) on `64e88da`: S1-S5 PASS, no blockers; own probes 56/56
  service and 7/7 CLI with exact stderr; S4 revert experiment fails 11 tests; differential vs
  `e8420e0` over 9 CLI scenarios byte-identical (stdout, stderr, exit, writes, deletes, final
  registry). Gates 2671 passed, 3 skipped; live registry 2 passed, no key left. It proposed extra
  tests (CLI rival-read and create_key failures with exact stderr, `-1` restrictive flag, rival
  holding the requested Path) for the follow-up work. README trusted-locations text is still true
  but does not describe S1-S3 detail (non-blocking).
