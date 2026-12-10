# ADR-0007: Progressive disclosure (tool search) as the default MCP surface

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

- Orogen will expose well over 1,000 operations: 729 Processing algorithms on a stock QGIS 3.44
  install, plus 100+ native tools, growing with third-party providers.
- Listing every tool up front costs a lot of the agent's context and lowers tool-selection
  accuracy. In the Unreal 5.8 live probe, listing 280 tools took 321 KB; tool search
  reduced it to 1.7 KB.
- Some tools are used in almost every session (project overview, map render), and an extra
  lookup round trip for those wastes time.

## Decision

- **Default surface (tool-search mode):**
  `list_toolsets`, `search_tools(query, limit)`, `describe_toolset(name)`,
  `describe_tool(name)`, `call_tool(name, arguments)`, `list_skills`, `get_skill(name)`, plus a
  small **pinned** set of high-frequency tools listed directly (initially `project.info`,
  `layers.list`, `render.map`). The pinned set is configurable.
- **Processing** is exposed as a generated toolset, not 729 MCP tools. Algorithms are named
  `processing.<provider>.<algorithm>` (e.g. `processing.native.buffer`), found with
  `search_tools`, described with `describe_tool`, and run with `call_tool`. Their schemas come
  from the algorithms' own parameter definitions.
- **Eager mode** (`--eager`): every non-Processing tool is listed directly with full schemas and
  annotations, for clients and evaluations that prefer it. Processing stays behind search.
- **Names:** `describe_*` returns exactly the name form that `call_tool` accepts, and `call_tool`
  accepts both qualified and unambiguous short names. Unknown names return an error that
  lists close matches.
- **Server `instructions`** explain the flow: "Start with `project.info`; use `search_tools` to
  find operations; read `get_skill` for workflows."

## Alternatives considered

- **Everything eager:** simple, but costs a lot of context and selection accuracy drops past
  roughly 100 tools.
- **One `run_processing(algorithm_id, params)` tool with free-form params** (what most existing
  QGIS MCPs do): the agent has no schema, so it guesses parameter names and types and fails
  often.

## Consequences

- One extra round trip the first time a tool is used. `search_tools` results include short
  argument summaries, so simple calls often need no `describe_tool`.
- MCP clients can't validate `call_tool` arguments themselves (they are `object`), so the
  server validates every call against the real schema (ADR-0005).
- `search_tools` quality matters: keyword plus tag matching first; better ranking later if needed.
