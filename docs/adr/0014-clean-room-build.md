# ADR-0014: Build from scratch (clean-room policy)

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

- Benchmarks used [nkarasiak/qgis-mcp](https://github.com/nkarasiak/qgis-mcp) (GPL-2.0). The
  architecture is modelled on Epic's Unreal Engine 5.8 MCP, whose source is covered by the
  Unreal Engine EULA.
- Copying code from either would put GPL obligations on our proprietary server, or EULA
  obligations on everything (ADR-0011).

## Decision

- MCP for QGIS is **written from scratch**. No code, schemas, prompts or test fixtures are copied from
  other MCP servers or from Unreal Engine sources.
- **Allowed:** reading public documentation; using our own benchmark findings (behaviour
  observed from the outside); implementing well-known patterns (JSON-RPC, tool search, registry
  vs transport split) in our own code.
- The Unreal study notes stay in a private folder outside the repository
  (`~/dev/mcp-for-qgis-private/`). A pre-commit hook blocks the study files by name.
- Reviews ask: "was any of this copied?" (PR template checkbox).

## Consequences

- More work than forking, but full ownership of the code and its licensing.
- The question "reuse nkarasiak/qgis-mcp?" from Phase 0.5 is closed: no reuse.
