# ODD Feature: Server and prompt icons (A3)

Publish an original icon on the server and the 5 prompts. Branch `feat/icons` from main `ff46ed5`.

## Specs

- S1 (user: "SVG + PNG fallback", "Server + prompts"): `build_server` passes `icons=` to `MCPServer`
  and every prompt (`mcp_tools/prompts.py`) gets the same `icons=`, in this order: the SVG as
  `data:image/svg+xml;base64,...` with `sizes=["any"]`, then `icon-48.png` and `icon-128.png` as
  `data:image/png;base64,...` with `sizes=["48x48"]` and `["128x128"]`. The data URIs are built at
  runtime from the packaged files `src/ms_access_mcp/assets/icon.svg`, `icon-48.png`, `icon-128.png`
  (approved by the user, L1), never pasted as base64 into source.
- S2: `initialize` reports the icons on `serverInfo.icons`; `prompts/list` reports them on every
  prompt. Tools carry no icons, so the `tools/list` digest
  `14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e` (full profile) is unchanged.
- S3 (safety, the spec warns SVG can carry script): a test proves the packaged SVG has no
  `<script`, no `on*=` event attributes, no `href`/`xlink:href`, no `<foreignObject`, no external
  URLs, and parses as well-formed XML; each PNG starts with the PNG signature and its IHDR size equals
  its declared size.
- S4: the assets ship in the built wheel (hatchling, `packages = ["src/ms_access_mcp"]`); a check
  builds the wheel and lists the three files. Loading uses `importlib.resources`, so it works from an
  installed wheel, not only the source tree.
- S5 (docs): `docs/02-contracts.md` notes the icons; `docs/mcp-protocol-upgrades.md` marks A3
  applied.

## Tasks

| ID | Specs | Route | Commit |
|---|---|---|---|
| T1 | S1-S5 | worker, test-first, one commit | `687cf20`, review not due (medium, under budget) |

Risk: none of items 1-6 expected (additive metadata; contract digest pinned).

## Log

- L1 (user): "Can those icons be svg and be saved like that or could you create the them?" Answers:
  "You design it", "SVG + PNG fallback", "Server + prompts". Parent drew an original icon (database
  cylinder with a table grid and an amber key badge on a teal tile, no Microsoft Access logo or red),
  rendered PNGs with `resvg` in a throwaway `uvx` env (not a project dependency), iterated once for
  legibility at 48 px; user: "Go ahead". Files committed with the plan.
- L2 Evidence (worker + parent): `icons.py` loads the assets with `importlib.resources`, builds the
  data URIs once (cached), returns a fresh list per call; wired into `MCPServer(icons=...)` and every
  `Prompt(icons=...)`. RED 4 failed (`server_info.icons is None`, `prompt.icons is None`), GREEN 9
  new tests. Wheel built outside the repo contains `ms_access_mcp/assets/icon.svg`, `icon-48.png`,
  `icon-128.png`. Parent full suite: first run invalid (632 setup errors: pytest's temp folders
  inside the session temp dir were emptied by something outside the run mid-way); rerun with its own
  `--basetemp`: 2877 passed, 3 skipped, basetemp intact; ruff clean; pyright 0.
- L3 Native assess of `8c56bba..687cf20`: medium, not due (under budget); no high-risk item. Risk: none.
