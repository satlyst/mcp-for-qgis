# ADR-0026: Feature editing, the changes journal, permission modes and policy

- **Status:** Accepted
- **Date:** 2026-12-11
- **Research and validation:** [editing-safety-research.md](../research/editing-safety-research.md)

## Context

Phase 8 adds tools that change data: feature editing and a Python escape hatch. These are the
tools where a wrong result is not just a bad answer. They change the user's records. The
phase needs:

- editing that never changes a value silently;
- one undo step per call, with rollback when a call fails;
- a log of what the agent changed that can be reverted;
- user control over what the agent may do: modes, protected layers, allowed folders, blocked
  tools, and Python off unless asked for.

The QGIS undo stack covers feature edits only (see the research note §2), and MCP clients
differ in whether they can show an approval dialog (§3).

## Decision

1. **Feature tools** (`features.add`, `features.update`, `features.delete`):
   - Every value goes through `QgsField.convertCompatible`, and any change of value (rounding,
     truncation, overflow, bool mismatch, NaN) is refused.
   - Geometries are read from WKT, EWKT, GeoJSON (WGS 84 by definition) or a GeoJSON Feature.
     They are checked against the layer's type and transformed to the layer CRS. GEOS-invalid
     geometries are refused unless `allow_invalid`.
   - Every feature is checked before any is written, so a call is all or nothing.
   - Update and delete take explicit fids or a filter expression. They support `dry_run`, and
     refuse more than `max_features` (default 1000) matches.
   - Results are read back from the provider and report the final fids.
   - `layers.create` makes a new memory or GeoPackage layer to edit.
2. **Edit sessions** (`edits.start` / `status` / `commit` / `rollback` / `undo` / `redo`):
   - Each call is one QGIS edit command, so one undo step.
   - Without a session, each feature call saves at once. Inside a session, edits stay
     buffered until `edits.commit`.
   - A failed save undoes the call's step and reports `write_failed`.
3. **The changes journal** wraps every non-read-only tool call as registry middleware in the
   host:
   - It records the call's changes: feature attributes and geometries with old and new values,
     added and deleted features, fields with their values, styles, layer metadata, joins, tree
     order, project settings, bookmarks, map themes, layouts, and files written.
   - **A failed call is rolled back**: the call's undo steps are removed, then its other changes
     are reverted, and the error lists what was undone.
   - `changes.list` shows the log. `changes.revert` undoes one call:
     - It refuses if a later call touched the same things, unless `cascade` (revert those
       too, newest first).
     - It refuses if the data was changed since, unless `force`.
     - Reverting is itself atomic and logged, so a revert can be reverted.
   - Memory-layer fids that change on re-add are followed through a fid map.
   - Replacing the project (`project.new`, `project.open`) ends revertability for older
     entries.
   - Each result carries `change: {id, changes, revertable}`, shown to the model as a `CHANGE`
     line.
   - If the journal itself fails, the call's result is still returned, with a
     `change_log_failed` warning.
   - Limits: the last 100 entries, data diffs up to 100 000 features, and removed memory
     layers up to 200 000 features. A larger change is logged as not revertable, with the
     reason.
4. **Policy** is TOML, read when the server starts:
   - The user file is `$XDG_CONFIG_HOME/mcp-for-qgis/policy.toml`. The project file is `./mcp-for-qgis.toml`,
     or the file named with `--policy`.
   - Sections: `[permissions] mode, python, network`, `[paths] allowed`, `[tools] blocked`,
     `[layers] protected`.
   - **A project file can only tighten**:
     - the stricter mode wins;
     - allowed paths are intersected;
     - blocked tools and protected layers are unioned;
     - only the user can enable Python or the network.
   - Flags (`--permission`, `--allow-python`) speak for the user.
   - Unknown keys or bad values stop the server with a message, instead of being ignored.
   - `safety_status` reports the policy in force.
5. **Enforcement is split by what each side can see:**
   - **The server** enforces modes, blocked tools and network-off from the tool annotations,
     before the host is called:
     - `read-only` refuses any tool that is not read-only.
     - `ask` asks before destructive tools: by elicitation in the handshake era, or by
       `InputRequiredResult` with sealed `requestState` in 2026-07-28. "Don't ask again"
       lasts for the connection (for the server process in 2026-07-28, which has no
       sessions).
     - A client that cannot ask gets `approval_required`. An agent's chat message is never
       taken as approval.
   - **The host** gets the policy in `MCP_FOR_QGIS_HOST_POLICY` and enforces paths and protected
     layers:
     - Every write goes through `guard_write`. A path outside the allowed roots (plus the
       temp folder) is refused, and so is a protected layer's source.
     - Protected vector layers are set read-only.
     - Any call that still changed a protected layer's data, CRS or presence is rolled back.
     - Display changes (style, name, visibility) are allowed.
   - A malformed host policy fails closed (no writes).
6. **`python.execute`** exists only when the user enables it (`--allow-python` or the user
   policy):
   - It runs in a persistent namespace with `project`, the `Qgs*` classes and `processing`.
   - It returns stdout, stderr and the last expression's value.
   - Time limit: 30 s by default, enforced by an async exception that also stops code that
     catches `Exception`.
   - A thread-local audit hook refuses writes outside the allowed paths, process creation,
     `ctypes`, new audit hooks and, with network off, socket connections.
   - Its changes are journaled like any tool, and a failing run is rolled back.
   - **The audit hook is a guard against mistakes, not a sandbox.** Native code can bypass
     it. The docs say so, and this is why the tool is off by default and only the user can
     enable it.

## Consequences

- **Positive:**
  - Every change an agent makes is visible, attributable to one call and undoable.
  - Data values are never altered silently.
  - Users can hand an agent a project with reference layers and output folders fenced off.
  - Ask mode works in Claude Code, which declares form elicitation.
- **Negative:**
  - The journal lives in host memory and is lost when the host restarts. A host crash
    mid-save can leave a partial write, which is reported, not repaired.
  - Database layers edited outside MCP for QGIS between a call and its revert are detected for
    attribute and geometry changes only.
  - Python is guarded, not isolated.
- **Follow-up:**
  - Persist the journal with the project.
  - Ask-mode approvals per argument pattern (for example, "allow deletes on layer X").
  - Run Python in a separate, resource-limited process when untrusted code matters.

## Amendment 2026-12-12 (second audit pass)

- **Qt classes in `python.execute`.** Python's audit hook does not see work Qt does in C++.
  While guarded code runs, the Python entry points of `QFile`, `QSaveFile`, `QDir`,
  `QProcess`, `QDesktopServices`, image `save`, `QNetworkAccessManager`,
  `QgsBlockingNetworkRequest` and sockets are wrapped and follow the same rules as the hook
  (`mcp_for_qgis_host.qtguard`). They are restored afterwards, and other threads and QGIS's own C++
  code are not affected. Still not seen: files written by GDAL and by QGIS classes
  (`QgsVectorFileWriter`, `QgsFileDownloader`). It stays a guard rail, not a boundary.
- **Files written by background jobs.** `processing.plan` remembers the output files it
  planned under a token. When an output is added as a layer, its file is logged with that
  layer; the job engine then calls `processing.finish(token)`, which logs the remaining files
  (a run with `add_to_project=false`). Only files of a plan made in this session can be
  logged, so the tool cannot be used to make `changes.revert(delete_files=true)` delete
  other files.
- **Removing a geometry.** `features.update` accepts `remove_geometry: true`; the change is
  logged and reverts like any geometry change (two missing geometries count as equal).
- **Reverts put back only what the call changed.** Styles, layer settings, layouts, bookmarks
  and map themes are compared item by item, three ways: the state before the call, the state
  the call left, and the state now. An item the call did not change is left alone. An item
  that changed again since (for example by the user) is a conflict, and `changes.revert`
  refuses unless `force` is given. Before this a revert restored whole groups and silently
  overwrote later work.
- **Feature ids across restores.** Restoring a removed memory layer gives its features new
  ids. The journal keeps the mapping in order of the restores (`FidMap`), so an older data
  change still finds its features; a change whose ids can no longer be followed is marked not
  revertable instead of touching the wrong features.
- **Also logged and reverted:** field renames, joins (restored in their original order) and
  the layer styles pinned for a map theme. An entry that only wrote files says so, and
  reverting it needs `delete_files=true`.
