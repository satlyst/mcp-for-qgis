# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The ``db`` toolset on real databases: GeoPackage, SpatiaLite and PostGIS.

PostGIS tests need ``OROGEN_TEST_PG``: a libpq connection string for a role that may create
databases (CI runs a ``postgis/postgis`` service container). Each test session creates and
drops its own database. Results and the cases behind them:
``docs/research/database-validation.md``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis


def ok(result: dict[str, Any]) -> Any:
    assert result["is_error"] is False, result
    return result["data"]


def err(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is True, result
    return result["error"]


def codes(result: dict[str, Any]) -> dict[str, str]:
    return {w["code"]: w["severity"] for w in result["warnings"]}


def memory_layer(project: Any, name: str = "basins", crs: str = "EPSG:32644") -> Any:
    """Polygons with awkward field names; feature 3 is a self-intersecting bow-tie."""
    from qgis.core import QgsFeature, QgsGeometry, QgsVectorLayer

    layer = QgsVectorLayer(
        f"Polygon?crs={crs}&field=Name:string(20)&field=Area_KM2:double&field=gauge id:integer",
        name,
        "memory",
    )
    feats = []
    for i in range(6):
        f = QgsFeature(layer.fields())
        f.setAttributes([f"b{i}", float(i), i])
        size = (i + 1) * 1000
        wkt = f"POLYGON((0 0,{size} 0,{size} 1000,0 1000,0 0))"
        if i == 3:
            wkt = "POLYGON((0 0,1000 1000,1000 0,0 1000,0 0))"
        f.setGeometry(QgsGeometry.fromWkt(wkt))
        feats.append(f)
    layer.dataProvider().addFeatures(feats)
    project.addMapLayer(layer)
    return layer


# ----------------------------------------------------------------------------------------
# SQL text, redaction, EWKB
# ----------------------------------------------------------------------------------------


def test_split_respects_quotes_comments_and_dollar_bodies() -> None:
    from orogen_qgis.sqltext import SqlLexError, split_statements

    sql = (
        "select ';' as a; -- c;\n/* x; /* nested; */ */ select $$a;b$$, $1, E'it\\'s;'; ;\n"
        "create function f() returns int as $body$ select 1; $body$ language sql"
    )
    parts = split_statements(sql, "postgres")
    assert len(parts) == 3
    assert parts[2].startswith("create function") and parts[2].endswith("language sql")
    assert split_statements("select [a;b] from [t;1]", "mssql") == ["select [a;b] from [t;1]"]
    with pytest.raises(SqlLexError):
        split_statements("select 'unterminated", "postgres")


@pytest.mark.parametrize(
    ("sql", "reads", "loss"),
    [
        ("select * from t where name = 'into delete'", True, None),
        ("select 1 into t2", False, None),
        ("with x as (delete from a returning *) select * from x", False, "DELETE"),
        ("with x as (delete from a where b returning *) select * from x", False, None),
        ("explain analyze delete from a", False, "DELETE"),
        ("explain select 1", True, None),
        ("pragma journal_mode=wal", False, None),
        ("delete from a", False, "DELETE"),
        ("delete from a where id in (select id from b)", False, None),
        ("update a set x = 1", False, "UPDATE"),
        ("drop table if exists a cascade", False, "DROP TABLE"),
        ("drop index i", False, None),
        ("truncate a", False, "TRUNCATE"),
        ("alter table a drop column b", False, "DROP"),
        ("alter table a alter c drop not null", False, None),
    ],
)
def test_classify(sql: str, reads: bool, loss: str | None) -> None:
    from orogen_qgis.sqltext import classify

    st = classify(sql, "postgres")
    assert st.reads_only is reads
    if loss is None:
        assert st.data_loss is None
    else:
        assert st.data_loss is not None and loss in st.data_loss


def test_classify_tables_units_and_transactions() -> None:
    from orogen_qgis.sqltext import classify, with_returning

    st = classify('select st_area(b.geom) from public.pts p join "Hydro".basin b on true')
    assert st.tables == [("public", "pts"), ("Hydro", "basin")]
    assert st.metric_functions == ["st_area"] and not st.geodetic
    assert classify("select st_area(geom::geography) from t").geodetic
    tr = classify(
        "select st_area(st_transform(geom, 4326)), st_length(st_transform(g, 32644)) from t"
    )
    assert not tr.geodetic and tr.transform_targets == [4326, 32644]
    assert classify("select length(name) from t").metric_functions == []
    assert classify("vacuum analyze t", "postgres").non_transactional
    assert classify("create index concurrently i on t(g)", "postgres").non_transactional
    assert classify("COMMIT").transaction_control
    upd = classify("update t set a = 1 where b = 2")
    assert upd.dml and with_returning(upd).endswith("RETURNING 1")
    assert with_returning(classify("delete from t where a returning id")) == (
        "delete from t where a returning id"
    )


def test_redact_quoted_secrets_but_not_key_columns() -> None:
    from orogen_qgis.describe import redact

    uri = "dbname='x' host=h user='u' password='s3cr et' key='gid' sslmode=require"
    assert redact(uri) == "dbname='x' host=h user='u' password=REDACTED key='gid' sslmode=require"
    assert redact("password='a\\'b c' port=5") == "password=REDACTED port=5"
    assert redact("https://h/x?key=abc&y=1") == "https://h/x?key=REDACTED&y=1"
    assert redact("authcfg=ab12cd3 dbname=x") == "authcfg=ab12cd3 dbname=x"


def test_decode_postgis_ewkb() -> None:
    from orogen_qgis.db import decode_ewkb

    geom, srid = decode_ewkb(bytes.fromhex("0101000020E6100000713D0AD7A38053400000000000003E40"))
    assert srid == 4326 and geom.ExportToIsoWkt().startswith("POINT (78.01 30")
    geom, srid = decode_ewkb(
        bytes.fromhex("01010000a0e6100000000000000000f03f00000000000000400000000000000840")
    )
    assert srid == 4326 and geom.GetZ() == 3 and geom.GetX() == 1 and geom.GetY() == 2


def test_host_uses_the_test_profile_not_the_users(qgis_app: Any) -> None:
    from qgis.core import QgsApplication, QgsSettings

    from orogen_qgis import runtime

    root = runtime.profile_root()
    assert root and root == os.environ["OROGEN_QGIS_PROFILE"]
    assert QgsApplication.qgisSettingsDirPath().startswith(root)
    assert QgsSettings().fileName().startswith(root)
    am = QgsApplication.authManager()
    auth_db = (
        am.authenticationDatabasePath()
        if hasattr(am, "authenticationDatabasePath")
        else QgsApplication.qgisAuthDatabaseFilePath()
    )
    assert auth_db.startswith(root)


# ----------------------------------------------------------------------------------------
# GeoPackage and SpatiaLite
# ----------------------------------------------------------------------------------------


@pytest.fixture
def gpkg(registry: Any, project: Any, tmp_path: Path) -> tuple[Any, str]:
    path = str(tmp_path / "work.gpkg")
    info = ok(
        registry.call(
            "db.connect", {"kind": "geopackage", "path": path, "create": True, "name": "work"}
        )
    )
    assert info["spatial"] == "GeoPackage" and info["auth"] == "file"
    memory_layer(project)
    return registry, path


def test_gpkg_import_counts_and_reports_renamed_fields(gpkg: tuple[Any, str]) -> None:
    registry, _path = gpkg
    res = registry.call(
        "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
    )
    data = ok(res)
    assert data["rows"] == data["source_rows"] == 6
    assert data["crs"] == "EPSG:32644" and data["geometry_type"] == "Polygon"
    assert data["spatial_index"] is True
    again = err(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    assert again["code"] == "already_exists"
    listed = ok(registry.call("db.tables", {"connection": "work"}))
    assert [t["name"] for t in listed["tables"]] == ["basins"]
    assert (
        listed["tables"][0]["rows"] == 6 and listed["tables"][0]["geometry"][0]["units"] == "meters"
    )


def test_gpkg_describe_counts_invalid_geometries(gpkg: tuple[Any, str]) -> None:
    registry, path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    res = registry.call(
        "db.describe", {"connection": path, "table": "basins", "check_geometry": True}
    )
    data = ok(res)
    check = data["geometry_check"]
    assert check["checked"] == 6 and check["invalid"] == 1 and check["complete"]
    assert codes(res)["invalid_geometries"] == "warning"
    assert data["extent"] == [0.0, 0.0, 6000.0, 1000.0]


def test_gpkg_query_pages_and_is_read_only(gpkg: tuple[Any, str]) -> None:
    from orogen_qgis import db

    registry, _path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    page = ok(
        registry.call(
            "db.query",
            {
                "connection": "work",
                "limit": 4,
                "sql": "select name, geom from basins order by name",
            },
        )
    )
    assert page["row_count"] == 4 and page["more"] is True and page["read_only"] == "read_only_file"
    assert page["rows"][0][1]["type"] == "Polygon" and page["rows"][0][1]["srid"] == 32644
    rest = ok(
        registry.call(
            "db.query",
            {"connection": "work", "offset": 4, "sql": "select name from basins order by name"},
        )
    )
    assert [r[0] for r in rest["rows"]] == ["b4", "b5"] and rest["more"] is False
    assert (
        err(registry.call("db.query", {"connection": "work", "sql": "delete from basins"}))["code"]
        == "not_read_only"
    )
    # The file handle itself refuses writes (wording depends on the GDAL version).
    with pytest.raises(Exception, match=r"(?i)read-?only"):
        db._gdal_read(db.resolve("work"), "delete from basins", 0, 10)


def test_gpkg_execute_dry_run_atomicity_and_data_loss(gpkg: tuple[Any, str]) -> None:
    registry, _path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    layer = ok(
        registry.call("db.add_layer", {"connection": "work", "table": "basins", "name": "mapped"})
    )
    assert layer["feature_count"] == 6
    script = "update basins set name = upper(name) where pk <= 2; delete from basins where pk > 5"
    dry = ok(registry.call("db.execute", {"connection": "work", "sql": script, "dry_run": True}))
    assert [s["rows_affected"] for s in dry["statements"]] == [2, 1] and not dry["committed"]
    assert ok(
        registry.call("db.query", {"connection": "work", "sql": "select count(*) from basins"})
    )["rows"] == [[6]]
    bad = err(
        registry.call(
            "db.execute",
            {
                "connection": "work",
                "sql": "update basins set name = 'x' where pk = 1; insert into nosuch values (1)",
            },
        )
    )
    assert bad["code"] == "sql_error" and "rolled back" in bad["message"]
    names = ok(
        registry.call(
            "db.query", {"connection": "work", "sql": "select name from basins where pk = 1"}
        )
    )
    assert names["rows"] == [["b0"]]
    assert (
        err(registry.call("db.execute", {"connection": "work", "sql": "delete from basins"}))[
            "code"
        ]
        == "data_loss"
    )
    done = ok(registry.call("db.execute", {"connection": "work", "sql": script}))
    assert done["committed"] and "mapped" in done["reloaded_layers"]
    from orogen_qgis.toolsets.layers import resolve_layer

    assert resolve_layer("mapped").featureCount() == 5


def test_gpkg_units_warning_and_layers(gpkg: tuple[Any, str], project: Any) -> None:
    registry, _path = gpkg
    memory_layer(project, name="geo", crs="EPSG:4326")
    ok(registry.call("db.import_layer", {"layer": "geo", "connection": "work", "table": "geo"}))
    res = registry.call(
        "db.query", {"connection": "work", "sql": "select sum(st_area(geom)) from geo"}
    )
    assert codes(res)["degrees_in_sql"] == "critical"
    filtered = ok(
        registry.call(
            "db.add_layer", {"connection": "work", "table": "geo", "filter": '"gauge id" < 3'}
        )
    )
    assert filtered["feature_count"] == 3
    inject = err(
        registry.call(
            "db.add_layer", {"connection": "work", "table": "geo", "filter": "1=1; drop table geo"}
        )
    )
    assert inject["code"] == "invalid_sql"
    q = ok(
        registry.call(
            "db.add_layer",
            {
                "connection": "work",
                "key": "pk",
                "sql": "select pk, name, geom from geo where pk < 4",
            },
        )
    )
    assert q["feature_count"] == 3 and q["geometry_type"] == "Polygon"


def test_gpkg_overwrite_refuses_a_loaded_table(gpkg: tuple[Any, str]) -> None:
    registry, _path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    ok(registry.call("db.add_layer", {"connection": "work", "table": "basins", "name": "shown"}))
    res = err(
        registry.call(
            "db.import_layer",
            {"layer": "basins", "connection": "work", "table": "basins", "overwrite": True},
        )
    )
    assert res["code"] == "output_in_use"


def test_spatialite_layer_counts_after_import(registry: Any, project: Any, tmp_path: Path) -> None:
    path = str(tmp_path / "work.sqlite")
    info = ok(registry.call("db.connect", {"kind": "spatialite", "path": path, "create": True}))
    assert info["spatial"].startswith("SpatiaLite")
    memory_layer(project)
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": info["name"], "table": "basins"}
        )
    )
    layer = ok(registry.call("db.add_layer", {"connection": info["name"], "table": "basins"}))
    # QGIS reads SpatiaLite counts and extents from layer statistics, refreshed after writes.
    assert layer["feature_count"] == 6 and layer["extent"]["xmax"] == 6000.0
    done = ok(
        registry.call(
            "db.execute",
            {"connection": info["name"], "sql": "delete from basins where name = 'b5'"},
        )
    )
    assert done["statements"][0]["rows_affected"] == 1


def test_wrong_file_and_missing_connection(registry: Any, tmp_path: Path) -> None:
    csv = tmp_path / "a.csv"
    csv.write_text("a,b\n1,2\n")
    assert err(registry.call("db.tables", {"connection": str(csv)}))["code"] == "not_a_database"
    assert err(registry.call("db.tables", {"connection": "nope"}))["code"] == "not_found"
    listed = ok(registry.call("db.connections", {}))
    assert listed["available"]["geopackage"] and listed["available"]["postgres"]


# ----------------------------------------------------------------------------------------
# PostGIS
# ----------------------------------------------------------------------------------------

PG_ADMIN = os.environ.get("OROGEN_TEST_PG")


@pytest.fixture(scope="module")
def pg_db(qgis_app: Any) -> Iterator[dict[str, Any]]:
    """A fresh database with PostGIS and test tables; dropped afterwards."""
    if not PG_ADMIN:
        pytest.skip("needs OROGEN_TEST_PG (a libpq connection string to a PostGIS server)")
    from qgis.core import QgsDataSourceUri, QgsProviderRegistry

    md = QgsProviderRegistry.instance().providerMetadata("postgres")
    admin = md.createConnection(PG_ADMIN, {})
    name = f"orogen_test_{uuid.uuid4().hex[:8]}"
    role = f"orogen_pw_{uuid.uuid4().hex[:6]}"
    admin.executeSql(f"CREATE DATABASE {name}")
    u = QgsDataSourceUri(PG_ADMIN)
    u.setDatabase(name)
    conn = md.createConnection(str(u.uri(False)), {})
    conn.executeSql(
        "CREATE EXTENSION postgis; "
        "CREATE TABLE pts (id serial PRIMARY KEY, name text, g geometry(Point, 4326)); "
        "INSERT INTO pts (name, g) SELECT 'p' || i, ST_SetSRID(ST_MakePoint(78 + i * 0.01, "
        "30), 4326) FROM generate_series(1, 20) i; "
        "CREATE VIEW v_pts AS SELECT * FROM pts; "
        "CREATE TABLE messy (gid int PRIMARY KEY, geom geometry); "
        "INSERT INTO messy VALUES (1, ST_GeomFromText('POLYGON((0 0,1 1,1 0,0 1,0 0))', 32644)),"
        " (2, ST_GeomFromText('POINT(1 1)', 4326)), (3, NULL); "
        f"CREATE ROLE {role} LOGIN PASSWORD 'Pw-{role}'; GRANT SELECT ON pts TO {role}; "
        "ANALYZE"
    )
    yield {
        "host": u.host(),
        "port": int(u.port() or 5432),
        "database": name,
        "user": u.username(),
        "password": u.password() or None,
        "role": role,
    }
    from orogen_qgis import db

    db._SESSION.clear()
    admin.executeSql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    admin.executeSql(f"DROP ROLE IF EXISTS {role}")


@pytest.fixture
def pg(registry: Any, project: Any, pg_db: dict[str, Any]) -> Any:
    args = {k: pg_db[k] for k in ("host", "port", "database", "user")}
    if pg_db["password"]:
        args["password"] = pg_db["password"]
    info = ok(registry.call("db.connect", {"kind": "postgres", "name": "pg", **args}))
    assert info["spatial"].startswith("PostGIS") and info["read_only"] is False
    return registry


def test_pg_tables_describe_and_geometry_check(pg: Any) -> None:
    listed = pg.call("db.tables", {"connection": "pg"})
    tables = {t["name"]: t for t in ok(listed)["tables"]}
    assert {"pts", "v_pts", "messy"} <= set(tables)
    assert "spatial_ref_sys" not in tables
    assert tables["pts"]["rows"] == 20 and tables["pts"]["rows_estimated"] is True
    assert tables["pts"]["geometry"][0]["crs"] == "EPSG:4326"
    assert tables["v_pts"]["kind"] == "view" and tables["v_pts"]["primary_key"] == []
    res = pg.call("db.describe", {"connection": "pg", "table": "messy", "check_geometry": True})
    check = ok(res)["geometry_check"]
    assert check["invalid"] == 1 and check["nulls"] == 1 and sorted(check["srids"]) == [4326, 32644]
    assert "Self-intersection" in check["invalid_examples"][0]["reason"]
    assert codes(res)["mixed_srid"] == "critical"


def test_pg_query_is_enforced_read_only_by_the_server(pg: Any) -> None:
    page = ok(
        pg.call(
            "db.query", {"connection": "pg", "limit": 3, "sql": "select id, g from pts order by id"}
        )
    )
    assert page["more"] and page["read_only"] == "transaction"
    first = page["rows"][0]
    assert first[0] == 1 and first[1]["type"] == "Point" and first[1]["srid"] == 4326
    assert first[1]["bbox"] == [78.01, 30.0, 78.01, 30.0]
    seq = err(pg.call("db.query", {"connection": "pg", "sql": "select nextval('pts_id_seq')"}))
    assert "read-only transaction" in seq["message"]
    slow = err(
        pg.call("db.query", {"connection": "pg", "sql": "select pg_sleep(5)", "timeout_s": 0.5})
    )
    assert "statement timeout" in slow["message"]
    assert (
        err(pg.call("db.query", {"connection": "pg", "sql": "select 1; select 2"}))["code"]
        == "multiple_statements"
    )


def test_pg_units_warning(pg: Any) -> None:
    degrees = pg.call(
        "db.query", {"connection": "pg", "sql": "select sum(st_area(st_buffer(g, 0.01))) from pts"}
    )
    assert codes(degrees)["degrees_in_sql"] == "critical"
    metres = pg.call(
        "db.query",
        {"connection": "pg", "sql": "select sum(st_area(st_buffer(g::geography, 1000))) from pts"},
    )
    assert "degrees_in_sql" not in codes(metres)
    assert 6.0e7 < ok(metres)["rows"][0][0] < 6.4e7  # 20 circles of r = 1 km: 20π km²


def test_pg_execute_counts_dry_run_and_rollback(pg: Any) -> None:
    script = "update pts set name = upper(name) where id <= 3; delete from pts where id > 18"
    dry = ok(pg.call("db.execute", {"connection": "pg", "sql": script, "dry_run": True}))
    assert [s["rows_affected"] for s in dry["statements"]] == [3, 2]
    assert ok(pg.call("db.query", {"connection": "pg", "sql": "select count(*) from pts"}))[
        "rows"
    ] == [[20]]
    failed = err(
        pg.call(
            "db.execute",
            {
                "connection": "pg",
                "sql": "update pts set name = 'z' where id = 1; insert into nosuch values (1)",
            },
        )
    )
    assert "rolled back" in failed["message"]
    assert ok(
        pg.call("db.query", {"connection": "pg", "sql": "select name from pts where id = 1"})
    )["rows"] == [["p1"]]
    assert (
        err(pg.call("db.execute", {"connection": "pg", "sql": "begin; select 1; commit"}))["code"]
        == "transaction_control"
    )
    assert err(pg.call("db.execute", {"connection": "pg", "sql": "truncate pts"}))["code"] == (
        "data_loss"
    )
    done = ok(
        pg.call(
            "db.execute",
            {
                "connection": "pg",
                "sql": "insert into pts (name, g) values "
                "('new', st_setsrid(st_makepoint(79, 31), 4326))",
            },
        )
    )
    assert done["statements"][0]["rows_affected"] == 1 and done["atomic"]


def test_pg_import_and_layers(pg: Any, project: Any) -> None:
    memory_layer(project)
    imp = pg.call("db.import_layer", {"layer": "basins", "connection": "pg", "table": "Basins"})
    data = ok(imp)
    assert data["table"] == "basins" and data["rows"] == 6 and data["spatial_index"] is True
    assert data["crs"] == "EPSG:32644" and data["primary_key"] == ["id"]
    assert (
        data["renamed"] == {"Name": "name", "Area_KM2": "area_km2", "gauge id": "gauge id"}
        or "Area_KM2" in data["renamed"]
    )
    assert codes(imp)["fields_renamed"] == "info"
    area = ok(
        pg.call(
            "db.query",
            {
                "connection": "pg",
                "sql": "select round(sum(st_area(geom)) / 1e6) from basins where name <> 'b3'",
            },
        )
    )
    assert area["rows"][0][0] in (17, 17.0)  # 1+2+3+5+6 km²
    view = pg.call("db.add_layer", {"connection": "pg", "table": "v_pts"})
    rows = ok(pg.call("db.query", {"connection": "pg", "sql": "select count(*) from pts"}))["rows"]
    assert codes(view)["view_key_guessed"] == "info" and ok(view)["feature_count"] == rows[0][0]
    q = ok(
        pg.call(
            "db.add_layer",
            {"connection": "pg", "key": "id", "sql": "select id, name, g from pts where id < 10"},
        )
    )
    assert q["geometry_type"] == "Point" and q["feature_count"] == 9
    assert "password" not in q["source"] or "REDACTED" in q["source"]


def test_pg_save_never_writes_a_plain_password(registry: Any, pg_db: dict[str, Any]) -> None:
    from qgis.core import QgsApplication, QgsDataSourceUri, QgsProviderRegistry, QgsSettings

    am = QgsApplication.authManager()
    am.setPasswordHelperEnabled(False)  # never touch the developer's system keychain
    if not am.masterPasswordIsSet():
        assert am.setMasterPassword("orogen-test-master", True)
    role = pg_db["role"]
    res = registry.call(
        "db.connect",
        {
            "kind": "postgres",
            "name": "saved",
            "host": pg_db["host"],
            "port": pg_db["port"],
            "database": pg_db["database"],
            "user": role,
            "password": f"Pw-{role}",
            "save": True,
        },
    )
    info = ok(res)
    assert info["saved"] and info["auth"] == "auth_config"
    assert codes(res)["password_in_conversation"] == "info"
    ini = Path(QgsSettings().fileName()).read_text()
    assert f"Pw-{role}" not in ini
    stored = QgsProviderRegistry.instance().providerMetadata("postgres").connections(False)["saved"]
    assert (
        QgsDataSourceUri(stored.uri()).authConfigId()
        and not QgsDataSourceUri(stored.uri()).password()
    )
    from orogen_qgis import db

    db._SESSION.pop("saved", None)  # use the saved copy, as a new session would
    rows = ok(registry.call("db.query", {"connection": "saved", "sql": "select current_user"}))
    assert rows["rows"] == [[role]]
    gone = ok(registry.call("db.disconnect", {"connection": "saved"}))
    assert "its auth config" in gone["removed"]


def test_plain_text_password_connections_are_flagged(registry: Any, pg_db: dict[str, Any]) -> None:
    from qgis.core import QgsProviderRegistry

    md = QgsProviderRegistry.instance().providerMetadata("postgres")
    md.createConnection(f"dbname='{pg_db['database']}' host=h user='u' password='leaky'", {}).store(
        "legacy"
    )
    try:
        res = registry.call("db.connections", {})
        assert codes(res)["plain_text_password"] == "warning"
        legacy = next(c for c in ok(res)["connections"] if c["name"] == "legacy")
        assert legacy["auth"] == "plain_text_password" and "leaky" not in legacy["uri"]
    finally:
        md.deleteConnection("legacy")


def test_session_password_layers_stay_out_of_job_plans(pg: Any, pg_db: dict[str, Any]) -> None:
    role = pg_db["role"]
    ok(
        pg.call(
            "db.connect",
            {
                "kind": "postgres",
                "name": "pw",
                "host": pg_db["host"],
                "port": pg_db["port"],
                "database": pg_db["database"],
                "user": role,
                "password": f"Pw-{role}",
            },
        )
    )
    ok(pg.call("db.add_layer", {"connection": "pw", "table": "pts", "name": "pw_pts"}))
    plan = ok(
        pg.call(
            "processing.plan",
            {
                "algorithm": "native:buffer",
                "parameters": {"INPUT": "pw_pts", "DISTANCE": 0.01, "OUTPUT": "TEMPORARY_OUTPUT"},
            },
        )
    )
    assert plan["portable"] is False and "password" in plan["reason"]
    assert f"Pw-{role}" not in str(plan)


def test_pg_units_follow_st_transform_targets(pg: Any) -> None:
    to_metres = pg.call(
        "db.query",
        {
            "connection": "pg",
            "sql": "select st_area(st_buffer(st_transform(g, 32644), 100)) from pts limit 1",
        },
    )
    assert "degrees_in_sql" not in codes(to_metres)  # projected target: metres
    back = pg.call(
        "db.query",
        {
            "connection": "pg",
            "sql": "select st_area(st_transform(st_buffer(st_transform(g, 32644), 100), 4326)) "
            "from pts limit 1",
        },
    )
    assert codes(back)["degrees_in_sql"] == "critical"  # geographic target: degrees again


def test_pg_dry_run_shows_what_a_data_loss_script_would_do(pg: Any) -> None:
    dry = ok(pg.call("db.execute", {"connection": "pg", "dry_run": True, "sql": "delete from pts"}))
    assert dry["statements"][0]["rows_affected"] >= 20 and not dry["committed"]
    assert ok(pg.call("db.query", {"connection": "pg", "sql": "select count(*) > 0 from pts"}))[
        "rows"
    ] == [[True]]
