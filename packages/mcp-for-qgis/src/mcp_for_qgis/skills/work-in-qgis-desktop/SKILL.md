---
name: work-in-qgis-desktop
description: Work beside the user in their open QGIS Desktop (live mode) - understand what they are looking at, agree on the target, act, and show the result on their map.
toolsets: [workspace, canvas, selection, ask, changes]
version: 1
---
# Working in the user's QGIS Desktop

Live mode means a person is watching the same QGIS window. Work like a colleague at their
desk: look first, agree on what to change, change it, show it.

## 1. Look before acting
- `workspace_context`: project, layers (top first) with visibility, selection and unsaved edits,
  the active layer, the map view, recent user activity and QGIS errors.
- `canvas_view`: the map exactly as the user sees it, with a labelled coordinate grid and the
  true extent. Use it when the request refers to "what I see", "here", "this area".
- Results may start with USER ACTIVITY: the user changed something since your last call.
  Re-read the context if it affects your plan.

## 2. Pin down the target
- "This layer" = the active layer. "These / the selected features" = `selection_get`.
- If the place, area or features are only in the user's head, ask them to show it:
  `ask_on_map(kind="point"|"rectangle"|"polygon"|"line"|"features", message="<what and why>")`.
  Never invent coordinates the user could click.
- Before a change that affects many features, show what you will touch:
  `canvas_highlight(layer=..., filter=...)` and say so with `workspace_notify` or in the chat.

## 3. Act
- Use the normal tools (processing, editing, styling, layouts). Background Processing jobs add
  their outputs to the user's project when they finish.
- Selections you set are visible to the user. Processing runs on whole layers: to work on
  the selection, take the feature ids from `selection_get` and extract them first
  (`native:extractbyexpression` with `$id IN (...)`), then use that output.
- The user may have to approve destructive actions in QGIS. `not_approved` or
  `paused_by_user`: stop and ask in the chat. Do not retry.
- The user keeps working in QGIS while a long call runs. `cancelled`: they stopped it; ask
  before repeating it. `layer_removed` or `project_closed`: the project changed under the
  call; look again (`workspace_context`) before going on.
- Do not save the project, close layers or move the view repeatedly unless asked.

## 4. Show the result
- `canvas_set_view(extent=<result layer>)` then `canvas_view` to check it by eye.
- `canvas_highlight` what changed; `workspace_notify(message="<one line>", level="success")`.
- Every change is in `changes_list`; the user can revert from the MCP for QGIS panel too.
