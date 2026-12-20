# Research: Phase 3 completion (HTTP transport, resources, prompts, client setup)

Date: 2026-12-10. SDK: `mcp` 2.3.0 (Python), protocol eras 2025-11-25 (handshake) and
2026-07-28 (per-request envelope). Everything below was measured on this machine or read from
the SDK source and the clients' own documentation; nothing is from memory.

## 1. What the open items needed

| Item | Outcome expected |
|---|---|
| Streamable HTTP | POST requests, a GET SSE stream for server notifications, DELETE to end; sessions that expire when idle and a cap on how many exist |
| Auth / bind | A per-launch bearer token; loopback only; Host and Origin checked (DNS rebinding) |
| Bind failures | A plain message saying why (in use, privileged, not local) and what to do; try the next port when none was asked for |
| outputSchema | Listed tools declare what `structuredContent` holds |
| Resources | Project info, layer metadata, algorithm help, skills (`skill://name`) |
| Prompts | One per skill |
| list_changed | Clients learn when the tool list changes |
| Client setup | `mcp-for-qgis install --client claude-code\|cursor\|vscode\|codex\|gemini` |
| End to end | MCP Inspector and a real Claude Code session |

## 2. SDK findings (mcp 2.3.0 source)

- `Server.streamable_http_app()` builds a Starlette app around `StreamableHTTPSessionManager`,
  which already does stateful sessions, the GET stream, `session_idle_timeout` (404 for an
  expired id) and `max_sessions` (503 beyond the cap), plus a 4 MiB body limit.
- `TransportSecuritySettings` checks `Host` (421) and `Origin` (403); a missing `Origin` passes
  (non-browser clients). Its allow-list supports `name:*` port wildcards; MCP for QGIS pins the
  actual port for `Host`.
- The SDK's auth is OAuth (issuer, token verifier, metadata routes). A static per-launch token
  needs a small ASGI middleware; the SDK has none.
- **Clients validate `structuredContent` against `outputSchema`** for every non-error result
  and raise on a mismatch (Python `ClientSession.validate_tool_result`; the TypeScript client
  does the same). A mismatch therefore hides the whole result, so the schema must describe the
  real envelope (`data` / `warnings` / `complete`) and must never be wrong.
- Change notifications are era-dependent. On handshake connections
  `Connection.send_tool_list_changed()` writes to the standalone channel (stdout on stdio, the
  GET stream on HTTP). On 2026-07-28 connections the SDK drops them from that channel; they
  reach the client only through a `subscriptions/listen` stream fed by a `SubscriptionBus`
  (`ListenHandler`). MCP for QGIS does both.
- Resource-not-found answers `-32602` (invalid params), per SEP-2164, as the SDK's own
  `MCPServer` does.
- uvicorn shuts down gracefully on SIGTERM and then **re-raises the signal**; with the default
  SIGTERM action the process dies before cleanup code after `serve()` runs (measured: exit
  -15, connection file left). MCP for QGIS turns SIGTERM into an exception for the serve call.

## 3. Output-schema conformance (measured)

The whole host suite (293 tests) was run with a hook that validated every successful result's
`data` against its tool's declared output schema (the protocol package's strict validator):
**58 tools with schemas, 0 mismatches**. One server-side case breaks the host schema:
`processing.run` behind the job engine returns `job_id` or a job handle, so that tool
advertises no schema. A server-side check still converts any future mismatch into an error
that carries the full result text, instead of a client exception.

## 4. Client configuration formats (official docs, 2026-12-10)

| Client | Project file | User scope | Gotchas |
|---|---|---|---|
| Claude Code | `.mcp.json`, `mcpServers` | `claude mcp add-json <name> '<json>' --scope user` | An entry with `url` but no `type` is read as stdio. `${VAR}` expands in `headers`. |
| Cursor | `.cursor/mcp.json` | `~/.cursor/mcp.json` | `${env:VAR}` interpolation; remote entries are `url` + `headers` |
| VS Code | `.vscode/mcp.json`, `servers` | `code --add-mcp '<json>'` | `type` required; the user file's path is not documented, so the CLI is used. Files may hold comments (JSONC): not rewritten. |
| Codex CLI | `.codex/config.toml` (trusted projects only) | `~/.codex/config.toml` | `startup_timeout_sec` defaults to **10 s** and `tool_timeout_sec` to 60 s. QGIS needs longer, so 120 s and 660 s are set. HTTP: `url` + `bearer_token_env_var`. |
| Gemini CLI | `.gemini/settings.json` | `~/.gemini/settings.json` | `httpUrl` is deprecated for `url` + `type: "http"`. Gemini **blanks variables whose names contain TOKEN, KEY, AUTH**, etc., hence the token variable `MCP_FOR_QGIS_HTTP_BEARER`. |

Codex's 10 s start-up limit also led to answering the MCP handshake at once and starting QGIS
in the background (tool calls and `tools/list` wait for it).

## 5. Validation runs

- **HTTP smoke, real QGIS:**
  - Missing or wrong token: 401 with `WWW-Authenticate: Bearer realm="mcp-for-qgis"`.
  - Foreign `Origin`: 403. Foreign `Host`: 421. A local origin (`http://localhost:6274`) is accepted.
  - The listing returned 16 tools, 6 of them with output schemas.
  - Resources, prompts and skills all answered.
  - On SIGTERM the server exits 0 and removes its connection file (mode 0600).
- **Bind failures through the CLI:**

  | Case | Result |
  |---|---|
  | Explicit busy port | "Port 8410 on 127.0.0.1 is already in use ...", exit 1 |
  | Default port busy | Listens on 8411, with a warning |
  | `0.0.0.0` or a LAN address | "listens on loopback only", exit 1 |
  | Port 80 | "Permission denied ... ports below 1024", exit 1 |
- **MCP Inspector 2.18 (CLI mode):**
  - Over stdio: `tools/list`, `tools/call` (`project_info`, schema-validated by the TypeScript client), `resources/read`, `resources/templates/list` and `prompts/get` all worked.
  - Over HTTP with `--header "Authorization: Bearer ..."`: `tools/list` and `tools/call` worked.
  - Without a token it gets the 401.
- **Claude Code 2.1.341, headless (`claude -p --strict-mcp-config`):** both configs were written by `mcp-for-qgis install`.
  - Stdio: it listed the 3 skills, added a GeoJSON layer (2 features, degrees) and reported the `geographic_crs` warning. 4 turns.
  - HTTP with `"Authorization": "Bearer ${MCP_FOR_QGIS_HTTP_BEARER}"`: it added the layer and `project_info` gave layer_count 1. 4 turns.
- **Codex TOML:** written over an existing file with a sub-table, then parsed with Python 3.12 `tomllib`. Other tables were kept; Windows paths and spaces were quoted correctly.

## 6. Limits

- One QGIS project is shared by every HTTP session (like windows of one desktop QGIS).
  Per-session projects would need one host per session.
- No OAuth: clients that react to a 401 by starting OAuth discovery (MCP Inspector does) cannot
  log in that way; they must send the header.
- Resource subscriptions (`resources/updated`) are not offered yet: layer changes are not
  pushed; clients re-read.
