---
name: save-workflow-as-model
description: Turn Processing steps that worked into a reusable model (.model3) the user can open in the QGIS Model Designer and rerun on other data, and prove it gives the same result.
toolsets: [models, processing]
version: 1
---
# Save a workflow as a Processing model

A model is a saved chain of Processing algorithms with its own inputs. Make one when the user
will repeat an analysis on other data, or wants to see and change the steps in QGIS.

## 1. Run the steps one by one first
Use `processing_run` for each step and check the measured outputs and warnings. Only a chain
that gave the right answer is worth saving. Keep the exact parameters you used.

## 2. Decide what varies
- **Inputs**: the layers, and the numbers a user will change (a distance, a threshold).
  Everything else is a fixed value in the step.
- A distance gets `type: "distance"` with `parent` = the layer input it belongs to. Then a
  run on a layer in degrees is warned about. A plain number or a fixed distance is only
  checked for steps whose layer is a model input.
- Do not fix a project layer inside the model: it is stored as a file path, and memory
  layers are refused. Make it an input.

## 3. Write the spec
`models_create(name, path="<absolute>.model3", inputs=[...], steps=[...])`. Each step has an
`id`, an `algorithm` and `parameters`; each parameter names its source:
- `{"input": "<model input>"}`
- `{"step": "<earlier step id>", "output": "OUTPUT"}` (output names: `processing_describe`)
- `{"value": ...}` exactly as you passed it to `processing_run` (enum by label)
- `{"expression": "@reach * 2"}` (model inputs are `@name`)

List steps in running order. Name the results the user wants under a step's `outputs`
(`{"OUTPUT": "Served area"}`); other outputs are temporary. Steps that return numbers
(statistics) need no output: `processing_run` returns them under `steps`.

If the spec is wrong, the error lists every problem at once and nothing is written. Fix them
all and call again.

## 4. Prove it
Run the model on the same data: `processing_run(algorithm=<run_with from the result>,
parameters={<input names>...})`. An input you leave out takes the model's default. Compare
feature counts, extents, statistics and step values with the single steps. They must be
identical, not close. Report any difference instead of handing the model over.

## 5. Hand over
- The `.model3` file opens in QGIS with Processing > Model Designer > Open.
- `register=true` also puts the model into the Processing toolbox (as `model:<name>`); it
  writes into the user's QGIS profile, so do it only when the user wants that.
- To change a model: `models_describe` returns `inputs` and `steps` in the shape
  `models_create` takes; edit them and save with `overwrite=true`.
