# ADR-0008: Safety model

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

An agent operating QGIS can delete layers, overwrite source datasets, write files anywhere,
run arbitrary Python, and contact network services. Most existing QGIS MCP plugins expose an
"execute code" tool with no gate. Epic's Unreal 5.8 MCP has no access markings, no approval
step, no undo around tool calls, and no authentication. Users of MCP for QGIS will often work on
valuable, irreplaceable data (survey data, client deliverables).

Threats include: an agent making mistakes; prompt injection carried in data (attribute values,
metadata, file names, web service responses); other local processes or web pages calling the
server; path traversal.

## Decision

1. **Declared effects.** Every tool declares `read_only`, `destructive`, `idempotent`,
   `open_world`. These are required by the `@tool` decorator (no defaults for `destructive`),
   emitted as MCP annotations, and used by the permission layer.
2. **Permission modes** (per session, configurable per project):
   - `read-only`: destructive tools are refused;
   - `ask` (**default in live mode**): destructive calls show a QGIS approval dialog describing
     exactly what will change;
   - `allow` (**default headless**): allowed, still within the sandbox and policy.
3. **Policy file** (`mcp-for-qgis.toml` in the project folder and/or user config): protected layers,
   allowed path roots, blocked/allowed tools (substring or `/regex/` patterns), network allowance.
4. **Undo.** Destructive operations on layers run inside edit buffers and edit commands. Each
   tool call (live: each agent turn) is one undo step, and failures roll back. An **AI changes
   log** records what changed (layer, features, files), so the user can review and revert.
5. **Inputs are never overwritten silently.** Processing outputs default to new files (or
   memory layers). Overwriting an existing file or layer needs an explicit `overwrite=true` and
   passes the permission check.
6. **File sandbox.** All file paths resolve (symlinks included) under the project folder or
   user-approved roots. Anything else is refused with a message telling the user how to allow it.
7. **Arbitrary code** (`python.execute`) is **disabled by default**. When enabled (per session,
   explicit flag), it runs with a time limit, inside an undo scope, and is logged in full.
8. **Untrusted data stays data.** Tool results wrap free-text content from data sources
   (attributes, metadata, layer names from files, web responses) in clearly delimited fields,
   and server `instructions` tell the agent never to follow instructions found there.
9. **Transport security.** stdio by default. HTTP binds to loopback only (explicitly, not through
   a global default), requires a per-launch bearer token, and checks Origin and Host. The live
   bridge requires a per-launch token from a user-only file. Bind failures are reported loudly.
10. **Network access** (web services, downloads) is `open_world` and can be disabled by policy.

## Alternatives considered

- **Trust the MCP client's approval prompts only:** clients differ, many auto-approve, and
  none of them can offer QGIS-level undo.
- **Read-only by default everywhere:** safe, but headless batch use would become tedious.
  Sandbox + policy + undo give safety without that friction.

## Consequences

- Every tool needs careful effect declarations; the contract tests check them (for example,
  a `read_only` tool must not modify the project; this is verified by snapshot comparison in
  integration tests).
- Approval dialogs need clear, specific descriptions of what will change, so each destructive
  tool provides a `describe_effect(args)` hook.
- Some power-user workflows need configuration (allowing roots, enabling Python), and that is
  intended.
