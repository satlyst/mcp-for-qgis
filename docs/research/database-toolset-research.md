# Database toolset: research and design

- **Date:** 2026-12-10
- **Scope:** roadmap item "Databases: PostGIS, SpatiaLite connections; run SQL; import/export",
  widened to every spatial database QGIS can talk to: PostgreSQL/PostGIS, GeoPackage,
  SpatiaLite, Microsoft SQL Server, Oracle Spatial and SAP HANA.
- **Decision record:** [ADR-0019](../adr/0019-database-toolset.md)

## 1. What a GIS user expects

A GIS user working with a spatial database does five things:

1. **Connect** to the database, with credentials kept safe. The same connections should be
   visible in QGIS Desktop and in the Processing algorithms that take a connection name.
2. **Look around:** schemas, tables and views; geometry columns with type and SRID;
   primary keys; row counts; spatial indexes.
3. **Query** in SQL. The result can be read as rows or opened as a map layer.
4. **Load** a table, a view, a filtered table or a query result as a layer, so it can be
   styled, analysed and exported with the other tools.
5. **Write:** import a layer into the database as a new table, and run DDL/DML.

Where silent errors come from:

| Silent error | Example | Guard |
| --- | --- | --- |
| Units of geographic SRIDs | `ST_Area(geom)` on EPSG:4326 returns square degrees. Measured here: a 1-unit buffer gives 3.14 | Warn when metric functions run on a geographic SRID without `::geography` or `ST_Transform` |
| Read query writes | `SELECT ... INTO`, writable CTEs, `EXPLAIN ANALYZE DELETE`, `nextval()` | Read-only transaction (PostgreSQL) or read-only file handle (SQLite family); refuse multiple statements |
| Huge results | `SELECT * FROM parcels` returns 10 M rows to the agent | Limit pushed into the query (`LIMIT n+1`) and a paged result that says it is partial |
| Runaway queries | Missing join condition | `statement_timeout` set in the same transaction (PostgreSQL) |
| Partial writes | Script fails at statement 3 of 5 | One transaction per call; rows affected per statement; dry run that rolls back |
| Accidental data loss | `DELETE` without `WHERE`, `DROP TABLE`, `TRUNCATE` | Refused unless `allow_data_loss`; a dry run reports the row counts first |
| Import loses rows | Invalid geometries, type mismatches | Rows in the database are counted against the source after import |
| Import changes names | Upper case or reserved field names | Every renamed field is reported |
| Unusable tables | No primary key (QGIS cannot edit or identify), no spatial index (slow), SRID 0 | Warnings in `db.tables` / `db.describe` |
| Bad geometries | Invalid, empty or NULL geometries; mixed SRIDs | `db.describe(check_geometry=true)` counts them in the database |
| Leaked credentials | Passwords in results, logs or settings | Redaction; never stored as plain text; encrypted QGIS auth configs |

## 2. QGIS facilities (verified on QGIS 3.44.16)

**Unified connection API.** `QgsAbstractDatabaseProviderConnection` (QGIS 3.10+, extended in
3.22 and later) gives one interface over every database provider:

- `providerMetadata(key).createConnection(uri, {})`;
- saved connections: `connections()`, `store(name)`, `deleteConnection(name)`;
- `tables(schema)`, which returns `TableProperty` (geometry column types with CRS, primary
  key columns, flags for views, rasters and so on);
- `fields(schema, table)`;
- SQL: `executeSql`, plus `execSql` (3.22+), which returns a `QueryResult` iterator;
- `createSqlVectorLayer` (3.22+): a query becomes a layer;
- `createSpatialIndex` and `spatialIndexExists`;
- `capabilities()`.

The providers with this API in this build are `postgres`, `ogr` (GeoPackage), `spatialite`,
`mssql` and `hana`. Oracle is not compiled into this build: an MCP for QGIS tool must report a
missing provider rather than fail obscurely.

**Measured behaviour**

- **PostgreSQL**
  - `executeSql` sends the whole string through one `PQexec`. Several statements in one
    call run in a single implicit transaction, and only the last statement's rows come back.
  - So `SET TRANSACTION READ ONLY; CREATE TABLE x(...)` fails with "cannot execute CREATE
    TABLE in a read-only transaction", and nothing is created.
  - Geometry values come back as hex EWKB strings. OGR does not read EWKB: the SRID flag
    (0x20000000) and the SRID must be removed first.
  - `tables('')` also lists `information_schema` and `pg_catalog`; those must be filtered.
  - Views get a guessed "primary key" made of every column. A view without a key does not
    open as a layer at all ("no reason given"). MCP for QGIS therefore picks an `id`-like integer
    column, checks in the database that it is unique and non-NULL, and says so; otherwise it
    asks for `key`.
  - `QgsVectorLayerExporter.exportLayer(..., 'postgres', ...)` creates the table with a
    primary key and SRID, and refuses an existing table unless `overwrite` is set.
    `lowercaseFieldNames` lowercases field names. A double field becomes `numeric`.
- **GeoPackage and SpatiaLite**
  - Opened with `gdal.OpenEx(path, OF_VECTOR | OF_READONLY)`, every write fails with
    "attempt to write a readonly database". That makes read-only a property of the file
    handle, not of SQL parsing.
  - GDAL registers the `ST_*` functions in both formats.
  - Writing GeoPackages through Python's own `sqlite3` would break the R-tree triggers,
    which call GDAL-registered functions. Writes therefore go through GDAL, inside
    `StartTransaction` and `CommitTransaction`.

**Profiles (a bug found during this research)**
- Headless QGIS started without application names writes its settings to
  `~/.local/share/profiles/default/Unknown Organization.ini`. It therefore cannot see the
  user's QGIS Desktop connections or auth configurations.
- With the QGIS organisation and application names set, settings and `qgis-auth.db` resolve
  to the Desktop default profile, as with `qgis_process`.
- The `profileFolder` argument of `QgsApplication` is overridden by `initQgis()`. The variable
  that works is `QGIS_CUSTOM_CONFIG_PATH` (a folder that holds `profiles/default`): it moves
  settings and the auth database together.

**Credentials**
- `connection.store(name)` writes a password found in the URI to the settings file in plain
  text, even when the connection's `savePassword` option is off. In that case the URI read
  back hides the password, so detecting plain-text passwords requires reading the settings
  file (`PostgreSQL/connections/<name>/password`). Verified twice; the first test entries
  were removed.
- QGIS's encrypted auth database (`QgsAuthMethodConfig("Basic")`, referenced as
  `authcfg=<id>`) works headless when the master password is available. Sources of the
  master password:
  - the system keychain, which QGIS 3.44 uses on Desktop;
  - the `QGIS_AUTH_PASSWORD_FILE` variable.
- libpq also reads `~/.pgpass` and `pg_service.conf` (`service=<name>`) by itself, so no
  secret has to pass through the agent at all.
- `redact()` missed quoted values (`password='s3cr et'` was shown in clear). This is fixed
  as part of this work.

## 3. Design

### Toolset `db`

| Tool | Does |
| --- | --- |
| `db.connections` | Saved connections of every available provider, with the auth method (service, auth config, `.pgpass`/none, or stored plain-text password, which gets a warning). Also lists providers missing from this QGIS build |
| `db.connect` | Tests a connection and reports server, PostGIS/SpatiaLite version, user and read-only state. Optionally saves it; a password is saved only as an encrypted auth config, never as plain text. File databases (GeoPackage, SpatiaLite) can be created |
| `db.tables` | Tables and views: geometry column, type, SRID and its units, primary key, row count (estimated or exact), spatial index. Warns about no primary key, no spatial index on big tables, SRID 0 |
| `db.describe` | Columns, keys, indexes, geometry columns with extent and row count. `check_geometry` counts NULL, empty and invalid geometries and mixed SRIDs and types in the database |
| `db.query` | One read-only statement, enforced by transaction or file handle. Paged rows, with geometry as a summary, WKT or nothing. Has a timeout. Warns about degree units |
| `db.execute` | DDL/DML in one transaction, with rows affected per statement and `dry_run` (rolled back). Data-losing statements need `allow_data_loss` |
| `db.add_layer` | A table, a filtered table, a view (with a key) or a query result as a project layer, raster tables included. Measured like `layers.add` |
| `db.import_layer` | Writes a project layer into a new table: CRS, primary key, spatial index, `ANALYZE`. Rows counted against the source; renamed fields reported |

### Enforcement per database

| Database | Read-only `db.query` | `db.execute` atomicity | Row limit |
| --- | --- | --- | --- |
| PostgreSQL | `SET TRANSACTION READ ONLY` in the same `PQexec`; one statement only | One `PQexec` = one transaction; counts through writable CTEs into a temporary table; dry run raises at the end so everything rolls back | `SELECT * FROM (<sql>) q LIMIT n+1 OFFSET k` |
| GeoPackage, SpatiaLite | GDAL read-only file handle | GDAL transaction; `changes()` after each statement; dry run rolls back | Iteration stops at n+1 |
| SQL Server, Oracle, HANA | Lexical check only (a single SELECT/WITH without writes), with a warning to use a read-only login | Statements run in order; atomicity depends on the server (warned) | Iteration stops at n+1 |

SQL Server, Oracle and HANA use the same QGIS connection API, but cannot be tested on this
machine: no server, and no Oracle provider in this build. They are marked untested in the
tool descriptions and the validation note.

### SQL text handling

A pure-Python splitter and classifier lives in `mcp_for_qgis_host.sqltext`. It handles:

- `'...'` with `''` escapes, `E'...'` with backslash escapes, and `"..."` identifiers;
- `$tag$...$tag$` dollar quoting;
- `--` comments and nested `/* */` comments;
- `[...]` identifiers (SQL Server).

It is used for:
- splitting scripts into statements;
- classifying a statement (read, write, data loss);
- adding `RETURNING 1` for row counts;
- finding the tables a query reads and the metric functions it calls (units check).

It is a lexer, not a parser: where it guesses, a server-side guard backs it up. The two
exceptions are the lexical read-only check for untested providers and the units warning,
which is advisory.

### Profiles

The headless host uses the user's QGIS Desktop profile by default, as `qgis_process` does.
Saved connections, auth configurations and `pg_service` set up in QGIS Desktop are
therefore available to the agent, and connections saved by the agent appear in QGIS Desktop.

`MCP_FOR_QGIS_QGIS_PROFILE` chooses the profile:
- `default`;
- `isolated`: a private profile under `~/.local/share/mcp-for-qgis/qgis`;
- an absolute folder.

It works through `QGIS_CUSTOM_CONFIG_PATH`. Tests always use a temporary folder.

## 4. Validation plan

- **Unit tests:** the splitter and classifier, EWKB decoding, redaction of quoted secrets.
- **PostGIS** (a private PostgreSQL 14 + PostGIS 3.7 instance), connecting with and without
  a password:
  - a write inside `db.query` is refused by the server;
  - limits and paging;
  - `statement_timeout`;
  - `execute` counts, dry-run rollback and atomic failure;
  - import of a layer, with count, SRID, primary key, spatial index and renamed fields;
  - layers from a table, a view with a key, and a query;
  - the units warning on EPSG:4326;
  - geometry checks on deliberately invalid rows;
  - an auth config saved with no plain text in the settings file.
- **GeoPackage and SpatiaLite:** the same, through files.
- **Real data:** Mandakini catchment outputs imported into PostGIS, catchment area queried in
  SQL against MCP for QGIS's 1,642.17 km², and exported back to a GeoPackage.

## 5. References

- QGIS API: `QgsAbstractDatabaseProviderConnection`, `QgsVectorLayerExporter`,
  `QgsAuthManager`, `QgsDataSourceUri`.
- PostgreSQL 17 documentation:
  - libpq `PQexec`: multiple statements run in one transaction;
  - `SET TRANSACTION`;
  - `statement_timeout`;
  - data-modifying statements in `WITH`;
  - the password file;
  - the connection service file.
- PostGIS 3 manual: `geometry` vs `geography`; `ST_Area`, `ST_Length` and `ST_Distance` units.
- GDAL: SQLite/GeoPackage SQL dialect, `GDALOpenEx` read-only flag, dataset transactions.
- GeoPackage 1.3 (OGC 12-128r18): R-tree spatial index triggers.
