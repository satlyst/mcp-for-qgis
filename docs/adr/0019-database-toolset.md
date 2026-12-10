# ADR-0019: A database toolset on QGIS's connection API, with guards enforced by the database

- **Status:** Accepted
- **Date:** 2026-12-10
- **Research:** [database-toolset-research.md](../research/database-toolset-research.md)
- **Validation:** [database-validation.md](../research/database-validation.md)

## Context

GIS work often happens in spatial databases (PostGIS above all, also GeoPackage, SpatiaLite,
SQL Server, Oracle and SAP HANA). Agents need five things:

- connect;
- see what is there;
- read with SQL;
- map tables and queries;
- write.

Each step has a known way of going silently wrong:

- degrees used as metres in `ST_Area`;
- a "read" that writes;
- unbounded result sets;
- half-applied scripts;
- passwords leaking into settings or results.

Research found three facts that shape the design:

- Headless Orogen could not see any connection saved in QGIS Desktop. Without the QGIS
  application names, settings went to `~/.local/share/profiles/default/Unknown Organization.ini`.
- `QgsAbstractProviderConnection.store()` writes a URI's password to the settings file in plain
  text, even when the connection's `savePassword` option is off.
- `redact()` showed quoted passwords (`password='...'`) in clear.

## Decision

1. **One toolset, `db`, on `QgsAbstractDatabaseProviderConnection`.** It works across the
   six providers. Its tools:
   - `connections`, `connect`, `disconnect`;
   - `tables`, `describe`;
   - `query`, `execute`;
   - `add_layer`, `import_layer`.

   Saved connections are the user's QGIS connections. Processing algorithms and QGIS Desktop
   use the same list.
2. **The host uses the user's QGIS profile by default,** like `qgis_process`.
   `OROGEN_QGIS_PROFILE` selects `default`, `isolated` or a folder, through
   `QGIS_CUSTOM_CONFIG_PATH`. Tests always use a throw-away profile.
3. **Guards are enforced by the database where it can, and lexically only where it cannot:**
   - **reads on PostgreSQL:** `SET TRANSACTION READ ONLY` plus `statement_timeout` in the same
     `PQexec`;
   - **reads on GeoPackage and SpatiaLite:** a read-only GDAL file handle;
   - **scripts:** one transaction, with rows affected counted per statement and a dry run that
     always rolls back;
   - **SQL Server, Oracle and HANA:** the read-only check is lexical and results say so.
4. **Refusals before damage:**
   - multiple statements in `db.query`;
   - BEGIN/COMMIT in `db.execute`;
   - data-losing statements (DROP TABLE/SCHEMA, TRUNCATE, DELETE/UPDATE without WHERE, dropping
     a column) unless `allow_data_loss` is set; a dry run is always allowed;
   - SQL in a layer filter;
   - overwriting a table that a project layer shows.
5. **Credentials never in clear:**
   - a password is saved only as an encrypted QGIS auth config, or the save is refused;
   - `db.connections` reads the settings file to flag connections saved with plain-text
     passwords;
   - layers opened with a session password stay out of job plans, which the agent can read;
   - redaction handles quoted values.
6. **Units checked in SQL.** Metric functions are checked against the CRS of the tables a query
   reads, and against the target SRID of each `ST_Transform`. Degrees give `degrees_in_sql`:
   critical for areas and lengths, a warning for distances and buffers.

## Alternatives considered

- **psycopg / Python's own sqlite3.** These drivers would bypass QGIS's providers. Saved
  connections and auth configs would be lost, and the drivers would cover only two databases.
  Writing GeoPackages through `sqlite3` also breaks their R-tree triggers, which call
  GDAL-registered functions.
- **Lexical read-only everywhere.** A lexer cannot see `nextval()` or functions that write.
  The database's own guard is exact.
- **Hiding SQL behind higher-level tools only.** SQL is what database users work in. Guards
  make it safe without taking it away.

## Consequences

- Agents can use the user's existing connections and logins, and their saved connections
  appear in QGIS Desktop. Running Orogen now reads, and may update, the user's QGIS profile.
  `OROGEN_QGIS_PROFILE=isolated` opts out.
- PostgreSQL, GeoPackage and SpatiaLite are tested against real databases; PostGIS runs as a
  CI service on QGIS 3.40, 3.44 and 4. SQL Server, Oracle and HANA are not tested: results
  carry `untested_database` and `read_only_lexical`.
- The lexer is a maintained component. Its classifications are unit-tested, and a
  server-side guard backs every guess that matters.
