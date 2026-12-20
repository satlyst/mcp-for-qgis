# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""MCP adapter: exposes the MCP for QGIS catalogue through the official ``mcp`` SDK (low-level API).

Two surfaces (ADR-0007):

* **progressive** (default): a few meta-tools (``list_toolsets``, ``search_tools``,
  ``describe_tools``, ``call_tool``) plus a handful of high-frequency tools. Schemas are fetched
  on demand, so the client's context stays small however many tools exist.
* **eager**: every tool is listed directly, for clients that prefer that.

Listed tools carry an ``outputSchema`` describing the ``structuredContent`` envelope
(``data`` / ``warnings`` / ``complete``). Resources, prompts, completions and change
notifications live in :mod:`mcp_for_qgis.mcp_features`.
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

from mcp_for_qgis import __version__, mcp_features
from mcp_for_qgis import skills as skill_files
from mcp_for_qgis.app import CallCheck, McpForQgisApp
from mcp_for_qgis.catalog import mcp_name
from mcp_for_qgis.gate import Gate, NeedsInput
from mcp_for_qgis.hosts import ProgressCallback
from mcp_for_qgis.policy import Policy
from mcp_for_qgis.results import error_result, render_text, to_call_result
from mcp_for_qgis.skills import Skill
from mcp_for_qgis_protocol.approval import changes_something
from mcp_for_qgis_protocol.validation import validate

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
MCP for QGIS does real GIS work: data, analysis, checked results, maps.
1. Whole job (watershed, map layout)? list_skills, then get_skill(name).
   get_skill("tool-guide") says which tool fits what.
2. Find tools: search_tools or list_toolsets. describe_tools before a tool's first use.
   Run with read_tool (read-only) or call_tool, or directly if listed.
3. Read WARNINGS at the top of every result. "critical" means the result is probably wrong
   (degrees used as metres): fix the cause, do not report it. PARTIAL / CUT = not the whole.
4. Never assume metres: results state units, CRS and ellipsoid. EPSG:4326 is [longitude,
   latitude]. Pick a metric CRS (crs_suggest_projected) before measuring.
5. Paths are absolute. Tools refuse to overwrite files or drop unsaved work unless told to.
6. Analysis: processing_search -> processing_describe -> processing_run (layers by name,
   options by label). If it returns a job: jobs_status(job_id, wait=60) until done. Check
   the outputs.
7. Read data, do not guess: layers_features, layers_field_stats, raster_sample,
   expressions_aggregate. Look at results with map_render before a map-based conclusion.
8. Changes are logged: changes_list, changes_revert. Safety refusals (tool_blocked,
   read_only_mode, approval_required, not_approved, protected_layer): tell the user; never
   work around them.
9. Environment failures (missing algorithms, remote reads): system_diagnose.
"""

#: Added to the instructions when MCP for QGIS works in the user's QGIS Desktop (ADR-0027).
DESKTOP_INSTRUCTIONS = """\
LIVE: you work in the QGIS Desktop window the user is looking at, beside them.
- Start with workspace_context (layers, selection, unsaved edits, view).
- USER ACTIVITY atop a result: the user changed QGIS since your last call.
- "These / selected features" = selection_get. Their map = canvas_view. Point at things with
  canvas_highlight. A place only the user knows: ask_on_map, never guess coordinates.
- not_approved or paused_by_user: stop and ask in chat. Never save the project or remove
  layers unless asked. See get_skill("work-in-qgis-desktop").

"""

#: Clients show only about this much of the instructions (Claude Code: 2,000 characters).
INSTRUCTIONS_LIMIT = 2000


def instructions(desktop: bool) -> str:
    """The server instructions: the live-mode part first, where it is sure to be read."""
    return (DESKTOP_INSTRUCTIONS if desktop else "") + INSTRUCTIONS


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
        description="List MCP for QGIS toolsets (groups of GIS tools) with one-line descriptions.",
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
        name="read_tool",
        description="Run an MCP for QGIS tool that only reads (marked read-only by search_tools "
        "and describe_tools), by name with its arguments object. It refuses any call that would "
        "change the project, data or files, so it is safe to allow without asking. A read-only "
        "tool given 'path' writes a file: run that with call_tool.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Tool name, e.g. layers.features"},
                "arguments": {"type": "object", "default": {}},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        annotations=_annotations(True, False, True, False, "Run a read-only tool"),
    ),
    types.Tool(
        name="call_tool",
        description="Run any MCP for QGIS tool by name with its arguments object, including tools "
        "that change or delete data. Use describe_tools first to get the schema. For tools that "
        "only read, prefer read_tool.",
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
    app: McpForQgisApp,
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
        skills: Workflow guides; default: the bundled ones plus ``MCP_FOR_QGIS_SKILLS_PATH``.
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
        "mcp-for-qgis",
        version=__version__,
        title="MCP for QGIS",
        description="Lets AI agents do real GIS work in QGIS.",
        instructions=instructions(app.host.kind == "desktop"),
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
        RequestStateBoundary(RequestStateSecurity.ephemeral(), default_audience="mcp-for-qgis")
    )
    server.mcp_for_qgis_notifier = notifier  # type: ignore[attr-defined]  # for tests and transports
    server.mcp_for_qgis_gate = gate  # type: ignore[attr-defined]
    return server


def _checked_result(
    result: dict[str, Any], data_schema: dict[str, Any] | None
) -> types.CallToolResult:
    """The MCP result; checked against the advertised output schema when there is one.

    Clients reject a non-error result that does not match the tool's ``outputSchema`` (the
    Python and TypeScript SDKs raise), which would hide the result entirely. A mismatch is a
    bug in MCP for QGIS; it comes back as an error that still carries the full result text.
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
        f"output schema ({'; '.join(problems[:3])}). This is a bug in MCP for QGIS; the result "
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
    app: McpForQgisApp,
    name: str,
    args: dict[str, Any],
    progress: ProgressCallback | None = None,
    check: CallCheck | None = None,
) -> types.CallToolResult:
    if name in {"call_tool", "read_tool"}:
        tool_name = args.get("name")
        arguments = args.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return to_call_result(
                error_result(
                    "invalid_arguments", f"{name} needs 'name' (string) and 'arguments' (object)."
                )
            )
        if name == "read_tool":
            # A client's "always allow" on call_tool covered every tool. read_tool is the one
            # that is safe to allow for good: it never runs a call that changes something.
            if not len(app.catalog):
                await app.call("project.info", {})  # triggers a (re)start attempt
            spec = app.catalog.get(tool_name)
            if spec is not None and changes_something(spec, arguments):
                return to_call_result(
                    error_result(
                        "not_read_only",
                        f"read_tool runs calls that only read; this call of "
                        f"{spec.qualified_name} changes the project, data or files.",
                        "Run it with call_tool.",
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
                "Run `mcp-for-qgis doctor` in a terminal.",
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
        "run_with": "read_tool" if spec.read_only else "call_tool",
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


async def _search_algorithms(
    app: McpForQgisApp, query: str, limit: int = 5
) -> list[dict[str, Any]]:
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
