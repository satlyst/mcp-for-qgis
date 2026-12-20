# MCP for QGIS

[![Licence: GPL-2.0-or-later](https://img.shields.io/badge/Licence-GPL--2.0--or--later-blue.svg)](LICENSE)
[![QGIS 3.40+](https://img.shields.io/badge/QGIS-3.40%2B%20%7C%204.x-589632?logo=qgis&logoColor=white)](https://qgis.org/)
[![Platforms: Linux and Windows](https://img.shields.io/badge/Platform-Linux%20%7C%20Windows-lightgrey)](#setup)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![PyPI](https://img.shields.io/pypi/v/mcp-for-qgis)](https://pypi.org/project/mcp-for-qgis/)
[![MCP Registry](https://img.shields.io/badge/MCP%20Registry-published-green)](https://registry.modelcontextprotocol.io/v0.1/servers?search=mcp-for-qgis)
[![Watch the setup video](https://img.shields.io/badge/YouTube-setup%20video-red?logo=youtube&logoColor=white)](https://youtu.be/a8p_dSFdRV4)

**Let AI agents do real GIS work in QGIS, and get it right.**

MCP for QGIS is a [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) server for
[QGIS](https://qgis.org/). Agents such as Claude Code use it to load data, run analysis, check
their results and produce maps, either headless (servers, batch jobs, CI) or live inside QGIS
Desktop.

> **Status: pre-alpha, feature-broad.** `mcp-for-qgis serve` speaks MCP over stdio or HTTP and drives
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
degrees came out near 90°, and scaling was applied twice. MCP for QGIS is designed around that finding:

- **Results carry units and warnings.** CRS units, raster scale/offset and no-data are stated in
  every description; known traps are flagged with a severity the agent cannot miss.
- **QGIS runs in a separate host process.** A crash or out-of-memory kill in QGIS does not end the
  agent's session. Long jobs move to workers (planned).
- **Tools fail before they change anything.** Paths, CRSs and overwrite rules are checked
  first, and unsaved work is never discarded silently.
- **Schemas come from the code.** Each tool's schema is generated from its typed signature, so
  the schema and the runtime cannot drift apart. Tool search keeps the agent's context small.

## Setup

**Video walkthrough (3 minutes, Ubuntu):** the whole setup from an empty machine to Claude
working in QGIS.

[![Watch: set up MCP for QGIS with Claude](https://img.youtube.com/vi/a8p_dSFdRV4/maxresdefault.jpg)](https://youtu.be/a8p_dSFdRV4)

You need **QGIS 3.40 or newer** (3.44 LTR and 4.x are tested), **[uv](https://docs.astral.sh/uv/)**
and **git**. MCP for QGIS runs on QGIS's own Python, so there is no separate Python to install.

> **`mcp-for-qgis` is not a global command.** It lives in the project's virtual environment. Run every
> command below **from the repository folder** and prefix it with `uv run`
> (`uv run mcp-for-qgis doctor`, not `mcp-for-qgis doctor`).

### Linux (Ubuntu / Debian)

**1. Install QGIS and uv**

```bash
sudo apt install git curl
git clone https://github.com/satlyst/mcp-for-qgis.git
cd mcp-for-qgis
sudo scripts/dev/install-qgis-ubuntu.sh            # LTR; use "latest" for the newest release
curl -LsSf https://astral.sh/uv/install.sh | sh    # then open a new terminal
```

Other distributions: install QGIS from your package manager or
[qgis.org](https://qgis.org/download/); `python3 -c "import qgis.core"` must work.

**2. Create the environment**

```bash
cd mcp-for-qgis
scripts/dev/setup.sh                                # venv on QGIS's Python, installs the workspace
echo 'export PYTHONNOUSERSITE=1' >> ~/.bashrc       # a pip PyQt in ~/.local breaks qgis.core
```

If QGIS's Python is not `/usr/bin/python3`, run `QGIS_PYTHON=/path/to/python3 scripts/dev/setup.sh`.

**3. Check it**

```bash
uv run mcp-for-qgis doctor            # finds QGIS, starts the headless host, checks GDAL/PROJ/GRASS
```

### Windows 10 / 11

**1. Install QGIS, uv and git**

- QGIS: the **standalone installer** from [qgis.org/download](https://qgis.org/download/) (it
  installs to `C:\Program Files\QGIS x.y.z`), or the OSGeo4W network installer (`C:\OSGeo4W`).
  Or unattended, from an **elevated** PowerShell in the cloned repository (it checks the
  installer's SHA-256; `-Series 3.44` for the LTR):
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\dev\install-qgis-windows.ps1
  ```
- uv, in PowerShell:
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```
- git: [git-scm.com](https://git-scm.com/download/win).

Open a **new** PowerShell window afterwards so `uv` is on `PATH`. If `uv` is still not found:

```powershell
$env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
```

**2. Create the environment**

```powershell
git clone https://github.com/satlyst/mcp-for-qgis.git
cd mcp-for-qgis
powershell -ExecutionPolicy Bypass -File scripts\dev\setup.ps1
```

The script finds QGIS (OSGeo4W first, else the newest `C:\Program Files\QGIS x.y.z`), makes the
venv on QGIS's Python and configures it to start with QGIS's own environment, GRASS included.
With several QGIS installs, choose one:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev\setup.ps1 -QgisRoot "C:\Program Files\QGIS 4.4.0"
```

Run it again after upgrading or moving QGIS. Details: [ADR-0030](docs/adr/0030-windows-support.md).

**3. Check it**

```powershell
uv run mcp-for-qgis doctor            # finds QGIS, starts the headless host, checks GDAL/PROJ/GRASS
```

A healthy result ends with `[OK  ] host started ...` and a list of `[OK  ]` checks.

### Connect an AI client

MCP for QGIS runs in one of two ways. Pick one (or install both under different names).

**A. Headless:** MCP for QGIS starts its own QGIS in the background. Nothing to open.

```bash
uv run mcp-for-qgis install --client claude-code --scope user
```

**B. Live in QGIS Desktop:** the agent works in the QGIS window you have open, sees your map
and selection, and every action appears in a panel where you can pause or revert it.

1. Install the plugin into your QGIS profile.

   Linux:
   ```bash
   uv run python packages/mcp-for-qgis-host/qgis_plugin/build_plugin.py --install ~/.local/share/QGIS/QGIS4/profiles/default
   # QGIS 3.x: ~/.local/share/QGIS/QGIS3/profiles/default
   ```
   Windows:
   ```powershell
   uv run python packages\mcp-for-qgis-host\qgis_plugin\build_plugin.py --install "$env:APPDATA\QGIS\QGIS4\profiles\default"
   # QGIS 3.x: "$env:APPDATA\QGIS\QGIS3\profiles\default"
   ```
2. Restart QGIS. Open **Plugins > MCP for QGIS > MCP for QGIS** and press **Start** in the panel (tick
   "Start the server when QGIS starts" to skip this next time). If the menu is missing, enable
   **MCP for QGIS** under Plugins > Manage and Install Plugins > Installed.
3. Register the desktop server with the client, and check that it sees QGIS:
   ```bash
   uv run mcp-for-qgis install --client claude-code --desktop --scope user
   uv run mcp-for-qgis desktop list      # should list your QGIS, e.g. "qgis-1234 ... QGIS 4.4.0"
   ```

**Then, for either mode:** start a **new** Claude Code session (`claude`), type `/mcp` and check
that `mcp-for-qgis` (or `mcp-for-qgis-desktop`) is connected. Ask in plain language, for example:

- "What layers are in my QGIS project?"
- "Load `/data/dem.tif` (or `C:\data\dem.tif`), compute slope in degrees and show the map."
- "Buffer the selected features by 500 m and save them as a GeoPackage."

Other clients: `--client cursor`, `vscode`, `codex` or `gemini`. `mcp-for-qgis install` writes the
client's own config format: project scope by default (the current folder), `--scope user` for
all projects, `--print` to see it without writing, `--force` to replace an existing entry.

### Troubleshooting

| Problem | Fix |
|---|---|
| `mcp-for-qgis` / `mcp_for_qgis.exe` is not recognized | Run it as `uv run mcp-for-qgis ...` from the repository folder. |
| `uv` is not recognized (Windows) | Open a new PowerShell, or `$env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"`. |
| `setup.ps1` cannot be loaded (execution policy) | Start it with `powershell -ExecutionPolicy Bypass -File scripts\dev\setup.ps1`. |
| `doctor`: cannot import QGIS | Linux: install QGIS's Python bindings (`python3-qgis`) or set `QGIS_PYTHON`. Windows: rerun `setup.ps1`, with `-QgisRoot` if QGIS is not in the usual place. |
| `doctor`: GRASS provider missing | Linux: `sudo apt install grass`. Windows: the QGIS installers include GRASS; rerun `setup.ps1`. |
| `mcp-for-qgis desktop list` finds nothing | In QGIS press **Start** in the MCP for QGIS panel; the plugin must be enabled. |
| "DB Manager is no longer installed" (QGIS 4) | A QGIS 4 notice, unrelated to MCP for QGIS. Install "DB Manager (community)" if you use it. |
| Client shows the server as failed | Run `uv run mcp-for-qgis doctor`; start a new client session after `mcp-for-qgis install`. |

### Other transports

`mcp-for-qgis serve` speaks stdio by default (what `mcp-for-qgis install` configures). For HTTP:

```bash
uv run mcp-for-qgis serve --transport http          # Streamable HTTP on 127.0.0.1:8410/mcp
# prints the bearer token; set MCP_FOR_QGIS_HTTP_BEARER to fix it for client configs:
uv run mcp-for-qgis install --client cursor --transport http
```

The HTTP server listens on loopback only and needs the bearer token on every request. Besides
tools, MCP for QGIS offers workflow guides (`list_skills`, or as MCP prompts), and resources for the
project, layers and Processing algorithms (`mcp-for-qgis://project`, `mcp-for-qgis://layers/{layer}`,
`mcp-for-qgis://algorithms/{id}`).

## Editing, undo and permissions

Every tool call that changes something is logged: `changes_list` shows what each call changed,
and `changes_revert` undoes one call. It checks first that nothing later depends on the call. A
call that fails part-way is rolled back. Feature edits (`features_add`, `features_update`,
`features_delete`) refuse any value or geometry they cannot store exactly.

The user decides what the agent may do, with flags or a TOML policy file:

```bash
uv run mcp-for-qgis serve --permission ask        # read-only | ask (approve destructive calls) | allow
uv run mcp-for-qgis serve --allow-python          # enables python_execute (off by default)
```

```toml
# ~/.config/mcp-for-qgis/policy.toml (user) or ./mcp-for-qgis.toml (project; it can only tighten)
[permissions]
mode = "ask"
network = true
[paths]
allowed = ["~/gis/outputs"]        # writes elsewhere are refused (the temp folder is always allowed)
# Windows paths: forward slashes or single quotes, "C:/gis/outputs" or 'C:\gis\outputs'
[tools]
blocked = ["db.execute"]
[layers]
protected = ["parcels*"]           # never edited, re-written or removed; styling still allowed
```

In ask mode, clients with MCP elicitation (Claude Code, for example) show an approval dialog.
Other clients get a refusal telling the agent to ask the user. See
[ADR-0026](docs/adr/0026-editing-journal-safety.md).

## Live in QGIS Desktop

The MCP for QGIS plugin lets the agent work in the QGIS window you are using. It sees your map
and selection, highlights what it means, asks you to click places when it needs them, and
shows each action in a panel where you can pause it or revert its changes. Setup: see
[Connect an AI client](#connect-an-ai-client), option B. To share the plugin as a file that
installs through **Plugins > Manage and Install Plugins > Install from ZIP**:

```bash
uv run python packages/mcp-for-qgis-host/qgis_plugin/build_plugin.py --zip dist/mcp_for_qgis_desktop.zip
```

The client runs `mcp-for-qgis serve --desktop`, which attaches to the running QGIS:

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
| `packages/mcp-for-qgis/` | MCP server: catalogue, tool search, results, host management, CLI | GPL-2.0-or-later |
| `packages/mcp-for-qgis-host/` | QGIS host: tools on PyQGIS, headless worker, QGIS Desktop plugin (`qgis_plugin/`) | GPL-2.0-or-later |
| `packages/mcp-for-qgis-protocol/` | Host protocol + tool SDK (schemas, validation, registry); stdlib only | MIT |
| `docs/` | Design, ADRs, research | GPL-2.0-or-later |

MCP for QGIS is open source. Licences: [ADR-0031](docs/adr/0031-open-source-gpl.md). Architecture:
[design document](docs/design.md) and [ADRs](docs/adr/).

## Licence

Open source: GPL-2.0-or-later, with the protocol package under MIT; see [LICENSE](LICENSE). Copyright (c) 2026 Satlyst.
