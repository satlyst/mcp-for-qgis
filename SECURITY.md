# Security policy

MCP for QGIS lets an AI agent act on a user's GIS data and files, so we treat security bugs as
release blockers.

## Reporting

Please **do not open a public issue**. Report vulnerabilities privately through GitHub's
"Report a vulnerability" (private vulnerability reporting) on the repository, or directly to the
Satlyst maintainers. We aim to acknowledge reports within 3 working days.

## In scope

- Reading or writing files outside the allowed folders; path traversal
- Running code without the user's opt-in (the Python escape hatch must stay off by default)
- Bypassing approval or read-only modes; destructive actions without confirmation
- Prompt injection through layer data, attributes, metadata or file contents that makes MCP for QGIS
  itself (not the model) take an unsafe action
- Leaking secrets (tokens, signed URLs, passwords) into tool results, logs or session records
- Authentication bypass on the HTTP transport or the host bridge

## Supported versions

Before 1.0 only the latest release receives fixes.
