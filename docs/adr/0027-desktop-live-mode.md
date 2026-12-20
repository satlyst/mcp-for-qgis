# ADR-0027: QGIS Desktop live mode

- **Status:** Accepted
- **Date:** 2026-12-11
- **Research and validation:** [desktop-plugin-research.md](../research/desktop-plugin-research.md)

## Context

Headless mode gives an agent a private QGIS. Most GIS work, though, happens in a QGIS window
that a person is using. To take over that manual work, the agent has to work in that window,
beside the person, the way a colleague at the same desk would:

- see the map they see;
- know what they selected and changed;
- point at things;
- ask them to show a place;
- talk where they are looking;
- be stoppable and reversible.

ADR-0012 fixed the boundary: the GPL host code may run in QGIS, the proprietary server may not.

## Decision

1. **Process model.** The `mcp_for_qgis_desktop` QGIS plugin (GPL, code in `mcp_for_qgis_host.desktop`)
   serves the MCP for QGIS Host Protocol from QGIS's GUI thread:
   - A `QTcpServer` listens on 127.0.0.1, on port 0 or a chosen port.
   - Each QGIS launch has a 256-bit token, and non-loopback peers are refused.
   - At most four clients connect at once.

   The server attaches with `mcp-for-qgis serve --desktop [--instance NAME]` (`DesktopHostClient`).
   Stopping the server only disconnects; `host.shutdown` from a client never closes QGIS.
2. **Discovery.** The plugin writes a connection file (`mcp_for_qgis_protocol.discovery`, MIT) with
   the port, token, instance name, pid and QGIS version:
   - Linux: `$XDG_STATE_HOME/mcp-for-qgis/desktop/<pid>.json`. Windows and macOS use their own state
     folders.
   - The file is mode 0600 in a 0700 folder.

   The server attaches to the only live instance, or to the one named. Files of dead processes
   are removed, and unreachable ones are skipped. `mcp-for-qgis desktop list` shows the instances.
3. **One call at a time.** Incoming frames are queued and handled one by one on the GUI thread.
   A tool that waits in a nested event loop (an approval dialog, `ask.on_map`, a long run)
   therefore never lets another call run underneath it. `tools.cancel` alone is handled at
   once: it stops the call that is waiting, or takes a queued call out of the queue.

   Long work does not freeze the window (amended 2026-12-12, see
   [ADR-0009](0009-threading-and-long-running-jobs.md)): Processing runs, renders, file
   writes, the 3D view and downloads run off the GUI thread while the call waits in an event
   loop. If the user removes a layer in use or closes the project meanwhile, the call fails
   with `layer_removed` or `project_closed`.
4. **Live toolsets** add to every headless toolset:
   - `workspace`: `context`, `set_active_layer`, `notify`, `message_log`,
     `open_attribute_table`, `open_layout`, `screenshot`.
   - `canvas`: `view`, `set_view`, `highlight`, `clear_highlights`.
   - `selection`: `get`, `set`, `clear`.
   - `ask`: `on_map`.

   Specifics:
   - `canvas.view` returns an MCP image (a capture when the canvas is shown, otherwise a render
     of the canvas settings with highlights painted in). It also returns the true extent, the
     user's scale, a labelled coordinate grid, and the exact pixel-to-map conversion.
   - Every view change reports the extent actually shown, because QGIS widens it to the canvas
     shape.
   - Presentation tools (view, highlight, notify, opening windows, asking) change no data. They
     are read-only, so they work in read-only mode and skip the changes journal. Selecting
     features is not read-only.
5. **User activity.** `UserActivity` follows the signals for layers, selection, edits, styles,
   names, view and active layer while no agent call runs. It folds them into one note per
   subject. The notes are attached to the next result (`user_activity`). The server shows them
   first in the text ("USER ACTIVITY since your last call") and in the envelope. The agent's own
   changes are not notes.
6. **Approvals in QGIS.** In ask mode the gate sends `confirm` to a host that advertises it, and
   the plugin shows the approval dialog in QGIS:
   - Deny is the default, and an unanswered dialog is denied after 5 minutes.
   - "Don't ask again" lasts for that connection.
   - Clients without MCP elicitation therefore get approvals too.

   The plugin setting "ask before destructive tools" (on by default) adds approvals whatever the
   server's mode. **Pause** refuses every call with `paused_by_user`.
7. **Policy.** The plugin's settings are merged with the policy the server sends in the
   handshake, and the stricter rule wins:
   - protected layers are combined;
   - write folders must satisfy both sides;
   - Python and the network need both sides.

   Protected layers are refused per call. They are not locked read-only, because that would
   stop the user editing them too.
8. **Panel.** The MCP for QGIS dock has:
   - status (instance, port, connected clients);
   - Start/Stop and Pause;
   - the live activity of each call, and while a call waits for long work what it is
     running, with **Cancel**;
   - the changes log with Revert;
   - settings;
   - "Connect an AI client", which runs `mcp-for-qgis install --client X --desktop` as a
     `QProcess`: the dialog shows its output and a Cancel button, and QGIS stays usable.
9. **Processing jobs.** Jobs still run in headless workers when a QGIS Python is available, so
   the UI stays responsive.
   - Outputs are added to the user's project.
   - `memory:` outputs become GeoPackages in the job folder.
   - The job result reports the change made in the user's project.
   - Job outputs are kept when the server stops. They are written to QGIS's own Processing
     temp folder (the plugin reports it in the handshake), which QGIS deletes when it exits,
     as it does its own temporary outputs.
10. **Packaging.** `build_plugin.py` builds a zip (or a symlinked development install). It
    vendors `mcp_for_qgis_host` and `mcp_for_qgis_protocol` with their licences. The proprietary server is
    never inside the plugin.
11. **No generic UI automation.** Domain tools only.

## Consequences

- An agent can work in the user's QGIS with the same tools as headless mode. It also gets tools
  for what a desktop session adds: sight, context, pointing, asking, approvals and reverts.
- The plugin's settings and the server's policy both apply, so neither side can loosen the
  other.
- Live mode is tested at three levels:
  - unit tests;
  - a GUI-QGIS harness process driven over the socket;
  - real QGIS Desktop under Xvfb with an MCP client over stdio.
- Unload removes everything the plugin added: server, connection file, signal connections,
  highlights, panel, menu entry and Processing provider. Plugin Reloader works.
- Not covered yet: screen-to-map for rotated maps, and showing the AI client's own name in
  the panel (it shows the MCP for QGIS server's). A client can cancel a waiting desktop call
  (`tools.cancel`, sent when the MCP request is cancelled or times out); a call that is
  computing on the GUI thread (a layout export) cannot be interrupted.
