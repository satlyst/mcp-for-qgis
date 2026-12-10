# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
from __future__ import annotations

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


def severities(result: dict[str, Any]) -> dict[str, str]:
    return {w["code"]: w["severity"] for w in result["warnings"]}


@pytest.fixture(scope="module")
def terrain(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """An inclined plane (rising 10 m per 30 m pixel: slope ~18.4 deg) in UTM and in WGS84."""
    from osgeo import gdal, osr

    root = tmp_path_factory.mktemp("terrain")
    out = {}
    for key, epsg, origin, px in (
        ("utm", 32644, (500000.0, 3400000.0), 30.0),
        ("wgs84", 4326, (78.0, 30.5), 0.0003),
    ):
        path = root / f"plane_{key}.tif"
        ds = gdal.GetDriverByName("GTiff").Create(str(path), 20, 20, 1, gdal.GDT_Float32)
        ds.SetGeoTransform([origin[0], px, 0, origin[1], 0, -px])
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        ds.SetProjection(srs.ExportToWkt())
        band = ds.GetRasterBand(1)
        band.SetNoDataValue(-9999)
        band.WriteArray(__import__("numpy").fromfunction(lambda r, c: 1000 + 10 * c, (20, 20)))
        ds.FlushCache()
        ds = None
        out[key] = path
    return out


def test_toolset_registered(registry: Any) -> None:
    names = {s.qualified_name for s in registry.specs()}
    assert {"processing.search", "processing.describe", "processing.run"} <= names
    run = next(s for s in registry.specs() if s.qualified_name == "processing.run")
    assert "ctx" not in run.input_schema["properties"]


def test_search_finds_buffer_first(registry: Any) -> None:
    hits = ok(registry.call("processing.search", {"query": "buffer"}))["data"]
    assert hits[0]["id"] == "native:buffer"
    gdal_only = ok(registry.call("processing.search", {"query": "slope", "provider": "gdal"}))
    assert {h["provider"] for h in gdal_only["data"]} == {"gdal"}
    none = ok(registry.call("processing.search", {"query": "zzqqxx nothing"}))["data"]
    assert none == []


def test_describe_lists_enum_options_and_units(registry: Any) -> None:
    data = ok(registry.call("processing.describe", {"algorithm": "native:buffer", "schema": True}))[
        "data"
    ]
    params = {p["name"]: p for p in data["parameters"]}
    assert [o["value"] for o in params["END_CAP_STYLE"]["options"]] == ["Round", "Flat", "Square"]
    assert params["END_CAP_STYLE"]["default"] == "Round"
    assert params["DISTANCE"]["parent"] == "INPUT"
    assert "INPUT" in params["DISTANCE"]["units"]
    assert params["OUTPUT"]["is_output"] is True
    schema = data["input_schema"]
    assert schema["required"] == ["INPUT"]
    assert schema["additionalProperties"] is False


def test_describe_unknown_and_ambiguous(registry: Any) -> None:
    error = err(registry.call("processing.describe", {"algorithm": "native:bufer"}), "not_found")
    assert "native:buffer" in error["details"]["close"]
    error = err(registry.call("processing.describe", {"algorithm": "slope"}), "ambiguous_algorithm")
    assert {"native:slope", "gdal:slope"} <= set(error["details"]["candidates"])
    ok(registry.call("processing.describe", {"algorithm": "buffer"}))  # unique bare name


def test_run_buffer_by_layer_name_with_enum_label(
    registry: Any, project: Any, data_dir: Path
) -> None:
    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson")}))
    res = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "native:buffer",
                "parameters": {"INPUT": "points", "DISTANCE": 0.001, "END_CAP_STYLE": "Flat"},
                "output_names": {"OUTPUT": "buffers"},
            },
        )
    )
    out = res["data"]["outputs"][0]
    assert out["feature_count"] == 3
    assert out["geometry_type"].startswith("Polygon") or "Polygon" in out["geometry_type"]
    assert out["layer_name"] == "buffers"
    assert project.mapLayer(out["layer_id"]) is not None
    # 0.001 degrees: a warning, not critical
    assert severities(res)["distance_in_degrees"] == "warning"


def test_distance_in_degrees_is_critical(registry: Any, project: Any, data_dir: Path) -> None:
    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson")}))
    res = ok(
        registry.call(
            "processing.run",
            {"algorithm": "native:buffer", "parameters": {"INPUT": "points", "DISTANCE": 100}},
        )
    )
    assert severities(res)["distance_in_degrees"] == "critical"


def test_invalid_parameters_fail_before_running(
    registry: Any, project: Any, data_dir: Path
) -> None:
    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson")}))
    before = len(project.mapLayers())
    error = err(
        registry.call(
            "processing.run",
            {"algorithm": "native:buffer", "parameters": {"INPUT": "points", "DISTANSE": 5}},
        ),
        "invalid_arguments",
    )
    assert any("DISTANCE" in p for p in error["details"]["problems"])
    error = err(
        registry.call(
            "processing.run",
            {"algorithm": "native:buffer", "parameters": {"INPUT": "points", "END_CAP_STYLE": 7}},
        ),
        "invalid_arguments",
    )
    error = err(
        registry.call(
            "processing.run",
            {"algorithm": "native:buffer", "parameters": {"INPUT": "pionts"}},
        ),
        "not_found",
    )
    assert "points" in error["hint"]
    error = err(
        registry.call(
            "processing.run",
            {
                "algorithm": "native:extractbyattribute",
                "parameters": {"INPUT": "points", "FIELD": "nmae", "VALUE": "p1"},
            },
        ),
        "invalid_arguments",
    )
    assert "name" in error["hint"]
    assert len(project.mapLayers()) == before


def test_output_paths_are_protected(
    registry: Any, project: Any, data_dir: Path, tmp_path: Path
) -> None:
    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson")}))
    target = tmp_path / "buf.gpkg"
    args = {
        "algorithm": "native:buffer",
        "parameters": {"INPUT": "points", "DISTANCE": 0.001, "OUTPUT": str(target)},
    }
    first = ok(registry.call("processing.run", args))
    assert target.exists()
    assert first["data"]["outputs"][0]["layer_name"] == "buf"
    err(registry.call("processing.run", args), "already_exists")
    # the file is now open as a project layer, so even overwrite=true is refused
    err(registry.call("processing.run", {**args, "overwrite": True}), "output_in_use")
    missing = {**args, "parameters": {**args["parameters"], "OUTPUT": "/no/such/dir/x.gpkg"}}
    err(registry.call("processing.run", missing), "not_found")


def test_slope_on_metric_dem_is_clean(
    registry: Any, project: Any, terrain: dict[str, Path]
) -> None:
    res = ok(
        registry.call(
            "processing.run",
            {"algorithm": "native:slope", "parameters": {"INPUT": str(terrain["utm"])}},
        )
    )
    band = res["data"]["outputs"][0]["bands"][0]
    assert band["max"] == pytest.approx(18.43, abs=0.1)
    assert band["valid_pixels"] > 0
    assert not {"terrain_on_geographic_dem", "implausible_values", "slope_near_vertical"} & codes(
        res
    )


def test_slope_on_geographic_dem_is_flagged(
    registry: Any, project: Any, terrain: dict[str, Path]
) -> None:
    ok(registry.call("layers.add", {"source": str(terrain["wgs84"]), "name": "dem_deg"}))
    res = ok(
        registry.call(
            "processing.run", {"algorithm": "native:slope", "parameters": {"INPUT": "dem_deg"}}
        )
    )
    sev = severities(res)
    assert sev["terrain_on_geographic_dem"] == "critical"
    assert sev["slope_near_vertical"] == "critical"  # post-condition caught it too


def test_numeric_outputs_are_returned(
    registry: Any, project: Any, terrain: dict[str, Path]
) -> None:
    res = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "native:rasterlayerstatistics",
                "parameters": {"INPUT": str(terrain["utm"]), "BAND": 1},
            },
        )
    )
    values = {o["name"]: o["value"] for o in res["data"]["outputs"]}
    assert values["MIN"] == pytest.approx(1000)
    assert values["MAX"] == pytest.approx(1190)


def test_every_algorithm_has_a_consistent_schema(registry: Any) -> None:
    """Contract: all installed algorithms describe cleanly and their defaults pass their schema."""
    from orogen_protocol.validation import validate
    from orogen_qgis.processing_params import algorithm_schema
    from orogen_qgis.runtime import ensure_processing

    algorithms = ensure_processing().algorithms()
    assert len(algorithms) > 300
    problems: list[str] = []
    untyped: set[str] = set()
    for alg in algorithms:
        try:
            infos, schema = algorithm_schema(alg)
        except Exception as exc:
            problems.append(f"{alg.id()}: {exc!r}")
            continue
        for info in infos:
            prop = schema["properties"][info.name]
            if "type" not in prop and "anyOf" not in prop:
                untyped.add(info.type)
            if "default" in prop:
                bad = validate(prop["default"], prop)
                if bad:
                    problems.append(f"{alg.id()}.{info.name}: default {bad}")
    assert not problems, "\n".join(problems[:30])
    # Rare QGIS-specific types are accepted as any JSON value; keep that list short and known.
    assert untyped <= {
        "meshdatasettime", "meshdatasetgroups", "vectortilewriterlayers", "idw_interpolation_data",
        "aggregates", "alignrasterlayers", "dxflayers", "tininputlayers", "execute_sql",
        "raster_calc_expression", "relief_colors", "fields_mapping",
        "tileextentmaxzoomlist", "heatmappixelsize",  # QGIS 4
    }, untyped  # fmt: skip


def test_enum_values_index_or_static_label(registry: Any) -> None:
    """Ordinary enums get the index; static-string enums (dxf ENCODING) get the label."""
    from orogen_qgis.processing_params import describe_parameter
    from orogen_qgis.runtime import ensure_processing
    from orogen_qgis.toolsets.processing import _enum_value

    reg = ensure_processing()
    cap = reg.algorithmById("native:buffer").parameterDefinition("END_CAP_STYLE")
    assert _enum_value(cap, describe_parameter(cap), "Square") == 2
    assert _enum_value(cap, describe_parameter(cap), 1) == 1
    enc = reg.algorithmById("native:dxfexport").parameterDefinition("ENCODING")
    info = describe_parameter(enc)
    assert info.default == "ISO-8859-1"
    assert _enum_value(enc, info, "ISO-8859-2") == "ISO-8859-2"
    assert _enum_value(enc, info, 0) == "ISO-8859-1"


def test_run_refuses_when_no_output_requested(
    registry: Any, project: Any, terrain: dict[str, Path]
) -> None:
    """GRASS tools often have only optional outputs; running with none is a silent no-op."""
    args = {"algorithm": "grass:r.slope.aspect", "parameters": {"elevation": str(terrain["utm"])}}
    error = err(registry.call("processing.run", args), "invalid_arguments")
    assert "slope" in error["details"]["outputs"]
    args["parameters"]["slope"] = "TEMPORARY_OUTPUT"
    res = ok(registry.call("processing.run", args))
    slope = next(o for o in res["data"]["outputs"] if o["name"] == "slope")
    assert slope["bands"][0]["max"] == pytest.approx(18.43, abs=0.1)


def test_exact_name_ranks_first(registry: Any) -> None:
    """Real-data test: "slope" ranked "DTM filter (slope-based)" above Slope."""
    for query, expected in (("slope", "native:slope"), ("buffer", "native:buffer"),
                            ("hillshade", "native:hillshade")):  # fmt: skip
        hits = registry.call("processing.search", {"query": query, "limit": 3})["data"]
        assert hits[0]["id"] == expected, (query, [h["id"] for h in hits])


def test_unambiguous_enum_prefix_is_accepted(registry: Any, project: Any, data_dir: Path) -> None:
    """Real-data test 03: "Bilinear" was refused although only one option starts with it."""
    base = {"INPUT": str(data_dir / "dem_utm.tif"), "TARGET_CRS": "EPSG:4326"}
    planned = registry.call(
        "processing.plan",
        {"algorithm": "gdal:warpreproject", "parameters": {**base, "RESAMPLING": "bilinear"}},
    )
    assert planned["is_error"] is False, planned
    assert planned["data"]["parameters"]["RESAMPLING"] == 1
    assert "enum_matched" in codes(planned)
    vague = registry.call(
        "processing.plan",
        {"algorithm": "gdal:warpreproject", "parameters": {**base, "RESAMPLING": "Cubic"}},
    )
    assert vague["error"]["code"] == "invalid_arguments"  # two options start with "Cubic"


def test_plan_writes_memory_outputs_to_files(
    registry: Any, project: Any, data_dir: Path, tmp_path: Path
) -> None:
    """Real desktop run: a ``memory:`` output was lost in the background worker."""
    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson")}))
    planned = ok(registry.call("processing.plan", {
        "algorithm": "native:buffer", "output_dir": str(tmp_path / "job"),
        "parameters": {"INPUT": "points", "DISTANCE": 10, "OUTPUT": "memory:buffered zone"},
    }))  # fmt: skip
    out = planned["data"]["outputs"][0]
    assert out["layer_name"] == "buffered zone"
    assert Path(out["final"]) == tmp_path / "job" / "buffered_zone.gpkg"
    assert out["staged"].endswith("buffered_zone.gpkg") and out["temporary"] is True
    assert "memory_output_as_file" in codes(planned)
    direct = ok(registry.call("processing.plan", {
        "algorithm": "native:buffer",
        "parameters": {"INPUT": "points", "DISTANCE": 10, "OUTPUT": "memory:x"},
    }))  # fmt: skip
    assert direct["data"]["parameters"]["OUTPUT"] == "memory:x"  # no job folder: unchanged
