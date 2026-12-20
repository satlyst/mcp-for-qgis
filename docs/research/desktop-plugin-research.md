# QGIS Desktop live mode: research and validation

Phase 9 puts the agent inside the QGIS window the user is working in. Headless mode (Phases
1–8) gives an agent a private QGIS. Live mode is different in kind: the agent and a person share
one project, one map and one undo history, at the same time. This note records:

- what that has to achieve;
- what we learned from the Unreal Engine 5.8 study (private notes, ADR-0014: ideas only);
- what QGIS Desktop actually does, measured on QGIS 3.44.16 under Xvfb;
- what we decided.

The decision is [ADR-0027](../adr/0027-desktop-live-mode.md).

## 1. What "replace the manual effort" requires

An analyst at a QGIS desktop spends most of their time on work an agent could take over:
loading and styling data, selecting things, editing attributes, running tools, building a map.
To take that work over, an agent needs what a colleague sitting next to the analyst would have.

| Capability | A colleague can... | So the agent needs... |
| --- | --- | --- |
| See | look at the screen | a picture of the map exactly as displayed, and the facts behind it (extent, scale, CRS, visible layers) |
| Know the context | see what is selected, which layer is active, what was just changed | the user's current context in one call, and a running account of what the user did since the agent last looked |
| Point | say "these ones" and point at the screen | highlights on the map, view changes, opening the attribute table filtered to the features meant |
| Ask | say "show me where the outlet is" | the user can click a point, drag a box, draw a shape or select features, and the answer comes back as exact coordinates |
| Talk | speak | messages in the QGIS window (message bar, status) |
| Be safe | be stopped, undo their own work | approvals in the QGIS window, a pause switch, a list of what the agent changed with one-click revert |
| Work without blocking | let the person keep working | long jobs off the UI thread, short tool calls on it |

A plugin that only lets the agent run headless-style tools inside the desktop process would
get the "work" half and miss everything that makes live mode worth having.

## 2. What the Unreal study taught (ideas, not code)

Epic's editor integration is the most mature example of an agent working inside a desktop
application. The study read the 5.8.4 source and probed a live editor. The lessons that apply:

1. **One registry, many front doors.** The MCP server and Epic's in-editor assistant both sit on
   one tool registry. We already have this: headless and desktop hosts serve the same toolsets.
   Desktop adds toolsets and keeps every existing one.
2. **Everything runs on the main thread, and the server is ticked by the editor's own loop.**
   Calls are serialised by construction and need no locks. QGIS has the same rule (the Qt GUI
   thread). A `QTcpServer` on the main thread gives the same property with no extra thread.
3. **Context as tools, fetched when needed.** Epic's assistant pulls project and editor context
   with tools (`GetProjectContext`, `GetDockedContext`) instead of pushing it every turn. It
   also sends hidden context with one-click questions ("explain this widget").
4. **Viewport capture with annotations** (grid, labels) helps a model reason about positions on
   screen. Epic's version returned a 1.6 MB base64 PNG inside a JSON text block, which a vision
   model cannot see. **Do:** return MCP image content, downscaled, with the facts as structured
   data.
5. **Screen ↔ world conversions** (`WorldPosToScreenCoords`, `ScreenCoordsToWorld`) and
   "what is visible" (`GetVisibleActors`) let an agent connect a picture to the model's
   coordinates.
6. **Review-then-revert** (the assistant's optional undo buffer with Accept / Reject) and **file
   locking** while the agent works.
7. **Weaknesses to avoid:**
   - no authentication;
   - a silent bind failure;
   - no access modes or approvals;
   - no timeouts;
   - cancellation that never reaches the tool;
   - images as text;
   - a generic "drive any UI widget" toolset (the riskiest tools in the inventory, and a way
     around every filter).

   We keep domain tools, not UI automation.

## 3. What QGIS Desktop does (measured)

Probes ran in a GUI `QgsApplication` (offscreen platform), and in a real `qgis` binary under
Xvfb with a plugin loaded from a throwaway profile. Settings were never written to the user's
own profile.

### Plugins and start-up

- A folder in `<profiles>/<profile>/python/plugins/<name>/` with `metadata.txt` and an
  `__init__.py` defining `classFactory(iface)` loads when `[PythonPlugins] <name>=true` is set in
  `QGIS/QGIS3.ini`.
- `qgis --profiles-path DIR --profile NAME --nologo --noversioncheck` starts with that profile
  and leaves the user's own settings alone. This is how the end-to-end test runs real Desktop.
- **With no project open, QGIS shows its Welcome page in place of the map canvas.** The canvas
  widget is then 100 × 30 px and hidden. Grabbing the widget would return nothing useful, so the
  view tool renders from `mapCanvas().mapSettings()`. That gives the same layers, extent, CRS,
  styles and rotation, at a size we choose, and the tool reports whether the user can see the
  canvas at the moment.

### The canvas

- `QgsMapCanvas.grab()` returns what is on screen, including `QgsHighlight` overlays. A red
  highlight over a purple fill read back as `#c84261`.
- **A requested extent is widened to the canvas aspect ratio.** We asked for x −20…300,
  y −20…100 on a 640 × 480 canvas and got y −79.9…159.9. A view tool must return the extent
  actually shown, not the one asked for.
- A simulated click (`QTest.mouseClick` on the viewport) reaches a `QgsMapToolEmitPoint`.
  The point it emits equals `getCoordinateTransform().toMapCoordinates(x, y)` exactly. So
  "ask the user to click" can be tested without a person, and the coordinates are exact.

### Signals for following the user

`QgsMessageLog.messageReceived` carries provider and plugin errors that QGIS only shows in a log
panel. `QgsVectorLayer.selectionChanged`, the project's `layersAdded` / `layersRemoved`, edit
signals and the canvas `extentsChanged` describe what the user does between agent calls.

### Serving the protocol from the GUI thread

- A `QTcpServer` bound to `QHostAddress.LocalHost`, port 0, serves NDJSON frames to a client in
  another process. The peer address is visible, so non-loopback peers can be refused.
- Qt does not emit `readyRead` recursively for one socket. A tool that opens a nested event loop
  (a modal dialog, an "ask the user" wait) can still let a *second* client's frames dispatch in
  the middle. So the server queues incoming calls, and runs one at a time with a busy flag.

## 4. Decisions in brief

- **Boundary unchanged (ADR-0011/0012).** The GPL plugin serves the MCP for QGIS Host Protocol on
  loopback TCP with a per-launch token. The proprietary server attaches with
  `mcp-for-qgis serve --desktop`. It never runs inside QGIS.
- **Discovery by connection file.** The plugin writes
  `$XDG_STATE_HOME/mcp-for-qgis/desktop/<pid>.json` (mode 0600) with port, token, instance name and
  QGIS version, and removes it on unload. The server picks the only running instance, or the
  one named with `--instance`. Stale files (dead process, refused connection) are ignored. The
  shared code lives in the MIT protocol package, so both sides read and write the same format.
- **Live toolsets**, registered only when `iface` exists:
  - `canvas`: view, set view, highlight, clear highlights. Screen↔map is part of `view`:
    every image comes with the exact pixel-to-map conversion and a labelled grid, which needs
    no extra round trip.
  - `selection`: get, set, clear.
  - `workspace`: context, active layer, notify, open attribute table, open layout designer,
    message log, window screenshot.
  - `ask`: one tool, `ask.on_map(kind=point|points|rectangle|line|polygon|features)`. The user
    answers on the map, with a timeout and a Cancel.
- **User activity.** Between agent calls the plugin records what the user did. The next result
  carries a short "since your last call the user…" note, so the agent never works from a stale
  picture.
- **Approvals in QGIS.** In ask mode, when the attached host can show dialogs, the server asks
  the host to confirm destructive calls in the QGIS window. The user is looking at QGIS, not at
  the terminal. Clients' elicitation stays the fallback.
- **Pause.** A switch in the dock refuses calls with `paused_by_user` until the user resumes.
- **Dock panel:** connection status, live activity (each call, its result and warnings), the
  changes log with Revert, Pause, and "Connect an AI client".
- **Long work stays off the UI thread:** Processing runs on headless workers (ADR-0017), and
  outputs are added to the live project.
- **No generic UI automation.**

## 5. Validation plan

| Requirement | Test |
| --- | --- |
| Connection file format, stale detection, choosing an instance | unit tests (protocol package) |
| Socket client: handshake with token, wrong token refused, calls, progress, reconnect, never shuts QGIS down | server tests against a socket host in a subprocess |
| Live toolsets on real widgets | GUI `QgsApplication` tests in a subprocess (QGIS allows one application per process) |
| Ask tools | simulated clicks and drags, Cancel and timeout |
| Approval dialog, pause, activity notes, busy queue | GUI tests with the dialog answered by a timer |
| Real QGIS Desktop | end-to-end: `qgis` under Xvfb with the plugin in a throwaway profile, an MCP client running `mcp-for-qgis serve --desktop` |

## 6. What the validation found

Every row of §5 ran. The real Desktop run (QGIS 3.44.16 under Xvfb, plugin installed by
`build_plugin.py` into a throwaway profile, MCP for QGIS attached over stdio) found three defects that
the in-process tests could not:

1. **A `memory:` output of a background Processing job was lost.** The worker ran the algorithm
   into its own memory layer and exited. The plan now writes `memory:NAME` outputs to a GeoPackage
   in the job folder and adds them as layer `NAME`, with an info warning. The same defect existed
   in headless mode with workers.
2. **A job result carried the worker's change id.** It named a different change in the
   interactive project, so `changes_revert` on it would have undone the wrong thing. Job results
   now report the change recorded where the layers were added.
3. **Job outputs were deleted when the server stopped.** In Desktop the user's project still
   uses them, so they now stay. They go into QGIS's Processing temp folder
   (`QgsProcessingUtils.tempFolder()`). Measured: QGIS deletes that folder, files in
   sub-folders included, on exit, so job outputs live exactly as long as QGIS's own.

Smaller findings:

- QGIS emits view changes with a null extent while a project loads. They are no longer
  reported as user activity, and repeated pans keep only the latest view in the history.
- Memory layers get a random colour, which made one pixel test flaky; the harness now fixes it.
- A GUI test application must set the QGIS organisation names and `QGIS_CUSTOM_CONFIG_PATH`
  before `QgsApplication` exists. Without them QGIS writes to `~/.local/share/profiles/default`;
  the harness sets both and requires a temp profile.
