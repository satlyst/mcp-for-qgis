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

- Headless MCP for QGIS could not see any connection saved in QGIS Desktop. Without the QGIS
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
   `MCP_FOR_QGIS_QGIS_PROFILE` selects `default`, `isolated` or a folder, through
   `QGIS_CUSTOM_CONFIG_PATH`. Tests always use a throw-away profile.
3. **Guards are enforced by the database where it can, and lexically only where it cannot:**
   - **reads on PostgreSQL:** `SET TRANSACTION READ ONLY` plus `statement_timeout` in the same
     `PQexec`;
   - **reads on GeoPackage and SpatiaLite:** a read-only GDAL file handle;
   - **scripts:** one transaction, with rows affected counted per statement and a dry run that
     always rolls back;
   - **SQL Server, Oracle and HANA:** the read-only check is lexical and results say so.

   Sections "How user SQL reaches PostgreSQL", "Side effects in reads", "Protected tables"
   and "Guarantees per database" below give the detail (added 2026-12-12 after an audit).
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

## How user SQL reaches PostgreSQL

User SQL is never spliced into the script MCP for QGIS sends. It travels as a dollar-quoted string
whose tag is random and does not occur in the text, so nothing in it can close the quote.

- **Reads** (`db.query`, query layers, layer filters). One `PQexec` holds `SET TRANSACTION
  READ ONLY`, `SET LOCAL statement_timeout`, a `DO` block that opens the string as a cursor
  (`OPEN c NO SCROLL FOR EXECUTE $tag$...$tag$`), then `MOVE` and `FETCH` for the page. The
  server parses the text itself. It refuses more than one statement ("cannot open
  multi-query plan as cursor") and statements that return no rows, and no `COMMIT` in the
  text can end the read-only transaction.
- **Scripts** (`db.execute`). One `PQexec`, so one implicit transaction: `SET LOCAL
  statement_timeout`, a temporary count table, and a `DO` block that runs each statement
  with `EXECUTE $tag$...$tag$` and reads its row count with `GET DIAGNOSTICS`. `EXECUTE`
  cannot run transaction commands, so no statement can commit part of the script. A dry run
  ends the block with `RAISE EXCEPTION`, which rolls everything back.
- **Alone.** `VACUUM`, `CREATE DATABASE`, `... CONCURRENTLY` and the like cannot run in a
  transaction. They are sent as they are, one statement per call, never as a dry run.

## Side effects in reads (PostgreSQL)

A read-only transaction stops writes to tables. It does not stop functions that act outside
the transaction. Each function below ran inside `SET TRANSACTION READ ONLY` on PostgreSQL 14:

- `dblink`, `dblink_exec` (another connection, which can write and commit);
- `lo_import`, `lo_export`, `pg_read_file`, `pg_ls_dir`, `pg_file_write` (server files);
- `lo_create`, `lo_from_bytea` (large objects);
- `set_config(..., false)` and `pg_advisory_lock` (the session, which QGIS keeps in a pool
  and reuses: a setting or a lock taken in one call was still there in the next);
- `pg_terminate_backend`, `pg_cancel_backend`, `pg_reload_conf`, `pg_notify`,
  `pg_stat_reset`, `pg_switch_wal`, replication slots and origins (the server);
- `query_to_xml` (runs SQL text).

`nextval` and `setval` are refused by the server itself; `COPY ... TO PROGRAM` cannot be
opened as a cursor. Both were verified, and neither needs a rule.

**Policy:** reads refuse these functions by name, with code `side_effect` and a message
that names the function, the reason and the alternative. `db.execute` is where an intended
side effect belongs. Three looks, each further than the last:

1. the SQL text, and string literals in it that are themselves statements
   (`pgr_dijkstra('SELECT ...')`);
2. the server's plan (`EXPLAIN (VERBOSE, FORMAT JSON)`, through the same read-only cursor;
   it executes nothing), which shows what views and inlined SQL functions call;
3. `pg_proc` for the user-defined functions the plan calls, three levels deep: a body that
   names a listed function is refused, and so is a function in an untrusted language
   (PL/Python, PL/Perl...), which can do anything.

`pg_proc.provolatile` and `proparallel` were considered as the rule and rejected. `VOLATILE`
is the default for user functions and also marks `random()` and `clock_timestamp()`;
refusing it would break ordinary reads. Neither flag separates `set_config` from them.

**Not seen:** SQL text a function builds at run time (`EXECUTE 'se' || 'lect ...'`), C
functions outside extensions, functions that are members of an extension (trusted as
installed by an administrator), and functions reached through operators, casts or
row-level security policies. A read-only database role is the guard against those.

## Protected tables

A user can mark project layers as protected (ADR-0026). `db.execute` must not change what
they read.

**PostgreSQL** is asked what each statement really did:

1. The tables protected layers read are resolved in the catalog: the layer's table, the
   tables under a view (`pg_rewrite` with `pg_depend`, views over views included), and the
   partitions and children of a parent (`pg_inherits`). A query layer contributes the
   tables its SQL names and the tables in the server's plan for it.
2. Before the script, statements that target one of those by name, or through a view or a
   parent, are refused; nothing runs.
3. Inside the script's transaction, the `DO` block takes a fingerprint of each protected
   relation before the first statement and compares it after every statement:
   - rows inserted, updated and deleted in it by this transaction
     (`pg_stat_get_xact_tuples_inserted/updated/deleted`). The server counts them whoever
     issued the write: a rule, a trigger, a function with dynamic SQL, a foreign-key
     cascade, a partition's parent;
   - its file node, which `TRUNCATE` and rewrites replace (the counters do not count
     `TRUNCATE`);
   - a digest of its name, schema, columns, children and view query.

   A difference raises an exception, so the whole script rolls back. The comparison runs
   with `search_path = pg_catalog` and schema-qualified names, so objects the script
   created cannot stand in for the catalog.

`EXPLAIN` was considered for step 3 and is not enough: it shows rule rewrites and
auto-updatable views, but not triggers, cascades, tuple routing into partitions or anything
a function does. `db.import_layer` with `overwrite` uses steps 1 and 2.

**What PostgreSQL's check cannot see:**

- a write made outside the transaction. `dblink`, `COPY ... TO` a file or program and
  functions that write server files are refused in scripts when protected layers read the
  database, and in every dry run, but only when the text names them;
- rows of a foreign table (it has no local counters);
- row changes when `track_counts` is off (a superuser setting). The result then carries the
  warning `protection_partial`; a script that switches it off is rolled back;
- statements that must run alone (`REFRESH MATERIALIZED VIEW CONCURRENTLY`...): only names;
- sequences, which are not table data.

A change made and undone inside the script (a savepoint rolled back in a function) still
counts and is refused.

**GeoPackage and SpatiaLite.** Protection is per file. `db.execute` refuses to open a file
that a protected layer reads, so no view or trigger inside the file can reach the layer.
Other files are reached only by `ATTACH` and `VACUUM INTO` (checked against the write
policy), by `VirtualOGR` in the SQL (refused), or by a `VirtualOGR` table the database
already holds. The last was open: with GDAL 3.4, `INSERT` into such a table wrote the other
file. Its data source is now checked against the write policy before any script runs.

SQLite's authorizer (`sqlite3.set_authorizer`) was tried: with `EXPLAIN` it reports every
table a statement would write, through views and triggers. It is not used. The tools run
SQL through GDAL, whose handle has no authorizer, and Python's `sqlite3` lacks the functions
GeoPackage and SpatiaLite triggers call (`ST_IsEmpty`...), so statements fail to compile
there. Per-file protection needs no finer answer.

**SQL Server, Oracle, HANA.** Table names in the SQL text are compared with the protected
layers' tables. Views, synonyms, triggers, procedures and cascades are not seen. When
protected layers read the database, the result carries the warning `protection_lexical`.

## Guarantees per database

| | Read-only (`db.query`) | Side effects in reads | Protected tables (`db.execute`) | Script atomic |
|---|---|---|---|---|
| PostgreSQL | Server: read-only transaction, one statement | Refused by name: text, plan, function bodies | Server reports changes; script rolled back | Yes |
| GeoPackage, SpatiaLite | Read-only file handle | None possible on a read-only handle; `VirtualOGR` and `load_extension` refused | Whole file refused | Yes |
| SQL Server, Oracle, HANA | SQL text only | Listed keywords and packages only | Names in the SQL text only | No |

For SQL Server, Oracle and HANA the lexer follows each vendor's grammar; it was tested on
syntax from their documentation, not on servers. A read:

- starts with `SELECT` or `WITH` (`EXPLAIN PLAN` writes a plan table on Oracle and HANA);
- holds no `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `INTO` or DDL keyword;
- **SQL Server:** is one statement. Transact-SQL needs no semicolon between statements, so a
  second top-level `SELECT` and every reserved keyword that begins another statement
  (`EXEC`, `DECLARE`, `SET`, `IF`, `USE`, `WAITFOR`, `GRANT`, `BACKUP`, `DBCC`, `KILL`...)
  are refused, with `OPENROWSET`, `OPENQUERY`, `OPENDATASOURCE` and `NEXT VALUE FOR`.
  Scripts find `DROP`, `TRUNCATE` and unfiltered `DELETE`/`UPDATE` anywhere in a batch;
- **Oracle:** has no `FOR UPDATE`, no `seq.NEXTVAL`, no PL/SQL declared in `WITH`, and no
  call to a package that runs SQL text or reaches files or the network (`DBMS_SQL`,
  `DBMS_XMLGEN`, `UTL_FILE`, `UTL_HTTP`...);
- **HANA:** has no `FOR UPDATE`, no `FOR SHARE LOCK`, no `seq.NEXTVAL`.

Not guaranteed there: what a view, a synonym, a trigger or a user-defined function does. An
Oracle function with `PRAGMA AUTONOMOUS_TRANSACTION` can write and commit from inside a
`SELECT`. Results carry `read_only_lexical` with this list, and connecting carries
`untested_database`. A read-only login is the guard.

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
  appear in QGIS Desktop. Running MCP for QGIS now reads, and may update, the user's QGIS profile.
  `MCP_FOR_QGIS_QGIS_PROFILE=isolated` opts out.
- PostgreSQL, GeoPackage and SpatiaLite are tested against real databases; PostGIS runs as a
  CI service on QGIS 3.40, 3.44 and 4. SQL Server, Oracle and HANA are not tested: results
  carry `untested_database`, `read_only_lexical` and `protection_lexical`.
- A PostgreSQL read costs two more round trips (the plan and the function catalog). A
  script pays for the fingerprint only when protected layers read the database.
- Reads that call a listed function are now refused, also behind a view or a function.
- The lexer is a maintained component. Its classifications are unit-tested, and a
  server-side guard backs every guess that matters.
