# ODD Feature: Linked-table tools that work and lose nothing

Branch `fix/linked-tables` from main `8ff8f49`. Goes into 0.4.2.

## Specs

- S1: unlink, upsert and refresh change only links; a local or system table is refused and left untouched.
- S2: upsert keeps the old link until the new one works; any failure leaves the old link and no extra tables.
- S3: create works for ODBC and Access sources; list returns links only, never system tables.
- S4: a saved link holds no user name and no password, also after refreshing one that was saved with them.
- S5: error messages remove a braced password whole (`{a;b}}c}`), and up to the end if it is cut off.
- S6: links work in a process that already used pyodbc. A hidden link stays hidden.
- S8: through the MCP server, one connection field is enough: an absent or empty one counts as not given. Two are
  still refused. Create and upsert without a connection say what is required.
- S9: SQL that reaches an ODBC server link or pass-through query without a login, also through saved queries, is
  refused with an error that names it; so is refreshing such a link without a connection. Links with a password,
  integrated login, a DSN or a file source, and sources this session logged in to, are not refused.
- S7: `alter_table` operations after a `rename_table` apply to the renamed table (found by the
  corrected fake; adapter only, the tools send one action per call).

## Log

- L1 User: "Yes, hold 0.4.2 for them (recommended)"; saved login "Neither password nor user name (recommended)".
- L2 Root cause: `0x80000000` was used as the link flag; it marks system objects. Links are `0x20000000` (ODBC) and
  `0x40000000` (other). The unit fakes copied the wrong flag, so every test passed.
- L3 Measured: without `dbAttachSavePWD` the engine itself leaves UID and PWD out of the file. pyodbc pooling made
  linking fail 6 of 6 times. PostgreSQL: 60 links, no crash. SQLite ODBC driver 0.99991 reads uninitialized memory
  for options left out: garbage in the saved link and some crashes; with every option given, 8 of 8 clean.
- L4 review-3d89da16fdc4c3ca approved `56a13c9` + `08b1269`; independent verify: S1-S7 met. Both noted that a failure
  while deleting the old link or restoring its attributes left a duplicate: now every step rolls back.
  Not changed: pooling off is process-wide by design; links made by other tools can show `UID=` in the list.
  Older defect found: `maintenance_compact_repair` fails, `AccessAdapter` has no `compact_repair`.
- L5 Release gate G16 (first test through the real server) was RED: the parameter models default both fields to `""`
  and the tools forwarded both, so every call was "Ambiguous". A unit test had pinned those `""`. Branch
  `fix/linked-table-params`; two live tests now go through the server.
- L6 Measured: reading a PostgreSQL link without a login hangs the engine in a bare script too; `dbDriverNoPrompt`
  without credentials hangs as well. With one logged-in connection open, the link reads in 0.1 s. The ODBC backend
  fails cleanly. User: "Clear error now, automatic login later (recommended)"; for the later version, "Yes, if the
  profile matches exactly (recommended)".
- L7 review-21cccce289cb1100 on `fa00e3f`: R4-1, the name was matched anywhere in the SQL text. Corrected: only names
  used as tables or queries count and are looked up directly; an insert is checked once. Measured live: refusals
  and local queries take milliseconds with 500 tables and 500 queries. Independent verify: S8 met, no tool freezes.
- Risk: items 1 (deletes tables), 2 (credentials) and 3 (shared password cleanup, process-wide pooling).
