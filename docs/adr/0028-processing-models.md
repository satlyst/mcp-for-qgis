# ADR-0028: Processing models: a checked spec in, a Model Designer file out

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

An agent that got a chain of Processing steps right has nothing to hand over but a chat log.
QGIS users keep such chains as **Processing models** (`.model3`), which the Model Designer
opens, shows as a diagram and reruns on other data. Models live in three places: files in the
profile's `processing/models` folder (provider `model`, shown in the toolbox), definitions
inside a project (provider `project`), and loose files.

Checked in QGIS 3.44 while building this:

- QGIS gives a model only the values it is handed. A model input left out does **not** take
  the model's declared default: the step falls back to the *step algorithm's* default (a
  buffer of 10 instead of the model's 250). The QGIS dialog hides this by always sending every
  value.
- The registry holds the model it loaded at start-up. A file changed later (in QGIS Desktop,
  or by an agent while a background worker is alive) is not picked up, so a run would compute
  the old model.
- A model's outputs are layers and files only. Numbers a step returns (statistics) appear
  only in the raw `CHILD_RESULTS`.
- The unit checks of `processing.run` see the model's inputs, not the steps inside.
- QGIS derives the parameter name of each model result itself (`served_area` for "Served
  area" in 3.44), and the rule has changed between versions.

## Decision

1. **A small toolset, no second run path.** `models.list`, `models.describe` and
   `models.create`. A model runs through `processing.run` / `processing.plan` / jobs like any
   algorithm, given by id (`model:<name>`, `project:<name>`) or by `.model3` path. All path,
   overwrite, policy, measuring and job rules apply unchanged.
2. **A declarative spec.** `inputs` (typed, with default, parent, options) and `steps` in
   running order. Each step parameter names one source: a model input, an earlier step's
   output, a fixed value, or an expression. `describe` returns the same shape, so a model can
   be read, edited and saved again.
3. **Everything is checked before anything is written**, and all problems are reported in
   one error: unknown algorithms, parameters and outputs; a source of the wrong type (from a
   small table that refuses only what is certainly wrong); a step using itself or a later step
   (which also rules out cycles); missing required parameters; bad enum labels and values.
   Then QGIS's own `validateChildAlgorithm` and `canExecute` must agree.
4. **Fixed values are read the way `processing.run` reads them** (the same schema, enum
   labels to indexes, extents, layer names), so the model stores what the single steps were
   given. A fixed project layer is stored as its data source; memory layers and sources with
   passwords are refused.
5. **Runs are made honest** in `processing.run`:
   - omitted model inputs get the model's declared default;
   - a model with a file is read from the file at call time, and a plan hands the worker the
     file path, not the id;
   - plain values returned by steps come back as `steps` in the result;
   - `distance_in_degrees` and `terrain_on_geographic_dem` are also raised for steps whose
     layer is a model input. `models.create` warns when a distance is fixed or fed by a plain
     number, and recommends a `distance` input with a parent;
   - project models run on the interactive host (a worker has no project).
6. **Files.** `models.create` writes the `.model3` path the caller gives, through the usual
   write policy and journal. `register=true` also copies it into the profile's models folder
   and refreshes the toolbox; a model of the same name is never replaced without
   `overwrite`. Results created by a model are mandatory outputs, so they are always produced
   (temporary when no path is given).
7. **Layout.** Inputs sit in a row on top, steps in rows by depth in the chain, results half a
   row below their step. Boxes never overlap.
8. **Version care.** Names are read from the model, never computed. Enums that moved
   (`Qgis.ProcessingModelChildParameterSource`, `ProcessingSourceType`,
   `ProcessingNumberParameterType`) are looked up in both places; `setParameterOrder` is used
   when present.

## Alternatives considered

- **A `models.run` tool:** a second run path would need its own copies of the output, policy
  and job rules, and would drift.
- **Accept QGIS's internal variant map:** exact, but unreadable for an agent and unchecked.
- **Use QGIS's type-compatibility lists** (`acceptedParameterTypes`): not present in every
  supported version; a table of certain mismatches behaves the same everywhere.
- **Store project models from `create`:** left out. A file can be reviewed, versioned and
  reverted by the journal; a definition inside the project cannot.
- **Run project models on a worker by exporting them to a file:** nested project models
  would still be missing there; the foreground is always right.

## Consequences

- A workflow can be handed over as something a QGIS user already knows how to open.
- The equality of "model" and "steps one by one" is a test (vector: buffer, dissolve, area,
  statistics; raster: slope, reclassify, statistics), compared exactly.
- Model inputs of rarer types (matrix, mesh, point cloud, TIN layers...) are described but
  cannot be created yet; such a model does not round-trip.
- Steps fed by other steps are not unit-checked before the run: their CRS is unknown then.
- Conditional branches, group boxes and comments of existing models are not described.
