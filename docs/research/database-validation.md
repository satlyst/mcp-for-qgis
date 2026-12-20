# Database toolset: validation

Companion to [database-toolset-research.md](database-toolset-research.md) and
[ADR-0019](../adr/0019-database-toolset.md).

**Setup**
- QGIS 3.40 (local), throw-away QGIS profile.
- PostgreSQL 14.25 with PostGIS 3.7.0 in a private cluster.
- GDAL GeoPackage and SpatiaLite drivers.
- CI runs the same tests against `postgis/postgis:16-3.4` on QGIS 3.40, 3.44 and 4.

**Tests:** `packages/mcp-for-qgis-host/tests/test_databases.py` (37 cases).

## Guards: expected vs observed

| Case | Expected | Observed |
| --- | --- | --- |
| `db.query` with `CREATE` / `DELETE` | refused before running | `not_read_only` |
| `db.query` calling `nextval()` (lexically a read) | server refuses | "cannot execute nextval() in a read-only transaction" |
| GeoPackage write through the read handle | file refuses | "attempt to write a readonly database" |
| `select pg_sleep(5)` with `timeout_s=0.5` | cancelled | "canceling statement due to statement timeout" |
| two statements in `db.query` | refused | `multiple_statements` |
| script: UPDATE 3 rows; DELETE 2 rows, `dry_run` | counts, then nothing changed | `[3, 2]`; row count unchanged (PG and GeoPackage) |
| script whose second statement fails | first statement rolled back | name unchanged; error says "rolled back" |
| `BEGIN; …; COMMIT` | refused | `transaction_control` |
| `DELETE` without WHERE, `TRUNCATE`, `DROP SCHEMA … CASCADE` | refused unless `allow_data_loss` | `data_loss`; a dry run is allowed and shows the counts |
| layer filter `1=1; drop table geo` | refused | `invalid_sql` |
| overwrite a table a project layer shows | refused | `output_in_use` |
| re-import into an existing table | refused | `already_exists` |
| PostgreSQL view without a key column | QGIS cannot open it ("no reason given") | key `id` picked after a uniqueness and NOT NULL check, `view_key_guessed` |

## Units

| SQL | Expected | Observed |
| --- | --- | --- |
| `ST_Area(ST_Buffer(g, 1))` on EPSG:4326 | degrees: critical | `degrees_in_sql` critical (56.19 "square degrees"; geography gives 56,122,086 m²) |
| `ST_Area(ST_Buffer(g::geography, 1000))`, 20 points | metric, 20π km² | 6.28 × 10⁷ m², no warning |
| `ST_Area(ST_Transform(geom, 4326))` on a UTM table | degrees: critical | 0.154 for a 1,642 km² catchment, which led to the target-SRID check; now critical |
| `ST_Area(ST_Buffer(ST_Transform(g, 32644), 100))` on a 4326 table | metric | no warning |

## Geometry checks (`db.describe`, `check_geometry`)

| Data | Observed |
| --- | --- |
| PG table: bow-tie polygon (32644), point (4326), NULL | invalid 1 ("Self-intersection"), nulls 1, srids [4326, 32644] → `mixed_srid` critical |
| GeoPackage: 6 polygons, 1 bow-tie | checked 6, invalid 1, `invalid_geometries` warning; extent exact |

## Credentials

- Saving a PG connection with a password stores an encrypted auth config. The settings file was
  read back: no password in it. The saved name reconnects, `current_user` is the role, and
  `disconnect` removes the auth config as well.
- A connection stored the legacy way, with its password in plain text, is reported as
  `plain_text_password` (warning). The URI shown is redacted.
- A layer opened with a session password is not portable in `processing.plan`. The password
  is absent from the plan.
- `redact`:
  - `password='s3cr et'` becomes `password=REDACTED`;
  - a PG `key='gid'` is kept;
  - a URL `?key=` is redacted.

## Real data: Mandakini catchment through PostGIS

The hydrology benchmark outputs (`b_cat.gpkg`, `b_streams.gpkg`, `b_paths.gpkg`, UTM 44N) were
imported with `db.import_layer`:

| Table | Rows imported (source) | Primary key | Spatial index |
| --- | --- | --- | --- |
| catchment | 2 (2) | yes | yes |
| streams | 1,016 (1,016) | yes | yes |
| flow_paths | 4 (4) | yes | yes |

**Catchment area at Rudraprayag**

| Source | Area |
| --- | --- |
| Hydrology tool (stored attribute) | 1,642.17 km² |
| PostGIS planar `ST_Area` | 1,642.17 km² |
| PostGIS ellipsoidal (geography) | 1,642.08 km² |
| Upstream outlet | 895.33 km² (both) |

**Streams by order:** 510 / 229 / 130 / 91 / 49 / 7 links for orders 1–6, total 1,100.4 km.

**Longest flow path:** 85.2 km, with a 5,774 m drop. Returned as a geometry summary of 2,413
vertices, not raw WKT.

**Round trip:** a query layer (`strahler >= 5`, key `id`) exported to GeoPackage with 56
features, matching its source.

**Clean-up:** `DROP SCHEMA mandakini CASCADE` was refused without `allow_data_loss`, and
applied with it. The project layer on that schema was reloaded.

## Not tested

- SQL Server, Oracle and SAP HANA: no servers were available. These results carry
  `untested_database`, and their read-only check is lexical (`read_only_lexical`).
- Oracle is not compiled into the QGIS builds used. `db.connections` reports it as
  unavailable.
