# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The ``db`` toolset on real databases: GeoPackage, SpatiaLite and PostGIS.

PostGIS tests need ``MCP_FOR_QGIS_TEST_PG``: a libpq connection string for a role that may create
databases (CI runs a ``postgis/postgis`` service container). Each test session creates and
drops its own database. Results and the cases behind them:
``docs/research/database-validation.md``.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest


def symlink_or_skip(link: Path, target: Any) -> None:
    """Make a symbolic link; skip the test where the user may not (Windows without the
    Developer Mode setting or an elevated shell)."""
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"cannot create symbolic links here: {exc}")


pytestmark = pytest.mark.qgis


def ok(result: dict[str, Any]) -> Any:
    assert result["is_error"] is False, result
    return result["data"]


def err(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is True, result
    return result["error"]


def codes(result: dict[str, Any]) -> dict[str, str]:
    return {w["code"]: w["severity"] for w in result["warnings"]}


@pytest.fixture
def host_policy() -> Iterator[Any]:
    """Set the host policy for one test; restored afterwards."""
    from mcp_for_qgis_host import policy

    before = policy.current()
    yield policy
    policy.set_current(before)


def count(registry: Any, connection: str, table: str) -> int:
    sql = f"select count(*) from {table}"
    return int(ok(registry.call("db.query", {"connection": connection, "sql": sql}))["rows"][0][0])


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
    from mcp_for_qgis_host.sqltext import SqlLexError, split_statements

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
    from mcp_for_qgis_host.sqltext import classify

    st = classify(sql, "postgres")
    assert st.reads_only is reads
    if loss is None:
        assert st.data_loss is None
    else:
        assert st.data_loss is not None and loss in st.data_loss


def test_classify_tables_units_and_transactions() -> None:
    from mcp_for_qgis_host.sqltext import classify, with_returning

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
    from mcp_for_qgis_host.describe import redact

    uri = "dbname='x' host=h user='u' password='s3cr et' key='gid' sslmode=require"
    assert redact(uri) == "dbname='x' host=h user='u' password=REDACTED key='gid' sslmode=require"
    assert redact("password='a\\'b c' port=5") == "password=REDACTED port=5"
    assert redact("https://h/x?key=abc&y=1") == "https://h/x?key=REDACTED&y=1"
    assert redact("authcfg=ab12cd3 dbname=x") == "authcfg=ab12cd3 dbname=x"


def test_catalog_literals_read_the_same_under_both_string_settings() -> None:
    from mcp_for_qgis_host.db import _lit
    from mcp_for_qgis_host.sqltext import tokenize

    assert _lit("it's") == "'it''s'"
    for name in ("a\\", "a\\'; drop table t; --", "\\'"):
        literal = _lit(name)
        assert literal.startswith("E'")
        assert [t.kind for t in tokenize(f"select {literal}", "postgres")] == ["word", "string"]


def test_decode_postgis_ewkb() -> None:
    from mcp_for_qgis_host.db import decode_ewkb

    geom, srid = decode_ewkb(bytes.fromhex("0101000020E6100000713D0AD7A38053400000000000003E40"))
    assert srid == 4326 and geom.ExportToIsoWkt().startswith("POINT (78.01 30")
    geom, srid = decode_ewkb(
        bytes.fromhex("01010000a0e6100000000000000000f03f00000000000000400000000000000840")
    )
    assert srid == 4326 and geom.GetZ() == 3 and geom.GetX() == 1 and geom.GetY() == 2


def test_host_uses_the_test_profile_not_the_users(qgis_app: Any) -> None:
    from qgis.core import QgsApplication, QgsSettings

    from mcp_for_qgis_host import runtime

    root = runtime.profile_root()
    assert root and root == os.environ["MCP_FOR_QGIS_QGIS_PROFILE"]
    assert Path(root) in Path(QgsApplication.qgisSettingsDirPath()).parents
    assert Path(root) in Path(QgsSettings().fileName()).parents
    am = QgsApplication.authManager()
    auth_db = (
        am.authenticationDatabasePath()
        if hasattr(am, "authenticationDatabasePath")
        else QgsApplication.qgisAuthDatabaseFilePath()
    )
    assert Path(root) in Path(auth_db).parents


def test_lexical_dialects_say_what_was_refused_and_why(qgis_app: Any) -> None:
    """SQL Server, Oracle and HANA: db.query refuses before anything reaches the server."""
    from mcp_for_qgis_host import db
    from mcp_for_qgis_protocol import ToolError

    def refusal(kind: str, sql: str) -> ToolError:
        conn = db.Conn("c", db.SPECS[kind], None, "")
        with pytest.raises(ToolError) as caught:
            db.query(conn, sql, limit=10, offset=0, geometry="summary", timeout_s=5)
        return caught.value

    batch = refusal("mssql", "SELECT name FROM sys.tables SELECT 1")
    assert batch.code == "multiple_statements" and "UNION" in (batch.hint or "")
    cases = {
        ("mssql", "SELECT 1 EXEC sp_executesql N'DROP TABLE t'"): "EXEC runs a procedure",
        ("mssql", "SELECT * FROM OPENQUERY(srv, 'DELETE FROM t')"): "OPENQUERY sends",
        ("mssql", "SELECT NEXT VALUE FOR dbo.seq"): "NEXT VALUE FOR advances a sequence",
        ("mssql", "EXEC sp_who"): "starts with EXEC",
        ("oracle", "SELECT seq.NEXTVAL FROM dual"): "NEXTVAL advances a sequence",
        ("oracle", "SELECT * FROM t FOR UPDATE NOWAIT"): "FOR UPDATE locks",
        ("oracle", "EXPLAIN PLAN FOR SELECT * FROM t"): "starts with EXPLAIN",
        ("hana", "SELECT * FROM t FOR SHARE LOCK"): "FOR SHARE locks",
        ("hana", "CALL my_proc()"): "starts with CALL",
    }
    for (kind, sql), why in cases.items():
        error = refusal(kind, sql)
        assert error.code == "not_read_only" and why in error.message, (sql, error.message)
        assert "db.execute" in (error.hint or "")
    for kind in ("mssql", "oracle", "hana"):
        assert db.SPECS[kind].dialect == kind and not db.SPECS[kind].tested


def test_lexical_protection_says_what_it_cannot_see(
    qgis_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On SQL Server the protected tables are compared by name, and the result says so."""
    from mcp_for_qgis_host import db
    from mcp_for_qgis_host.sqltext import classify
    from mcp_for_qgis_protocol import ToolError, ToolResult

    conn = db.Conn("c", db.SPECS["mssql"], None, "")
    monkeypatch.setattr(db, "_protected_tables", lambda _conn: [("dbo", "parcels", "locked")])
    # Transact-SQL needs no semicolon: the DROP is a second statement in the same text.
    for sql in ("SELECT 1 DROP TABLE dbo.parcels", "PRINT 'x' TRUNCATE TABLE [dbo].[parcels]"):
        with pytest.raises(ToolError) as caught:
            db._guard_database_write(conn, [classify(sql, "mssql")], [], dry_run=False)
        assert caught.value.code == "protected_layer", sql
    result: ToolResult[Any] = ToolResult()
    through_view = classify("UPDATE dbo.parcels_view SET owner = 'x' WHERE id = 1", "mssql")
    assert db._guard_database_write(conn, [through_view], [], dry_run=False, result=result) is None
    warning = result.warnings[0]
    assert warning.code == "protection_lexical" and "by name only" in warning.message
    assert "view" in warning.message and "read-only login" in warning.message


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
    from mcp_for_qgis_host import db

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
    from mcp_for_qgis_host.toolsets.layers import resolve_layer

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


def test_gpkg_sql_that_reads_two_ways_is_refused(gpkg: tuple[Any, str]) -> None:
    registry, _path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    for sql in (
        "select 1 -- x\r; drop table basins",  # a comment SQLite ends only at a line feed
        "select 1 \x00; drop table basins",
        "select name from basins)",
    ):
        for tool in ("db.query", "db.execute"):
            res = err(registry.call(tool, {"connection": "work", "sql": sql}))
            assert res["code"] == "invalid_sql", (tool, sql, res)
    inner = err(
        registry.call("db.query", {"connection": "work", "sql": "select (1; delete from basins)"})
    )
    assert inner["code"] == "multiple_statements"
    control = err(
        registry.call("db.query", {"connection": "work", "sql": "select 1 union select 2 commit"})
    )
    assert control["code"] == "transaction_control"
    assert count(registry, "work", "basins") == 6


def test_gpkg_classification_of_reads_and_writes(gpkg: tuple[Any, str]) -> None:
    registry, _path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    # replace() is a function here, not REPLACE INTO.
    rows = ok(
        registry.call(
            "db.query",
            {"connection": "work", "sql": "select replace(name, 'b', 'c') from basins limit 1"},
        )
    )["rows"]
    assert rows == [["c0"]]
    assert ok(registry.call("db.query", {"connection": "work", "sql": "pragma user_version"}))
    setter = err(registry.call("db.query", {"connection": "work", "sql": "pragma user_version(7)"}))
    assert setter["code"] == "not_read_only"
    # WITH ... DELETE without WHERE deletes every row: refused like a bare DELETE.
    hidden = "with x as (select 1) delete from basins"
    assert err(registry.call("db.execute", {"connection": "work", "sql": hidden}))["code"] == (
        "data_loss"
    )
    assert count(registry, "work", "basins") == 6
    dry = ok(registry.call("db.execute", {"connection": "work", "sql": hidden, "dry_run": True}))
    assert dry["statements"][0]["rows_affected"] == 6 and count(registry, "work", "basins") == 6
    # A trigger body has semicolons of its own.
    trigger = (
        "create table log (n integer); create trigger basins_log after delete on basins "
        "begin insert into log values (old.pk); insert into log values (-old.pk); end; "
        "delete from basins where pk = 1"
    )
    done = ok(registry.call("db.execute", {"connection": "work", "sql": trigger}))
    assert [s["rows_affected"] for s in done["statements"]] == [None, None, 1]
    assert count(registry, "work", "log") == 2


def test_gpkg_add_layer_refuses_filter_with_sql(gpkg: tuple[Any, str]) -> None:
    registry, _path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    res = err(
        registry.call(
            "db.add_layer",
            {
                "connection": "work",
                "key": "pk",
                "sql": "select pk, name, geom from basins",
                "filter": "pk < 3",
            },
        )
    )
    assert res["code"] == "invalid_arguments" and "WHERE" in res["hint"]
    kept = ok(
        registry.call(
            "db.add_layer",
            {
                "connection": "work",
                "table": "basins",
                "filter": "replace(name, 'b', 'c') in ('c0', 'c1')",
            },
        )
    )
    assert kept["feature_count"] == 2


def test_gpkg_query_stops_at_the_timeout(gpkg: tuple[Any, str]) -> None:
    registry, _path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    walk = (
        "with recursive c(n) as (select 1 union all select n + 1 from c where n < 30000000) "
        "select n from c"
    )
    res = err(
        registry.call(
            "db.query",
            {"connection": "work", "sql": walk, "offset": 29_999_999, "timeout_s": 0.2},
        )
    )
    assert res["code"] == "timeout" and "rows read" in res["message"]


def test_gpkg_writes_obey_the_write_policy(
    gpkg: tuple[Any, str], tmp_path: Path, host_policy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, path = gpkg
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": "work", "table": "basins"}
        )
    )
    ok(registry.call("db.add_layer", {"connection": "work", "table": "basins", "name": "mapped"}))
    link = tmp_path / "link.gpkg"
    symlink_or_skip(link, path)
    delete = "delete from basins where pk = 1"

    # A protected layer's file cannot be changed through SQL, by any name for the file.
    host_policy.set_current(host_policy.HostPolicy(protected_layers=("mapped",)))
    for connection in ("work", path, str(link)):
        for dry_run in (False, True):
            res = err(
                registry.call(
                    "db.execute", {"connection": connection, "sql": delete, "dry_run": dry_run}
                )
            )
            assert res["code"] == "protected_layer", (connection, dry_run, res)
    again = err(
        registry.call("db.import_layer", {"layer": "basins", "connection": "work", "table": "b2"})
    )
    assert again["code"] == "protected_layer"
    assert count(registry, "work", "basins") == 6

    # Writes stay inside the allowed folders: the database, VACUUM INTO and ATTACH targets.
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))  # tmp_path is under /tmp
    host_policy.set_current(host_policy.HostPolicy(write_roots=(str(allowed),)))
    assert err(registry.call("db.execute", {"connection": "work", "sql": delete}))["code"] == (
        "path_not_allowed"
    )
    inside = str(allowed / "inside.gpkg")
    ok(registry.call("db.connect", {"kind": "geopackage", "path": inside, "create": True}))
    ok(
        registry.call(
            "db.import_layer", {"layer": "basins", "connection": inside, "table": "basins"}
        )
    )
    outside = str(tmp_path / "copy.gpkg")
    for sql in (
        f"vacuum into '{outside}'",
        f"attach database '{path}' as other; delete from other.basins where pk = 1",
    ):
        res = err(registry.call("db.execute", {"connection": inside, "sql": sql}))
        assert res["code"] == "path_not_allowed", (sql, res)
    for sql in (
        f"attach database '{allowed}/' || 'x.gpkg' as other",
        "vacuum into 'relative.gpkg'",
        "attach database 'file:/x.gpkg?mode=rwc' as other",
    ):
        res = err(registry.call("db.execute", {"connection": inside, "sql": sql}))
        assert res["code"] == "invalid_arguments", (sql, res)
    assert not Path(outside).exists() and count(registry, path, "basins") == 6

    copy = str(allowed / "copy.gpkg")
    ok(registry.call("db.execute", {"connection": inside, "sql": f"vacuum into '{copy}'"}))
    assert Path(copy).exists()
    log = ok(registry.call("changes.list", {"limit": 1}))["changes"][0]
    assert log["tool"] == "db.execute"
    assert {f["path"]: f["created"] for f in log["files"]} == {inside: False, copy: True}
    ok(registry.call("db.execute", {"connection": inside, "sql": delete}))
    log = ok(registry.call("changes.list", {"limit": 1}))["changes"][0]
    assert log["tool"] == "db.execute" and [f["path"] for f in log["files"]] == [inside]
    assert log["revertable"] is False


def test_spatialite_cannot_open_other_files_through_sql(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    path = str(tmp_path / "work.sqlite")
    name = ok(registry.call("db.connect", {"kind": "spatialite", "path": path, "create": True}))[
        "name"
    ]
    other = tmp_path / "other.geojson"
    other.write_text(
        '{"type": "FeatureCollection", "features": [{"type": "Feature", "properties": '
        '{"a": 1}, "geometry": {"type": "Point", "coordinates": [0, 0]}}]}'
    )
    # GDAL's VirtualOGR module opens any file for update from inside the database.
    for tool, sql in (
        ("db.execute", f"create virtual table o using VirtualOGR('{other}', 1)"),
        ("db.query", f"select ogr_datasource_load_layers('{other}', 1)"),
    ):
        res = err(registry.call(tool, {"connection": name, "sql": sql}))
        assert res["code"] == "not_allowed", (sql, res)


def test_file_protection_covers_views_and_triggers(gpkg: tuple[Any, str], host_policy: Any) -> None:
    """Protection is per file: no route inside the file reaches a protected layer's table."""
    registry, path = gpkg
    for table in ("basins", "notes"):
        ok(
            registry.call(
                "db.import_layer", {"layer": "basins", "connection": "work", "table": table}
            )
        )
    routes = (
        "create view through_view as select pk, name from basins; "
        "create trigger through_view_i instead of insert on through_view begin "
        "update basins set name = new.name where pk = new.pk; end; "
        "create trigger notes_d after delete on notes begin delete from basins; end"
    )
    ok(registry.call("db.execute", {"connection": "work", "sql": routes}))
    ok(registry.call("db.add_layer", {"connection": "work", "table": "basins", "name": "mapped"}))
    host_policy.set_current(host_policy.HostPolicy(protected_layers=("mapped",)))
    for sql in (
        "insert into through_view (pk, name) values (1, 'changed')",
        "delete from notes where pk = 1",
    ):
        res = err(registry.call("db.execute", {"connection": "work", "sql": sql}))
        assert res["code"] == "protected_layer", (sql, res)
    names = ok(registry.call("db.query", {"connection": path, "sql": "select name from basins"}))
    assert sorted(r[0] for r in names["rows"]) == [f"b{i}" for i in range(6)]


def test_a_virtual_ogr_table_cannot_carry_a_write_to_another_file(
    registry: Any,
    project: Any,
    tmp_path: Path,
    host_policy: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A VirtualOGR table already in a database writes another file without naming it.

    GDAL makes such a table only in a database without triggers and views, so the database
    here is plain SQLite with SpatiaLite's two metadata tables.
    """
    import sqlite3

    from osgeo import gdal, ogr

    target = str(tmp_path / "target.gpkg")
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(target)
    lyr = ds.CreateLayer("secret", geom_type=ogr.wkbPoint)
    lyr.CreateField(ogr.FieldDefn("a", ogr.OFTInteger))
    feat = ogr.Feature(lyr.GetLayerDefn())
    feat.SetField("a", 1)
    lyr.CreateFeature(feat)
    feat = lyr = ds = None
    (tmp_path / "inside").mkdir()
    carrier = str(tmp_path / "inside" / "carrier.sqlite")
    with sqlite3.connect(carrier) as c:
        c.execute("create table spatial_ref_sys (srid integer)")
        c.execute("create table geometry_columns (f_table_name text)")
        c.execute("create table plain (a integer)")
    ds = gdal.OpenEx(carrier, gdal.OF_VECTOR | gdal.OF_UPDATE)
    ds.ExecuteSQL(f"create virtual table ext using VirtualOGR('{target}', 1, 'secret')")
    ds = None

    def secret_rows() -> int:
        with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as c:
            return int(c.execute("select count(*) from secret").fetchone()[0])

    ok(registry.call("layers.add", {"source": target, "name": "kept"}))
    host_policy.set_current(host_policy.HostPolicy(protected_layers=("kept",)))
    for dry_run in (True, False):
        res = err(
            registry.call(
                "db.execute",
                {
                    "connection": carrier,
                    "sql": "insert into ext (a) values (7)",
                    "dry_run": dry_run,
                },
            )
        )
        assert res["code"] == "protected_layer" and "VirtualOGR" in res["message"], res
    # Even a statement that does not name the virtual table: a trigger could lead to it.
    res = err(
        registry.call("db.execute", {"connection": carrier, "sql": "insert into plain values (1)"})
    )
    assert res["code"] == "protected_layer"
    assert secret_rows() == 1
    # Outside the allowed folders it is refused as well; with no policy it is the user's call.
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))  # tmp_path is under /tmp
    host_policy.set_current(host_policy.HostPolicy(write_roots=(str(tmp_path / "inside"),)))
    res = err(
        registry.call("db.execute", {"connection": carrier, "sql": "insert into plain values (1)"})
    )
    assert res["code"] == "path_not_allowed" and "VirtualOGR" in res["message"], res
    host_policy.set_current(host_policy.HostPolicy())
    ok(registry.call("db.execute", {"connection": carrier, "sql": "insert into plain values (1)"}))


def test_layer_sources_leave_the_password_to_an_auth_config(qgis_app: Any) -> None:
    from mcp_for_qgis_host import db

    spec = db.SPECS["postgres"]
    both = db.Conn("x", spec, None, "dbname='d' host=h user='u' password='s3cret' authcfg=abc1234")
    uri = db._layer_uri(both)
    assert uri.authConfigId() == "abc1234" and not uri.password() and not uri.username()
    assert "s3cret" not in uri.uri(False)
    plain = db._layer_uri(db.Conn("x", spec, None, "dbname='d' host=h user='u' password='s3cret'"))
    assert plain.password() == "s3cret"  # nothing else can supply it: add_layer warns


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

PG_ADMIN = os.environ.get("MCP_FOR_QGIS_TEST_PG")


@pytest.fixture(scope="module")
def pg_db(qgis_app: Any) -> Iterator[dict[str, Any]]:
    """A fresh database with PostGIS and test tables; dropped afterwards."""
    if not PG_ADMIN:
        pytest.skip("needs MCP_FOR_QGIS_TEST_PG (a libpq connection string to a PostGIS server)")
    from qgis.core import QgsDataSourceUri, QgsProviderRegistry

    md = QgsProviderRegistry.instance().providerMetadata("postgres")
    admin = md.createConnection(PG_ADMIN, {})
    name = f"mcp_for_qgis_test_{uuid.uuid4().hex[:8]}"
    role = f"mcp_for_qgis_pw_{uuid.uuid4().hex[:6]}"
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
    from mcp_for_qgis_host import db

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
        assert am.setMasterPassword("mcp-for-qgis-test-master", True)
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
    from mcp_for_qgis_host import db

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


@pytest.fixture
def victim(pg: Any) -> Iterator[Any]:
    """A table that hostile SQL tries to drop or change; (registry, connection object)."""
    from mcp_for_qgis_host import db

    make = "drop table if exists victim; create table victim (id serial primary key, a int)"
    ok(pg.call("db.execute", {"connection": "pg", "sql": make, "allow_data_loss": True}))
    yield pg, db.resolve("pg")
    ok(
        pg.call(
            "db.execute",
            {"connection": "pg", "sql": "drop table if exists victim", "allow_data_loss": True},
        )
    )


#: One read-only statement to a lexer that ends ``--`` comments only at a line feed; a
#: SELECT, COMMIT and DROP to PostgreSQL once the text is spliced into a wrapper.
CARRIAGE_RETURN = "SELECT 1) AS q -- \r; COMMIT; DROP TABLE victim; SELECT * FROM (SELECT 1"


def test_pg_query_cannot_leave_its_read_only_transaction(victim: tuple[Any, Any]) -> None:
    pg, _conn = victim
    refused = {
        CARRIAGE_RETURN: "invalid_sql",
        "select 1 -- \r; commit; drop table victim": "multiple_statements",
        "select 1 /* /* */ */; commit; drop table victim": "multiple_statements",
        "select 1 \x00; drop table victim": "invalid_sql",
        "select 'a\\'' ; commit; drop table victim; --'": "invalid_sql",
        "select 1 from victim where true commit": "transaction_control",
        "select (1; drop table victim)": "multiple_statements",
        "with gone as (delete from victim returning id) select * from gone": "not_read_only",
        "explain analyze delete from victim": "not_read_only",
    }
    for sql, code in refused.items():
        assert err(pg.call("db.query", {"connection": "pg", "sql": sql}))["code"] == code, sql
    layer = err(pg.call("db.add_layer", {"connection": "pg", "sql": CARRIAGE_RETURN}))
    assert layer["code"] == "invalid_sql"
    hidden = "id > 0 -- \r; drop table victim"
    for filter_sql in (hidden, "id > 0) or (1 = 1; drop table victim"):
        res = err(
            pg.call("db.add_layer", {"connection": "pg", "table": "pts", "filter": filter_sql})
        )
        assert res["code"] == "invalid_sql", filter_sql
    assert count(pg, "pg", "victim") == 0
    from mcp_for_qgis_host import db

    for name in ("a\\", "it's", "a\\'b"):  # catalog names with quotes and backslashes
        assert db.run_rows(db.resolve("pg"), f"select {db._lit(name)}") == [[name]]
    # Text that reads the same either way still runs.
    fine = "select replace('a--b', '--', E'\\'') as x -- trailing\r\n, $q$;$q$ as y /* ; */"
    assert ok(pg.call("db.query", {"connection": "pg", "sql": fine}))["rows"] == [["a'b", ";"]]
    paged = ok(
        pg.call(
            "db.query",
            {"connection": "pg", "sql": "select id from pts order by id", "offset": 18, "limit": 5},
        )
    )
    assert [r[0] for r in paged["rows"]][:2] == [19, 20] and paged["more"] is False


def test_pg_server_refuses_what_the_lexer_might_miss(victim: tuple[Any, Any]) -> None:
    """The guarantee does not rest on the lexer: these calls skip it."""
    from mcp_for_qgis_host import db
    from mcp_for_qgis_host.sqltext import Statement
    from mcp_for_qgis_protocol import ToolError

    pg, conn = victim
    reads = {
        CARRIAGE_RETURN: "sql_error",  # a syntax error: nothing closes MCP for QGIS's own script
        "select 1; commit; drop table victim; select 1": "multiple_statements",
        "commit": "not_read_only",
        "drop table victim": "not_read_only",
        "select 1 into victim2": "not_read_only",
        "insert into victim (a) values (1) returning id": "sql_error",  # read-only transaction
        "select nextval('victim_id_seq')": "sql_error",
        "select set_config('transaction_read_only', 'off', true)": "sql_error",
    }
    for sql, code in reads.items():
        with pytest.raises(ToolError) as caught:
            db._pg_run_read(conn, sql, 10, offset=0, limit=5)
        assert caught.value.code == code, (sql, caught.value.message)
    with pytest.raises(ToolError, match="does not accept"):  # asked of the server's parser
        db.check_filter(conn, "id > 0 or", db.find_table(conn, "pts", None))
    # A dry run cannot be made to commit, whatever one "statement" turns out to contain.
    scripts = [
        "insert into victim (a) values (1); commit",
        "insert into victim (a) values (1)) select 1; commit; select (1",
        "insert into victim (a) values (1); do $$ begin commit; end $$",
        "insert into victim (a) values (1); savepoint s",
    ]
    for text in scripts:
        stmt = Statement(text=text, verb="insert", reads_only=False, dml=True)
        with pytest.raises(ToolError, match="rolled back"):
            db._pg_execute(conn, [stmt], dry_run=True, timeout_s=10, alone=False)
    assert count(pg, "pg", "victim") == 0
    for sql in ("drop table victim \x00", "insert into victim (a) values (1); commit"):
        res = err(pg.call("db.execute", {"connection": "pg", "sql": sql, "dry_run": True}))
        assert res["code"] in ("invalid_sql", "transaction_control"), sql
    assert count(pg, "pg", "victim") == 0


def test_pg_backslash_strings_cannot_hide_statements(
    victim: tuple[Any, Any], pg_db: dict[str, Any]
) -> None:
    """With standard_conforming_strings off, 'a\\'' ends at the second quote."""
    from mcp_for_qgis_host import db
    from mcp_for_qgis_protocol import ToolError

    pg, _conn = victim
    role = f"mcp_for_qgis_scs_{uuid.uuid4().hex[:6]}"
    setup = (
        f"create role {role} login password 'Pw-{role}'; grant select on pts, victim to {role}; "
        f"alter role {role} set standard_conforming_strings = off"
    )
    ok(pg.call("db.execute", {"connection": "pg", "sql": setup}))
    try:
        args = {k: pg_db[k] for k in ("host", "port", "database")}
        res = pg.call(
            "db.connect",
            {"kind": "postgres", "name": "scs", "user": role, "password": f"Pw-{role}", **args},
        )
        assert codes(res)["backslash_strings"] == "warning"
        hostile = "select 'a\\'' ; commit; drop table victim; --'"
        assert err(pg.call("db.query", {"connection": "scs", "sql": hostile}))["code"] == (
            "invalid_sql"
        )
        with pytest.raises(ToolError) as caught:  # past the lexer: the server counts three
            db._pg_run_read(db.resolve("scs"), hostile, 10, offset=0, limit=5)
        assert caught.value.code == "multiple_statements"
        same = ok(pg.call("db.query", {"connection": "scs", "sql": "select E'a\\'b', 'c''d'"}))
        assert same["rows"] == [["a'b", "c'd"]]
    finally:
        db._SESSION.pop("scs", None)
        drop = f"revoke all on pts, victim from {role}; drop role {role}"
        ok(pg.call("db.execute", {"connection": "pg", "sql": drop}))
    assert count(pg, "pg", "victim") == 0


def test_pg_execute_sees_writes_behind_with_and_explain(victim: tuple[Any, Any]) -> None:
    pg, _conn = victim
    fill = "insert into victim (a) select generate_series(1, 5)"
    done = ok(pg.call("db.execute", {"connection": "pg", "sql": fill}))
    assert done["statements"][0]["rows_affected"] == 5
    for sql in (
        "with x as (select 1) delete from victim",
        "explain analyze delete from victim",
        "with gone as (delete from victim returning id) select count(*) from gone",
    ):
        assert err(pg.call("db.execute", {"connection": "pg", "sql": sql}))["code"] == "data_loss"
    script = "with x as (select 2 as a) delete from victim using x where victim.a <= x.a"
    dry = pg.call("db.execute", {"connection": "pg", "sql": script, "dry_run": True})
    assert ok(dry)["statements"][0]["rows_affected"] == 2
    note = next(w["message"] for w in dry["warnings"] if w["code"] == "dry_run")
    assert "nextval" in note  # sequences are not rolled back
    assert count(pg, "pg", "victim") == 5
    slow = err(
        pg.call(
            "db.execute",
            {"connection": "pg", "sql": f"{fill}; select pg_sleep(5)", "timeout_s": 0.5},
        )
    )
    assert "statement timeout" in slow["message"] and count(pg, "pg", "victim") == 5


def test_pg_protected_layer_tables_are_not_written(
    victim: tuple[Any, Any], host_policy: Any
) -> None:
    pg, _conn = victim
    ok(pg.call("db.add_layer", {"connection": "pg", "table": "pts", "name": "locked"}))
    ok(
        pg.call(
            "db.add_layer",
            {"connection": "pg", "key": "id", "sql": "select id, a from victim", "name": "seen"},
        )
    )
    host_policy.set_current(host_policy.HostPolicy(protected_layers=("locked", "seen")))
    for sql in (
        "update pts set name = 'x' where id = 1",
        "with x as (select 1) delete from public.pts where id = 1",
        "insert into victim (a) values (1)",
        "alter table pts add column extra int",
        "drop schema public cascade",
    ):
        for dry_run in (False, True):
            res = err(
                pg.call(
                    "db.execute",
                    {"connection": "pg", "sql": sql, "dry_run": dry_run, "allow_data_loss": True},
                )
            )
            assert res["code"] == "protected_layer", (sql, res)
    # Reading a protected table into another one is not a change to it.
    copy = "create table pts_copy as select * from pts; drop table pts_copy"
    ok(pg.call("db.execute", {"connection": "pg", "sql": copy, "allow_data_loss": True}))
    assert count(pg, "pg", "pts") >= 20


# What a statement really touches, and what a read-only transaction does not stop
# ----------------------------------------------------------------------------------------

#: Ways to change ``guarded`` (and the partitioned ``guarded_parts``) without naming them.
INDIRECT_ROUTES = """
create table guarded (id int primary key, v text);
insert into guarded select i, 'v' || i from generate_series(1, 10) i;
create view guarded_view as select * from guarded;
create view guarded_view2 as select id, v from guarded_view where id > 0;
create table feeder (id int primary key);
create function feeder_trigger() returns trigger language plpgsql as $f$
  begin update guarded set v = 'by trigger' where id = 1; return new; end $f$;
create trigger feeder_t after insert on feeder for each row execute function feeder_trigger();
create table ruled (id int);
create rule ruled_r as on insert to ruled do also delete from guarded where id = new.id;
create function sweep() returns int language plpgsql as $f$
  begin execute 'del' || 'ete from guarded where id = 2'; return 1; end $f$;
create table owner_ (id int primary key);
insert into owner_ values (1);
create table guarded_child (id int primary key, owner_id int references owner_ on delete cascade);
insert into guarded_child values (1, 1);
create table guarded_parts (id int, v text) partition by range (id);
create table guarded_p1 partition of guarded_parts for values from (0) to (100);
insert into guarded_parts values (1, 'a');
create table guarded_heir () inherits (guarded);
"""


@pytest.fixture
def guarded(pg: Any, host_policy: Any) -> Iterator[Any]:
    """Tables behind protected layers, with views, a trigger, a rule... that lead to them."""
    names = (
        "guarded_view2, guarded_view",
        "feeder, ruled, guarded_child, owner_, guarded_parts, guarded_heir, guarded, stray",
    )
    drop = (
        f"drop view if exists {names[0]}; drop table if exists {names[1]} cascade; "
        "drop function if exists feeder_trigger() cascade; drop function if exists sweep()"
    )
    setup = {"connection": "pg", "sql": drop + ";" + INDIRECT_ROUTES, "allow_data_loss": True}
    ok(pg.call("db.execute", setup))
    for table in ("guarded", "guarded_child", "guarded_parts"):
        added = pg.call(
            "db.add_layer", {"connection": "pg", "table": table, "key": "id", "name": f"L {table}"}
        )
        ok(added)
    host_policy.set_current(host_policy.HostPolicy(protected_layers=("L *",)))
    yield pg
    host_policy.set_current(host_policy.HostPolicy())
    ok(pg.call("db.execute", {"connection": "pg", "sql": drop, "allow_data_loss": True}))


def _state(pg: Any) -> list[Any]:
    sql = (
        "select (select string_agg(id || v, ',' order by id) from guarded), (select count(*) "
        "from guarded_child), (select count(*) from guarded_parts), (select count(*) from "
        "pg_class where relname in ('guarded', 'guarded_p1', 'guarded_p2', 'stray'))"
    )
    return list(ok(pg.call("db.query", {"connection": "pg", "sql": sql}))["rows"][0])


@pytest.mark.parametrize(
    ("sql", "table", "how"),
    [
        ("update guarded_view set v = 'x' where id = 3", "guarded", "the view"),
        ("delete from guarded_view2 where id = 3", "guarded", "the view"),
        ("insert into feeder values (1)", "guarded", "1 row(s) updated"),
        ("insert into ruled values (4)", "guarded", "1 row(s) deleted"),
        ("select sweep()", "guarded", "1 row(s) deleted"),
        ("delete from owner_ where id = 1", "guarded_child", "1 row(s) deleted"),
        ("truncate owner_ cascade", "guarded_child", "truncated"),
        ("insert into guarded_p1 values (5, 'b')", "guarded_p1", "partitioned table"),
        ("insert into guarded_heir values (50, 'heir')", "guarded_heir", '"guarded"'),
        ("do $$ begin execute 'trunc' || 'ate guarded'; end $$", "guarded", "truncated"),
        (
            "do $$ begin execute 'alter table guar' || 'ded add extra int'; end $$",
            "guarded",
            "definition",
        ),
        ("do $$ begin execute 'drop table guar' || 'ded cascade'; end $$", "guarded", "dropped"),
        (
            "create table guarded_p2 partition of guarded_parts for values from (100) to (200)",
            "guarded_parts",
            "definition",
        ),
        ("create table stray (a int); insert into feeder values (2)", "guarded", "Statement 2"),
        ("set search_path = pg_temp, public, pg_catalog; select sweep()", "guarded", "deleted"),
    ],
)
def test_pg_protected_tables_are_guarded_by_what_statements_do(
    guarded: Any, sql: str, table: str, how: str
) -> None:
    """No statement here names the protected table it changes; the server reports it."""
    before = _state(guarded)
    for dry_run in (True, False):
        args = {"connection": "pg", "sql": sql, "dry_run": dry_run, "allow_data_loss": True}
        res = err(guarded.call("db.execute", args))
        assert res["code"] == "protected_layer", (sql, res)
        assert f'"{table}"' in res["message"] and how in res["message"], res["message"]
        assert "L guarded" in res["message"] and res["hint"]
        assert _state(guarded) == before, sql


def test_pg_protection_leaves_other_writes_alone(guarded: Any) -> None:
    """The check is about protected tables only, and reading them is not a change."""
    script = (
        "create table stray as select * from guarded_view; update stray set v = 'x' where "
        "id < 3; create index on guarded (v); comment on table guarded is 'kept'; "
        "select id from guarded where id = 1 for share; drop table stray"
    )
    done = ok(
        guarded.call("db.execute", {"connection": "pg", "sql": script, "allow_data_loss": True})
    )
    assert done["committed"] and done["statements"][1]["rows_affected"] == 2
    # A change that another connection would make is outside the transaction being watched.
    for sql in (
        "select dblink_exec('dbname=x', 'delete from guarded')",
        "select * from dblink('dbname=x', 'delete from guarded returning 1') as t (a int)",
        "copy guarded to program 'cat'",
    ):
        res = err(guarded.call("db.execute", {"connection": "pg", "sql": sql}))
        assert res["code"] == "side_effect" and "protected" in res["message"], (sql, res)


def test_pg_import_cannot_replace_a_partition_of_a_protected_layer(
    guarded: Any, project: Any
) -> None:
    memory_layer(project, "fresh")
    args = {"layer": "fresh", "connection": "pg", "table": "guarded_p1", "overwrite": True}
    res = err(guarded.call("db.import_layer", args))
    assert res["code"] == "protected_layer" and '"guarded_parts"' in res["message"], res
    assert _state(guarded)[2] == 1


def test_pg_dry_run_refuses_what_it_cannot_roll_back(pg: Any, tmp_path: Path) -> None:
    for sql in (
        "select dblink_exec('dbname=x', 'delete from pts')",
        f"copy pts to '{tmp_path}/never.csv'",
        "copy (select 1) to program 'true'",
        f"select lo_export(1, '{tmp_path}/never')",
    ):
        res = err(pg.call("db.execute", {"connection": "pg", "sql": sql, "dry_run": True}))
        assert res["code"] == "side_effect" and "dry run" in res["message"], (sql, res)
    assert not list(tmp_path.iterdir())


def _setting(pg: Any, name: str) -> str:
    sql = f"select current_setting('{name}')"
    return str(ok(pg.call("db.query", {"connection": "pg", "sql": sql}))["rows"][0][0])


def _advisory_locks(pg: Any) -> int:
    sql = "select count(*) from pg_locks where locktype = 'advisory'"
    return int(ok(pg.call("db.query", {"connection": "pg", "sql": sql}))["rows"][0][0])


def test_pg_reads_refuse_functions_a_read_only_transaction_lets_through(
    pg: Any, tmp_path: Path
) -> None:
    """Each of these ran inside SET TRANSACTION READ ONLY on PostgreSQL 14 before the fix."""
    helpers = (
        "create or replace view leaky as select id, set_config('application_name', 'leak', "
        "false) as s from pts; "
        "create or replace function wrapper(int) returns int language plpgsql as $f$ "
        "begin perform pg_advisory_lock($1); return 1; end $f$; "
        "create or replace function wrapper2(int) returns int language sql volatile as "
        "$f$ select wrapper($1) $f$; "
        "create or replace function dynamic(int) returns int language plpgsql as $f$ "
        "begin execute 'select pg_advisory_lock(7)'; return 1; end $f$; "
        "create or replace function harmless(int) returns int language plpgsql as $f$ "
        "begin return $1 + 1; end $f$"
    )
    ok(pg.call("db.execute", {"connection": "pg", "sql": helpers}))
    work_mem, app = _setting(pg, "work_mem"), _setting(pg, "application_name")
    refused = {
        "select set_config('work_mem', '123MB', false)": "set_config",
        "select pg_catalog.\"set_config\" ('work_mem', '123MB', false)": "set_config",
        "select pg_advisory_lock(42)": "pg_advisory_lock",
        "select id from pts where pg_try_advisory_lock(id)": "pg_try_advisory_lock",
        "select * from dblink('dbname=x', 'delete from pts') as t (a int)": "dblink",
        "select dblink_exec('dbname=x', 'delete from pts')": "dblink_exec",
        "select lo_import('/etc/hostname')": "lo_import",
        f"select lo_export(1, '{tmp_path}/never')": "lo_export",
        "select lo_create(0)": "lo_create",
        "select pg_read_file('/etc/hostname')": "pg_read_file",
        "select count(*) from pg_ls_dir('.')": "pg_ls_dir",
        "select pg_terminate_backend(pid) from pg_stat_activity": "pg_terminate_backend",
        "select pg_cancel_backend(1)": "pg_cancel_backend",
        "select pg_reload_conf()": "pg_reload_conf",
        "select pg_notify('c', 'x')": "pg_notify",
        "select pg_stat_reset()": "pg_stat_reset",
        "select query_to_xml('select set_config(''a.b'', ''c'', false)', true, false, '')": (
            "query_to_xml"
        ),
        "explain analyze select set_config('work_mem', '123MB', false)": "set_config",
        # Behind a view, a function, a function's function, dynamic SQL, a quoted query.
        "select * from leaky": "set_config",
        "select wrapper(42)": "pg_advisory_lock",
        "select wrapper2(42) from pts limit 1": "pg_advisory_lock",
        "select dynamic(1)": "pg_advisory_lock",
        "select ts_stat('select set_config(''work_mem'', ''123MB'', false)::tsvector')": (
            "set_config"
        ),
    }
    for sql, function in refused.items():
        res = err(pg.call("db.query", {"connection": "pg", "sql": sql}))
        assert res["code"] == "side_effect", (sql, res)
        assert res["details"]["function"] == function and f"{function}()" in res["message"]
        assert "read-only transaction" in res["message"] and res["hint"], res
    # Nothing leaked into the session QGIS keeps, and no lock is held.
    assert _setting(pg, "work_mem") == work_mem and _setting(pg, "application_name") == app
    assert _advisory_locks(pg) == 0
    assert not list(tmp_path.iterdir())
    # A layer's query and filter are read paths too.
    layer = err(
        pg.call("db.add_layer", {"connection": "pg", "key": "id", "sql": "select * from leaky"})
    )
    assert layer["code"] == "side_effect"
    for filter_sql in ("pg_try_advisory_lock(id)", "id > wrapper(42)"):
        args = {"connection": "pg", "table": "pts", "filter": filter_sql}
        assert err(pg.call("db.add_layer", args))["code"] == "side_effect", filter_sql
    assert _advisory_locks(pg) == 0
    # The server still refuses on its own what it always refused.
    seq = err(pg.call("db.query", {"connection": "pg", "sql": "select nextval('pts_id_seq')"}))
    assert seq["code"] == "sql_error" and "read-only transaction" in seq["message"]
    ok(
        pg.call(
            "db.execute",
            {
                "connection": "pg",
                "sql": "drop view leaky; drop function wrapper2(int); drop function wrapper(int); "
                "drop function dynamic(int); drop function harmless(int)",
            },
        )
    )


def test_pg_ordinary_reads_still_run(pg: Any) -> None:
    ok(
        pg.call(
            "db.execute",
            {
                "connection": "pg",
                "sql": "create or replace function plus_one(int) returns int language plpgsql "
                "as $f$ begin return $1 + 1; end $f$",
            },
        )
    )
    reads = (
        "select id, st_astext(st_buffer(g::geography, 10)::geometry) from pts order by id limit 2",
        "select count(*), max(name), now(), clock_timestamp(), random() < 2 from pts",
        "select st_area(st_transform(st_buffer(g, 0.01), 32644)), st_isvalid(g) from v_pts",
        "select st_asgeojson(st_union(g)), st_extent(g), array_agg(id order by id) from pts",
        "select p.id, q.id from pts p join pts q on st_dwithin(p.g::geography, "
        "q.g::geography, 1500)",
        "select current_setting('work_mem'), current_user, version(), pg_backend_pid() > 0",
        "select plus_one(id), currval('pts_id_seq') is not null from pts where id = 1",
        "select column_name from information_schema.columns where column_default like 'nextval(%'",
        "select 'dblink_exec(x)' as text, 1 as set_config, 'select set_config' as note",
        "with a as (select generate_series(1, 3) as i) select sum(i), pg_typeof(sum(i)) from a",
        "select last_value from pts_id_seq",
        "values (1, 'a'), (2, 'b')",
        "show work_mem",
        "explain select * from pts",
        "explain analyze select count(*) from pts",
        "select pg_sleep(0), pg_size_pretty(pg_relation_size('pts')), txid_current_if_assigned()",
    )
    for sql in reads:
        ok(pg.call("db.query", {"connection": "pg", "sql": sql}))
    ok(pg.call("db.add_layer", {"connection": "pg", "table": "pts", "filter": "st_x(g) > 78.05"}))
    ok(pg.call("db.execute", {"connection": "pg", "sql": "drop function plus_one(int)"}))


def test_pg_layer_password_is_flagged_or_left_to_the_auth_config(
    pg: Any, pg_db: dict[str, Any]
) -> None:
    from qgis.core import QgsApplication

    from mcp_for_qgis_host.toolsets.layers import resolve_layer

    am = QgsApplication.authManager()
    am.setPasswordHelperEnabled(False)  # never touch the developer's system keychain
    if not am.masterPasswordIsSet():
        assert am.setMasterPassword("mcp-for-qgis-test-master", True)
    role = pg_db["role"]
    login = {
        "kind": "postgres",
        "host": pg_db["host"],
        "port": pg_db["port"],
        "database": pg_db["database"],
        "user": role,
        "password": f"Pw-{role}",
    }
    ok(pg.call("db.connect", {"name": "plain", **login}))
    plain = pg.call("db.add_layer", {"connection": "plain", "table": "pts", "name": "plain_pts"})
    assert codes(plain)["password_in_layer_source"] == "warning"
    ok(pg.call("db.connect", {"name": "kept", "save": True, **login}))
    try:
        kept = pg.call("db.add_layer", {"connection": "kept", "table": "pts", "name": "kept_pts"})
        assert "password_in_layer_source" not in codes(kept)
        source = resolve_layer("kept_pts").source()
        assert "authcfg=" in source and f"Pw-{role}" not in source
        assert ok(kept)["feature_count"] >= 20
    finally:
        ok(pg.call("db.disconnect", {"connection": "kept"}))
