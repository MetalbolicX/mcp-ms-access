# ODD Feature: Trusted-locations follow-ups after hardening

Close the follow-ups left by `odd/tasks/trusted-locations-hardening.md` (L4, L5). Branch
`feat/trusted-locations-followups` from main `4b245d8`.

## Specs

- S1 (user: "remove's delete_key traceback"; recorded L4: "`remove`'s `delete_key` OSError still
  escapes as a traceback"): when `remove` deletes the matching HKCU key and `delete_key` raises
  `OSError`, `remove_location` returns an `Err` with the message
  `Trusted Location delete failed: <hive>\<key> failed with <error>`; the CLI prints
  `Error: <message>` on stderr, exit 1, empty stdout, no `Traceback`.
- S2 (user: "Clean up empty key after a failed write"; recorded L4: "a write failure after a
  successful claim leaves an empty `LocationN` key behind (best-effort delete of the just-created
  key)"): when `write_values` fails on a key `add` created in this call, `add` deletes that key once,
  best-effort, and returns the existing `Trusted Location write failed: <hive>\<key> failed with
  <error>` message unchanged. If that delete also fails, the message gets the suffix
  `; the empty key <name> was left behind`. No delete happens for a key `add` did not create, nor
  after a verifying re-read failure (the key then holds written values another writer may own).
- S3 (user: "Tighten the scan-failure test"; recorded L4 R3-001: "assert the subkeys call
  sequence"): the free-key-scan failure test proves the claim-loop scan raised (the user-key
  `subkeys` call happened once before it), so it fails if the guard moves or the earlier read raises
  instead.
- S4: the verifier's proposed tests from hardening L5 are added: CLI rival-read failure and CLI
  `create_key` failure with exact stderr; `-1` in the restrictive-flag out-of-domain list; rival
  keys holding the requested Path reported as already trusted with their values untouched.
- S5: `docs/03-safety-and-configuration.md` states S1 and S2 with the exact messages.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1-S5 | worker, test-first, one commit | `8b12f57` |
| T2 | S1-S5 | native review (Risk: item 1, deletes registry keys) | review-970245a4eb4d6835 approved (L3) |

Risk: item 1 (deleting a registry key), item 2 (trust guard error paths).

## Log

- L1 (user, verbatim answers): "Rerun the independent check of all five specs now that you're
  here"; merge "After the check passes (Recommended)"; follow-ups "remove's delete_key
  traceback", "Clean up empty key after a failed write", "Tighten the scan-failure test".
- L2 Map: `remove_location` deletes at `src/ms_access_mcp/application/trusted_locations.py:672`;
  `_write_verified` claim loop :460-497 (`_write_failed` :139, `_unreadable` :135); scan-failure test
  `tests/unit/test_trusted_locations_service.py:1378` (`ClaimLoopFakeRegistry`, `skip=1`). Baseline
  2671 passed, 3 skipped.
- L3 T1 `8b12f57` (worker task mxdanelr-8-xx6l): RED 4 failing (2 S1, 2 S2), GREEN; S3 checked by
  skip=0 vs skip=1 call logs; S4 tests pin existing behavior. Unit 2681 passed, 3 skipped; ruff,
  pyright, tool budget pass. The delete guard is proven through fakes only (no live delete failure).
  Native review review-970245a4eb4d6835 (risk, resilience, reliability) approved and acknowledged.
  Advisories (non-blocking, same point): R1-cleanup-delete-race-window and R3-001 at
  `trusted_locations.py:496`, the cleanup delete does not re-check that the key is still empty, so
  a writer that ignores the free-key protocol and fills it in that narrow window would lose its
  entry; a re-read before deleting would close it.
