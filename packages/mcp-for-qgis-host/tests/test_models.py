# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Processing models: a model built from a spec computes what its steps compute one by one."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, result
    return result


def err(result: dict[str, Any], code: str) -> dict[str, Any]:
    assert result["is_error"] is True, result
    assert result["error"]["code"] == code, result
    return result["error"]


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result["warnings"]}


@pytest.fixture(scope="module")
def data(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Wells in two districts (UTM 44N and WGS 84) and a rough DEM in UTM."""
    import numpy as np
    from osgeo import gdal, osr

    root = tmp_path_factory.mktemp("models")
    spots = [(500000 + 370 * i + 55 * (i % 3), 3400000 + 410 * (i % 4)) for i in range(12)]
    for key, epsg, coords in (
        ("wells", 32644, spots),
        ("wells_wgs84", 4326, [(78.0 + i / 50, 30.5 + (i % 4) / 60) for i in range(12)]),
    ):
        collection = {
            "type": "FeatureCollection",
            "crs": {"type": "name", "properties": {"name": f"EPSG:{epsg}"}},
            "features": [
                {
                    "type": "Feature",
                    "properties": {"district": "north" if i % 2 else "south", "yield": 3 + i},
                    "geometry": {"type": "Point", "coordinates": list(xy)},
                }
                for i, xy in enumerate(coords)
            ],
        }
        (root / f"{key}.geojson").write_text(json.dumps(collection))
    rng = np.random.default_rng(7)
    rows, cols = 60, 80
    surface = np.fromfunction(lambda r, c: 900 + 4.0 * c + 2.5 * r, (rows, cols))
    surface = surface + rng.normal(0, 6, (rows, cols))
    ds = gdal.GetDriverByName("GTiff").Create(
        str(root / "dem.tif"), cols, rows, 1, gdal.GDT_Float32
    )
    ds.SetGeoTransform([500000.0, 30.0, 0, 3402000.0, 0, -30.0])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32644)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).SetNoDataValue(-9999)
    ds.GetRasterBand(1).WriteArray(surface.astype("float32"))
    ds.FlushCache()
    ds = None
    return {p.stem: p for p in root.iterdir()}


@pytest.fixture
def models_dir(qgis_app: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A temporary toolbox models folder: no test ever writes into a QGIS profile."""
    from qgis.core import QgsProcessingUtils, QgsSettings

    from mcp_for_qgis_host.models import refresh_models
    from mcp_for_qgis_host.runtime import ensure_processing

    ensure_processing()
    folder = tmp_path / "toolbox_models"
    folder.mkdir()
    key = "Processing/Configuration/MODELS_FOLDER"
    settings = QgsSettings()
    before = settings.value(key)
    if hasattr(QgsProcessingUtils, "modelFolders"):  # QGIS 4.4+: read from the settings
        settings.setValue(key, str(folder))
    else:
        from processing.modeler.ModelerUtils import ModelerUtils

        monkeypatch.setattr(ModelerUtils, "modelsFolders", staticmethod(lambda: [str(folder)]))
    refresh_models()
    yield folder
    monkeypatch.undo()
    if hasattr(QgsProcessingUtils, "modelFolders"):
        if before:
            settings.setValue(key, before)
        else:
            settings.remove(key)
    refresh_models()


WELL_INPUTS = [
    {"name": "wells", "type": "source", "description": "Wells", "geometry": "point"},
    {"name": "reach", "type": "distance", "parent": "wells", "default": 250, "minimum": 0},
]
#: buffer -> dissolve by district -> area field -> statistics of the areas
WELL_STEPS: list[dict[str, Any]] = [
    {
        "id": "buffer",
        "algorithm": "native:buffer",
        "parameters": {
            "INPUT": {"input": "wells"},
            "DISTANCE": {"input": "reach"},
            "SEGMENTS": {"value": 12},
            "END_CAP_STYLE": {"value": "Round"},
            "JOIN_STYLE": {"value": "Round"},
        },
    },
    {
        "id": "dissolve",
        "algorithm": "native:dissolve",
        "parameters": {
            "INPUT": {"step": "buffer", "output": "OUTPUT"},
            "FIELD": {"value": ["district"]},
        },
    },
    {
        "id": "area",
        "algorithm": "native:fieldcalculator",
        "parameters": {
            "INPUT": {"step": "dissolve", "output": "OUTPUT"},
            "FIELD_NAME": {"value": "area_m2"},
            "FIELD_TYPE": {"value": "Decimal (double)"},
            "FORMULA": {"value": "area($geometry)"},
        },
        "outputs": {"OUTPUT": "Served area"},
    },
    {
        "id": "stats",
        "algorithm": "qgis:basicstatisticsforfields",
        "parameters": {
            "INPUT_LAYER": {"step": "area", "output": "OUTPUT"},
            "FIELD_NAME": {"value": "area_m2"},
        },
    },
]


def create(registry: Any, path: Path, **spec: Any) -> dict[str, Any]:
    return registry.call("models.create", {"path": str(path), **spec})


def well_model(registry: Any, path: Path, **more: Any) -> dict[str, Any]:
    spec = {"name": "Served area", "inputs": WELL_INPUTS, "steps": WELL_STEPS, **more}
    return ok(create(registry, path, **spec))


def features(project: Any, layer_id: str) -> list[tuple[Any, ...]]:
    layer = project.mapLayer(layer_id)
    rows = [
        (f["district"], f["area_m2"], f.geometry().asWkt(), f.geometry().area())
        for f in layer.getFeatures()
    ]
    return sorted(rows)


def run(registry: Any, algorithm: str, parameters: dict[str, Any], **more: Any) -> dict[str, Any]:
    return ok(
        registry.call("processing.run", {"algorithm": algorithm, "parameters": parameters, **more})
    )


# ---------------------------------------------------------------------- toolset


def test_toolset_registered(registry: Any) -> None:
    specs = {s.qualified_name: s for s in registry.specs()}
    assert {"models.list", "models.describe", "models.create"} <= set(specs)
    assert specs["models.list"].read_only and specs["models.describe"].read_only
    schema = specs["models.create"].input_schema
    assert schema["required"] == ["name", "path", "steps"]
    step = schema["properties"]["steps"]["items"]
    assert step["required"] == ["id", "algorithm"] and "parameters" in step["properties"]
    inputs = schema["properties"]["inputs"]["anyOf"][0]["items"]
    assert inputs["required"] == ["name", "type"] and inputs["additionalProperties"] is False


# ---------------------------------------------------------------------- equality


def test_vector_model_equals_the_steps_run_one_by_one(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path
) -> None:
    """buffer -> dissolve -> area -> statistics: same geometries, same numbers."""
    wells = str(data["wells"])
    made = well_model(registry, tmp_path / "served.model3")
    assert made["data"]["valid"] and made["warnings"] == []

    # The steps one by one, as an agent runs them.
    s1 = run(registry, "native:buffer", {
        "INPUT": wells, "DISTANCE": 250, "SEGMENTS": 12, "END_CAP_STYLE": "Round",
        "JOIN_STYLE": "Round",
    })  # fmt: skip
    s2 = run(registry, "native:dissolve", {
        "INPUT": s1["data"]["outputs"][0]["layer_id"], "FIELD": ["district"],
    })  # fmt: skip
    s3 = run(registry, "native:fieldcalculator", {
        "INPUT": s2["data"]["outputs"][0]["layer_id"], "FIELD_NAME": "area_m2",
        "FIELD_TYPE": "Decimal (double)", "FORMULA": "area($geometry)",
    })  # fmt: skip
    s4 = run(registry, "qgis:basicstatisticsforfields", {
        "INPUT_LAYER": s3["data"]["outputs"][0]["layer_id"], "FIELD_NAME": "area_m2",
    })  # fmt: skip
    by_hand = {o["name"]: o["value"] for o in s4["data"]["outputs"] if o["type"] == "outputNumber"}

    modelled = run(registry, made["data"]["run_with"], {"wells": wells, "reach": 250})
    out = modelled["data"]["outputs"]
    assert [o["name"] for o in out] == [made["data"]["outputs"][0]["name"]]
    assert out[0]["layer_name"] == "Served area" and out[0]["feature_count"] == 2
    assert out[0]["crs"]["authid"] == "EPSG:32644" and out[0]["crs"]["units"] == "meters"

    expected = features(project, s3["data"]["outputs"][0]["layer_id"])
    got = features(project, out[0]["layer_id"])
    assert got == expected  # districts, areas and every vertex are identical
    assert len(got) == 2 and all(row[1] == row[3] and row[1] > 0 for row in got)
    assert out[0]["extent"] == s3["data"]["outputs"][0]["extent"]

    stats = modelled["data"]["steps"]["stats"]
    assert set(by_hand) <= set(stats)
    for key in ("COUNT", "SUM", "MEAN", "MIN", "MAX", "STD_DEV"):
        assert stats[key] == by_hand[key], key  # exactly, not approximately
    assert stats["COUNT"] == 2 and stats["SUM"] == sum(row[1] for row in got)
    # 12 discs of radius 250 m that overlap little: just under 12 * pi * r^2.
    assert 0.6 * 12 * math.pi * 250**2 < stats["SUM"] < 12 * math.pi * 250**2


def test_raster_model_equals_the_steps_run_one_by_one(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path
) -> None:
    """slope -> reclassify into classes, plus the slope statistics: identical pixels."""
    import numpy as np
    from osgeo import gdal

    dem = str(data["dem"])
    table = [0, 5, 1, 5, 10, 2, 10, 90, 3]
    steps = [
        {
            "id": "slope",
            "algorithm": "native:slope",
            "parameters": {"INPUT": {"input": "dem"}, "Z_FACTOR": {"value": 1.0}},
            "outputs": {"OUTPUT": "Slope"},
        },
        {
            "id": "classes",
            "algorithm": "native:reclassifybytable",
            "parameters": {
                "INPUT_RASTER": {"step": "slope", "output": "OUTPUT"},
                "RASTER_BAND": {"value": 1},
                "TABLE": {"value": table},
                "RANGE_BOUNDARIES": {"value": "min <= value < max"},
                "DATA_TYPE": {"value": "Byte"},
                "NO_DATA": {"value": 0},
            },
            "outputs": {"OUTPUT": "Slope classes"},
        },
        {
            "id": "summary",
            "algorithm": "native:rasterlayerstatistics",
            "parameters": {"INPUT": {"step": "slope", "output": "OUTPUT"}, "BAND": {"value": 1}},
        },
    ]
    made = ok(
        create(
            registry,
            tmp_path / "slope.model3",
            name="Slope classes",
            inputs=[{"name": "dem", "type": "raster", "description": "Elevation (m)"}],
            steps=steps,
        )
    )
    names = {o["description"]: o["name"] for o in made["data"]["outputs"]}
    assert set(names) == {"Slope", "Slope classes"}

    hand_slope, hand_classes = tmp_path / "hand_slope.tif", tmp_path / "hand_classes.tif"
    s1 = run(registry, "native:slope", {"INPUT": dem, "Z_FACTOR": 1.0, "OUTPUT": str(hand_slope)})
    s2 = run(registry, "native:reclassifybytable", {
        "INPUT_RASTER": str(hand_slope), "RASTER_BAND": 1, "TABLE": table,
        "RANGE_BOUNDARIES": "min <= value < max", "DATA_TYPE": "Byte", "NO_DATA": 0,
        "OUTPUT": str(hand_classes),
    })  # fmt: skip
    s3 = run(registry, "native:rasterlayerstatistics", {"INPUT": str(hand_slope), "BAND": 1})
    by_hand = {o["name"]: o["value"] for o in s3["data"]["outputs"] if o["type"] == "outputNumber"}

    model_slope, model_classes = tmp_path / "model_slope.tif", tmp_path / "model_classes.tif"
    modelled = run(registry, made["data"]["run_with"], {
        "dem": dem, names["Slope"]: str(model_slope), names["Slope classes"]: str(model_classes),
    })  # fmt: skip
    outs = {o["name"]: o for o in modelled["data"]["outputs"]}

    def pixels(path: Path) -> Any:
        dataset = gdal.Open(str(path))  # kept alive while the band is read
        return dataset.GetRasterBand(1).ReadAsArray()

    assert np.array_equal(pixels(model_slope), pixels(hand_slope), equal_nan=True)
    assert np.array_equal(pixels(model_classes), pixels(hand_classes))
    assert set(np.unique(pixels(model_classes))) <= {0, 1, 2, 3}
    assert len(set(np.unique(pixels(model_classes))) - {0}) >= 2  # the DEM has several classes
    for mine, theirs in ((outs[names["Slope"]], s1), (outs[names["Slope classes"]], s2)):
        other = theirs["data"]["outputs"][0]
        assert mine["bands"] == other["bands"] and mine["bands"][0]["valid_pixels"] > 0
        assert (mine["width"], mine["height"], mine["pixel_size"]) == (80, 60, 30.0)
        assert mine["extent"] == other["extent"]
    summary = modelled["data"]["steps"]["summary"]
    for key in ("MIN", "MAX", "MEAN", "STD_DEV", "SUM"):
        assert summary[key] == by_hand[key], key
    assert 0 < summary["MEAN"] < 45  # degrees, on a metric DEM


def test_omitted_input_uses_the_models_default(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path
) -> None:
    """QGIS would silently use the buffer algorithm's own default (10), not the model's 250."""
    made = well_model(registry, tmp_path / "served.model3")
    given = run(registry, made["data"]["run_with"], {"wells": str(data["wells"]), "reach": 250})
    omitted = run(registry, made["data"]["run_with"], {"wells": str(data["wells"])})
    assert omitted["data"]["steps"]["stats"] == given["data"]["steps"]["stats"]
    assert omitted["data"]["outputs"][0]["extent"] == given["data"]["outputs"][0]["extent"]


# ---------------------------------------------------------------------- unit traps


def test_model_run_warns_about_degrees(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path
) -> None:
    geographic = str(data["wells_wgs84"])
    made = well_model(registry, tmp_path / "served.model3")
    result = run(registry, made["data"]["run_with"], {"wells": geographic, "reach": 250})
    warning = next(w for w in result["warnings"] if w["code"] == "distance_in_degrees")
    assert warning["severity"] == "critical" and "250 degrees" in warning["message"]

    # A distance fixed inside the model gets the same check, at create time and at run time.
    fixed_steps = [dict(WELL_STEPS[0]), *WELL_STEPS[1:]]
    fixed_steps[0] = {**fixed_steps[0], "parameters": {
        **WELL_STEPS[0]["parameters"], "DISTANCE": {"value": 2},
    }}  # fmt: skip
    fixed = ok(
        create(
            registry,
            tmp_path / "fixed.model3",
            name="Fixed reach",
            inputs=WELL_INPUTS[:1],
            steps=fixed_steps,
        )
    )
    assert "distance_units_unchecked" in codes(fixed)
    result = run(registry, fixed["data"]["run_with"], {"wells": geographic})
    warning = next(w for w in result["warnings"] if w["code"] == "distance_in_degrees")
    assert warning["severity"] == "critical" and warning["details"]["step"] == "buffer"
    metric = run(registry, fixed["data"]["run_with"], {"wells": str(data["wells"])})
    assert "distance_in_degrees" not in codes(metric)


def test_terrain_step_on_geographic_dem_warns(
    registry: Any, project: Any, data_dir: Path, tmp_path: Path
) -> None:
    made = ok(
        create(
            registry,
            tmp_path / "slope.model3",
            name="Slope",
            inputs=[{"name": "dem", "type": "raster"}],
            steps=[{
                "id": "slope", "algorithm": "native:slope",
                "parameters": {"INPUT": {"input": "dem"}}, "outputs": {"OUTPUT": "Slope"},
            }],
        )
    )  # fmt: skip
    result = run(
        registry, made["data"]["run_with"], {"dem": str(data_dir / "reflectance_wgs84.tif")}
    )
    warning = next(w for w in result["warnings"] if w["code"] == "terrain_on_geographic_dem")
    assert warning["severity"] == "critical"


# ---------------------------------------------------------------------- the file


def test_saved_model_loads_back_and_is_laid_out(
    registry: Any, qgis_app: Any, tmp_path: Path
) -> None:
    from qgis.core import QgsProcessingModelAlgorithm

    path = tmp_path / "served.model3"
    made = well_model(registry, path, group="Water", description="Area served by wells.")
    assert made["change"]["changes"] == [f"created {path}"]

    model = QgsProcessingModelAlgorithm()
    assert model.fromFile(str(path))
    assert (model.name(), model.group()) == ("Served area", "Water")
    assert model.canExecute()[0] and model.validate()[0]
    assert set(model.childAlgorithms()) == {"buffer", "dissolve", "area", "stats"}
    assert model.childAlgorithm("buffer").algorithmId() == "native:buffer"
    assert model.dependsOnChildAlgorithms("stats") == {"buffer", "dissolve", "area"}
    assert [p.name() for p in model.parameterDefinitions()][:2] == ["wells", "reach"]
    reach = model.parameterDefinition("reach")
    assert reach.type() == "distance" and reach.defaultValue() == 250
    assert reach.parentParameterName() == "wells"
    # Values are stored as processing.run passes them: the enum label became its index.
    cap = model.childAlgorithm("buffer").parameterSources()["END_CAP_STYLE"][0]
    assert cap.staticValue() == 0

    boxes = [c.position() for c in model.parameterComponents().values()]
    boxes += [c.position() for c in model.childAlgorithms().values()]
    boxes += [
        o.position() for c in model.childAlgorithms().values() for o in c.modelOutputs().values()
    ]
    assert len(boxes) == 7
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:  # a box is 200 x 30 around its position
            assert abs(a.x() - b.x()) >= 200 or abs(a.y() - b.y()) >= 30, (a, b)
    ys = {cid: c.position().y() for cid, c in model.childAlgorithms().items()}
    assert ys["buffer"] < ys["dissolve"] < ys["area"] < ys["stats"]  # the chain reads downwards
    assert all(c.position().y() < ys["buffer"] for c in model.parameterComponents().values())


def test_describe_round_trips_through_create(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path
) -> None:
    first = well_model(registry, tmp_path / "a.model3", group="Water", description="Served.")
    described = ok(registry.call("models.describe", {"model": str(tmp_path / "a.model3")}))["data"]
    assert described["inputs"] == [
        {"name": "wells", "type": "source", "description": "Wells", "geometry": "point"},
        {"name": "reach", "type": "distance", "default": 250, "parent": "wells", "minimum": 0.0},
    ]
    assert [s["id"] for s in described["steps"]] == ["buffer", "dissolve", "area", "stats"]
    buffer = described["steps"][0]["parameters"]
    assert buffer["INPUT"] == {"input": "wells"} and buffer["DISTANCE"] == {"input": "reach"}
    assert buffer["END_CAP_STYLE"] == {"value": "Round"}  # the label, not the stored index
    assert described["steps"][1]["parameters"]["INPUT"] == {"step": "buffer", "output": "OUTPUT"}
    assert described["steps"][2]["outputs"] == {"OUTPUT": "Served area"}
    assert described["valid"] and described["problems"] == []
    assert described["source"] == "file" and described["id"] is None
    assert described == first["data"]

    again = ok(
        create(
            registry,
            tmp_path / "b.model3",
            name=described["name"],
            group=described["group"],
            description=described["description"],
            inputs=described["inputs"],
            steps=described["steps"],
        )
    )["data"]
    for key in ("name", "group", "description", "inputs", "steps", "outputs", "valid"):
        assert again[key] == described[key], key
    wells = {"wells": str(data["wells"]), "reach": 180}
    one = run(registry, str(tmp_path / "a.model3"), wells, add_to_project=False)
    two = run(registry, str(tmp_path / "b.model3"), wells, add_to_project=False)
    assert one["data"]["steps"] == two["data"]["steps"]
    assert one["data"]["steps"]["stats"]["COUNT"] == 2


def test_expression_source_and_every_input_type(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path
) -> None:
    inputs = [
        {"name": "wells", "type": "vector"},
        {"name": "reach", "type": "number", "default": 100, "minimum": 1, "maximum": 1000},
        {"name": "count", "type": "number", "integer": True, "default": 8},
        {"name": "cap", "type": "enum", "options": ["Round", "Flat", "Square"], "default": "Flat"},
        {"name": "merge", "type": "boolean", "default": False},
        {"name": "by", "type": "field", "parent": "wells", "optional": True, "multiple": True},
        {"name": "target", "type": "crs", "default": "EPSG:32644"},
        {"name": "label", "type": "string", "default": "x"},
        {"name": "where", "type": "expression", "parent": "wells", "default": '"yield" > 5'},
        {"name": "window", "type": "extent", "optional": True},
        {"name": "others", "type": "multilayer", "optional": True},
        {"name": "dem", "type": "raster", "optional": True},
        {"name": "band", "type": "band", "parent": "dem", "optional": True},
        {"name": "any", "type": "layer", "optional": True},
        {"name": "notes", "type": "file", "optional": True},
        {"name": "spot", "type": "point", "optional": True},
    ]
    steps = [
        {
            "id": "keep",
            "algorithm": "native:extractbyexpression",
            "parameters": {"INPUT": {"input": "wells"}, "EXPRESSION": {"input": "where"}},
        },
        {
            "id": "project",
            "algorithm": "native:reprojectlayer",
            "parameters": {
                "INPUT": {"step": "keep", "output": "OUTPUT"},
                "TARGET_CRS": {"input": "target"},
            },
        },
        {
            "id": "buffer",
            "algorithm": "native:buffer",
            "parameters": {
                "INPUT": {"step": "project", "output": "OUTPUT"},
                "DISTANCE": {"expression": "@reach * 2"},
                "SEGMENTS": {"input": "count"},
                "END_CAP_STYLE": {"input": "cap"},
                "DISSOLVE": {"input": "merge"},
            },
            "outputs": {"OUTPUT": "Zones"},
            "depends_on": ["keep"],
        },
    ]
    made = ok(create(registry, tmp_path / "all.model3", name="All inputs", inputs=inputs,
                     steps=steps))  # fmt: skip
    info = made["data"]
    assert info["valid"], info["problems"]
    assert [i["type"] for i in info["inputs"]] == [i["type"] for i in inputs]
    by_name = {i["name"]: i for i in info["inputs"]}
    assert by_name["cap"]["default"] == "Flat" and by_name["cap"]["options"][2] == "Square"
    assert by_name["count"]["integer"] is True and by_name["reach"]["maximum"] == 1000
    assert by_name["by"] == {
        "name": "by", "type": "field", "optional": True, "parent": "wells", "multiple": True,
    }  # fmt: skip
    assert info["steps"][2]["parameters"]["DISTANCE"] == {"expression": "@reach * 2"}
    assert info["steps"][2]["depends_on"] == ["keep"]
    assert "distance_units_unchecked" not in codes(made)

    result = run(registry, info["run_with"], {"wells": str(data["wells_wgs84"]), "reach": 150})
    zones = result["data"]["outputs"][0]
    assert zones["crs"]["authid"] == "EPSG:32644" and zones["feature_count"] == 9  # yield > 5
    layer = project.mapLayer(zones["layer_id"])
    # Flat caps on points give empty buffers in QGIS; with the default "Flat" nothing remains.
    areas = [f.geometry().area() for f in layer.getFeatures()]
    rounded = run(registry, info["run_with"], {
        "wells": str(data["wells_wgs84"]), "reach": 150, "cap": "Round", "count": 90,
    })  # fmt: skip
    layer = project.mapLayer(rounded["data"]["outputs"][0]["layer_id"])
    round_areas = [f.geometry().area() for f in layer.getFeatures()]
    assert len(round_areas) == 9
    for area in round_areas:  # the expression doubled the reach: radius 300 m
        assert area == pytest.approx(math.pi * 300**2, rel=1e-3)
    assert areas != round_areas


# ---------------------------------------------------------------------- validation


def test_every_problem_of_a_spec_is_reported_and_nothing_is_written(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    path = tmp_path / "bad.model3"
    steps = [
        {"id": "typo", "algorithm": "native:bufer", "parameters": {}},
        {
            "id": "dissolve",
            "algorithm": "native:dissolve",
            "parameters": {"INPUT": {"step": "nowhere", "output": "OUTPUT"}, "NOPE": {"value": 1}},
            "outputs": {"OUT": "x"},
        },
        {
            "id": "a",
            "algorithm": "native:buffer",
            "parameters": {
                "INPUT": {"step": "b", "output": "OUTPUT"},
                "DISTANCE": {"input": "dem"},
                "END_CAP_STYLE": {"value": "Rund"},
                "SEGMENTS": {"value": "many"},
                "JOIN_STYLE": {"input": "missing"},
            },
        },
        {
            "id": "b",
            "algorithm": "native:buffer",
            "parameters": {
                "INPUT": {"step": "b", "output": "OUTPUT"},
                "OUTPUT": {"value": "/tmp/x.gpkg"},
                "DISSOLVE": {"value": True, "input": "dem"},
            },
        },
        {
            "id": "c",
            "algorithm": "native:slope",
            "parameters": {
                "INPUT": {"step": "ok", "output": "OUTPUT"},
                "Z_FACTOR": {"expression": "1 +"},
            },
            "depends_on": ["zz"],
        },
        {
            "id": "ok",
            "algorithm": "native:buffer",
            "parameters": {"INPUT": {"input": "pts"}, "DISTANCE": {"step": "ok2", "output": "X"}},
            "outputs": {"OUTPUT": "Same"},
        },
        {
            "id": "ok2",
            "algorithm": "native:centroids",
            "parameters": {"INPUT": {"input": "pts"}},
            "outputs": {"OUTPUT": "Same"},
        },
        {"id": "ok2", "algorithm": "native:centroids"},
        {"id": "not valid", "algorithm": "native:centroids"},
        {"id": "bare", "algorithm": "native:centroids"},
    ]
    inputs = [
        {"name": "dem", "type": "raster"},
        {"name": "pts", "type": "source"},
        {"name": "pts", "type": "source"},
        {"name": "9lives", "type": "number"},
        {"name": "odd", "type": "tin"},
        {"name": "fld", "type": "field"},
        {"name": "dist", "type": "distance", "parent": "nope"},
        {"name": "pick", "type": "enum", "options": ["a", "b"], "default": "c"},
    ]
    error = err(create(registry, path, name="Bad", inputs=inputs, steps=steps), "invalid_arguments")
    problems = error["details"]["problems"]
    text = "\n".join(problems)
    for expected in (
        "step typo: No Processing algorithm with id 'native:bufer'. Did you mean native:buffer",
        "step dissolve: INPUT: no step 'nowhere'",
        "step dissolve: native:dissolve has no parameter 'NOPE'",
        "step dissolve: outputs names 'OUT', which is not an output destination",
        "step a: INPUT: uses step 'b', which comes later",
        "step a: DISTANCE: input 'dem' is a raster, but this parameter takes a distance",
        "step a: END_CAP_STYLE: ",
        "Did you mean 'Round'?",
        "step a: SEGMENTS: ",
        "step a: JOIN_STYLE: the model has no input 'missing'",
        "step b: INPUT: the step uses its own output",
        "step b: OUTPUT is an output destination",
        "step b: DISSOLVE: a source is an object with exactly one of",
        "step bare: required parameter INPUT (source) of native:centroids has no source",
        "step c: INPUT: uses step 'ok', which comes later",
        "step c: Z_FACTOR: the expression does not parse",
        "step c: depends_on names 'zz'",
        "step ok: DISTANCE: uses step 'ok2', which comes later",
        "step ok2: the result name 'Same' is already used by step ok",
        "step ok2: the id is used twice",
        "step 'not valid': ids use letters",
        "input pts: the name is used twice",
        "input '9lives': names use letters",
        "input odd: type 'tin' is not supported",
        "input fld: a field input needs parent",
        "input dist: parent 'nope' is not a layer input",
        "input pick: default 'c' is not one of its options",
    ):
        assert expected in text, expected
    assert error["message"].startswith(f"The model spec has {len(problems)} problem(s)")
    assert not path.exists() and list(tmp_path.iterdir()) == []


def test_wrong_output_type_and_missing_output_are_refused(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    steps = [
        {"id": "slope", "algorithm": "native:slope", "parameters": {"INPUT": {"input": "dem"}}},
        {
            "id": "buffer",
            "algorithm": "native:buffer",
            "parameters": {
                "INPUT": {"step": "slope", "output": "OUTPUT"},
                "DISTANCE": {"step": "slope", "output": "RESULT"},
            },
        },
    ]
    error = err(
        create(
            registry,
            tmp_path / "m.model3",
            name="Bad",
            inputs=[{"name": "dem", "type": "raster"}],
            steps=steps,
        ),
        "invalid_arguments",
    )
    text = "\n".join(error["details"]["problems"])
    assert (
        "output 'OUTPUT' of step 'slope' is a outputRaster, but this parameter takes a source"
        in text
    )
    assert "step 'slope' (native:slope) has no output 'RESULT'; it has OUTPUT" in text
    empty = err(create(registry, tmp_path / "m.model3", name="Bad", steps=[]), "invalid_arguments")
    assert "steps is empty" in empty["details"]["problems"][0]


def test_fixed_layers_are_stored_as_sources_never_memory(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path
) -> None:
    ok(registry.call("layers.add", {"source": str(data["wells"]), "name": "wells"}))
    ok(registry.call("layers.create", {"name": "scratch", "geometry": "point"}))

    def spec(layer: str) -> dict[str, Any]:
        return {
            "name": "Fixed",
            "steps": [{
                "id": "buffer", "algorithm": "native:buffer",
                "parameters": {"INPUT": {"value": layer}, "DISTANCE": {"value": 10}},
                "outputs": {"OUTPUT": "Zones"},
            }],
        }  # fmt: skip

    memory = err(create(registry, tmp_path / "m.model3", **spec("scratch")), "invalid_arguments")
    assert "is a memory layer" in memory["details"]["problems"][0]
    missing = err(create(registry, tmp_path / "m.model3", **spec("nothing")), "invalid_arguments")
    assert "no layer named 'nothing'" in missing["details"]["problems"][0]

    made = ok(create(registry, tmp_path / "m.model3", **spec("wells")))
    assert {"fixed_layer_source", "distance_units_unchecked"} <= codes(made)
    stored = made["data"]["steps"][0]["parameters"]["INPUT"]["value"]
    assert Path(stored.split("|")[0]) == data["wells"]  # QGIS writes C:/... on Windows
    project.clear()  # the model does not need the project it was made in
    result = run(registry, made["data"]["run_with"], {})
    assert result["data"]["outputs"][0]["feature_count"] == 12


def test_model_without_results_warns(registry: Any, project: Any, tmp_path: Path) -> None:
    made = ok(
        create(
            registry,
            tmp_path / "m.model3",
            name="Count",
            inputs=[{"name": "layer", "type": "source"}],
            steps=[{
                "id": "stats", "algorithm": "qgis:basicstatisticsforfields",
                "parameters": {"INPUT_LAYER": {"input": "layer"}, "FIELD_NAME": {"value": "yield"}},
            }],
        )
    )  # fmt: skip
    assert codes(made) == {"no_model_outputs"} and made["data"]["outputs"] == []


# ---------------------------------------------------------------------- files and the toolbox


def test_paths_are_checked_before_writing(registry: Any, project: Any, tmp_path: Path) -> None:
    path = tmp_path / "served.model3"
    spec = {"name": "Served area", "inputs": WELL_INPUTS, "steps": WELL_STEPS}
    err(create(registry, tmp_path / "served.json", **spec), "invalid_arguments")
    err(registry.call("models.create", {"path": "served.model3", **spec}), "invalid_arguments")
    err(create(registry, tmp_path / "nope" / "served.model3", **spec), "not_found")
    ok(create(registry, path, **spec))
    before = path.read_bytes()
    err(create(registry, path, **{**spec, "name": "Other"}), "already_exists")
    assert path.read_bytes() == before
    replaced = ok(create(registry, path, overwrite=True, **{**spec, "name": "Other"}))
    assert replaced["data"]["name"] == "Other" and path.read_bytes() != before


def test_write_policy_applies(
    registry: Any, project: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses

    from mcp_for_qgis_host import policy

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    home = Path.home() / "mcp-for-qgis-test-never-written.model3"
    rules = dataclasses.replace(policy.current(), write_roots=(str(allowed),))
    monkeypatch.setattr(policy, "current", lambda: rules)
    spec = {"name": "Served area", "inputs": WELL_INPUTS, "steps": WELL_STEPS}
    err(create(registry, home, **spec), "path_not_allowed")
    assert not home.exists()
    ok(create(registry, allowed / "served.model3", **spec))


def test_register_puts_the_model_in_the_toolbox(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path, models_dir: Path
) -> None:
    assert ok(registry.call("models.list", {}))["data"] == []
    path = tmp_path / "served.model3"
    made = well_model(registry, path, register=True, group="Water")
    info = made["data"]
    assert info["id"] == "model:Served area" and info["source"] == "profile"
    registered = Path(info["path"])
    assert registered.parent == models_dir and registered.name == "Served_area.model3"
    assert path.is_file() and registered.is_file() and info["run_with"] == str(registered)
    assert "model_registered" in codes(made)
    # Only the caller's file and the (temporary) models folder were written.
    assert sorted(made["change"]["changes"]) == sorted([f"created {path}", f"created {registered}"])

    listed = ok(registry.call("models.list", {}))["data"]
    assert [m["id"] for m in listed] == ["model:Served area"]
    assert (
        listed[0]["group"] == "Water" and listed[0]["valid"] and listed[0]["path"] == info["path"]
    )
    assert listed[0]["inputs"] == [
        {"name": "wells", "type": "source", "optional": False},
        {"name": "reach", "type": "distance", "optional": False},
    ]
    assert listed[0]["outputs"] == [{"name": info["outputs"][0]["name"], "type": "outputVector"}]
    by_name = ok(registry.call("models.describe", {"model": "Served area"}))["data"]
    assert by_name["id"] == "model:Served area" and by_name["steps"] == info["steps"]

    described = ok(registry.call("processing.describe", {"algorithm": "model:Served area"}))["data"]
    assert described["id"] == "model:Served area" and described["provider"] == "model"
    assert [p["name"] for p in described["parameters"]][:2] == ["wells", "reach"]
    result = run(registry, "model:Served area", {"wells": str(data["wells"])})
    assert result["data"]["algorithm"] == "model:Served area"
    assert result["data"]["steps"]["stats"]["COUNT"] == 2

    # The same name again: refused unless overwrite, and the registered file is untouched.
    before = registered.read_bytes()
    err(create(registry, tmp_path / "again.model3", name="Served area", inputs=WELL_INPUTS,
               steps=WELL_STEPS, register=True), "already_exists")  # fmt: skip
    assert registered.read_bytes() == before and not (tmp_path / "again.model3").exists()


def test_a_changed_model_file_is_never_run_from_a_stale_copy(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path, models_dir: Path
) -> None:
    """The registry keeps the model it loaded; the file may have changed since."""
    wells = {"wells": str(data["wells"])}
    well_model(registry, tmp_path / "v1.model3", register=True)
    first = run(registry, "model:Served area", wells)
    wider = [{**WELL_INPUTS[1], "default": 400}]
    well_model(registry, tmp_path / "v2.model3", inputs=[WELL_INPUTS[0], *wider])
    # Replace the registered file behind QGIS's back, as QGIS Desktop or a worker would see it.
    (models_dir / "Served_area.model3").write_bytes((tmp_path / "v2.model3").read_bytes())
    second = run(registry, "model:Served area", wells)
    a, b = first["data"]["steps"]["stats"]["SUM"], second["data"]["steps"]["stats"]["SUM"]
    assert b > 1.5 * a
    plan = ok(
        registry.call("processing.plan", {"algorithm": "model:Served area", "parameters": wells})
    )["data"]
    # A background worker gets the file itself and every declared default.
    assert plan["algorithm"] == str(models_dir / "Served_area.model3") and plan["portable"]
    assert plan["parameters"]["reach"] == 400


def test_model_dropped_into_the_folder_is_found(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path, models_dir: Path
) -> None:
    well_model(registry, tmp_path / "served.model3")
    (models_dir / "dropped.model3").write_bytes((tmp_path / "served.model3").read_bytes())
    result = run(registry, "model:Served area", {"wells": str(data["wells"])})
    assert result["data"]["outputs"][0]["feature_count"] == 2


def test_project_models_are_listed_and_run_in_the_foreground(
    registry: Any, project: Any, data: dict[str, Path], tmp_path: Path, models_dir: Path
) -> None:
    from qgis.core import QgsApplication

    from mcp_for_qgis_host.models import load_model_file

    well_model(registry, tmp_path / "served.model3")
    provider = QgsApplication.processingRegistry().providerById("project")
    # The Python provider of QGIS 3 calls it add_model; the C++ one of 4.4+ addModel.
    add = getattr(provider, "addModel", None) or provider.add_model
    add(load_model_file(str(tmp_path / "served.model3")))
    try:
        listed = ok(registry.call("models.list", {}))["data"]
        assert [(m["id"], m["source"], m["path"]) for m in listed] == [
            ("project:Served area", "project", None)
        ]
        info = ok(registry.call("models.describe", {"model": "project:Served area"}))["data"]
        assert info["run_with"] == "project:Served area" and len(info["steps"]) == 4
        wells = {"wells": str(data["wells"])}
        plan = ok(
            registry.call(
                "processing.plan", {"algorithm": "project:Served area", "parameters": wells}
            )
        )["data"]
        assert plan["portable"] is False and "stored in the project" in plan["reason"]
        result = run(registry, "project:Served area", wells)
        assert result["data"]["steps"]["stats"]["COUNT"] == 2
    finally:
        provider.clear()


def test_missing_and_broken_models(registry: Any, project: Any, tmp_path: Path) -> None:
    error = err(registry.call("models.describe", {"model": "model:nope"}), "not_found")
    assert "models.list" in error["hint"]
    err(registry.call("models.describe", {"model": str(tmp_path / "no.model3")}), "not_found")
    broken = tmp_path / "broken.model3"
    broken.write_text("<not a model>")
    err(registry.call("models.describe", {"model": str(broken)}), "invalid_model")
    err(registry.call("processing.run", {"algorithm": str(broken), "parameters": {}}),
        "invalid_model")  # fmt: skip
    err(registry.call("processing.run", {"algorithm": "model:nope", "parameters": {}}), "not_found")


def test_describe_reports_why_a_model_cannot_run(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    """A model made elsewhere whose algorithm is not installed here."""
    path = tmp_path / "served.model3"
    well_model(registry, path)
    path.write_text(path.read_text().replace("native:dissolve", "nowhere:dissolve"))
    result = ok(registry.call("models.describe", {"model": str(path)}))
    assert result["data"]["valid"] is False
    assert any("nowhere:dissolve" in p for p in result["data"]["problems"])
    assert [w["severity"] for w in result["warnings"] if w["code"] == "model_invalid"] == [
        "critical"
    ]
    assert [s["algorithm"] for s in result["data"]["steps"]][1] == "nowhere:dissolve"
