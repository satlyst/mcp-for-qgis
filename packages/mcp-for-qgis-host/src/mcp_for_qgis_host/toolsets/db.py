# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""``db`` toolset: spatial databases (PostGIS, GeoPackage, SpatiaLite, SQL Server, Oracle, HANA).

The engine is :mod:`mcp_for_qgis_host.db`; the design is in ADR-0019.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mcp_for_qgis_host import db
from mcp_for_qgis_host.describe import LayerInfo, describe_layer, redact
from mcp_for_qgis_host.refs import CrsRef, FileIn, LayerRef
from mcp_for_qgis_protocol import Severity, ToolResult, Toolset, tool


@dataclass
class ConnectionList:
    """Database connections and the providers this QGIS build has.

    Args:
        connections: Saved (QGIS profile) and session connections, secrets hidden.
        available: Database kinds this QGIS build can open.
        profile: QGIS profile folder the saved connections come from.
    """

    connections: list[dict[str, Any]]
    available: dict[str, bool]
    profile: str


class DatabaseToolset(Toolset):
    """Tools for spatial databases."""

    name = "db"
    description = "Spatial databases: connect (PostGIS, GeoPackage, SpatiaLite, SQL Server, \
Oracle, HANA), list tables with geometry/CRS/keys, run read-only SQL with paging, run scripts \
in one transaction with row counts and dry runs, load tables or queries as layers, import \
layers into tables."
    version = "0.1.0"

    @tool(read_only=True, idempotent=True)
    def connections(self) -> ToolResult[ConnectionList]:
        """List database connections: saved in the QGIS profile and opened in this session.

        Saved connections are the ones QGIS Desktop shows in its Browser; Processing
        algorithms that take a connection name use the same list. A connection saved with a
        plain-text password gets a warning.
        """
        from qgis.core import QgsApplication

        result: ToolResult[ConnectionList] = ToolResult()
        saved = db.list_saved()
        names = {(c["name"], c["kind"]) for c in saved}
        session = [
            {
                "name": n,
                "kind": k,
                "saved": False,
                "auth": db._auth_of(uri, db.SPECS[k]),
                "uri": redact(uri),
            }
            for n, (k, uri, _p) in db._SESSION.items()
            if (n, k) not in names
        ]
        plain = [c["name"] for c in saved if c["auth"] == "plain_text_password"]
        if plain:
            result.warn(
                "plain_text_password",
                f"{len(plain)} saved connection(s) keep their password unencrypted in the QGIS "
                f"settings file ({', '.join(plain[:10])}). Re-save them with db.connect "
                "(save=true moves the password into the encrypted auth database).",
                Severity.WARNING,
                connections=plain,
            )
        result.data = ConnectionList(
            saved + session, db.available_kinds(), str(QgsApplication.qgisSettingsDirPath())
        )
        return result

    @tool(destructive=False, open_world=True)
    def connect(
        self,
        kind: db.Kind,
        *,
        name: str | None = None,
        host: str | None = None,
        port: int | None = None,
        database: str | None = None,
        user: str | None = None,
        password: str | None = None,
        password_env: str | None = None,
        service: str | None = None,
        authcfg: str | None = None,
        sslmode: str | None = None,
        driver: str | None = None,
        path: FileIn | None = None,
        create: bool = False,
        save: bool = False,
        overwrite: bool = False,
    ) -> ToolResult[db.ConnectionInfo]:
        """Open and test a database connection; optionally save it in the QGIS profile.

        The result reports the server version, PostGIS/SpatiaLite version, user and whether
        the server is read-only. Pass the returned ``name`` as ``connection`` to the other db
        tools. Credentials, safest first:

        1. ``service``: a pg_service.conf entry.
        2. ``authcfg``: a QGIS auth config.
        3. Nothing: libpq reads ~/.pgpass.
        4. ``password_env``: an environment variable of the QGIS host.
        5. ``password``: stays in the conversation's history.

        Saving never writes a password as plain text: it goes into QGIS's encrypted auth
        database, or the save is refused. GeoPackage and SpatiaLite take ``path``, and
        ``create`` makes a new, empty database. SQL Server, Oracle and HANA use the same QGIS
        API but are untested.

        Args:
            kind: postgres, geopackage, spatialite, mssql, oracle or hana.
            name: Name for the connection (default: kind:database or the file name).
            host: Server host name or address.
            port: Server port (default: 5432 postgres, 1433 mssql, 1521 oracle, 30015 hana).
            database: Database name (Oracle: service name or SID).
            user: User name.
            password: Password (prefer service, authcfg, ~/.pgpass or password_env).
            password_env: Name of an environment variable in the QGIS host holding the password.
            service: pg_service.conf service name (PostgreSQL).
            authcfg: Id of a QGIS auth config holding the credentials.
            sslmode: disable, allow, prefer (default), require, verify-ca or verify-full.
            driver: ODBC driver name (SQL Server, HANA), e.g. "ODBC Driver 18 for SQL Server".
            path: Absolute path of a GeoPackage (.gpkg) or SpatiaLite (.sqlite) file.
            create: Create a new empty GeoPackage / SpatiaLite database at path.
            save: Save the connection in the QGIS profile (QGIS Desktop and Processing see it).
            overwrite: Replace a saved connection of the same name (or an existing file with
                create).
        """
        return db.connect(
            kind,
            name=name,
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            password_env=password_env,
            service=service,
            authcfg=authcfg,
            sslmode=sslmode,
            driver=driver,
            path=path,
            create=create,
            save=save,
            overwrite=overwrite,
        )

    @tool(destructive=True, idempotent=True)
    def disconnect(self, connection: str, kind: db.Kind | None = None) -> dict[str, Any]:
        """Forget a connection: from this session and, if saved, from the QGIS profile.

        An auth config MCP for QGIS created for it is deleted too; the database is not touched.

        Args:
            connection: Connection name.
            kind: Database kind, when names clash.
        """
        return db.forget(connection, kind)

    @tool(read_only=True, idempotent=True)
    def tables(
        self,
        connection: str,
        *,
        schema: str | None = None,
        pattern: str | None = None,
        include_system: bool = False,
        exact_counts: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> ToolResult[db.TableList]:
        """List tables and views: geometry column, type, CRS and units, key, rows, spatial index.

        Row counts are PostgreSQL's estimates unless ``exact_counts`` (they say which). Flags
        tables without a primary key, big tables without a spatial index, and columns
        without an SRID.

        Args:
            connection: Connection name, or the path of a .gpkg/.sqlite file.
            schema: Only this schema (PostgreSQL, SQL Server).
            pattern: Table name filter: a substring, or a LIKE pattern with % and _.
            include_system: Also list catalog and PostGIS/SpatiaLite/GeoPackage system tables.
            exact_counts: Count rows exactly (slower on big tables).
            limit: Tables per page (1 to 500).
            offset: Tables to skip (next page).
        """
        return db.tables(
            db.resolve(connection),
            schema=schema,
            pattern=pattern,
            include_system=include_system,
            exact_counts=exact_counts,
            limit=limit,
            offset=offset,
        )

    @tool(read_only=True, idempotent=True)
    def describe(
        self,
        connection: str,
        table: str,
        *,
        schema: str | None = None,
        check_geometry: bool = False,
        max_check: int = 1_000_000,
    ) -> ToolResult[db.TableDescription]:
        """Describe a table: columns and types, key, geometry and CRS, extent, rows, indexes.

        With ``check_geometry`` the database counts NULL, empty and invalid geometries (with
        reasons) and finds mixed SRIDs or geometry types. Run it before measuring or
        overlaying.

        Args:
            connection: Connection name, or the path of a .gpkg/.sqlite file.
            table: Table or view name.
            schema: Schema (needed when the name exists in several).
            check_geometry: Check geometry validity, SRIDs and types row by row.
            max_check: Check at most this many rows.
        """
        return db.describe(
            db.resolve(connection),
            table,
            schema=schema,
            check_geometry=check_geometry,
            max_check=max_check,
        )

    @tool(read_only=True)
    def query(
        self,
        connection: str,
        sql: str,
        *,
        limit: int = 100,
        offset: int = 0,
        geometry: db.GeometryOut = "summary",
        timeout_s: float = 60.0,
    ) -> ToolResult[db.QueryResult]:
        """Run one read-only SQL statement and return a page of rows.

        Read-only is enforced by the database: a read-only transaction in which the server
        itself accepts exactly one statement (PostgreSQL), or a read-only file handle
        (GeoPackage, SpatiaLite). Only the page asked for is fetched. SQL that could be read
        in two ways is refused (e.g. a backslash before a quote in a plain PostgreSQL
        string). On PostgreSQL, functions that a read-only transaction does not stop are
        refused (code ``side_effect``): dblink, server files (pg_read_file, lo_import,
        lo_export), set_config, advisory locks, pg_terminate_backend and the like, also when
        a view or a user-defined function in the query calls them. On SQL Server, Oracle and
        HANA only the SQL text is checked (the result says what that covers); use a
        read-only login there. Geometries come back as summaries (type, SRID, bbox, short
        WKT) unless ``geometry`` says otherwise. Warns when ST_Area / ST_Length /
        ST_Distance run on degrees. To change data use db.execute; to map a query use
        db.add_layer with sql.

        Args:
            connection: Connection name, or the path of a .gpkg/.sqlite file.
            sql: One SELECT / WITH statement (PostgreSQL, GeoPackage and SpatiaLite also
                take VALUES / EXPLAIN / SHOW / PRAGMA).
            limit: Rows per page (1 to 1000).
            offset: Rows to skip (next page).
            geometry: summary, wkt or none.
            timeout_s: Cancel the query after this many seconds. PostgreSQL cancels it on the
                server; for GeoPackage and SpatiaLite it is checked between rows only.
        """
        return db.query(
            db.resolve(connection),
            sql,
            limit=limit,
            offset=offset,
            geometry=geometry,
            timeout_s=timeout_s,
        )

    @tool(destructive=True)
    def execute(
        self,
        connection: str,
        sql: str,
        *,
        dry_run: bool = False,
        allow_data_loss: bool = False,
        timeout_s: float = 300.0,
    ) -> ToolResult[db.ExecuteResult]:
        """Run SQL that changes data or structure, as one transaction, with rows affected.

        The whole call is kept or nothing is (PostgreSQL, GeoPackage, SpatiaLite). ``dry_run``
        runs everything and rolls back, reporting what would change (PostgreSQL sequences
        still advance: nextval() is never rolled back). Statements that can destroy data are
        refused without ``allow_data_loss``: DROP TABLE/SCHEMA, TRUNCATE, DELETE/UPDATE
        without WHERE (also inside WITH or EXPLAIN ANALYZE), dropping a column. Project
        layers on the database are reloaded afterwards.

        The write policy applies: a GeoPackage/SpatiaLite file must lie in the allowed
        folders and must not be the source of a protected layer (the same for files named by
        VACUUM INTO and ATTACH), and the write is noted in the changes log; it cannot be
        reverted (the same for the files of VirtualOGR tables the database holds). On a
        server, a script that changes the table of a protected layer is refused (code
        ``protected_layer``). PostgreSQL reports what each statement really changed, so a
        write that arrives through a view, rule, trigger, function, foreign-key cascade or
        partition is caught and the whole script rolled back; dblink and COPY to a file or
        program are refused there and in dry runs, because they act outside the
        transaction. SQL Server, Oracle and HANA compare table names in the SQL text only
        (warning ``protection_lexical``): give protected tables a read-only login as well.
        On PostgreSQL write CREATE TABLE ... AS SELECT, not SELECT ... INTO.

        Args:
            connection: Connection name, or the path of a .gpkg/.sqlite file.
            sql: One or more statements separated by semicolons (no BEGIN/COMMIT).
            dry_run: Run, report row counts, then roll back.
            allow_data_loss: Allow statements that delete tables, columns or all rows.
            timeout_s: Cancel the whole script after this many seconds (PostgreSQL).
        """
        return db.execute(
            db.resolve(connection),
            sql,
            dry_run=dry_run,
            allow_data_loss=allow_data_loss,
            timeout_s=timeout_s,
        )

    @tool(destructive=False)
    def add_layer(
        self,
        connection: str,
        table: str | None = None,
        *,
        schema: str | None = None,
        sql: str | None = None,
        filter: str | None = None,
        geometry_column: str | None = None,
        key: str | None = None,
        name: str | None = None,
    ) -> ToolResult[LayerInfo]:
        """Add a database table, view, raster table or query result to the project as a layer.

        The layer can then be styled, analysed (Processing) and exported (layers.export).
        Views and queries need a unique ``key`` column for QGIS to identify features. A
        connection opened with a password and no auth config puts that password into the
        layer's source (``password_in_layer_source``): saving the project would write it.

        Args:
            connection: Connection name, or the path of a .gpkg/.sqlite file.
            table: Table or view name (or give sql).
            schema: Schema of the table.
            sql: A SELECT whose result becomes the layer (instead of table).
            filter: SQL WHERE condition applied to the table, e.g. "area_km2 > 100". Not
                with sql: put the condition in the query's own WHERE.
            geometry_column: Geometry column, when the table has several.
            key: Unique integer column (needed for views and queries).
            name: Layer name in the project (default: the table name).
        """
        from qgis.core import QgsProject

        from mcp_for_qgis_host.toolsets.layers import unique_layer_name

        conn = db.resolve(connection)
        result: ToolResult[LayerInfo] = ToolResult()
        project = QgsProject.instance()
        if (table is None) == (sql is None):
            from mcp_for_qgis_protocol import ToolError

            raise ToolError("Give table or sql (one of them).", code="invalid_arguments")
        if filter and sql is not None:
            from mcp_for_qgis_protocol import ToolError

            raise ToolError(
                "filter applies to a table; with sql it would be ignored.",
                code="invalid_arguments",
                hint="Put the condition in the query's own WHERE clause.",
            )
        if sql is not None:
            display = unique_layer_name(project, name or "query")
            layer = db.query_layer(
                conn, sql, key=key, geometry_column=geometry_column, name=display
            )
            if not key:
                result.warn(
                    "query_without_key",
                    "No key column: QGIS numbers the rows itself, so selections and identify "
                    "results are not stable. Pass key with a unique integer column.",
                    Severity.INFO,
                )
        else:
            t = db.find_table(conn, str(table), schema)
            if filter:
                db.check_filter(conn, filter, t)
            display = unique_layer_name(project, name or t.tableName())
            kind = db._kind_of(t)
            if kind in ("view", "materialized_view") and not key and conn.spec.kind == "postgres":
                key = db.guess_view_key(conn, t)
                if key is None:
                    from mcp_for_qgis_protocol import ToolError

                    cands = db.integer_columns(conn, t)
                    raise ToolError(
                        f"{t.tableName()} is a view, and QGIS needs a unique key column to open "
                        "it; none of its integer columns was found unique and non-NULL.",
                        code="view_needs_key",
                        hint=f"Pass key (integer columns: {', '.join(cands) or 'none'}), or "
                        "add a row_number() column to the view.",
                    )
                result.warn(
                    "view_key_guessed",
                    f"{t.tableName()} is a view: column '{key}' is used as its key (checked: "
                    "unique and never NULL). Pass key to choose another.",
                    Severity.INFO,
                    key=key,
                )
            layer = db.table_layer(
                conn, t, geometry_column=geometry_column, key=key, filter_sql=filter, name=display
            )
        if not conn.spec.file and db.password_in_source(layer):
            result.warn(
                "password_in_layer_source",
                "This layer's source contains the connection's password, because the "
                "connection has no auth config: saving the project writes the password into "
                "the project file as plain text. Reconnect with db.connect(save=true) (the "
                "password moves into QGIS's encrypted auth database) or with a service / "
                "authcfg, and add the layer again before saving.",
                Severity.WARNING,
            )
        project.addMapLayer(layer)
        project.setDirty(True)
        info = describe_layer(layer)
        info.warnings[:0] = result.warnings
        return info

    @tool(destructive=False)
    def import_layer(
        self,
        layer: LayerRef,
        connection: str,
        table: str,
        *,
        schema: str | None = None,
        overwrite: bool = False,
        geometry_column: str | None = None,
        primary_key: str | None = None,
        lowercase: bool = True,
        spatial_index: bool = True,
        crs: CrsRef | None = None,
        filter: str | None = None,
    ) -> ToolResult[db.ImportResult]:
        """Write a project vector layer into a new database table, then count it there.

        Creates the table with a primary key, the geometry column in the layer's CRS (or
        ``crs``) and a spatial index; PostgreSQL tables are ANALYZEd. Rows in the table are
        compared with the features sent (``import_incomplete`` is critical) and renamed
        fields are listed.

        Args:
            layer: Project layer id or name.
            connection: Connection name, or the path of a .gpkg/.sqlite file.
            table: New table name.
            schema: Schema (default: public on PostgreSQL, dbo on SQL Server).
            overwrite: Replace an existing table of that name.
            geometry_column: Geometry column name (default: the database's usual, e.g. geom).
            primary_key: Primary key column to create (default: id / fid).
            lowercase: Lower-case table and field names (PostgreSQL; avoids quoting).
            spatial_index: Create a spatial index.
            crs: Reproject to this CRS while importing (default: the layer's CRS).
            filter: Import only features matching this QGIS expression.
        """
        from mcp_for_qgis_host.toolsets.layers import resolve_layer

        return db.import_layer(
            db.resolve(connection),
            resolve_layer(layer),
            table,
            schema=schema,
            overwrite=overwrite,
            geometry_column=geometry_column,
            primary_key=primary_key,
            lowercase=lowercase,
            spatial_index=spatial_index,
            crs=crs,
            filter_expr=filter,
        )
