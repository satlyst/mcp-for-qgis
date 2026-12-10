# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""MCP adapter: exposes the Orogen catalogue through the official ``mcp`` SDK (low-level API).

Two surfaces (ADR-0007):

* **progressive** (default): a few meta-tools (``list_toolsets``, ``search_tools``,
  ``describe_tools``, ``call_tool``) plus a handful of high-frequency tools. Schemas are fetched
  on demand, so the client's context stays small however many tools exist.
* **eager**: every tool is listed directly, for clients that prefer that.

Listed tools carry an ``outputSchema`` describing the ``structuredContent`` envelope
(``data`` / ``warnings`` / ``complete``). Resources, prompts, completions and change
notifications live in :mod:`orogen.mcp_features`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from typing import Any, Literal

import mcp_types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.request_state import RequestStateBoundary, RequestStateSecurity
from mcp.server.subscriptions import ListenHandler

from orogen import __version__, mcp_features
from orogen import skills as skill_files
from orogen.app import CallCheck, OrogenApp
from orogen.catalog import mcp_name
from orogen.gate import Gate, NeedsInput
from orogen.hosts import ProgressCallback
from orogen.policy import Policy
from orogen.results import error_result, render_text, to_call_result
from orogen.skills import Skill
from orogen_protocol.validation import validate

log = logging.getLogger(__name__)

Mode = Literal["progressive", "eager"]

#: Tools listed directly in progressive mode because nearly every session needs them.
DEFAULT_DIRECT = (
    "project.info",
    "layers.list",
    "layers.info",
    "layers.add",
    "processing.search",
    "processing.describe",
    "processing.run",
    "jobs.status",
    "map.render",
    "layers.features",
)

INSTRUCTIONS = """\
Orogen drives QGIS for real GIS work: loading data, analysis, checking results, maps.

How to work:
0. For a whole job (watershed, map layout, preparing data) read the workflow guide first:
   list_skills, then get_skill(name).
1. Find tools with search_tools (keywords) or list_toolsets; then describe_tools to read the
   exact schema before calling a tool you have not used yet in this session.
2. Run tools with call_tool (or directly, if the tool is listed).
3. Read WARNINGS at the top of every result before using it. Severity "critical" means the
   result is probably wrong (e.g. degrees used as metres) - fix the cause, do not report it.
4. Results state units (CRS units, raster scale/offset). Never assume metres.
5. Paths must be absolute. Tools refuse to overwrite files or drop unsaved work unless told to.
6. For analysis use QGIS Processing: processing_search -> processing_describe (shows enum
   options, units, defaults) -> processing_run. Pass layers by name and enum options by label.
   Every output comes back measured (feature counts, raster statistics); check it.
7. Long runs continue in a background QGIS worker: if processing_run returns a job handle,
   call jobs_status(job_id, wait=60) until it finishes (or jobs_cancel). Outputs appear only
   when a job succeeds.
8. Look at your results: map_render returns an image of the layers (current state, no stale
   canvas). Check shapes and alignment by eye before reporting a map-based conclusion.
   Style with style.vector / style.raster / style.labels; results list the legend classes.
9. Read data, do not guess it: layers_features (filtered, paged attributes), layers_field_stats,
   raster_sample (values at points), crs_transform and crs_suggest_projected (pick a metric
   CRS before measuring). Coordinates in EPSG:4326 are [longitude, latitude].
   Expressions: expressions_evaluate tests one (errors, NULLs, quoted field names);
   expressions_aggregate gives totals per group ($area summed by district, in km2) - no
   helper fields needed. Areas/lengths are ellipsoidal; results state units and ellipsoid.
   fields_calculate writes a field (checked and read back; overwrite=true to replace,
   virtual=true for a live field), fields_add/rename/delete change fields, fields_join joins
   a table by key (heed key_format / duplicate_keys), fields_spatial_join joins by location.
10. Data in and out: layers_add opens files (CSV with coordinates, GeoPackage/KML/NetCDF
   sublayers by name; meshes with their result files; LAS/LAZ/COPC point clouds, which it
   indexes and summarises - Z range, classes), layers_add_virtual makes a live SQL view over
   project layers (it does not reproject: ST_Transform when CRSs differ), mesh_sample reads
   mesh values at points and times, mesh_show picks what a mesh map draws.
   layers.add_web adds XYZ/WMS/WMTS/WFS/OGC API Features/ArcGIS layers (WFS and OGC API
   are checked for completeness) and WCS/ArcGIS map/vector-tile layers for display only;
   for values from a WCS or ImageServer use web_download_coverage (native grid, nodata and
   units checked). layers.export writes vectors and GeoTIFF/COG.
   Satellite scenes: stac_search (pick a date that covers the AOI) then stac_load with the
   item ids - it returns physical values (reflectance 0-1, kelvin) and masks cloud.
11. Maps for people: layout_create_map builds a whole page (title, map, legend, scale bar,
   north arrow, credits) in one call - the frame takes the extent's shape, the scale bar avoids
   the data, raster legends get rounded values with units (legend_units={"dem": "m"});
   layout_export writes PDF/PNG/SVG and returns a preview image - look at it before handing
   the map over. One page per district/basin/site: layout_create_atlas (coverage layer, filter,
   page_name; points need scale) then layout_export_atlas (.pdf = one file, folder = one file
   per page). Named extents: bookmarks_add, then pass the name as extent anywhere. Named
   layer sets with their styles: themes_create, then theme= in map_render or
   layout_create_map. A 3D look at relief: map_render_3d(dem=..., azimuth = direction the
   view looks toward, pitch, vertical_scale).
12. Hydrology: use the orogen:hydro_* algorithms (processing_search "watershed", "strahler",
   "HAND"). orogen:hydro_basin_analysis does DEM -> catchment, streams with Strahler order,
   longest flow path and morphometry in one run; the D8 raster from orogen:hydro_flow feeds
   every other step. Extend the DEM past the divides. Snap outlets with SNAP_MODE
   expected_area (known gauge area) or nearest_stream near confluences, and heed
   outlet_near_confluence and catchment_contaminated warnings. Thresholds are in km².
13. Databases (PostGIS, GeoPackage, SpatiaLite, SQL Server, Oracle, HANA): db_connect (prefer a
   service, saved connection or ~/.pgpass over a password), db_tables / db_describe
   (check_geometry before measuring), db_query for reads (enforced read-only, paged), db_execute
   for changes (one transaction; dry_run first), db_add_layer to map a table or query,
   db_import_layer to write a layer into a table. Measure geographic geometries with
   ::geography or ST_Transform to a projected CRS.
14. Editing data: layers_create makes an empty layer (memory or GeoPackage);
   features_add / features_update / features_delete write features (WKT or GeoJSON, CRS
   stated; values and geometries are checked and read back; dry_run first for bulk changes;
   each call is one undo step). edits_status / edits_commit / edits_rollback / edits_undo
   manage edit sessions. Every change a tool makes is logged: changes_list shows what each
   call changed, changes_revert undoes one (it refuses if later edits conflict).
   Refusals with codes tool_blocked, read_only_mode, approval_required, not_approved,
   network_disabled, protected_layer or path_not_allowed come from the user's safety policy
   (safety_status shows it): tell the user; never work around them.
15. If tools fail in ways that look environmental (missing algorithms, import errors, remote
   reads failing), call system.diagnose (network=true for remote reads) and report its fixes.
"""

#: Added to the instructions when Orogen works in the user's QGIS Desktop (ADR-0027).
DESKTOP_INSTRUCTIONS = """
QGIS Desktop live mode: you work in the QGIS window the user is looking at, beside them.
- Start with workspace_context: the project, layers in layer-tree order with visibility,
  selection and unsaved edits, the active layer ("this layer"), and the map view. Call it again
  when the user mentions something you do not know about.
- Results may begin with USER ACTIVITY: the user changed QGIS since your last call (added a
  layer, selected features, edited, moved the map). Take it into account before acting.
- "These features" / "the selected ones" = selection_get. To act on them, pass the layer and
  use selection_set / processing on selected features; do not guess fids.
- See what the user sees: canvas_view (image with a labelled coordinate grid and the true
  extent). Move the view with canvas_set_view; show what you mean with canvas_highlight; say
  what you are doing in QGIS with workspace_notify (short).
- When you need a place, area or features the user has in mind, ask them to show it:
  ask_on_map(kind=point|rectangle|polygon|line|features, message=why). Do not guess
  coordinates the user can click.
- The user may need to approve a change in QGIS; not_approved or paused_by_user means stop
  and ask in the chat. Never save the project or close layers unless asked.
"""

#: Also listed directly when attached to QGIS Desktop.
DESKTOP_DIRECT = ("workspace.context", "canvas.view", "selection.get", "ask.on_map")


def _annotations(read_only: bool, destructive: bool, idempotent: bool, open_world: bool,
                 title: str | None = None) -> types.ToolAnnotations:  # fmt: skip
    return types.ToolAnnotations(
        title=title,
        read_only_hint=read_only,
        destructive_hint=destructive and not read_only,
        idempotent_hint=idempotent,
        open_world_hint=open_world,
    )


META_TOOLS: tuple[types.Tool, ...] = (
    types.Tool(
        name="list_toolsets",
        description="List Orogen's toolsets (groups of GIS tools) with one-line descriptions.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations=_annotations(True, False, True, False, "List toolsets"),
    ),
    types.Tool(
        name="search_tools",
        description="Find tools by keywords (e.g. 'add raster', 'project crs'). Returns names "
        "and one-line summaries; then call describe_tools for full schemas.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords describing the task."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        annotations=_annotations(True, False, True, False, "Search tools"),
    ),
    types.Tool(
        name="describe_tools",
        description="Full descriptions and JSON Schemas for tools, by name and/or a whole "
        "toolset. Accepts qualified (layers.add) or MCP (layers_add) names.",
        input_schema={
            "type": "object",
            "properties": {
                "names": {"type": "array", "items": {"type": "string"}, "default": []},
                "toolset": {"type": ["string", "null"], "default": None},
                "output_schema": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also return each tool's output schema (long).",
                },
            },
            "additionalProperties": False,
        },
        annotations=_annotations(True, False, True, False, "Describe tools"),
    ),
    types.Tool(
        name="call_tool",
        description="Run any Orogen tool by name with its arguments object. Use describe_tools "
        "first to get the schema. Check the tool's annotations: some change data.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Tool name, e.g. layers.add"},
                "arguments": {"type": "object", "default": {}},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        annotations=_annotations(False, True, False, False, "Call a tool"),
    ),
)
SKILL_TOOLS: tuple[types.Tool, ...] = (
    types.Tool(
        name="list_skills",
        description="List workflow guides (skills): step-by-step methods with the checks that "
        "make a GIS result trustworthy (e.g. watershed delineation, map layouts).",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations=_annotations(True, False, True, False, "List skills"),
    ),
    types.Tool(
        name="get_skill",
        description="Read one workflow guide (skill) by name before starting that kind of job.",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Skill name."}},
            "required": ["name"],
            "additionalProperties": False,
        },
        annotations=_annotations(True, False, True, False, "Read a skill"),
    ),
)
_META_NAMES = {t.name for t in META_TOOLS}
_SKILL_NAMES = {t.name for t in SKILL_TOOLS}

#: Warning objects inside a result envelope.
WARNING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code": {"type": "string"},
        "severity": {"type": "string", "enum": ["critical", "warning", "info"]},
        "message": {"type": "string"},
        "details": {"type": "object"},
    },
    "required": ["code", "severity", "message"],
}


#: The changes-log entry a tool call made (present when it changed something).
CHANGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "changes": {"type": "array", "items": {"type": "string"}},
        "revertable": {"type": "boolean"},
    },
    "required": ["id", "changes", "revertable"],
}


def envelope_schema(data_schema: dict[str, Any]) -> dict[str, Any]:
    """The ``outputSchema`` of a tool whose ``data`` follows ``data_schema``.

    ``structuredContent`` is the whole envelope (ADR-0013), so that is what the schema
    describes; clients validate every non-error result against it.
    """
    return {
        "type": "object",
        "properties": {
            "data": data_schema,
            "warnings": {"type": "array", "items": WARNING_SCHEMA},
            "complete": {"type": "boolean"},
            "change": CHANGE_SCHEMA,
            "user_activity": {
                "type": "array",
                "items": {"type": "string"},
                "description": "QGIS Desktop: what the user did since the previous call.",
            },
        },
        "required": ["data", "warnings", "complete"],
    }


def build_server(
    app: OrogenApp,
    *,
    mode: Mode = "progressive",
    direct: Iterable[str] | None = None,
    skills: dict[str, Skill] | None = None,
    policy: Policy | None = None,
) -> Server[Any]:
    """Create the MCP server for ``app``.

    Args:
        app: The application core.
        mode: ``progressive`` (meta-tools plus ``direct``) or ``eager`` (every tool).
        direct: Tools listed directly in progressive mode (default: DEFAULT_DIRECT, plus
            DESKTOP_DIRECT when attached to QGIS Desktop).
        skills: Workflow guides; default: the bundled ones plus ``OROGEN_SKILLS_PATH``.
        policy: The safety policy; default: the app's.
    """
    if direct is None:
        direct = DEFAULT_DIRECT + (DESKTOP_DIRECT if app.host.kind == "desktop" else ())
    direct_set = set(direct)
    gate = Gate(
        policy or app.policy,
        host_confirms=lambda: (
            app.host.kind == "desktop" and bool(app.host.host_info.get("confirm"))
        ),
    )
    guides = skill_files.load(skill_files.search_path()) if skills is None else skills
    notifier = mcp_features.ChangeNotifier()
    app.on_catalog_change(notifier.tools_changed)

    def listed_specs() -> list[Any]:
        specs = app.catalog.specs()
        if mode == "eager":
            return specs
        return [s for s in specs if s.qualified_name in direct_set]

    def to_mcp_tool(spec: Any) -> types.Tool:
        return types.Tool(
            name=mcp_name(spec.qualified_name),
            title=spec.title,
            description=spec.description,
            input_schema=spec.input_schema,
            output_schema=envelope_schema(spec.output_schema) if spec.output_schema else None,
            annotations=_annotations(
                spec.read_only, spec.destructive, spec.idempotent, spec.open_world, spec.title
            ),
        )

    async def on_list_tools(
        ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        notifier.track(ctx)
        await app.ready()  # list the host's tools, not an empty catalogue mid-start
        meta = [*META_TOOLS, *(SKILL_TOOLS if guides else ())]
        return types.ListToolsResult(tools=[*meta, *(to_mcp_tool(s) for s in listed_specs())])

    async def on_call_tool(
        ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        notifier.track(ctx)
        args = dict(params.arguments or {})
        progress = _progress_sender(ctx)
        if params.name in _SKILL_NAMES:
            return _call_skill_tool(guides, params.name, args)
        if params.name in _META_NAMES:
            raw = args.get("arguments")
            inner: dict[str, Any] = raw if isinstance(raw, dict) else {}

            async def check_inner(spec: Any) -> dict[str, Any] | None:
                return await gate.check(ctx, spec, inner, params)

            try:
                return await _call_meta(app, params.name, args, progress, check_inner)
            except NeedsInput as exc:
                return exc.result

        async def check(spec: Any) -> dict[str, Any] | None:
            return await gate.check(ctx, spec, args, params)

        try:
            result = await app.call(params.name, args, progress=progress, check=check)
        except NeedsInput as exc:
            return exc.result
        spec = app.catalog.get(params.name)
        listed = spec is not None and (mode == "eager" or spec.qualified_name in direct_set)
        return _checked_result(result, spec.output_schema if listed and spec else None)

    async def on_list_resources(
        ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        notifier.track(ctx)
        return await mcp_features.list_resources(app, guides)

    async def on_list_resource_templates(
        ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        notifier.track(ctx)
        return mcp_features.list_resource_templates()

    async def on_read_resource(
        ctx: Any, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        notifier.track(ctx)
        return await mcp_features.read_resource(app, guides, str(params.uri))

    async def on_list_prompts(
        ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListPromptsResult:
        notifier.track(ctx)
        return mcp_features.list_prompts(guides)

    async def on_get_prompt(
        ctx: Any, params: types.GetPromptRequestParams
    ) -> types.GetPromptResult:
        notifier.track(ctx)
        return await mcp_features.get_prompt(app, guides, params.name, params.arguments)

    async def on_completion(ctx: Any, params: types.CompleteRequestParams) -> types.CompleteResult:
        notifier.track(ctx)
        return await mcp_features.complete(app, params)

    server: Server[Any] = Server(
        "orogen",
        version=__version__,
        title="Orogen for QGIS",
        description="Lets AI agents do real GIS work in QGIS.",
        instructions=INSTRUCTIONS + (DESKTOP_INSTRUCTIONS if app.host.kind == "desktop" else ""),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_list_resource_templates=on_list_resource_templates,
        on_read_resource=on_read_resource,
        on_list_prompts=on_list_prompts,
        on_get_prompt=on_get_prompt,
        on_completion=on_completion,
        on_subscriptions_listen=ListenHandler(notifier.bus),
    )
    # Seal the request state of 2026-07-28 approval rounds, so a client cannot forge one.
    server.middleware.append(
        RequestStateBoundary(RequestStateSecurity.ephemeral(), default_audience="orogen")
    )
    server.orogen_notifier = notifier  # type: ignore[attr-defined]  # for tests and transports
    server.orogen_gate = gate  # type: ignore[attr-defined]
    return server


def _checked_result(
    result: dict[str, Any], data_schema: dict[str, Any] | None
) -> types.CallToolResult:
    """The MCP result; checked against the advertised output schema when there is one.

    Clients reject a non-error result that does not match the tool's ``outputSchema`` (the
    Python and TypeScript SDKs raise), which would hide the result entirely. A mismatch is a
    bug in Orogen; it comes back as an error that still carries the full result text.
    """
    call = to_call_result(result)
    if data_schema is None or call.is_error or call.structured_content is None:
        return call
    problems = validate(call.structured_content, envelope_schema(data_schema))
    if not problems:
        return call
    log.error("output schema mismatch: %s", "; ".join(problems[:5]))
    text = (
        "ERROR [output_schema_mismatch]: the result does not match this tool's declared "
        f"output schema ({'; '.join(problems[:3])}). This is a bug in Orogen; the result "
        "follows and may still be usable.\n\n" + render_text(result)
    )
    content: list[types.ContentBlock] = [types.TextContent(text=text), *call.content[1:]]
    return types.CallToolResult(content=content, is_error=True)


def _call_skill_tool(
    guides: dict[str, Skill], name: str, args: dict[str, Any]
) -> types.CallToolResult:
    if name == "list_skills":
        rows = [s.summary() for s in guides.values()]
        text = "\n".join(f"- {r['name']}: {r['description']}" for r in rows)
        text += "\nRead one with get_skill(name)."
        return _ok(text, {"skills": rows})
    skill = guides.get(str(args.get("name", "")))
    if skill is None:
        return to_call_result(
            error_result(
                "unknown_skill",
                f"No skill named {args.get('name')!r}.",
                f"Skills: {', '.join(guides) or 'none'}",
            )
        )
    return _ok(skill.body, {**skill.summary(), "body": skill.body})


def initialization_options(server: Server[Any]) -> Any:
    """Initialization options advertising ``tools/list_changed`` (sent by the notifier)."""
    return server.create_initialization_options(NotificationOptions(tools_changed=True))


def _progress_sender(ctx: Any) -> ProgressCallback | None:
    """Forward host/job progress to the MCP client as ``notifications/progress``.

    Host progress arrives synchronously; it is sent from a task, throttled to whole-percent
    changes so a fast algorithm cannot flood the client.
    """
    session = getattr(ctx, "session", None)
    if session is None or not hasattr(session, "report_progress"):
        return None
    last: dict[str, Any] = {"pct": None, "msg": None}
    pending: set[asyncio.Task[None]] = set()

    def send(progress: float, total: float | None, message: str | None) -> None:
        pct = int(100 * progress / total) if total else int(progress)
        if pct == last["pct"] and message == last["msg"]:
            return
        last["pct"], last["msg"] = pct, message
        task = asyncio.ensure_future(_report(session, progress, total, message))
        pending.add(task)
        task.add_done_callback(pending.discard)

    return send


async def _report(session: Any, progress: float, total: float | None, message: str | None) -> None:
    try:
        await session.report_progress(progress, total, message)
    except Exception:
        log.debug("could not send progress", exc_info=True)


async def _call_meta(
    app: OrogenApp,
    name: str,
    args: dict[str, Any],
    progress: ProgressCallback | None = None,
    check: CallCheck | None = None,
) -> types.CallToolResult:
    if name == "call_tool":
        tool_name = args.get("name")
        arguments = args.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return to_call_result(
                error_result(
                    "invalid_arguments", "call_tool needs 'name' (string) and 'arguments' (object)."
                )
            )
        return to_call_result(await app.call(tool_name, arguments, progress=progress, check=check))

    if not len(app.catalog):
        await app.call("project.info", {})  # triggers a (re)start attempt
    if not len(app.catalog):
        return to_call_result(
            error_result(
                "host_unavailable",
                "No tools are available because the QGIS host is not running.",
                "Run `orogen doctor` in a terminal.",
                startup_error=app.startup_error,
            )
        )

    if name == "list_toolsets":
        rows = [
            {"name": ts.name, "tools": len(ts.tools), "description": ts.description}
            for ts in app.catalog.toolsets()
        ]
        text = "\n".join(f"- {r['name']} ({r['tools']} tools): {r['description']}" for r in rows)
        return _ok(text, {"toolsets": rows})

    if name == "search_tools":
        query = str(args.get("query", ""))
        limit = int(args.get("limit", 10))
        hits = app.catalog.search(query, limit=max(1, min(limit, 50)))
        rows = [_summary_row(s) for s in hits]
        algorithms = await _search_algorithms(app, query)
        lines = [
            f"- {r['name']}{' [read-only]' if r['read_only'] else ''}: {r['summary']}" for r in rows
        ]
        if algorithms:
            lines.append("Processing algorithms (run with processing_run, inspect with "
                         "processing_describe):")  # fmt: skip
            lines += [f"- {a['id']}: {a['name']}. {a['summary']}".rstrip() for a in algorithms]
        text = "\n".join(lines) or f"No tools match '{query}'. Try other words or list_toolsets."
        return _ok(text, {"tools": rows, "algorithms": algorithms})

    # describe_tools
    names = list(args.get("names") or [])
    toolset = args.get("toolset")
    specs: list[Any] = []
    unknown: list[str] = []
    if toolset:
        entry = app.catalog.toolset(str(toolset))
        if entry is None:
            known = ", ".join(ts.name for ts in app.catalog.toolsets())
            return to_call_result(
                error_result("unknown_toolset", f"No toolset '{toolset}'.", f"Toolsets: {known}")
            )
        specs.extend(entry.tools)
    for n in names:
        spec = app.catalog.get(str(n))
        if spec is None:
            unknown.append(n)
        elif spec not in specs:
            specs.append(spec)
    if not specs and not unknown:
        return to_call_result(error_result("invalid_arguments", "Give 'names' and/or 'toolset'."))
    described = [_describe(s, output=bool(args.get("output_schema"))) for s in specs]
    payload: dict[str, Any] = {"tools": described}
    if unknown:
        payload["unknown"] = [{"name": u, "did_you_mean": app.catalog.suggest(u)} for u in unknown]
    return _ok(json.dumps(payload, indent=1), payload)


def _summary_row(spec: Any) -> dict[str, Any]:
    return {
        "name": spec.qualified_name,
        "summary": spec.summary,
        "read_only": spec.read_only,
        "destructive": spec.destructive and not spec.read_only,
    }


def _describe(spec: Any, *, output: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": spec.qualified_name,
        "mcp_name": mcp_name(spec.qualified_name),
        "description": spec.description,
        "input_schema": spec.input_schema,
        "annotations": {
            "read_only": spec.read_only,
            "destructive": spec.destructive and not spec.read_only,
            "idempotent": spec.idempotent,
            "open_world": spec.open_world,
        },
    }
    if output and spec.output_schema:
        out["output_schema"] = spec.output_schema
    return out


async def _search_algorithms(app: OrogenApp, query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Analysis algorithms matching ``query``, via the host's processing.search (if present).

    Agents start from search_tools; without this, "reproject a layer" never reaches the 700+
    Processing algorithms (real-data test 01, F18).
    """
    if app.catalog.get("processing.search") is None or not query.strip():
        return []
    result = await app.call("processing.search", {"query": query, "limit": limit})
    if result.get("is_error") or not isinstance(result.get("data"), list):
        return []
    hits: list[dict[str, Any]] = []
    for hit in result["data"]:
        if isinstance(hit, dict) and "id" in hit:
            keep = ("id", "name", "provider", "summary")
            hits.append({k: hit.get(k, "") for k in keep})
    return hits


def _ok(text: str, data: dict[str, Any]) -> types.CallToolResult:
    """Meta-tool result in the same envelope as every other tool (ADR-0013)."""
    envelope = {"is_error": False, "data": data, "warnings": [], "complete": True}
    return types.CallToolResult(content=[types.TextContent(text=text)], structured_content=envelope)


__all__ = [
    "DEFAULT_DIRECT",
    "DESKTOP_DIRECT",
    "DESKTOP_INSTRUCTIONS",
    "INSTRUCTIONS",
    "SKILL_TOOLS",
    "build_server",
    "envelope_schema",
    "initialization_options",
    "render_text",
]
