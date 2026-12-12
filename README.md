# Orogen

**Let AI agents do real GIS work in QGIS, and get it right.**

Orogen is a [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) server for
[QGIS](https://qgis.org/). Agents such as Claude Code use it to load data, run analysis, check
their results and produce maps, either headless (servers, batch jobs, CI) or live inside QGIS
Desktop.

> **Status: pre-alpha, feature-broad.** `orogen serve` speaks MCP over stdio or HTTP and drives
> QGIS either as a separate headless process or inside the user's open QGIS Desktop (plugin).
> About 90 tools in 24 toolsets: project and layers, Processing with background jobs and batch
> runs, Processing models for the Model Designer, expressions and fields, editing with a revertable changes log, styling, maps, layouts
> and atlases, databases, web services, STAC, hydrology, meshes and point clouds, plus a safety
> policy (permission modes, protected layers, allowed folders). Every result states units and
> puts warnings first. See the [roadmap](docs/design.md#7-milestones).

## Why another QGIS MCP?

We ran nine real GIS tasks with the leading open-source QGIS MCP and logged 79 limitations
(12 in the [pilot](docs/research/benchmark-01-nkarasiak-qgis-mcp.md), 67 in the
[stress benchmark](docs/research/qgis-mcp-limitations-log.md)). The dominant failure was **silent
wrong answers**: the WFS reported 100 % of features while returning 11.5 %, slope computed in
degrees came out near 90°, and scaling was applied twice. Orogen is designed around that finding:

- **Results carry units and warnings.** CRS units, raster scale/offset and no-data are stated in
  every description; known traps are flagged with a severity the agent cannot miss.
- **QGIS runs in a separate host process.** A crash or out-of-memory kill in QGIS does not end the
  agent's session. Long jobs move to workers (planned).
- **Tools fail before they change anything.** Paths, CRSs and overwrite rules are checked
  first, and unsaved work is never discarded silently.
- **Schemas come from the code.** Each tool's schema is generated from its typed signature, so
  the schema and the runtime cannot drift apart. Tool search keeps the agent's context small.

## Quick start (development)

```bash
scripts/dev/setup.sh            # venv on QGIS's Python, installs the workspace
uv run orogen doctor            # checks QGIS and starts the headless host
uv run orogen install --client claude-code   # or cursor, vscode, codex, gemini
```

`orogen install` writes the client's own config format (project scope by default, `--scope
user` for all projects, `--print` to see it first). Other transports:

```bash
uv run orogen serve --transport http          # Streamable HTTP on 127.0.0.1:8410/mcp
# prints the bearer token; set OROGEN_HTTP_BEARER to fix it for client configs:
uv run orogen install --client cursor --transport http
```

The HTTP server listens on loopback only and needs the bearer token on every request. Besides
tools, Orogen offers workflow guides (`list_skills`, or as MCP prompts), and resources for the
project, layers and Processing algorithms (`orogen://project`, `orogen://layers/{layer}`,
`orogen://algorithms/{id}`).

## Editing, undo and permissions

Every tool call that changes something is logged: `changes_list` shows what each call changed,
and `changes_revert` undoes one call. It checks first that nothing later depends on the call. A
call that fails part-way is rolled back. Feature edits (`features_add`, `features_update`,
`features_delete`) refuse any value or geometry they cannot store exactly.

The user decides what the agent may do, with flags or a TOML policy file:

```bash
uv run orogen serve --permission ask        # read-only | ask (approve destructive calls) | allow
uv run orogen serve --allow-python          # enables python_execute (off by default)
```

```toml
# ~/.config/orogen/policy.toml (user) or ./orogen.toml (project; it can only tighten)
[permissions]
mode = "ask"
network = true
[paths]
allowed = ["~/gis/outputs"]        # writes elsewhere are refused (the temp folder is always allowed)
[tools]
blocked = ["db.execute"]
[layers]
protected = ["parcels*"]           # never edited, re-written or removed; styling still allowed
```

In ask mode, clients with MCP elicitation (Claude Code, for example) show an approval dialog.
Other clients get a refusal telling the agent to ask the user. See
[ADR-0026](docs/adr/0026-editing-journal-safety.md).

## Live in QGIS Desktop

The Orogen AI plugin lets the agent work in the QGIS window you are using. It sees your map
and selection, highlights what it means, asks you to click places when it needs them, and
shows each action in a panel where you can pause it or revert its changes.

```bash
# install the plugin into a QGIS profile (or build a zip with --zip dist/orogen_desktop.zip)
python packages/orogen-qgis/qgis_plugin/build_plugin.py --install ~/.local/share/QGIS/QGIS3/profiles/default
# in QGIS: Plugins > Orogen AI, press Start in the panel; then connect a client:
uv run orogen install --client claude-code --desktop
uv run orogen desktop list                      # running QGIS instances
```

The client then runs `orogen serve --desktop`, which attaches to the running QGIS:

- The plugin listens on 127.0.0.1 only, with a token that changes each time QGIS starts.
- Approvals for destructive actions appear in QGIS.
- The plugin's settings (protected layers, allowed folders, blocked tools) apply as well as the
  server's policy; the stricter rule wins.

Live tools:

- `workspace_context`, `canvas_view` (an image with coordinates), `canvas_highlight`,
  `selection_get` / `selection_set`;
- `ask_on_map` (the user clicks a point, drags a box, draws a shape or picks features);
- `workspace_notify`.

See [ADR-0027](docs/adr/0027-desktop-live-mode.md).

## Repository layout

| Path | What | Licence |
|---|---|---|
| `packages/orogen/` | MCP server: catalogue, tool search, results, host management, CLI | Proprietary |
| `packages/orogen-qgis/` | QGIS host: tools on PyQGIS, headless worker, QGIS Desktop plugin (`qgis_plugin/`) | GPL-2.0-or-later |
| `packages/orogen-protocol/` | Host protocol + tool SDK (schemas, validation, registry); stdlib only | MIT |
| `docs/` | Design, ADRs, research | Proprietary |

Why three licences: [ADR-0011](docs/adr/0011-licensing-open-core.md). Architecture:
[design document](docs/design.md) and [ADRs](docs/adr/).

## Licence

Multi-licensed; see [LICENSE](LICENSE). Copyright (c) 2026 Satlyst.
