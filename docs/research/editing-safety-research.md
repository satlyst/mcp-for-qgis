# Feature editing, undo, the changes log and permissions: research and validation

Phase 8 (editing and safety) had six open items:

- feature editing inside edit buffers;
- one undo step per tool call, with rollback on failure;
- an "AI changes" log that can be reverted;
- permission modes (read-only, ask before destructive, allow all);
- a policy file (protected layers, allowed paths, blocked tools);
- a Python escape hatch that is off by default.

This note records what the work had to achieve, what QGIS and MCP actually do (each point
measured on QGIS 3.44.16 / mcp 2.3.0 unless noted), and how each behaviour was checked. The
decision is [ADR-0026](../adr/0026-editing-journal-safety.md).

## 1. What "correct" means here

An agent that edits GIS data makes a scientific record. The bar is set by what a careful
analyst would expect from a colleague who edits the data for them:

1. **No silent changes to values.** If a value cannot be stored exactly (2.7 into an integer
   field, 12 characters into a 10-character field, a projected coordinate given as GeoJSON),
   the edit is refused, not rounded, truncated or reprojected without notice.
2. **All or nothing.** A call that adds 50 features either adds all 50 or none.
3. **Every change is visible and undoable afterwards**, including the ones the agent did not
   announce: styles, layer order, the project CRS, files written to disk.
4. **A failed call leaves nothing behind.** A half-finished call is undone, and the agent is
   told what was undone.
5. **The user decides what the agent may touch.** Some layers are reference data. Some folders
   are off limits. Some users want to approve each destructive step.

## 2. QGIS facts that shaped the design

### Edit buffers and saving

- `QgsVectorLayer.startEditing()` opens an edit buffer. `beginEditCommand` /
  `endEditCommand` group buffer edits into one undo-stack entry, and `destroyEditCommand`
  discards the group. `undoStack().setIndex(i)` undoes back to entry `i`.
- `beforeCommitChanges` fires while the buffer holds the new values and the provider still
  holds the old ones. This is the only point where both are readable, so the journal reads
  old values there, from the provider, for exactly the changed features.
- `committedFeaturesAdded` reports the provider's final ids, in insertion order. Buffer ids
  are negative and temporary.
- **A failed commit** emits `beforeCommitChanges` but not `afterCommitChanges`, and the layer
  stays editable with its buffer intact. The journal treats a "before" without an "after" as a
  partial save and marks the entry as not revertable, with the reason given.
- `setReadOnly(True)` makes `startEditing()` return False. MCP for QGIS uses this for protected
  layers, so QGIS itself refuses the edit.

### Values and geometries

- `QgsField.convertCompatible` **rounds** 2.7 to 3 for an integer field. It raises `ValueError`
  for text that is too long, a non-number, or an integer too large for the field. MCP for QGIS calls
  it, then compares the result with the input and refuses any change of value.
- `QgsVectorLayerUtils.makeFeatureCompatible` silently **splits** a multipart geometry into
  several features for a single-part layer. MCP for QGIS does not use it. A multipart geometry with
  more than one part is refused for a single-part layer, and one part is converted with a note.
- GeoJSON is WGS 84 by definition (RFC 7946). Coordinates outside ±180/±90 given as GeoJSON are
  refused as `crs_mismatch` instead of being treated as degrees.
- In a GeoPackage, `pkAttributeIndexes() == [0]` (the fid), and `createFeature` fills it with
  `QgsUnsetAttributeValue("Autogenerate")`. Setting the fid by hand is refused.
- `isGeosValid()` catches self-intersecting polygons ("bow-ties"). These are refused unless
  `allow_invalid` is passed, because overlay tools give wrong areas on them.

### Things that are not in the undo stack

The QGIS undo stack covers feature edits only. Field changes, styles, layer removal, the
layer tree, the project CRS, bookmarks, map themes and layouts are outside it. So the undo
stack cannot meet requirement 3. Measured points that shaped the journal:

- **Styles.** `exportNamedStyle` with style categories splits cleanly into "field settings"
  (Fields, Forms, AttributeTable: aliases, widgets, virtual fields) and "display" (the
  rest). Adding a field changes only the field part, so that change is recorded quietly.
- **Joins** are not in the style XML. They are captured from `vectorJoins()` separately.
- **Layer removal.** A removed file-backed layer can be recreated from its source and style. A
  removed memory layer cannot, so its data is copied (`materialize()`) before removal.
  `setId()` works only before the layer is added to the project, which is how a restored layer
  keeps its id (and so its joins, themes and layout links).
- **Memory providers reuse ids.** A deleted feature that is re-added gets a new fid. Later
  log entries that refer to the old fid must follow it, so the journal keeps a fid map per
  layer.

### Python

- `sys.addaudithook` sees `open`, `os.remove`, `subprocess.Popen`, `socket.connect`,
  `ctypes.dlopen` and other events. It is **not a security boundary**: C extensions and QGIS
  itself write files without audit events. It is a guard against mistakes, which is how it is
  described to users.
- `PyThreadState_SetAsyncExc` stops a runaway loop by raising in the worker's thread. A loop
  wrapped in `try / except Exception` still stops, because the timeout exception derives from
  `BaseException`. A pending exception that has not fired when the code finishes must be
  withdrawn, or it fires later in unrelated code.
- Code blocked in C (a long GDAL call) cannot be interrupted this way. The host process
  boundary is the backstop: the server can kill and restart the host.

## 3. MCP facts that shaped the permission gate

- **Elicitation.** In the 2025-11-25 protocol, a server asks the user mid-call with
  `elicitation/create`, if the client declared the `elicitation` capability (an empty object
  means form mode). In 2026-07-28 there are no server-to-client requests during a call.
  Instead the server returns `InputRequiredResult` with the questions and an opaque
  `requestState`, and the client retries the call with the answers. The SDK seals and checks
  `requestState` (`RequestStateBoundary`), so a client cannot forge an approval for different
  arguments.
- **Client support**, captured from the initialise messages:

  | Client | Elicitation capability |
  | --- | --- |
  | Claude Code 2.1.341 | `{"form": {}, "url": {}}`, in both the 2026-07-28 discovery probe and the 2025-11-25 handshake |
  | mcp 2.3 Python client with a callback | form |

  A client without the capability cannot show a dialog. The gate then refuses with
  `approval_required` and tells the agent to stop and ask the user. **An agent's chat reply is
  not taken as approval**: the agent could write it itself.
- **Annotations.** Every tool already carries `readOnlyHint`, `destructiveHint` and
  `openWorldHint` (ADR-0013), so modes can be enforced on the server from the same metadata
  the client sees.

## 4. Options considered

| Option | Verdict |
| --- | --- |
| Rely on the QGIS undo stack | Covers feature edits only, and is lost when a layer stops editing. Used for the in-call undo step only. |
| Snapshot the whole project (`.qgz` checkpoints) | Cannot snapshot data in files or databases. Restoring a snapshot reverts everything, including the user's own edits. |
| **Journal of per-call diffs** (chosen) | Records exactly what each call changed, with old and new values. Reverts one call and checks for later edits to the same things first. |
| Server-side policy only | The server cannot see layer sources or check paths inside Python code. The rules are split: the server enforces modes and blocked tools, the host enforces paths and protected layers. |

## 5. Validation

Every behaviour below has a test on real QGIS (`packages/mcp-for-qgis-host/tests/test_editing_safety.py`)
or through the real MCP server (`packages/mcp-for-qgis/tests/test_gate.py`, `test_policy.py`, and
`test_e2e_qgis.py::test_safety_end_to_end`, which launches `mcp-for-qgis serve` over stdio).

| Requirement | Checked by |
| --- | --- |
| No silent value change | 2.7 into integer, 11 chars into length 10, 2^40 into integer, a non-number: all refused |
| Correct reprojection | GeoJSON and `SRID=4326;` EWKT points land within 1 cm of `QgsCoordinateTransform`'s answer |
| Geometry checks | line into point layer, projected GeoJSON, two-part multipoint into single-part layer, bow-tie polygon: all refused; `allow_invalid` keeps the bow-tie with a warning |
| All or nothing | one bad feature in a batch adds none |
| One undo step per call | `edits.status` lists one undo entry per call; `edits.undo` removes exactly one |
| Rollback on failure | a Python call that edits a buffer, adds a layer, then raises leaves the earlier unsaved edit and removes only its own |
| Revert with checks | a later edit by the user is detected ("is now 7"); `force` overrides; `cascade` reverts dependent calls newest first; memory-layer fid remapping |
| Everything logged | style, field add/delete (with values), layer removal (GPKG and memory, ids and tree order kept), project CRS, bookmarks, written files |
| Project boundary | after `project.new`, older entries cannot be reverted |
| Protected layers | edits, field changes and removal refused or rolled back; exports over the source refused; styling allowed; a Python bypass (`setReadOnly(False)` plus commit) rolled back |
| Allowed paths | exports and project saves outside the roots refused, inside allowed; Python `open(..., "w")` refused outside |
| Modes | read-only refuses non-read-only tools, directly and through `call_tool`; network off refuses open-world tools; blocked patterns match both spellings |
| Ask mode | approval accepted, declined, unticked and "don't ask again", over both protocol eras; no capability gives `approval_required` |
| Python | off unless enabled; result of the last expression; timeout including `except Exception`; processes and ctypes blocked; changes journaled and revertable |
| Output schemas | every result of the new tools validates against its declared `outputSchema` |
