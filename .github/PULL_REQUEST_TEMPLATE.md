## What and why

<!-- One or two sentences. Link the issue / roadmap item. -->

## How it was checked

- [ ] Unit tests (`uv run pytest -m "not qgis"`)
- [ ] QGIS integration tests (`uv run pytest -m qgis`), or CI
- [ ] For new or changed tools: the result states units and attaches warnings for known traps
- [ ] For tools that change data: annotations (`read_only` / `destructive`) are correct and the
      tool fails *before* changing anything when its inputs are bad

## Licence boundary

- [ ] No QGIS / Qt / `mcp_for_qgis_host` import in `packages/mcp-for-qgis` (CI enforces)
- [ ] No new copyleft dependency in the server (CI enforces)
- [ ] No code copied from other MCP projects or from Epic's Unreal sources

## Notes for reviewers
