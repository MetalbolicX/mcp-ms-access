# ODD Feature: Access Trusted Locations (list, check, add, remove)

Let the user trust the exact folder of their own Access front ends (henselmans `db\`) so startup
VBA runs, without letting an MCP agent widen macro trust. Read tools are MCP + CLI; writes are CLI-only.
Branch `feat/trusted-locations` (stacked on `feat/per-project-configure`).

## Specs

- S1 Registry access sits behind a small port (read subkeys, read values, write a key's values,
  delete a key) with a `winreg` implementation and a test fake. Writes go only to HKCU; HKLM and
  the policy hives are read-only.
- S2 The Office version is detected by the first existing `HKCU\Software\Microsoft\Office\<ver>\Access`
  among `16.0`, `15.0`, `14.0`; none found is an error naming the probed key.
- S3 `list` returns every location from HKCU, HKLM and the HKCU/HKLM policy hives with `hive`,
  `key` (`LocationN`), `path` (environment variables expanded), `allow_subfolders`, `description`,
  `date`, plus `allow_network_locations` and `user_locations_disabled` (policy `AllLocationsDisabled`).
- S4 `check <path>` returns `is_trusted` and the matching location. A folder matches its exact
  location, or a parent location with `allow_subfolders`. Matching ignores case, trailing slashes
  and 8.3 short names; a file path is checked by its folder. With user locations disabled by
  policy, HKCU locations never match. A network (UNC) location matches only when
  `AllowNetworkLocations` is on.
- S5 `add <path>` (CLI only, `--yes` required, exit 2 without it) writes `HKCU\...\Trusted Locations\LocationN`
  (next free N) with `Path` (trailing backslash), `AllowSubfolders` (0 unless `--allow-subfolders`),
  `Description` `ms-access-mcp` and `Date`. Refused with `Error:`, exit 1 and nothing written when
  the path is not absolute, does not exist, is not a directory, is a UNC path, is outside
  `ACCESS_MCP_ALLOWED_DIRS` (or that variable is unset), is a drive root, is or is inside `%TEMP%`
  or the user's Downloads folder, is the user profile root, or when policy disables user locations.
  An existing HKCU entry for the same folder is a no-op reporting it; if its `AllowSubfolders`
  differs from the request it is an error asking to remove it first.
- S6 `remove <path>` (CLI only, `--yes` required, exit 2 without it) deletes the HKCU entry for
  that folder only when its `Description` is `ms-access-mcp`; other entries need `--force`.
  No entry for the folder is a no-op that says so. HKLM and policy entries are never removed.
- S7 `ms-access-mcp doctor` and `maintenance_diagnose_environment` report a `trusted_locations`
  check (Office version, number of locations, warning when policy disables user locations; not
  applicable off Windows). `maintenance_diagnose_environment` with a database `path` also reports
  whether that database's folder is trusted.
- S8 MCP tools `maintenance_trusted_locations_list` and `maintenance_trusted_locations_check` in the
  maintenance profile; no MCP tool can add or remove. CLI `maintenance trusted-locations
  {list,check,add,remove}` with help text.
- S9 README and docs/02, docs/03 describe the commands and carry the security note: trusting a folder
  lets any code in files there run without a prompt.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1, S2 | inline, test-first | 905c759 |
| T2 | S3, S4 | inline, test-first | bf01473 |
| T3 | S5, S6 | worker (context backstop), test-first; own commit; independent verify (Risk item 2) | 88716b7 |
| T4 | S7, S8, S9 | worker (context backstop), test-first | 4c27f70 + f77c0f6 |
| T5 | S5, S6 live | opt-in Windows integration test (temp folder, HKCU restored); live run pending user OK | test(trusted-locations): opt-in live HKCU round trip |

## Log

- L1 (user, 2026-11-04): "Get the memory from the henselmans project that we need to implement a feature on this project for trusted locations. Now, that porject is stopped"
- L2 (user): "In the reference version of this project, it have somthing about the trusted localtions" — reference `ms-access-mcp-server` only had capture/restore around VBA writes (Engram #182, #332), lost hive provenance (#9281); retired here (#9303).
- L3 (user): "Lets plan the features"
- L4 (user): "Follow your recommendation to maintain the security. I know it can be risky or find a way to work with DB that require the trusted location such as ones in the henselmans project which are the ones created by myself" — decision: list/check are MCP + CLI; add/remove are CLI-only.
- L5 (user): "Start implementing"
- L6 Source plan: Engram #10125 (henselmans/mcp-trusted-locations-plan). COM `AutomationSecurity=3` hang is out of scope (separate feature).
- L7 T3 evidence: independent verify (gentle-ai-verify) S5 met at service level, S6 met, no blockers; ~40 adversarial probes (device prefixes, junctions, 8.3, env vars) wrote nothing. Applied its note 1 (TEMP/Downloads/profile bases resolved like the target) and its regression tests. S5's `--yes`/exit-2 CLI part lands in T4.
- L8 T4 evidence: unit suite 2437 passed / 3 skipped, ruff clean, pyright 0 (with venv), tool budget PASS (core 21, maintenance 12, full 131). Live read-only run on this machine: `list` shows Office 16.0 with 2 HKCU entries; `check D:\JMS\henselmans\db` -> not trusted; `add` without `--yes` -> exit 2. Follow-up: the 3-line `WinRegistry` factory is duplicated in cli.py, doctor.py and mcp_tools/maintenance.py.
