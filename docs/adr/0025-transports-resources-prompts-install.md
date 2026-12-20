# ADR-0025: Streamable HTTP, resources, prompts, skills and client setup

- **Status:** Accepted
- **Date:** 2026-12-10
- **Research and validation:** [mcp-transports-and-clients-research.md](../research/mcp-transports-and-clients-research.md)

## Context

Phase 3 (MCP server and transports) had nine open items:

- Streamable HTTP with sessions;
- bearer-token auth with loopback and Host/Origin checks;
- clear bind failures;
- `outputSchema` passthrough;
- MCP resources;
- prompts for skills;
- `tools/list_changed`;
- a client config generator;
- end-to-end tests with MCP Inspector and Claude Code.

ADR-0008 §9 fixes the transport safety rules. The SDK (mcp 2.3.0) supplies sessions and
Host/Origin checks, but its auth is OAuth only. Clients reject results that do not match a
tool's `outputSchema`. Change notifications travel differently in the 2025-11-25 and
2026-07-28 protocol eras.

## Decision

1. **`mcp-for-qgis serve --transport http`** uses the SDK's stateful Streamable HTTP sessions at `/mcp`:
   - POST for requests, a GET SSE stream for notifications, DELETE to end a session.
   - Idle sessions close after 30 min (`--session-idle-timeout`).
   - At most 16 sessions at once (`--max-sessions`).
   - All sessions share the one QGIS project.
2. **Safety.**
   - The address must be a loopback address and is bound explicitly; anything else is refused.
   - Every request needs `Authorization: Bearer <token>`, compared in constant time. The token is random per launch unless `MCP_FOR_QGIS_HTTP_BEARER` sets one.
   - The token is printed to stderr and written to a 0600 connection file, which is removed on exit.
   - `Host` must name this port on a loopback name. A browser `Origin` must be a loopback origin, or one passed with `--allow-origin`.
3. **Binding happens before QGIS starts.** The port is bound first, so a problem shows up at once:
   - Errors name the cause (in use, privileged port, address not local) and the fix.
   - With no `--port`, the next 10 ports are tried.
4. **Listed tools declare `outputSchema` = the result envelope** (`data` per the tool's dataclass, `warnings`, `complete`).
   - `processing.run` behind the job engine declares none, because its result varies.
   - The server checks each result against the declared schema. A mismatch becomes an error that still shows the result, instead of a client exception.
5. **Skills** are `SKILL.md` folders (front matter: `name`, `description`, `toolsets`, `version`):
   - Bundled with the server: `prepare-data`, `watershed-delineation`, `map-layout`.
   - Users add folders with `--skills-dir` or `MCP_FOR_QGIS_SKILLS_PATH`.
   - They reach agents three ways: the `list_skills` / `get_skill` meta-tools (most clients only show tools to the model), one MCP prompt per skill (skill, live project layers and the task), and `skill://<name>` resources.
6. **Resources:**
   - `mcp-for-qgis://project` and `mcp-for-qgis://layers`.
   - `mcp-for-qgis://layers/{layer}`, listed per layer, and `mcp-for-qgis://algorithms/{algorithm}`, both with completions.
   - JSON with the host's warnings kept. An unknown resource answers `-32602`.
7. **Change notifications.** Each connection is tracked from its requests. When the catalogue's fingerprint changes:
   - handshake-era connections get `notifications/tools/list_changed`;
   - a `SubscriptionBus` feeds `subscriptions/listen` streams for 2026-07-28 clients.

   QGIS now starts in the background, so the handshake is answered at once. Codex waits 10 s by default. `tools/list` waits for QGIS.
8. **`mcp-for-qgis install --client …`** writes the client's documented format:
   - It merges into existing files, keeping other servers.
   - A different entry with the same name is replaced only with `--force`.
   - JSON files with comments are refused and get a snippet to paste instead.
   - User scope goes through `claude mcp add-json` and `code --add-mcp`.
   - The stdio entry pins this interpreter and the QGIS Python found now.
   - HTTP entries read the token from `MCP_FOR_QGIS_HTTP_BEARER`, so it is never written to disk.
   - Codex gets start-up and tool timeouts that fit QGIS.

## Consequences

- **Positive:**
  - MCP clients that only speak HTTP can connect, safely, on one machine.
  - Every client that validates output schemas works, as measured with the TypeScript (Inspector, Claude Code) and Python clients.
  - Skills are reachable from any client.
  - Setting up a client takes one command.
- **Negative:**
  - HTTP sessions share one project.
  - There is no OAuth, so a client must send the header.
  - Resource subscriptions are not offered yet.
- **Follow-up:**
  - Per-session projects (one host per session) if multi-user HTTP is needed.
  - `resources/updated` when layers change.
  - More skills in Phase 11.
