# ADR-0001: Record architecture decisions

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

MCP for QGIS is intended as a long-lived open-source project with outside contributors. Decisions
made early (licence, process layout, dependency rules, safety model) shape everything later,
and contributors need to know *why* things are the way they are.

## Decision

Record significant decisions as numbered ADRs in `docs/adr/`, using the template in
`docs/adr/template.md`. Accepted ADRs are not edited except for typos; a changed decision gets
a new ADR that supersedes the old one. Pull requests that make a significant decision include
an ADR.

## Consequences

- There is a reviewable history of decisions, and onboarding is easier.
- Writing an ADR is a small cost per decision.
