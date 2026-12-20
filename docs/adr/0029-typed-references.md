# ADR-0029: Typed references

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

Most tool arguments that go wrong are references: text that names a layer, a CRS, a field or
a file. Each tool read them itself. The 2026-12-12 audit found the readers disagreeing (five
extent readers, two layer finders, three CRS parsers), and which error a bad reference got
depended on what else the tool happened to check first: a bad CRS given to `raster.sample`
was reported as "not a raster layer".

## Decision

- A parameter says what it refers to by its type: `LayerRef`, `CrsRef`, `FieldRef`, `FileIn`,
  `FileOut` (`mcp_for_qgis_host.refs`). Each is `Annotated[str, Ref(kind)]`. The marker (`Ref`, in
  `mcp-for-qgis-protocol`) does not change the JSON Schema: clients still see a string.
- One reader per kind: `refs.layer`, `refs.crs`, `refs.read_box` for extents,
  `attributes.canonical_fields` for fields, `paths.existing_file` / `paths.writable_target`
  for files. `refs.transform_box` moves a box between CRSs and turns QGIS's exception for a
  box outside a CRS's area into `transform_failed`.
- The registry checks references before a tool runs (`ToolRegistry.set_ref_checker`): a layer
  must exist, a CRS must parse, a path must be absolute. Fields and file suffixes need the
  tool's context and stay with the tool.
- `test_contract.py` calls every tool with a bad value for each of its reference parameters
  and requires the code in `refs.REF_ERRORS`: `not_found` (layer, field), `invalid_crs`,
  `invalid_arguments` (path).

A parameter that takes a name which need not exist is not a reference: the `layer` filter of
`changes.list` (the layer may be gone), the service layer of `layers.add_web`, the field or
expression of `style.vector`.

## Alternatives considered

- Marking references in the JSON Schema (`x-...` keys): some clients reject unknown schema
  keys, and no client would use them.
- Checking by parameter name: a test could do it, but `layer` does not always mean a project
  layer, and the code would not say which is which.

## Consequences

- A new tool gets the checks and the contract test by using the types.
- The first run of the contract test found three defects, now fixed: `map.render` failed
  inside QGIS when the project held an empty layer in another CRS, `style.vector` ignored a
  field in mode `single` and reported an unknown field as "no classes", and a relative output
  path was reported differently by each writer.
- An unknown layer name now gets the closest names first, from every tool.
