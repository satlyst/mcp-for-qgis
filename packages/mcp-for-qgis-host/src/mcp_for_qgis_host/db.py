# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Spatial databases through QGIS's connection API: connect, list, query, write, import.

Design and measurements: ``docs/research/database-toolset-research.md`` (ADR-0019).

Guarantees per database:

- **PostgreSQL/PostGIS.** Reads run with ``SET TRANSACTION READ ONLY`` and a
  ``statement_timeout`` in the same ``PQexec``, so the server refuses any write. The user's
  text is never spliced into that script: it travels as a dollar-quoted string with a random
  tag and the server opens it as a cursor (reads) or runs it with ``EXECUTE`` in a ``DO``
  block (scripts). The server therefore parses it on its own: a read must be exactly one
  statement that returns rows, and no statement can COMMIT, so the guarantee does not rest
  on MCP for QGIS's lexer agreeing with the server. A script is one implicit transaction, with
  rows affected read per statement. A dry run raises at the end, so everything rolls back
  (except sequences, which PostgreSQL never rolls back).

  A read-only transaction does not stop functions that act outside it (``dblink``, server
  files, ``set_config``, advisory locks, ``pg_terminate_backend``...). Reads refuse those by
  name: in the text, in the plan the server makes of it (which shows what views and inlined
  SQL functions call) and in the bodies of the user-defined functions the plan calls
  (:func:`_pg_guard_read`).

  Protected layers: while a script runs, the server is asked after every statement whether
  a table that a protected layer reads has changed (its row counters for this transaction,
  its file, its definition); if so the script is rolled back. That sees writes through
  views, rules, triggers, functions, cascades and partitions (:func:`_pg_watch`).
- **GeoPackage, SpatiaLite.** Reads go through a read-only GDAL file handle; writes run in a
  GDAL transaction, after the write policy has been asked about the database file (allowed
  folders, protected layers), about files named by ``VACUUM INTO`` and ``ATTACH`` and about
  the data sources of VirtualOGR tables the database already holds. Protection is per file:
  no statement may write a file a protected layer reads, by whatever route.
- **SQL Server, Oracle, SAP HANA.** The same QGIS API, but read-only and the protected
  tables are checked from the SQL text only and atomicity is up to the server. Results say
  so, and say what the text check covers. These were not tested against real servers.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from mcp_for_qgis_host import refs, sqltext
from mcp_for_qgis_host.describe import redact
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

Kind = Literal["postgres", "geopackage", "spatialite", "mssql", "oracle", "hana"]
GeometryOut = Literal["summary", "wkt", "none"]


@dataclass(frozen=True)
class Spec:
    """One kind of database: QGIS provider, SQL dialect, default schema."""

    kind: str
    provider: str
    label: str
    dialect: sqltext.Dialect
    file: bool = False
    schema: str = ""
    tested: bool = True


SPECS: dict[str, Spec] = {
    "postgres": Spec("postgres", "postgres", "PostgreSQL/PostGIS", "postgres", schema="public"),
    "geopackage": Spec("geopackage", "ogr", "GeoPackage", "sqlite", file=True),
    "spatialite": Spec("spatialite", "spatialite", "SpatiaLite", "sqlite", file=True),
    "mssql": Spec("mssql", "mssql", "Microsoft SQL Server", "mssql", schema="dbo", tested=False),
    "oracle": Spec("oracle", "oracle", "Oracle Spatial", "oracle", tested=False),
    "hana": Spec("hana", "hana", "SAP HANA", "hana", tested=False),
}
PG_SYSTEM_SCHEMAS = {
    "information_schema",
    "pg_catalog",
    "pg_toast",
    "topology",
    "tiger",
    "tiger_data",
}
SYSTEM_TABLES = re.compile(
    r"(?i)^(spatial_ref_sys(_aux|_all)?|geometry_columns(_\w+)?|geography_columns|"
    r"raster_columns|raster_overviews|views_geometry_columns(_\w+)?|"
    r"virts_geometry_columns(_\w+)?|sql_statements_log|spatialite_history|sqlite_\w+|"
    r"spatialindex|elementarygeometries|knn2?|data_licenses|idx_\w+_\w+|gpkg_\w+|rtree_\w+|"
    r"layer_styles|layer_params|vector_layers(_\w+)?|iso_metadata\w*|ogr_\w+|"
    r"\w+_(rowid|node|parent))$"
)
BIG_TABLE = 10_000
MAX_ROWS = 1000
WKT_CHARS = 4000
DRY_RUN = "mcp-for-qgis-dry-run"
#: Session connections: name -> (kind, uri with secrets, path). Never returned to the agent.
_SESSION: dict[str, tuple[str, str, str | None]] = {}


# ----------------------------------------------------------------------------------------
# Connections
# ----------------------------------------------------------------------------------------


@dataclass
class Conn:
    """An open connection.

    Args:
        name: Saved, session or file name.
        spec: Kind of database.
        qconn: ``QgsAbstractDatabaseProviderConnection``.
        uri: Full URI, possibly with a password: never shown (use ``safe_uri``).
        path: File of a GeoPackage/SpatiaLite database.
        saved: Stored in the QGIS profile.
    """

    name: str
    spec: Spec
    qconn: Any
    uri: str
    path: str | None = None
    saved: bool = False

    @property
    def safe_uri(self) -> str:
        """The URI with secrets hidden."""
        return redact(self.uri)


def _metadata(spec: Spec) -> Any:
    from qgis.core import QgsProviderRegistry

    md = QgsProviderRegistry.instance().providerMetadata(spec.provider)
    if md is None:
        raise ToolError(
            f"This QGIS build has no {spec.label} provider ('{spec.provider}').",
            code="provider_unavailable",
            hint="Install a QGIS build with it (Oracle needs the Oracle Instant Client at build "
            "time), or use another database. db.connections lists what is available.",
        )
    return md


def available_kinds() -> dict[str, bool]:
    """Which database kinds this QGIS build can open."""
    from qgis.core import QgsProviderRegistry

    reg = QgsProviderRegistry.instance()
    return {k: reg.providerMetadata(s.provider) is not None for k, s in SPECS.items()}


def file_kind(path: str) -> str:
    """``geopackage`` or ``spatialite`` for an existing database file, from its contents.

    Read from the SQLite header and catalog, not through GDAL: GDAL will not open an empty
    GeoPackage read-only ("not recognized").

    Raises:
        ToolError: Not a GeoPackage or SpatiaLite database.
    """
    import sqlite3

    try:
        with open(path, "rb") as fh:
            head = fh.read(100)
    except OSError as e:
        raise ToolError(f"'{path}' cannot be read: {e}", code="open_failed") from e
    if head[:16] == b"SQLite format 3\x00":
        if head[68:72] in (b"GPKG", b"GP10", b"GP11"):
            return "geopackage"
        try:
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
                names = {
                    r[0].lower()
                    for r in c.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                    )
                }
        except sqlite3.Error:
            names = set()
        if "gpkg_contents" in names:
            return "geopackage"
        if {"spatial_ref_sys", "geometry_columns"} <= names:
            return "spatialite"
    raise ToolError(
        f"'{path}' is not a GeoPackage or SpatiaLite database.",
        code="not_a_database",
        hint="Open other files with layers.add; plain SQLite files need SpatiaLite metadata.",
    )


def resolve(ref: str, kind: str | None = None) -> Conn:
    """Open a connection by session name, saved name or database file path.

    Raises:
        ToolError: ``not_found`` (listing connections), ``ambiguous_connection`` or a
            connection failure.
    """
    if ref in _SESSION:
        k, uri, path = _SESSION[ref]
        if kind is None or kind == k:
            return _open(ref, SPECS[k], uri, path, saved=False)
    if os.path.isabs(ref):
        from mcp_for_qgis_host.paths import existing_file

        p = str(existing_file(ref, "database file"))
        k = kind or file_kind(p)
        return _open(Path(p).name, SPECS[k], _file_uri(SPECS[k], p), p, saved=False)
    hits = []
    for k, spec in SPECS.items():
        if kind not in (None, k):
            continue
        md = _try_metadata(spec)
        if md is None:
            continue
        try:
            names = md.connections(False)
        except Exception:  # noqa: S112 - a provider without saved connections
            continue
        if ref in names:
            hits.append((k, names[ref]))
    if len(hits) > 1:
        kinds = [k for k, _ in hits]
        raise ToolError(
            f"Saved connections named '{ref}' exist for {', '.join(kinds)}.",
            code="ambiguous_connection",
            hint="Pass kind to choose one.",
            details={"kinds": kinds},
        )
    if hits:
        k, qconn = hits[0]
        uri = qconn.uri()
        path = uri if SPECS[k].file else None
        if k == "spatialite":
            path = _uri_database(uri)
        return Conn(ref, SPECS[k], qconn, uri, path, saved=True)
    known = sorted(_SESSION) + [c["name"] for c in list_saved()]
    raise ToolError(
        f"No database connection named '{ref}'.",
        code="not_found",
        hint=(f"Connections: {', '.join(known[:30])}. " if known else "")
        + "Open one with db.connect, or pass a .gpkg/.sqlite path.",
        details={"connections": known[:100]},
    )


def _try_metadata(spec: Spec) -> Any:
    from qgis.core import QgsProviderRegistry

    return QgsProviderRegistry.instance().providerMetadata(spec.provider)


def _uri_database(uri: str) -> str:
    from qgis.core import QgsDataSourceUri

    return str(QgsDataSourceUri(uri).database())


def _file_uri(spec: Spec, path: str) -> str:
    if spec.kind == "spatialite":
        from qgis.core import QgsDataSourceUri

        u = QgsDataSourceUri()
        u.setDatabase(path)
        return str(u.uri(False))
    return path


def _open(name: str, spec: Spec, uri: str, path: str | None, *, saved: bool) -> Conn:
    from qgis.core import QgsProviderConnectionException

    md = _metadata(spec)
    try:
        qconn = md.createConnection(uri, {})
    except QgsProviderConnectionException as e:
        raise ToolError(
            f"Could not open the {spec.label} connection: {_clean_error(str(e))}",
            code="connect_failed",
        ) from e
    return Conn(name, spec, qconn, uri, path, saved=saved)


def list_saved() -> list[dict[str, Any]]:
    """Saved connections of every available provider (no secrets)."""
    from qgis.core import QgsDataSourceUri

    out = []
    for k, spec in SPECS.items():
        md = _try_metadata(spec)
        if md is None:
            continue
        try:
            conns = md.connections(False)
        except Exception:  # noqa: S112
            continue
        for name, qconn in conns.items():
            uri = qconn.uri()
            u = QgsDataSourceUri(uri)
            if u.authConfigId():
                auth = "auth_config"
            elif u.service():
                auth = "service"
            elif u.password() or _stored_password(k, name):
                auth = "plain_text_password"
            elif spec.file:
                auth = "file"
            else:
                auth = "none (.pgpass, trust or Kerberos)" if k == "postgres" else "none"
            out.append({"name": name, "kind": k, "saved": True, "auth": auth, "uri": redact(uri)})
    return out


#: Settings groups where QGIS keeps saved connections (``<group>/connections/<name>/...``).
SETTINGS_GROUPS = {"postgres": "PostgreSQL", "mssql": "MSSQL", "oracle": "Oracle", "hana": "HANA"}


def _stored_password(kind: str, name: str) -> bool:
    """A password saved in the settings file in plain text.

    ``store()`` writes the URI's password to the settings file even when the connection's
    ``savePassword`` option is off; the URI then hides it. So the file is read directly.
    """
    from qgis.core import QgsSettings

    group = SETTINGS_GROUPS.get(kind)
    if group is None:
        return False
    value = QgsSettings().value(f"{group}/connections/{name}/password", "")
    return bool(value)


@dataclass
class ConnectionInfo:
    """A database connection that answered.

    Args:
        name: Name to pass as ``connection`` to the other db tools.
        kind: postgres, geopackage, spatialite, mssql, oracle or hana.
        saved: Saved in the QGIS profile (also visible in QGIS Desktop and to Processing).
        auth: How it authenticates: auth_config (encrypted), service, session_password (kept
            in memory only), plain_text_password (saved unencrypted), file, none.
        server: Server or library version.
        user: User name the database sees.
        database: Database name or file.
        spatial: PostGIS / SpatiaLite version, or None if the database is not spatial.
        read_only: The server only accepts reads (replica or default_transaction_read_only).
        uri: Connection URI with secrets hidden.
        tested: MCP for QGIS has been tested against this kind of database.
    """

    name: str
    kind: str
    saved: bool
    auth: str
    server: str | None
    user: str | None
    database: str | None
    spatial: str | None
    read_only: bool | None
    uri: str
    tested: bool


def connect(
    kind: Kind,
    *,
    name: str | None,
    host: str | None,
    port: int | None,
    database: str | None,
    user: str | None,
    password: str | None,
    password_env: str | None,
    service: str | None,
    authcfg: str | None,
    sslmode: str | None,
    driver: str | None,
    path: str | None,
    create: bool,
    save: bool,
    overwrite: bool,
) -> ToolResult[ConnectionInfo]:
    """Open, test and optionally save a connection (see ``db.connect``)."""
    from qgis.core import QgsDataSourceUri

    spec = SPECS[kind]
    _metadata(spec)
    result: ToolResult[ConnectionInfo] = ToolResult()
    if password and password_env:
        raise ToolError("Give password or password_env, not both.", code="invalid_arguments")
    if password_env:
        password = os.environ.get(password_env)
        if not password:
            raise ToolError(
                f"The environment variable {password_env} is not set in the QGIS host.",
                code="not_found",
                hint="Set it where MCP for QGIS is started, or use a service / .pgpass entry.",
            )
    elif password:
        result.warn(
            "password_in_conversation",
            "The password was sent through the conversation and stays in its history. Prefer "
            "a pg_service.conf service, ~/.pgpass, password_env, or a QGIS auth config.",
            Severity.INFO,
        )
    if spec.file:
        uri, file_path = _file_connection(spec, path, create=create, overwrite=overwrite)
        label = name or Path(file_path).name
    else:
        if path:
            raise ToolError(
                f"path is for file databases, not {spec.label}.", code="invalid_arguments"
            )
        u = QgsDataSourceUri()
        if service:
            u.setConnection(
                service,
                database or "",
                user or "",
                password or "",
                _sslmode(sslmode),
                authcfg or "",
            )
        else:
            if not host:
                raise ToolError(
                    f"{spec.label} needs host (or service).",
                    code="invalid_arguments",
                    hint="E.g. host='localhost', port=5432, database='gis'.",
                )
            u.setConnection(
                host,
                str(port or _default_port(kind)),
                database or "",
                user or "",
                password or "",
                _sslmode(sslmode),
                authcfg or "",
            )
        if driver:
            u.setParam("driver", driver)
        uri, file_path = str(u.uri(False)), None
        label = name or f"{kind}:{database or service or host}"
    conn = _open(label, spec, uri, file_path, saved=False)
    facts = probe(conn)
    _SESSION[label] = (kind, uri, file_path)
    stored = False
    auth = _auth_of(uri, spec)
    if save:
        auth = _save(conn, label, password=password, overwrite=overwrite)
        stored = True
    if kind == "postgres" and not facts.get("spatial"):
        result.warn(
            "no_postgis",
            "PostGIS is not installed in this database: geometry columns and spatial SQL are "
            "not available. A superuser or the database owner can run CREATE EXTENSION postgis.",
            Severity.WARNING,
        )
    if facts.get("read_only"):
        result.warn("read_only_server", "This server accepts reads only.", Severity.INFO)
    if facts.get("standard_strings") is False:
        result.warn(
            "backslash_strings",
            "This server has standard_conforming_strings = off: a backslash in a plain "
            "'...' string is an escape. SQL with a backslash before a quote in such a string "
            "is refused; write E'...' strings with explicit escapes.",
            Severity.WARNING,
        )
    if not spec.tested:
        result.warn(
            "untested_database",
            f"MCP for QGIS has not been tested against {spec.label}: read-only queries and "
            "protected tables are checked from the SQL text only and scripts may not be atomic. "
            "Checked: "
            f"{sqltext.LEXICAL_RULES[spec.dialect]}. Not seen: "
            f"{sqltext.LEXICAL_GAPS[spec.dialect]}. Use a read-only login for exploration.",
            Severity.INFO,
        )
    result.data = ConnectionInfo(
        name=label,
        kind=kind,
        saved=stored,
        auth=auth,
        server=facts.get("server"),
        user=facts.get("user"),
        database=facts.get("database") or file_path or database,
        spatial=facts.get("spatial"),
        read_only=facts.get("read_only"),
        uri=redact(uri),
        tested=spec.tested,
    )
    return result


def _default_port(kind: str) -> int:
    return {"postgres": 5432, "mssql": 1433, "oracle": 1521, "hana": 30015}.get(kind, 0)


def _sslmode(mode: str | None) -> Any:
    from qgis.core import QgsDataSourceUri

    from mcp_for_qgis_host.compat import enum

    if not mode:
        return enum(QgsDataSourceUri, "SslMode", "SslPrefer")
    return QgsDataSourceUri.decodeSslMode(mode)


def _auth_of(uri: str, spec: Spec) -> str:
    from qgis.core import QgsDataSourceUri

    u = QgsDataSourceUri(uri)
    if spec.file:
        return "file"
    if u.authConfigId():
        return "auth_config"
    if u.service():
        return "service"
    if u.password():
        return "session_password"
    return "none"


def _file_connection(
    spec: Spec, path: str | None, *, create: bool, overwrite: bool
) -> tuple[str, str]:
    from mcp_for_qgis_host.paths import existing_file, writable_target

    if not path:
        raise ToolError(f"{spec.label} needs path.", code="invalid_arguments")
    suffixes = (".gpkg",) if spec.kind == "geopackage" else (".sqlite", ".db", ".spatialite")
    if create:
        target = writable_target(
            path, suffixes=suffixes, overwrite=overwrite, what=f"{spec.label} database"
        )
        _create_file_db(spec, str(target))
        p = str(target)
    else:
        p = str(existing_file(path, f"{spec.label} database"))
        actual = file_kind(p)
        if actual != spec.kind:
            raise ToolError(
                f"'{p}' is a {SPECS[actual].label} database, not {spec.label}.",
                code="invalid_arguments",
                hint=f"Use kind='{actual}'.",
            )
    return _file_uri(spec, p), p


def _create_file_db(spec: Spec, path: str) -> None:
    from osgeo import ogr

    if os.path.exists(path):
        os.remove(path)
    if spec.kind == "geopackage":
        ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
    else:
        ds = ogr.GetDriverByName("SQLite").CreateDataSource(path, options=["SPATIALITE=YES"])
    if ds is None:
        raise ToolError(f"GDAL could not create '{path}'.", code="create_failed")
    ds = None


def probe(conn: Conn) -> dict[str, Any]:
    """Test the connection; return server facts.

    Raises:
        ToolError: ``connect_failed`` with the server's reason (secrets hidden).
    """
    kind = conn.spec.kind
    try:
        if kind == "postgres":
            row = run_rows(
                conn,
                "SELECT version(), current_user, current_database(), "
                "(SELECT extversion FROM pg_extension WHERE extname = 'postgis'), "
                "current_setting('default_transaction_read_only') = 'on' OR "
                "pg_is_in_recovery(), current_setting('standard_conforming_strings')",
            )[0]
            return {
                "server": str(row[0]).split(",")[0],
                "user": row[1],
                "database": row[2],
                "spatial": _none(row[3]) and f"PostGIS {row[3]}",
                "read_only": bool(row[4]),
                "standard_strings": str(row[5]).lower() == "on",
            }
        if conn.spec.file:
            return _file_facts(conn)
        conn.qconn.schemas() if _cap(conn.qconn, "Schemas") else conn.qconn.tables("")
        return {"server": conn.spec.label}
    except ToolError as e:
        raise ToolError(
            f"Could not connect to {conn.spec.label}: {e.message}",
            code="connect_failed",
            hint=_connect_hint(conn.spec),
        ) from e


def _file_facts(conn: Conn) -> dict[str, Any]:
    import sqlite3

    path = str(conn.path)
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
            version = c.execute("SELECT sqlite_version()").fetchone()[0]
    except sqlite3.Error as e:
        raise ToolError(f"'{path}' cannot be read as SQLite: {e}", code="open_failed") from e
    spatial = "GeoPackage"
    if conn.spec.kind == "spatialite":
        try:
            _cols, rows, _ = _gdal_read(conn, "SELECT spatialite_version()", 0, 1)
            spatial = f"SpatiaLite {rows[0][0]}" if rows else "SpatiaLite"
        except ToolError:
            spatial = "SpatiaLite"
    return {
        "server": f"SQLite {version}",
        "user": None,
        "database": path,
        "spatial": spatial,
        "read_only": not os.access(path, os.W_OK),
    }


def _none(v: Any) -> Any:
    from qgis.core import NULL

    return None if v is None or v == NULL else v


def _connect_hint(spec: Spec) -> str:
    if spec.kind == "postgres":
        return (
            "Check host, port, database and that the server accepts this user (pg_hba.conf). "
            "Passwords can come from ~/.pgpass, a pg_service.conf service, password_env or "
            "a QGIS auth config."
        )
    if spec.kind == "mssql":
        return "Check the server, database and that an ODBC driver for SQL Server is installed."
    return "Check the connection details."


def _save(conn: Conn, name: str, *, password: str | None, overwrite: bool) -> str:
    """Store the connection in the QGIS profile; a password only as an encrypted auth config.

    ``QgsAbstractProviderConnection.store`` writes a password found in the URI to the
    settings file in plain text (verified on QGIS 3.44), so it is moved into the auth
    database first.
    """
    from qgis.core import QgsApplication, QgsAuthMethodConfig, QgsDataSourceUri

    md = _metadata(conn.spec)
    if name in md.connections(False) and not overwrite:
        raise ToolError(
            f"A saved {conn.spec.label} connection named '{name}' exists.",
            code="already_exists",
            hint="Choose another name, or pass overwrite=true to replace it.",
        )
    uri = conn.uri
    auth = _auth_of(uri, conn.spec)
    if not conn.spec.file:
        u = QgsDataSourceUri(uri)
        if u.password():
            am = QgsApplication.authManager()
            cfg = QgsAuthMethodConfig("Basic")
            cfg.setName(f"MCP for QGIS: {name}")
            cfg.setConfig("username", u.username())
            cfg.setConfig("password", password or u.password())
            ok = (not am.isDisabled()) and bool(am.storeAuthenticationConfig(cfg)[0])
            if not ok or not cfg.id():
                raise ToolError(
                    "The password could not be saved encrypted: the QGIS auth database is "
                    "locked (no master password available to this QGIS process).",
                    code="cannot_store_password",
                    hint="Save without the password and use ~/.pgpass or a pg_service.conf "
                    "service, set QGIS_AUTH_PASSWORD_FILE for the host, or create the auth "
                    "config in QGIS Desktop and pass authcfg.",
                )
            u.setPassword("")
            u.setUsername("")
            u.setAuthConfigId(cfg.id())
            uri = str(u.uri(False))
            auth = "auth_config"
    qconn = md.createConnection(uri, {})
    qconn.store(name)
    stored = md.connections(False).get(name)
    if stored is None or QgsDataSourceUri(stored.uri()).password():
        raise ToolError("QGIS did not save the connection as expected.", code="save_failed")
    _SESSION[name] = (conn.spec.kind, uri, conn.path)
    return auth


def forget(name: str, kind: str | None) -> dict[str, Any]:
    """Delete a saved or session connection (and the auth config MCP for QGIS made for it)."""
    from qgis.core import QgsApplication, QgsDataSourceUri

    removed: list[str] = []
    if name in _SESSION and kind in (None, _SESSION[name][0]):
        del _SESSION[name]
        removed.append("session")
    for k, spec in SPECS.items():
        if kind not in (None, k):
            continue
        md = _try_metadata(spec)
        if md is None or name not in md.connections(False):
            continue
        cfg_id = QgsDataSourceUri(md.connections(False)[name].uri()).authConfigId()
        md.deleteConnection(name)
        removed.append(f"saved {k} connection")
        am = QgsApplication.authManager()
        if cfg_id and cfg_id in am.configIds():
            cfg = _auth_config(am, cfg_id)
            if cfg is not None and cfg.name() == f"MCP for QGIS: {name}":
                am.removeAuthenticationConfig(cfg_id)
                removed.append("its auth config")
    if not removed:
        raise ToolError(f"No connection named '{name}'.", code="not_found")
    return {"name": name, "removed": removed}


def _auth_config(am: Any, cfg_id: str) -> Any:
    from qgis.core import QgsAuthMethodConfig

    cfg = QgsAuthMethodConfig()
    ok = am.loadAuthenticationConfig(cfg_id, cfg, False)
    return cfg if ok else None


# ----------------------------------------------------------------------------------------
# Running SQL
# ----------------------------------------------------------------------------------------


def _clean_error(message: str) -> str:
    """The server's error without QGIS's echo of the whole SQL text; secrets hidden."""
    m = re.search(r"\[((?:ERROR|FATAL|WARNING):.*?)\]?\s*$", message, re.S)
    text = " ".join((m.group(1) if m else message).split())
    return redact(_OWN_BLOCK.sub("", text))[:1500]


#: Where an error happened inside the DO block MCP for QGIS wraps user SQL in: noise to the reader.
_OWN_BLOCK = re.compile(
    r"\s*(?:CONTEXT:\s+)?PL/pgSQL function inline_code_block line \d+ at (?:OPEN|EXECUTE)\s*$"
)


def run_rows(conn: Conn, sql: str) -> list[list[Any]]:
    """Rows of ``sql`` through the QGIS connection (no limit: catalog queries only).

    Raises:
        ToolError: ``sql_error`` with the server's message.
    """
    from qgis.core import QgsProviderConnectionException

    try:
        return list(conn.qconn.executeSql(sql))
    except QgsProviderConnectionException as e:
        raise ToolError(_clean_error(str(e)), code="sql_error") from e


def _timeout_ms(timeout_s: float) -> int:
    """A statement_timeout in ms, never 0 (which would switch the timeout off)."""
    try:
        ms = int(float(timeout_s) * 1000)
    except (TypeError, ValueError, OverflowError):
        ms = 60_000
    return max(1, min(ms, 86_400_000))


def _pg_read(conn: Conn, sql: str, timeout_s: float) -> str:
    """Read-only script around SQL that MCP for QGIS wrote itself (catalog queries).

    Never for user text: that goes through :func:`_pg_user_read`.
    """
    return (
        f"SET TRANSACTION READ ONLY; SET LOCAL statement_timeout = {_timeout_ms(timeout_s)}; {sql}"
    )


def _tag(sql: str, role: str) -> str:
    """A dollar-quote tag that ``sql`` does not contain, so nothing in it can close the quote."""
    while True:
        tag = f"$mcp_for_qgis_{role}_{secrets.token_hex(16)}$"
        if tag[1:-1] not in sql:
            return tag


def _pg_user_read(sql: str, timeout_s: float, *, offset: int, limit: int) -> str:
    """A script that runs untrusted ``sql`` as exactly one read-only statement returning rows.

    The text is not spliced into the script. It is a dollar-quoted string with a random tag,
    which the server opens as a cursor (``OPEN ... FOR EXECUTE``). So the server parses it on
    its own and refuses anything but one statement that returns rows ("cannot open
    multi-query plan as cursor"): no ``)`` or ``;`` in it can close a wrapper and no COMMIT in
    it can end the read-only transaction, however MCP for QGIS's lexer read the text. Paging moves
    the cursor instead of wrapping the query in ``LIMIT``.
    """
    block, quote = _tag(sql, "do"), _tag(sql, "q")
    move = f"MOVE FORWARD {int(offset)} FROM _mcp_for_qgis_c; " if offset else ""
    return (
        f"SET TRANSACTION READ ONLY; SET LOCAL statement_timeout = {_timeout_ms(timeout_s)}; "
        f"DO {block} DECLARE c refcursor := '_mcp_for_qgis_c'; BEGIN OPEN c NO SCROLL FOR EXECUTE "
        f"{quote}{sql}\n{quote}; END {block}; "
        f"{move}FETCH FORWARD {int(limit)} FROM _mcp_for_qgis_c"
    )


def _pg_run_read(
    conn: Conn, sql: str, timeout_s: float, *, offset: int, limit: int
) -> tuple[list[str], list[list[Any]]]:
    """Columns and rows of one read-only user statement, as the server parsed it.

    Raises:
        ToolError: ``multiple_statements`` or ``not_read_only`` when the server found more
            than one statement or one that returns no rows; ``sql_error`` otherwise.
    """
    script = _pg_user_read(sql, timeout_s, offset=offset, limit=limit)
    try:
        return _exec_with_columns(conn, script)
    except ToolError as e:
        if "cannot open multi-query plan as cursor" in e.message:
            raise ToolError(
                "The server found more than one statement in the SQL; reads run exactly one.",
                code="multiple_statements",
                hint="Send them one at a time, or use db.execute for a script.",
            ) from e
        if re.search(r"cannot open .+ query as cursor", e.message):
            raise ToolError(
                f"The server does not read this as a statement that returns rows: {e.message}",
                code="not_read_only",
                hint="Use db.execute for statements that change data or structure.",
            ) from e
        raise


def _gdal_open(conn: Conn, *, update: bool) -> Any:
    from osgeo import gdal

    flags = gdal.OF_VECTOR | (gdal.OF_UPDATE if update else gdal.OF_READONLY)
    try:
        ds = gdal.OpenEx(str(conn.path), flags)
    except RuntimeError as e:
        raise ToolError(f"GDAL could not open '{conn.path}': {e}", code="open_failed") from e
    if ds is None:
        raise ToolError(f"GDAL could not open '{conn.path}'.", code="open_failed")
    return ds


def _gdal_read(
    conn: Conn,
    sql: str,
    offset: int,
    limit: int,
    geometry: GeometryOut = "summary",
    *,
    timeout_s: float | None = None,
) -> tuple[list[str], list[list[Any]], bool]:
    """Run ``sql`` on a read-only GDAL handle: (columns, rows, more).

    GDAL does not expose SQLite's interrupt or progress handler, so ``timeout_s`` is checked
    between rows: it stops a long walk through a big result (or a big ``offset``), not one
    long step inside SQLite such as an aggregate over a huge join.

    Raises:
        ToolError: ``sql_error``, or ``timeout``.
    """
    from osgeo import gdal

    deadline = None if timeout_s is None else time.monotonic() + max(float(timeout_s), 0.001)
    ds = _gdal_open(conn, update=False)
    gdal.UseExceptions()
    try:
        lyr = ds.ExecuteSQL(sql)
    except RuntimeError as e:
        raise ToolError(_clean_gdal(str(e)), code="sql_error") from e
    if lyr is None:
        return [], [], False
    try:
        defn = lyr.GetLayerDefn()
        cols = [defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())]
        has_geom = defn.GetGeomFieldCount() > 0
        srid = None
        if has_geom:
            cols.append(lyr.GetGeometryColumn() or "geometry")
            srs = lyr.GetSpatialRef()
            code = srs.GetAuthorityCode(None) if srs is not None else None
            srid = int(code) if code and code.isdigit() else None
        rows: list[list[Any]] = []
        more = False
        for k, feat in enumerate(lyr):
            if deadline is not None and k % 256 == 0 and time.monotonic() > deadline:
                raise ToolError(
                    f"The query was stopped after {timeout_s:g} s ({k:,} rows read).",
                    code="timeout",
                    hint="Narrow it with WHERE, or raise timeout_s.",
                )
            if k < offset:
                continue
            if len(rows) == limit:
                more = True
                break
            row = [jsonable(feat.GetField(i)) for i in range(defn.GetFieldCount())]
            if has_geom:
                row.append(_ogr_geometry(feat.GetGeometryRef(), srid, geometry))
            rows.append(row)
        return cols, rows, more
    finally:
        ds.ReleaseResultSet(lyr)


def _clean_gdal(message: str) -> str:
    return " ".join(message.replace("In ExecuteSQL(): ", "").split())[:1500]


@dataclass
class QueryResult:
    """Rows of one read-only statement.

    Args:
        columns: Column names.
        rows: Values per row; geometries as ``{type, srid, bbox, wkt?}`` summaries (``summary``),
            WKT strings (``wkt``) or omitted (``none``).
        row_count: Rows in this page.
        offset: Rows skipped.
        more: More rows follow: continue with ``offset + row_count``.
        read_only: How read-only was enforced: ``transaction`` (the server refused writes),
            ``read_only_file`` (GDAL read-only handle) or ``lexical`` (SQL text checked only).
        elapsed_ms: Run time.
    """

    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    offset: int
    more: bool
    read_only: str
    elapsed_ms: int


def query(
    conn: Conn, sql: str, *, limit: int, offset: int, geometry: GeometryOut, timeout_s: float
) -> ToolResult[QueryResult]:
    """Run one read-only statement (see ``db.query``)."""
    result: ToolResult[QueryResult] = ToolResult()
    stmt = _single_statement(conn, sql, purpose="query")
    if not stmt.reads_only:
        raise ToolError(
            "db.query runs read-only statements; this one "
            + (f"is not: {stmt.why_not_read}." if stmt.why_not_read else _not_a_read(conn, stmt)),
            code="not_read_only",
            hint="Use db.execute for INSERT/UPDATE/DELETE/DDL (it can do a dry run first).",
        )
    limit = max(1, min(int(limit), MAX_ROWS))
    offset = max(0, int(offset))
    t0 = time.monotonic()
    kind = conn.spec.kind
    if kind == "postgres":
        _pg_guard_read(conn, stmt, timeout_s, purpose="db.query")
        cols, raw = _pg_run_read(conn, stmt.text, timeout_s, offset=offset, limit=limit + 1)
        more = len(raw) > limit
        rows = [[_value(v, geometry) for v in r] for r in raw[:limit]]
        enforced = "transaction"
    elif conn.spec.file:
        cols, rows, more = _gdal_read(conn, stmt.text, offset, limit, geometry, timeout_s=timeout_s)
        enforced = "read_only_file"
    else:
        cols, rows, more = _iter_query(conn, stmt.text, offset, limit, geometry)
        enforced = "lexical"
        result.warn(
            "read_only_lexical",
            f"{conn.spec.label}: the statement was checked as read-only from its text only; "
            f"the server did not enforce it. Checked: {sqltext.LEXICAL_RULES[conn.spec.dialect]}. "
            f"Not seen: {sqltext.LEXICAL_GAPS[conn.spec.dialect]}. Use a read-only login for "
            "exploration.",
            Severity.INFO,
        )
    units_check(conn, stmt, result)
    if more:
        result.complete = False
    result.data = QueryResult(
        cols, rows, len(rows), offset, more, enforced, int((time.monotonic() - t0) * 1000)
    )
    return result


def _not_a_read(conn: Conn, stmt: sqltext.Statement) -> str:
    """Why a statement is not accepted as a read, for the error message."""
    lexical = conn.spec.dialect in sqltext.LEXICAL_DIALECTS
    if lexical and stmt.verb not in sqltext.LEXICAL_READ_VERBS:
        return (
            f"starts with {stmt.verb.upper()}; on {conn.spec.label}, where only the SQL text "
            "can be checked, a read starts with SELECT or WITH."
        )
    return f"({stmt.verb.upper()}) can change data."


def _split(conn: Conn, sql: str) -> list[sqltext.Statement]:
    """The statements of ``sql``, classified.

    Raises:
        ToolError: ``invalid_sql`` for text the lexer refuses (unterminated or ambiguous
            quoting, unbalanced parentheses, a NUL) and for an empty script.
    """
    try:
        parts = sqltext.split_statements(sql, conn.spec.dialect)
        stmts = [sqltext.classify(p, conn.spec.dialect) for p in parts]
    except (sqltext.SqlLexError, ValueError) as e:
        raise ToolError(f"The SQL could not be read: {e}", code="invalid_sql") from e
    if not stmts:
        raise ToolError("The SQL is empty.", code="invalid_sql")
    return stmts


def _single_statement(conn: Conn, sql: str, *, purpose: str) -> sqltext.Statement:
    """The one statement of a read (``db.query``, a query layer).

    Besides splitting, it refuses what has no place in a single read: a semicolon inside
    parentheses and transaction control words outside strings.
    """
    stmts = _split(conn, sql)
    inner = [
        t
        for t in sqltext.tokenize(stmts[0].text, conn.spec.dialect)
        if t.kind == "punct" and t.text == ";"
    ]
    if len(stmts) > 1 or inner:
        raise ToolError(
            f"db.{purpose} runs one statement; got {max(len(stmts), 2)}.",
            code="multiple_statements",
            hint="Send them one at a time, or use db.execute for a script.",
        )
    stmt = stmts[0]
    if stmt.batch:
        raise ToolError(
            f"db.{purpose} runs one statement; this text has a second SELECT that no UNION, "
            f"EXCEPT or INTERSECT joins to the first, which {conn.spec.label} runs as "
            "another statement.",
            code="multiple_statements",
            hint="Send the statements one at a time, or join them with UNION ALL.",
        )
    if stmt.transaction_control:
        raise ToolError(
            f"db.{purpose} runs inside its own read-only transaction; the SQL has transaction "
            "control words (COMMIT, ROLLBACK, SAVEPOINT, START TRANSACTION, SET TRANSACTION...).",
            code="transaction_control",
            hint='If one of them is a column or table name, put it in double quotes ("commit").',
        )
    _refuse_file_escapes(conn, stmt)
    return stmt


#: SQL that reaches other files from inside a SQLite database through GDAL: a VirtualOGR
#: table opens any data source for update, wherever it is.
_FILE_ESCAPES = {"virtualogr", "ogr_datasource_load_layers", "load_extension"}


def _refuse_file_escapes(conn: Conn, stmt: sqltext.Statement) -> None:
    """Refuse GeoPackage/SpatiaLite SQL that opens other files behind the write policy's back."""
    if not conn.spec.file:
        return
    used = sorted(
        {
            t.low
            for t in sqltext.tokenize(stmt.text, conn.spec.dialect)
            if t.kind in ("word", "ident", "string") and t.low in _FILE_ESCAPES
        }
    )
    if used:
        raise ToolError(
            f"{', '.join(used)} opens other files from inside the database, outside the "
            "write policy; it is not available here.",
            code="not_allowed",
            hint="Load other files with layers.add and write them with db.import_layer or "
            "layers.export.",
        )


# ----------------------------------------------------------------------------------------
# PostgreSQL: side effects a read-only transaction does not stop
# ----------------------------------------------------------------------------------------

#: How deep the bodies of user-defined functions are followed (a calls b calls c).
FUNCTION_DEPTH = 3
_CALL = re.compile(r"(?<![\w$.])\"?([A-Za-z_][\w$]*)\"?\s*\(")


def _side_effect(name: str, purpose: str, *, via: str = "") -> ToolError:
    """The refusal for a side-effecting function: what, why, and what to do instead."""
    why = sqltext.pg_side_effect(name) or ""
    hint = sqltext.PG_ALTERNATIVES.get(why, "")
    if purpose == "db.query":
        hint += (
            " If the effect is intended, run the statement with db.execute, the tool for changes."
        )
    else:
        hint += " A layer's query or filter is run again on every redraw: it must only read."
    return ToolError(
        f"{purpose} refused {name}(){via}: it {why}. A read-only transaction does not stop it.",
        code="side_effect",
        hint=hint.strip(),
        details={"function": name},
    )


def _text_calls(text: str) -> tuple[set[str], set[str]]:
    """Function names called in ``text`` (SQL, a plan expression or a function body).

    Returns the names in the text itself and those in string literals that read as
    statements (dynamic SQL). Text the lexer cannot read (a PL/Python body) is searched
    with a pattern instead.
    """
    try:
        toks = sqltext.tokenize(text, "postgres")
    except sqltext.SqlLexError:
        return {m.lower() for m in _CALL.findall(text)}, set()
    inner: set[str] = set()
    for sub in sqltext.embedded_statements(toks, "postgres"):
        inner.update(sqltext.calls(sub))
    return set(sqltext.calls(toks)), inner


def _refuse_side_effects(sql: str, purpose: str) -> set[str]:
    """Refuse SQL that names a side-effecting function; returns the names it calls.

    Raises:
        ToolError: ``side_effect``.
    """
    direct, quoted = _text_calls(sql)
    for name in sorted(direct):
        if sqltext.pg_side_effect(name):
            raise _side_effect(name, purpose)
    for name in sorted(quoted):
        if sqltext.pg_side_effect(name):
            raise _side_effect(name, purpose, via=" inside a quoted statement")
    return direct | quoted


def _pg_plan(conn: Conn, sql: str, timeout_s: float) -> Any:
    """The server's plan for ``sql`` as parsed JSON; nothing is executed.

    ``EXPLAIN`` goes through the same read-only cursor as a read, so the text is still
    exactly one statement to the server.

    Raises:
        ToolError: Whatever the statement itself would raise when parsed and planned.
    """
    text = f"EXPLAIN (VERBOSE, FORMAT JSON) {sql}"
    _cols, rows = _pg_run_read(conn, text, timeout_s, offset=0, limit=1)
    try:
        return json.loads(str(rows[0][0]))
    except (IndexError, ValueError):
        return []


def _plan_walk(node: Any, strings: list[str], relations: set[tuple[str, str]]) -> None:
    """Collect every expression and every (schema, relation) of a JSON plan."""
    if isinstance(node, dict):
        if "Relation Name" in node:
            relations.add((str(node.get("Schema") or ""), str(node["Relation Name"])))
        for value in node.values():
            _plan_walk(value, strings, relations)
    elif isinstance(node, list):
        for value in node:
            _plan_walk(value, strings, relations)
    elif isinstance(node, str):
        strings.append(node)


def _pg_guard_read(conn: Conn, stmt: sqltext.Statement, timeout_s: float, *, purpose: str) -> None:
    """Refuse a read that calls a function with effects outside its read-only transaction.

    Three looks, each further than the last:

    1. the text, and string literals in it that are statements (``pgr_dijkstra('SELECT
       ...')``);
    2. the server's plan (``EXPLAIN``, which executes nothing): it shows the functions that
       views and inlined SQL functions call;
    3. the definitions of user-defined functions the plan calls (``pg_proc``), followed
       :data:`FUNCTION_DEPTH` levels deep: a body that names a listed function, or a
       function in an untrusted language (PL/Python, PL/Perl...), is refused.

    Not seen: SQL text that a function builds at run time, C functions outside extensions,
    and what an untrusted-language function in an extension does.

    Raises:
        ToolError: ``side_effect``; or the statement's own parse error.
    """
    names = _refuse_side_effects(stmt.text, purpose)
    body = stmt.text
    if stmt.verb == "explain":
        toks = sqltext.tokenize(stmt.text, "postgres")
        inner, analyze = sqltext.explained(toks)
        if not analyze or not inner:
            return  # nothing runs
        body = stmt.text[inner[0].start :]
    elif stmt.verb not in ("select", "with", "values", "table"):
        return  # SHOW: no functions
    strings: list[str] = []
    _plan_walk(_pg_plan(conn, body, timeout_s), strings, set())
    planned: set[str] = set()
    for text in strings:
        if "(" in text:
            direct, _quoted = _text_calls(text)
            planned |= direct
    for name in sorted(planned - names):
        if sqltext.pg_side_effect(name):
            raise _side_effect(name, purpose, via=", which a view or function in the query calls")
    _pg_guard_functions(conn, names | planned, purpose)


def _pg_guard_functions(conn: Conn, names: set[str], purpose: str) -> None:
    """Look into the user-defined functions among ``names`` (see :func:`_pg_guard_read`)."""
    seen: set[str] = set()
    todo = {n for n in names if n}
    for _level in range(FUNCTION_DEPTH):
        todo -= seen
        if not todo:
            return
        seen |= todo
        wanted = ", ".join(_lit(n) for n in sorted(todo)[:500])
        sql = f"""
SELECT p.proname, n.nspname, l.lanname, l.lanpltrusted,
  CASE WHEN p.prosrc <> '' THEN p.prosrc WHEN p.prokind IN ('f', 'p')
    THEN pg_get_functiondef(p.oid) ELSE '' END
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  JOIN pg_language l ON l.oid = p.prolang
WHERE lower(p.proname) IN ({wanted}) AND l.lanname NOT IN ('internal', 'c')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                  AND d.objid = p.oid AND d.deptype = 'e')"""
        try:
            rows = run_rows(conn, _pg_read(conn, sql, 30))
        except ToolError:
            return  # a server too old for this catalog query: the first two looks stand
        todo = set()
        for name, schema, language, trusted, body in rows:
            full = f"{schema}.{name}"
            if language not in ("sql", "plpgsql") and trusted not in (True, "t", 1):
                raise ToolError(
                    f"{purpose} refused {full}(): it is written in {language}, an untrusted "
                    "language that can do anything on the server (files, programs, other "
                    "connections), so it cannot be checked.",
                    code="side_effect",
                    hint="If it is safe and intended, run the statement with db.execute, the "
                    "tool for changes."
                    if purpose == "db.query"
                    else "A layer's query or filter must only read.",
                    details={"function": full},
                )
            direct, quoted = _text_calls(str(_none(body) or ""))
            for called in sorted(direct | quoted):
                if sqltext.pg_side_effect(called):
                    raise _side_effect(called, purpose, via=f", which {full}() calls")
            todo |= direct | quoted


def _exec_with_columns(conn: Conn, sql: str) -> tuple[list[str], list[list[Any]]]:
    from qgis.core import QgsProviderConnectionException

    try:
        res = conn.qconn.execSql(sql)
        cols = [str(c) for c in res.columns()]
        rows = []
        while res.hasNextRow():
            rows.append(list(res.nextRow()))
        return cols, rows
    except QgsProviderConnectionException as e:
        raise ToolError(_clean_error(str(e)), code="sql_error") from e


def _iter_query(
    conn: Conn, sql: str, offset: int, limit: int, geometry: GeometryOut
) -> tuple[list[str], list[list[Any]], bool]:
    from qgis.core import QgsProviderConnectionException

    try:
        res = conn.qconn.execSql(sql)
        cols = [str(c) for c in res.columns()]
        rows: list[list[Any]] = []
        k, more = 0, False
        while res.hasNextRow():
            row = res.nextRow()
            if k >= offset:
                if len(rows) == limit:
                    more = True
                    break
                rows.append([_value(v, geometry) for v in row])
            k += 1
        return cols, rows, more
    except QgsProviderConnectionException as e:
        raise ToolError(_clean_error(str(e)), code="sql_error") from e


def jsonable(v: Any) -> Any:
    """A JSON-safe value: NULL -> None, dates -> ISO text, NaN -> None, bytes -> a note."""
    from qgis.core import NULL
    from qgis.PyQt.QtCore import QByteArray, QDate, QDateTime, QTime

    if v is None or (not isinstance(v, (int, float, str, bool)) and v == NULL):
        return None
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else v
    if isinstance(v, QDateTime):
        return v.toString("yyyy-MM-ddTHH:mm:ss.zzz") if v.isValid() else None
    if isinstance(v, QDate):
        return v.toString("yyyy-MM-dd") if v.isValid() else None
    if isinstance(v, QTime):
        return v.toString("HH:mm:ss.zzz") if v.isValid() else None
    if isinstance(v, (bytes, bytearray, QByteArray)):
        return f"<{len(v)} bytes>"
    if isinstance(v, (int, str, bool)):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return str(v)


_HEX_WKB = re.compile(r"^0[01][0-9A-Fa-f]{16,}$")


def _value(v: Any, geometry: GeometryOut) -> Any:
    """A cell value; PostGIS hex EWKB strings become geometry summaries / WKT."""
    if isinstance(v, str) and len(v) % 2 == 0 and _HEX_WKB.match(v):
        geom, srid = decode_ewkb(bytes.fromhex(v))
        if geom is not None:
            return _ogr_geometry(geom, srid, geometry)
    return jsonable(v)


def decode_ewkb(data: bytes) -> tuple[Any, int | None]:
    """Parse PostGIS EWKB (OGR rejects the SRID flag): (ogr geometry or None, srid)."""
    import struct

    from osgeo import ogr

    if len(data) < 5:
        return None, None
    order = "<" if data[0] == 1 else ">"
    (code,) = struct.unpack(order + "I", data[1:5])
    srid = None
    body = data
    if code & 0x20000000:
        (srid,) = struct.unpack(order + "i", data[5:9])
        code &= ~0x20000000
        body = data[:1] + struct.pack(order + "I", code) + data[9:]
    try:
        return ogr.CreateGeometryFromWkb(body), srid
    except RuntimeError:
        return None, srid


def _ogr_geometry(geom: Any, srid: int | None, mode: GeometryOut) -> Any:
    if geom is None:
        return None
    if mode == "none":
        return "<geometry>"
    wkt = geom.ExportToIsoWkt()
    if mode == "wkt":
        return wkt if len(wkt) <= WKT_CHARS else wkt[:WKT_CHARS] + f"... ({len(wkt):,} chars)"
    env = geom.GetEnvelope()
    out: dict[str, Any] = {
        "type": geom.GetGeometryName().title().replace("string", "String"),
        "srid": srid,
        "bbox": [round(env[0], 8), round(env[2], 8), round(env[1], 8), round(env[3], 8)],
    }
    if geom.IsEmpty():
        out["empty"] = True
    elif len(wkt) <= 200:
        out["wkt"] = wkt
    else:
        out["vertices"] = _vertex_count(geom)
    return out


def _vertex_count(geom: Any) -> int:
    n = geom.GetGeometryCount()
    if n == 0:
        return int(geom.GetPointCount())
    return sum(_vertex_count(geom.GetGeometryRef(i)) for i in range(n))


# ----------------------------------------------------------------------------------------
# Units: metric functions on geographic SRIDs
# ----------------------------------------------------------------------------------------

AREA_LENGTH = {
    "st_area",
    "st_length",
    "st_length2d",
    "st_length3d",
    "st_perimeter",
    "st_perimeter2d",
    "glength",
}


def units_check(conn: Conn, stmt: sqltext.Statement, result: ToolResult[Any]) -> None:
    """Warn when ST_Area/ST_Length/ST_Distance... measure in degrees.

    Degrees come from a geographic table CRS, or from ``ST_Transform`` to a geographic SRID
    (found on Mandakini: ``ST_Area(ST_Transform(geom, 4326))`` gave 0.154 "square degrees"
    for a 1,642 km² catchment). A projected ``ST_Transform`` target or a geography cast makes
    the result metric.
    """
    if not stmt.metric_functions or stmt.geodetic:
        return
    geographic = []
    targets = [_srid_geographic(s) for s in stmt.transform_targets]
    geographic += [
        f"ST_Transform to EPSG:{s}"
        for s, geo in zip(stmt.transform_targets, targets, strict=True)
        if geo
    ]
    if not stmt.transform_targets:
        for schema, table in stmt.tables:
            for t in _find_tables(conn, schema, table):
                for g in t.geometryColumnTypes():
                    if g.crs.isValid() and g.crs.isGeographic():
                        geographic.append(f"{t.tableName()} ({g.crs.authid()})")
    if not geographic:
        return
    funcs = stmt.metric_functions
    critical = bool(set(funcs) & AREA_LENGTH)
    result.warn(
        "degrees_in_sql",
        f"{', '.join(f.upper() for f in funcs)} with {', '.join(sorted(set(geographic)))}: the "
        "geometry is in a geographic CRS, so these results are in DEGREES (square degrees for "
        "areas), not metres. Cast to geography (ST_Area(geom::geography) gives m²) or "
        "ST_Transform to a projected CRS first.",
        Severity.CRITICAL if critical else Severity.WARNING,
        functions=funcs,
        tables=sorted(set(geographic)),
    )


def _srid_geographic(srid: int) -> bool:
    from qgis.core import QgsCoordinateReferenceSystem

    crs = QgsCoordinateReferenceSystem(f"EPSG:{srid}")
    return bool(crs.isValid() and crs.isGeographic())


def _find_tables(conn: Conn, schema: str | None, table: str) -> list[Any]:
    try:
        props = (
            conn.qconn.tables(schema or "") if schema or conn.spec.file else conn.qconn.tables("")
        )
    except Exception:
        return []
    return [
        t
        for t in props
        if t.tableName().lower() == table.lower()
        and (schema is None or t.schema().lower() == schema.lower())
    ]


# ----------------------------------------------------------------------------------------
# Catalog
# ----------------------------------------------------------------------------------------


def _cap(qconn: Any, name: str) -> bool:
    """Whether the connection has a capability.

    A flag this QGIS version does not name (QGIS 4 moved some enums) counts as present: the
    operation itself then reports a real failure, instead of a feature being switched off.
    """
    from qgis.core import Qgis
    from qgis.core import QgsAbstractDatabaseProviderConnection as Conn_

    for owner in (
        getattr(Conn_, "Capability", None),
        Conn_,
        getattr(Qgis, "DatabaseProviderConnectionCapability", None),
    ):
        flag = getattr(owner, name, None) if owner is not None else None
        if flag is not None:
            try:
                return bool(qconn.capabilities() & flag)
            except TypeError:
                return True
    return True


def _table_flag(name: str) -> Any:
    from qgis.core import Qgis
    from qgis.core import QgsAbstractDatabaseProviderConnection as C

    for owner in (
        getattr(C, "TableFlag", None),
        getattr(Qgis, "DatabaseProviderTableFlag", None),
        C,
    ):
        if owner is not None and hasattr(owner, name):
            return getattr(owner, name)
    return None


def _has_flag(t: Any, name: str) -> bool:
    flag = _table_flag(name)
    return flag is not None and bool(t.flags() & flag)


@dataclass
class GeometryColumn:
    """A geometry column: name, type, CRS and its units."""

    name: str
    type: str
    crs: str
    geographic: bool
    units: str


@dataclass
class TableEntry:
    """One table or view.

    Args:
        schema: Schema ("" for GeoPackage / SpatiaLite).
        name: Table name.
        kind: table, view, materialized_view, foreign or raster.
        geometry: Geometry columns (type, CRS, units).
        primary_key: Primary key columns ([] = none: QGIS cannot edit it reliably).
        rows: Row count (``rows_estimated`` says whether it is the planner's estimate).
        rows_estimated: True for an estimate (PostgreSQL statistics).
        spatial_index: A spatial index exists on the geometry column (None: unknown).
        comment: Table comment.
    """

    schema: str
    name: str
    kind: str
    geometry: list[GeometryColumn]
    primary_key: list[str]
    rows: int | None
    rows_estimated: bool
    spatial_index: bool | None
    comment: str | None


@dataclass
class TableList:
    """A page of tables."""

    connection: str
    tables: list[TableEntry]
    total: int
    offset: int
    more: bool


def _geometry_columns(t: Any) -> list[GeometryColumn]:
    from qgis.core import QgsUnitTypes, QgsWkbTypes

    cols = []
    for g in t.geometryColumnTypes():
        gtype = QgsWkbTypes.displayString(g.wkbType)
        if gtype in ("NoGeometry", "") or not t.geometryColumn():
            continue
        crs = g.crs
        cols.append(
            GeometryColumn(
                name=t.geometryColumn(),
                type=gtype,
                crs=(crs.authid() or "custom") if crs.isValid() else "none (SRID 0 / unknown)",
                geographic=bool(crs.isValid() and crs.isGeographic()),
                units=QgsUnitTypes.toString(crs.mapUnits()) if crs.isValid() else "unknown",
            )
        )
    return cols


def tables(
    conn: Conn,
    *,
    schema: str | None,
    pattern: str | None,
    include_system: bool,
    exact_counts: bool,
    limit: int,
    offset: int,
) -> ToolResult[TableList]:
    """List tables and views with geometry, keys, counts and indexes (see ``db.tables``)."""
    result: ToolResult[TableList] = ToolResult()
    try:
        props = list(conn.qconn.tables(schema or ""))
    except Exception as e:
        raise ToolError(f"Could not list tables: {_clean_error(str(e))}", code="sql_error") from e
    rx = re.compile(_like_to_regex(pattern), re.I) if pattern else None
    picked = [
        t
        for t in props
        if (include_system or not _is_system(conn, t)) and (rx is None or rx.search(t.tableName()))
    ]
    picked.sort(key=lambda t: (t.schema(), t.tableName()))
    page = picked[offset : offset + max(1, min(limit, 500))]
    extra = _pg_catalog(conn, page) if conn.spec.kind == "postgres" else {}
    entries = []
    for t in page:
        entries.append(_entry(conn, t, extra.get((t.schema(), t.tableName())), exact=exact_counts))
    _table_warnings(entries, result)
    more = offset + len(page) < len(picked)
    if more:
        result.complete = False
    result.data = TableList(conn.name, entries, len(picked), offset, more)
    return result


def _like_to_regex(pattern: str) -> str:
    if "%" in pattern or "_" in pattern:
        return "^" + re.escape(pattern).replace("%", ".*").replace("_", ".") + "$"
    return re.escape(pattern)


def _is_system(conn: Conn, t: Any) -> bool:
    if conn.spec.kind == "postgres" and t.schema() in PG_SYSTEM_SCHEMAS:
        return True
    if conn.spec.kind == "mssql" and t.schema() in ("sys", "INFORMATION_SCHEMA"):
        return True
    return bool(SYSTEM_TABLES.match(t.tableName()))


def _kind_of(t: Any) -> str:
    if _has_flag(t, "Raster"):
        return "raster"
    if _has_flag(t, "MaterializedView"):
        return "materialized_view"
    if _has_flag(t, "View"):
        return "view"
    if _has_flag(t, "Foreign"):
        return "foreign"
    return "table"


def _pg_catalog(conn: Conn, page: list[Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """Row estimates, spatial-indexed columns and comments for a page of PostgreSQL tables."""
    if not page:
        return {}
    names = ", ".join(f"({_lit(t.schema())}, {_lit(t.tableName())})" for t in page)
    sql = f"""
SELECT n.nspname, c.relname, c.reltuples::bigint, obj_description(c.oid, 'pg_class'),
  (SELECT string_agg(a.attname, ',') FROM pg_index i
     JOIN pg_class ic ON ic.oid = i.indexrelid JOIN pg_am am ON am.oid = ic.relam
     JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)
   WHERE i.indrelid = c.oid AND am.amname IN ('gist', 'spgist', 'brin'))
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE (n.nspname, c.relname) IN ({names})"""
    try:
        rows = run_rows(conn, _pg_read(conn, sql, 30))
    except ToolError:
        return {}
    out = {}
    for schema, table, tuples, comment, indexed in rows:
        out[(schema, table)] = {
            "tuples": _none(tuples),
            "comment": _none(comment),
            "indexed": set(str(_none(indexed) or "").split(",")),
        }
    return out


def _lit(text: str) -> str:
    """A PostgreSQL string literal that reads the same whatever standard_conforming_strings is.

    Names from the catalog go through here; one with a backslash becomes an ``E'...'`` string.
    """
    body = text.replace("'", "''")
    if "\\" in body:
        return "E'" + body.replace("\\", "\\\\") + "'"
    return "'" + body + "'"


def quote_ident(conn: Conn, *parts: str) -> str:
    """Quote a (schema, table) name for this database's SQL."""
    if conn.spec.kind == "mssql":
        return ".".join("[" + p.replace("]", "]]") + "]" for p in parts if p)
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts if p)


def _entry(conn: Conn, t: Any, extra: dict[str, Any] | None, *, exact: bool) -> TableEntry:
    geoms = _geometry_columns(t)
    kind = _kind_of(t)
    pk = list(t.primaryKeyColumns())
    if kind in ("view", "materialized_view") and len(pk) > 1 and geoms and geoms[0].name in pk:
        pk = []  # QGIS guesses every column of a view as the key
    rows: int | None = None
    estimated = False
    index: bool | None = None
    comment = t.comment() or None
    if extra:
        tuples = extra.get("tuples")
        if tuples is not None and int(tuples) >= 0:
            rows, estimated = int(tuples), True
        if geoms:
            index = geoms[0].name in extra["indexed"]
        comment = extra.get("comment") or comment
    if (exact or rows is None) and kind != "raster":
        rows = _count(conn, t.schema(), t.tableName(), timeout_s=10 if not exact else 60)
        estimated = rows is None and estimated
    if index is None and geoms and _cap(conn.qconn, "SpatialIndexExists"):
        try:
            index = bool(conn.qconn.spatialIndexExists(t.schema(), t.tableName(), geoms[0].name))
        except Exception:
            index = None
    return TableEntry(t.schema(), t.tableName(), kind, geoms, pk, rows, estimated, index, comment)


def _count(conn: Conn, schema: str, table: str, *, timeout_s: float) -> int | None:
    """Exact row count, or None if it fails or takes longer than the timeout."""
    target = (
        quote_ident(conn, schema, table)
        if conn.spec.kind != "geopackage"
        else quote_ident(conn, table)
    )
    sql = f"SELECT count(*) FROM {target}"
    try:
        if conn.spec.kind == "postgres":
            return int(run_rows(conn, _pg_read(conn, sql, timeout_s))[0][0])
        if conn.spec.file:
            ds = _gdal_open(conn, update=False)
            lyr = ds.GetLayerByName(table)
            if lyr is not None:
                return int(lyr.GetFeatureCount())
            return None
        return int(run_rows(conn, sql)[0][0])
    except (ToolError, RuntimeError, IndexError, TypeError, ValueError):
        return None


def _table_warnings(entries: list[TableEntry], result: ToolResult[Any]) -> None:
    no_pk = [e.name for e in entries if e.geometry and not e.primary_key and e.kind == "table"]
    if no_pk:
        result.warn(
            "no_primary_key",
            f"{len(no_pk)} spatial table(s) have no primary key ({', '.join(no_pk[:10])}): QGIS "
            "cannot edit them reliably and feature ids are not stable.",
            Severity.WARNING,
            tables=no_pk[:50],
        )
    slow = [
        e.name
        for e in entries
        if e.geometry and e.spatial_index is False and (e.rows or 0) >= BIG_TABLE
    ]
    if slow:
        result.warn(
            "no_spatial_index",
            f"{len(slow)} table(s) with {BIG_TABLE:,}+ rows have no spatial index "
            f"({', '.join(slow[:10])}): spatial queries and map drawing will be slow.",
            Severity.WARNING,
            tables=slow[:50],
        )
    no_srid = [e.name for e in entries for g in e.geometry if g.crs.startswith("none")]
    if no_srid:
        result.warn(
            "missing_srid",
            f"{len(no_srid)} geometry column(s) have no SRID ({', '.join(no_srid[:10])}): "
            "coordinates cannot be placed on Earth and measurements have no units.",
            Severity.CRITICAL,
            tables=no_srid[:50],
        )
    geographic = sorted({e.name for e in entries for g in e.geometry if g.geographic})
    if geographic:
        result.warn(
            "geographic_srid",
            f"{len(geographic)} table(s) store degrees ({', '.join(geographic[:10])}). In SQL, "
            "measure with ::geography or ST_Transform to a projected CRS.",
            Severity.INFO,
            tables=geographic[:50],
        )


def find_table(conn: Conn, table: str, schema: str | None) -> Any:
    """The ``TableProperty`` of one table.

    Raises:
        ToolError: ``not_found`` (with similar names) or ``ambiguous_table``.
    """
    try:
        props = list(conn.qconn.tables(schema or ""))
    except Exception as e:
        raise ToolError(f"Could not list tables: {_clean_error(str(e))}", code="sql_error") from e
    hits = [t for t in props if t.tableName() == table and schema in (None, t.schema())]
    if not hits:
        hits = [
            t
            for t in props
            if t.tableName().lower() == table.lower()
            and (schema is None or t.schema().lower() == schema.lower())
        ]
    if len(hits) > 1:
        schemas = sorted({t.schema() for t in hits})
        raise ToolError(
            f"Tables named '{table}' exist in schemas {', '.join(schemas)}.",
            code="ambiguous_table",
            hint="Pass schema.",
        )
    if not hits:
        near = sorted(t.tableName() for t in props if table.lower()[:4] in t.tableName().lower())
        raise ToolError(
            f"No table '{table}'" + (f" in schema '{schema}'" if schema else "") + ".",
            code="not_found",
            hint=(f"Similar: {', '.join(near[:15])}. " if near else "")
            + "List tables with db.tables.",
        )
    return hits[0]


@dataclass
class ColumnInfo:
    """One column: name, database type, length/precision, comment."""

    name: str
    type: str
    length: int | None
    precision: int | None
    comment: str | None


@dataclass
class GeometryCheck:
    """Geometry quality, counted in the database.

    Args:
        column: Geometry column.
        checked: Rows checked.
        nulls: NULL geometries.
        empty: Empty geometries.
        invalid: Invalid geometries (OGC rules; ST_IsValid / GEOS).
        invalid_examples: Primary key and reason of up to 5 invalid geometries.
        srids: Distinct SRIDs found in the rows.
        types: Distinct geometry types found.
        complete: Every row was checked.
    """

    column: str
    checked: int
    nulls: int
    empty: int
    invalid: int
    invalid_examples: list[dict[str, Any]]
    srids: list[int]
    types: list[str]
    complete: bool


@dataclass
class TableDescription:
    """A table: columns, keys, geometry, extent, rows, indexes, geometry quality."""

    connection: str
    schema: str
    name: str
    kind: str
    columns: list[ColumnInfo]
    primary_key: list[str]
    geometry: list[GeometryColumn]
    extent: list[float] | None
    rows: int | None
    indexes: list[str]
    spatial_index: bool | None
    comment: str | None
    geometry_check: GeometryCheck | None = None


def describe(
    conn: Conn, table: str, *, schema: str | None, check_geometry: bool, max_check: int
) -> ToolResult[TableDescription]:
    """Describe one table (see ``db.describe``)."""
    result: ToolResult[TableDescription] = ToolResult()
    t = find_table(conn, table, schema)
    entry = _entry(
        conn,
        t,
        (
            _pg_catalog(conn, [t]).get((t.schema(), t.tableName()))
            if conn.spec.kind == "postgres"
            else None
        ),
        exact=True,
    )
    cols = []
    try:
        for f in conn.qconn.fields(t.schema(), t.tableName()):
            cols.append(
                ColumnInfo(
                    f.name(),
                    f.typeName(),
                    f.length() if f.length() > 0 else None,
                    f.precision() if f.precision() > 0 else None,
                    f.comment() or None,
                )
            )
    except Exception as e:
        result.warn(
            "columns_unavailable",
            f"Columns could not be read: {_clean_error(str(e))}",
            Severity.WARNING,
        )
    extent = _extent(conn, t, entry.geometry[0].name) if entry.geometry else None
    indexes = _pg_indexes(conn, t) if conn.spec.kind == "postgres" else []
    check = None
    if check_geometry and entry.geometry:
        check = _check_geometry(conn, t, entry, max_check)
        _geometry_warnings(check, entry, result)
    _table_warnings([entry], result)
    result.data = TableDescription(
        connection=conn.name,
        schema=t.schema(),
        name=t.tableName(),
        kind=entry.kind,
        columns=cols,
        primary_key=entry.primary_key,
        geometry=entry.geometry,
        extent=extent,
        rows=entry.rows,
        indexes=indexes,
        spatial_index=entry.spatial_index,
        comment=entry.comment,
        geometry_check=check,
    )
    return result


def _extent(conn: Conn, t: Any, geom: str) -> list[float] | None:
    try:
        if conn.spec.kind == "postgres":
            sql = (
                f"SELECT ST_XMin(e), ST_YMin(e), ST_XMax(e), ST_YMax(e) FROM (SELECT "
                f"ST_Extent({quote_ident(conn, geom)}) AS e FROM "
                f"{quote_ident(conn, t.schema(), t.tableName())}) q"
            )
            row = run_rows(conn, _pg_read(conn, sql, 30))[0]
        elif conn.spec.file:
            ds = _gdal_open(conn, update=False)  # keep ds alive while its layer is used
            lyr = ds.GetLayerByName(t.tableName())
            e = lyr.GetExtent() if lyr is not None else None
            row = [e[0], e[2], e[1], e[3]] if e else [None]
        else:
            return None
    except (ToolError, RuntimeError, IndexError):
        return None
    vals = [_none(v) for v in row]
    return None if any(v is None for v in vals) else [float(v) for v in vals]


def _pg_indexes(conn: Conn, t: Any) -> list[str]:
    sql = (
        f"SELECT indexdef FROM pg_indexes WHERE schemaname = {_lit(t.schema())} AND "
        f"tablename = {_lit(t.tableName())} ORDER BY indexname"
    )
    try:
        return [str(r[0]) for r in run_rows(conn, _pg_read(conn, sql, 30))]
    except ToolError:
        return []


def _check_geometry(conn: Conn, t: Any, entry: TableEntry, max_check: int) -> GeometryCheck:
    geom = entry.geometry[0].name
    if conn.spec.kind == "postgres":
        return _pg_check(conn, t, geom, entry.primary_key, max_check)
    return _qgis_check(conn, t, entry, max_check)


def _pg_check(conn: Conn, t: Any, geom: str, pk: list[str], max_check: int) -> GeometryCheck:
    g = quote_ident(conn, geom)
    src = quote_ident(conn, t.schema(), t.tableName())
    sample = f"(SELECT * FROM {src} LIMIT {int(max_check) + 1}) s"
    row = run_rows(
        conn,
        _pg_read(
            conn,
            f"""
SELECT count(*), count(*) FILTER (WHERE {g} IS NULL),
  count(*) FILTER (WHERE ST_IsEmpty({g})), count(*) FILTER (WHERE NOT ST_IsValid({g})),
  array_to_string(array_agg(DISTINCT ST_SRID({g})), ','),
  array_to_string(array_agg(DISTINCT GeometryType({g})), ',')
FROM {sample}""",
            300,
        ),
    )[0]
    total = int(row[0])
    complete = total <= max_check
    key = quote_ident(conn, pk[0]) if pk else "NULL"
    examples = []
    if int(row[3]):
        ex = run_rows(
            conn,
            _pg_read(
                conn,
                f"SELECT {key}, ST_IsValidReason({g}) FROM {sample} "
                f"WHERE NOT ST_IsValid({g}) LIMIT 5",
                120,
            ),
        )
        examples = [{"key": jsonable(k), "reason": str(r)} for k, r in ex]
    return GeometryCheck(
        column=geom,
        checked=min(total, max_check),
        nulls=int(row[1]),
        empty=int(row[2]),
        invalid=int(row[3]),
        invalid_examples=examples,
        srids=[int(s) for s in str(_none(row[4]) or "").split(",") if s],
        types=[s for s in str(_none(row[5]) or "").split(",") if s],
        complete=complete,
    )


def _qgis_check(conn: Conn, t: Any, entry: TableEntry, max_check: int) -> GeometryCheck:
    from qgis.core import QgsFeatureRequest, QgsWkbTypes

    layer = table_layer(
        conn, t, geometry_column=entry.geometry[0].name, key=None, filter_sql=None, name="check"
    )
    req = QgsFeatureRequest()
    req.setLimit(max_check + 1)
    checked = nulls = empty = invalid = 0
    examples: list[dict[str, Any]] = []
    types: set[str] = set()
    complete = True
    for feat in layer.getFeatures(req):
        if checked == max_check:
            complete = False
            break
        checked += 1
        geom = feat.geometry()
        if geom is None or geom.isNull():
            nulls += 1
            continue
        if geom.isEmpty():
            empty += 1
            continue
        types.add(QgsWkbTypes.displayString(geom.wkbType()))
        if not geom.isGeosValid():
            invalid += 1
            if len(examples) < 5:
                errs = geom.validateGeometry()
                examples.append({"key": feat.id(), "reason": errs[0].what() if errs else "invalid"})
    crs = layer.crs()
    srid = crs.postgisSrid() if crs.isValid() else 0
    return GeometryCheck(
        entry.geometry[0].name,
        checked,
        nulls,
        empty,
        invalid,
        examples,
        [int(srid)],
        sorted(types),
        complete,
    )


def _geometry_warnings(check: GeometryCheck, entry: TableEntry, result: ToolResult[Any]) -> None:
    if check.invalid:
        why = check.invalid_examples[0]["reason"] if check.invalid_examples else "invalid"
        result.warn(
            "invalid_geometries",
            f"{check.invalid:,} of {check.checked:,} geometries are invalid (e.g. {why}). "
            "Areas, overlays and spatial joins on them can be wrong. Fix "
            "with ST_MakeValid in SQL, or the 'Fix geometries' algorithm.",
            Severity.WARNING,
            invalid=check.invalid,
        )
    if len([s for s in check.srids if s]) > 1:
        result.warn(
            "mixed_srid",
            f"The column {check.column} mixes SRIDs {check.srids}: coordinates in different "
            "systems are being compared as if they were the same.",
            Severity.CRITICAL,
            srids=check.srids,
        )
    if 0 in check.srids and entry.geometry and not entry.geometry[0].crs.startswith("none"):
        result.warn("srid_zero_rows", "Some rows have SRID 0 (no CRS).", Severity.WARNING)
    if len(check.types) > 1:
        result.warn(
            "mixed_geometry_types",
            f"The column {check.column} mixes {', '.join(check.types)}: QGIS shows one type per "
            "layer; filter by GeometryType() when loading.",
            Severity.INFO,
        )
    if check.nulls or check.empty:
        result.warn(
            "missing_geometries",
            f"{check.nulls:,} NULL and {check.empty:,} empty geometries: those rows do not "
            "appear on maps or in spatial results.",
            Severity.INFO,
        )
    if not check.complete:
        result.warn(
            "geometry_check_partial",
            f"Only the first {check.checked:,} rows were checked; raise max_check for all.",
            Severity.INFO,
        )


# ----------------------------------------------------------------------------------------
# Writing: scripts
# ----------------------------------------------------------------------------------------


@dataclass
class StatementResult:
    """One statement of a script: its first words and rows affected (None: not counted)."""

    statement: str
    rows_affected: int | None


@dataclass
class ExecuteResult:
    """A script run in one transaction.

    Args:
        connection: Connection name.
        statements: Each statement with rows affected (INSERT/UPDATE/DELETE).
        committed: The changes were committed; False for a dry run (rolled back).
        dry_run: Nothing was kept; counts show what would change.
        atomic: The whole script was one transaction (all or nothing).
        reloaded_layers: Project layers on this database that were reloaded.
        elapsed_ms: Run time.
    """

    connection: str
    statements: list[StatementResult]
    committed: bool
    dry_run: bool
    atomic: bool
    reloaded_layers: list[str]
    elapsed_ms: int


def execute(
    conn: Conn, sql: str, *, dry_run: bool, allow_data_loss: bool, timeout_s: float
) -> ToolResult[ExecuteResult]:
    """Run a script (see ``db.execute``)."""
    result: ToolResult[ExecuteResult] = ToolResult()
    stmts = _split(conn, sql)
    control = [i + 1 for i, s in enumerate(stmts) if s.transaction_control]
    if control:
        raise ToolError(
            "db.execute manages the transaction itself; remove the transaction control "
            f"(BEGIN, COMMIT, ROLLBACK, SAVEPOINT, SET TRANSACTION...) from statement "
            f"{', '.join(str(i) for i in control)}.",
            code="transaction_control",
            hint="Each call is one transaction: everything is kept, or nothing (dry_run=true "
            'rolls back on purpose). A column with such a name needs double quotes ("commit").',
            details={"statements": control},
        )
    for s in stmts:
        _refuse_file_escapes(conn, s)
    extra_files = _statement_files(conn, stmts)
    losses = [(i + 1, s.data_loss) for i, s in enumerate(stmts) if s.data_loss]
    if losses and not allow_data_loss and not dry_run:
        listed = "; ".join(f"statement {i}: {why}" for i, why in losses)
        raise ToolError(
            f"Refused: this script can destroy data ({listed}).",
            code="data_loss",
            hint="Run it with dry_run=true to see the row counts, then pass "
            "allow_data_loss=true if this is intended.",
            details={"statements": [i for i, _ in losses]},
        )
    lonely = [
        s
        for s in stmts
        if s.non_transactional or (conn.spec.dialect == "sqlite" and s.verb == "vacuum")
    ]
    if lonely and (len(stmts) > 1 or dry_run):
        raise ToolError(
            f"{lonely[0].verb.upper()} cannot run inside a transaction, so it must be sent alone "
            "and cannot be a dry run.",
            code="not_transactional",
        )
    watch = _guard_database_write(conn, stmts, extra_files, dry_run=dry_run, result=result)
    t0 = time.monotonic()
    if conn.spec.kind == "postgres":
        counts, atomic = _pg_execute(
            conn, stmts, dry_run=dry_run, timeout_s=timeout_s, alone=bool(lonely), watch=watch
        )
    elif conn.spec.file:
        counts, atomic = _gdal_execute(conn, stmts, dry_run=dry_run, alone=bool(lonely))
    else:
        if dry_run:
            raise ToolError(
                f"Dry runs are not available for {conn.spec.label}.", code="unsupported"
            )
        counts, atomic = _generic_execute(conn, stmts)
        result.warn(
            "not_atomic",
            f"{conn.spec.label}: statements ran one by one; if one failed, earlier ones may "
            "have been kept.",
            Severity.INFO,
        )
    if not dry_run:
        update_statistics(conn)
    reloaded = [] if dry_run else reload_layers(conn)
    result.data = ExecuteResult(
        connection=conn.name,
        statements=[StatementResult(_head(s.text), counts.get(i)) for i, s in enumerate(stmts)],
        committed=not dry_run,
        dry_run=dry_run,
        atomic=atomic,
        reloaded_layers=reloaded,
        elapsed_ms=int((time.monotonic() - t0) * 1000),
    )
    if dry_run:
        note = "Dry run: nothing was changed (rolled back)."
        if conn.spec.kind == "postgres":
            note += (
                " Sequences are the exception: PostgreSQL never rolls back nextval(), so "
                "serial and identity columns the script filled have skipped those numbers."
            )
        result.warn("dry_run", note, Severity.INFO)
    return result


def _statement_files(conn: Conn, stmts: list[sqltext.Statement]) -> list[str]:
    """Files a GeoPackage/SpatiaLite script names in ``VACUUM INTO`` and ``ATTACH``.

    Raises:
        ToolError: ``invalid_arguments`` when a target is not a plain absolute path, so it
            cannot be checked against the write policy.
    """
    if not conn.spec.file:
        return []
    out = []
    for i, s in enumerate(stmts):
        for target in s.files:
            if target in ("", ":memory:"):
                continue  # a private temporary or in-memory database
            if target is None or not os.path.isabs(target):
                raise ToolError(
                    f"Statement {i + 1}: {s.verb.upper()} must name its file as a quoted "
                    "absolute path, so that the write policy can check it.",
                    code="invalid_arguments",
                    hint="E.g. VACUUM INTO '/data/copy.gpkg' or ATTACH DATABASE "
                    "'/data/other.gpkg' AS other.",
                )
            out.append(target)
    return out


def _guard_database_write(
    conn: Conn,
    stmts: list[sqltext.Statement],
    extra_files: list[str],
    *,
    dry_run: bool,
    result: ToolResult[Any] | None = None,
) -> Watch | None:
    """Ask the write policy before a script runs (ADR-0026).

    A file database is a file like any other: it must lie in the allowed folders and must not
    be the source of a protected layer, and the same goes for files the script names and for
    the data sources of VirtualOGR tables the database holds. The write is noted in the
    changes log (as a file that was changed; SQL cannot be reverted).

    A server database has no file to check. There the statements' target tables are compared
    with the tables protected project layers read:

    - by name, from the SQL text (every server);
    - on PostgreSQL also by what the names stand for in the catalog: a view's tables, a
      parent's partitions and children;
    - on PostgreSQL the returned :class:`Watch` then has the server report, after each
      statement, whether a protected table really changed (:func:`_pg_execute`). That sees
      what no text shows: triggers, rules, functions, cascades.

    On SQL Server, Oracle and HANA only the text is compared; ``result`` gets a warning that
    says so when protected layers read this database.

    Raises:
        ToolError: ``path_not_allowed``, ``protected_layer`` or ``side_effect``.
    """
    from mcp_for_qgis_host import policy
    from mcp_for_qgis_host.paths import guard_write

    if conn.spec.file:
        for path in [str(conn.path), *extra_files]:
            if dry_run:
                policy.current().check_write(Path(path))
            else:
                guard_write(path)
        _guard_virtual_tables(conn)
        return None
    protected = _protected_tables(conn)
    if conn.spec.kind == "postgres":
        _refuse_escapes(stmts, dry_run=dry_run, protected=bool(protected))
    for i, s in enumerate(stmts):
        sweeping = s.action == "drop" and any(
            w in (s.data_loss or "") for w in ("DROP DATABASE", "DROP OWNED", "DROP EXTENSION")
        )
        for schema, table, layer in protected:
            hit = sweeping or any(d.lower() == schema.lower() for d in s.drops_schemas)
            hit = hit or any(
                name.lower() == table.lower()
                and (sch is None or not schema or sch.lower() == schema.lower())
                for sch, name in s.write_targets
            )
            if hit:
                raise ToolError(
                    f"Statement {i + 1} would change {quote_ident(conn, schema, table)}, which "
                    f"the protected layer '{layer}' reads.",
                    code="protected_layer",
                    hint="Protected layers are set in the MCP for QGIS policy. "
                    "Write to another table.",
                )
    if not protected:
        return None
    if conn.spec.kind != "postgres":
        if result is not None:
            result.warn(
                "protection_lexical",
                f"{conn.spec.label}: protected layers read this database, and the script was "
                "compared with their tables by name only. A write that reaches them through a "
                "view, synonym, trigger, procedure or cascade is not seen. Give protected "
                "tables a read-only login as well.",
                Severity.WARNING,
                tables=sorted({quote_ident(conn, sch, t) for sch, t, _ in protected}),
            )
        return None
    watch = _pg_watch(conn, protected)
    for i, s in enumerate(stmts):
        for group in _pg_reach(conn, s.write_targets).values():
            for rel in group:
                if rel.oid in watch.rels:
                    how = "" if rel is group[0] else f" through {group[0].label}"
                    raise watch.refusal(i, rel.oid, f"would be changed{how}")
    if not watch.counted and result is not None:
        result.warn(
            "protection_partial",
            "This server does not count row changes (track_counts is off), so a write that "
            "reaches a protected table through a trigger, rule, function or cascade cannot be "
            "detected. Names, views and partitions were checked; truncation and changes of "
            "definition still are.",
            Severity.WARNING,
        )
    return watch


def _guard_virtual_tables(conn: Conn) -> None:
    """Apply the write policy to data sources that VirtualOGR tables in the database open.

    A SQLite database can hold ``CREATE VIRTUAL TABLE x USING VirtualOGR('/other/file', 1)``
    made elsewhere. GDAL opens that file for update, and ``INSERT INTO x`` then writes it
    without the SQL naming a file (verified with GDAL 3.4 on a database without triggers or
    views; with them GDAL itself refuses). So every such data source must be a file the
    policy lets this call write.

    Raises:
        ToolError: ``path_not_allowed``, ``protected_layer`` or ``not_allowed``.
    """
    import sqlite3

    from mcp_for_qgis_host import policy

    rules = policy.current()
    if rules.write_roots is None and not rules.protected_layers:
        return
    try:
        with sqlite3.connect(f"file:{conn.path}?mode=ro", uri=True) as c:
            rows = c.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql LIKE "
                "'CREATE VIRTUAL TABLE%'"
            ).fetchall()
    except sqlite3.Error:
        return
    for name, sql in rows:
        try:
            toks = sqltext.tokenize(str(sql), "sqlite")
        except sqltext.SqlLexError:
            toks = []
        k = next((i for i, t in enumerate(toks) if t.kind == "word" and t.low == "using"), None)
        if k is None or k + 1 >= len(toks) or toks[k + 1].low != "virtualogr":
            continue
        source = next((t.text.replace("''", "'") for t in toks[k + 2 :] if t.kind == "string"), "")
        what = f"The database has a VirtualOGR table '{name}' that opens '{source}' for writing"
        if not os.path.isabs(source):
            raise ToolError(
                f"{what}; it is not a file path the write policy can check.",
                code="not_allowed",
                hint="Drop that virtual table (outside MCP for QGIS), or work on a copy of the "
                "database without it.",
            )
        try:
            rules.check_write(Path(source))
        except ToolError as e:
            raise ToolError(
                f"{what}, so SQL on this database can change that file. {e.message}",
                code=e.code,
                hint="Drop that virtual table (outside MCP for QGIS), or work on a copy of the "
                "database without it.",
            ) from e


def _refuse_escapes(stmts: list[sqltext.Statement], *, dry_run: bool, protected: bool) -> None:
    """Refuse what a transaction cannot hold back, when the call depends on holding it back.

    ``dblink_exec`` runs on another connection and ``COPY ... TO PROGRAM`` outside the
    database: a dry run cannot roll them back, and the check on protected tables, which
    watches this transaction, cannot see them.

    Raises:
        ToolError: ``side_effect``.
    """
    if not dry_run and not protected:
        return
    why = (
        "a dry run cannot roll it back"
        if dry_run
        else "protected layers read this database and the check on them cannot see it"
    )
    hint = (
        "Run the other connection's statements on that database with db.connect and "
        "db.execute; write files with layers.export."
    )
    for i, s in enumerate(stmts):
        direct, quoted = _text_calls(s.text)
        for name in sorted(direct | quoted):
            if sqltext.escapes_transaction(name):
                raise ToolError(
                    f"Statement {i + 1} calls {name}(), which "
                    f"{sqltext.pg_side_effect(name)}; {why}.",
                    code="side_effect",
                    hint=hint,
                    details={"statement": i + 1, "function": name},
                )
        words = [t.low for t in sqltext.tokenize(s.text, "postgres") if t.kind == "word"]
        if s.action == "copy" and ("program" in words or ("to" in words and "stdout" not in words)):
            raise ToolError(
                f"Statement {i + 1} is a COPY to a program or a file on the server, which is "
                f"outside the transaction; {why}.",
                code="side_effect",
                hint=hint,
                details={"statement": i + 1},
            )


def _protected_tables(conn: Conn) -> list[tuple[str, str, str]]:
    """(schema, table, layer name) of protected project layers on this server database.

    A query layer protects every table its SELECT names, and on PostgreSQL every table the
    server's plan for it reads (which looks through views and catches names the lexer
    missed).
    """
    from qgis.core import QgsDataSourceUri, QgsProject

    from mcp_for_qgis_host import policy

    rules = policy.current()
    if not rules.protected_layers:
        return []
    target = _db_identity(conn.spec.kind, conn.uri, None)
    providers = {conn.spec.provider} | (
        {"postgresraster"} if conn.spec.kind == "postgres" else set()
    )
    out: list[tuple[str, str, str]] = []
    for layer in QgsProject.instance().mapLayers().values():
        if layer.providerType() not in providers or not rules.is_protected(layer):
            continue
        if _db_identity(conn.spec.kind, layer.source(), None) != target:
            continue
        u = QgsDataSourceUri(layer.source())
        table = str(u.table()).strip()
        if table.startswith("("):
            query = table[1 : table.rfind(")")]
            try:
                inner = sqltext.classify(query, conn.spec.dialect).tables
            except (sqltext.SqlLexError, ValueError):
                inner = []
            out += [(sch or "", name, layer.name()) for sch, name in inner]
            if conn.spec.kind == "postgres":
                relations: set[tuple[str, str]] = set()
                try:
                    _plan_walk(_pg_plan(conn, query, 30), [], relations)
                except ToolError:
                    relations = set()
                out += [(sch, name, layer.name()) for sch, name in sorted(relations)]
        elif table:
            out.append((str(u.schema()), table, layer.name()))
    return list(dict.fromkeys(out))


@dataclass(frozen=True)
class Rel:
    """A relation in a PostgreSQL catalog."""

    oid: int
    schema: str
    name: str
    kind: str

    @property
    def label(self) -> str:
        """``"schema"."name"`` with its kind when it is not a plain table."""
        kinds = {
            "v": "view",
            "m": "materialized view",
            "p": "partitioned table",
            "f": "foreign table",
        }
        quoted = ".".join('"' + p.replace('"', '""') + '"' for p in (self.schema, self.name))
        return f"the {kinds[self.kind]} {quoted}" if self.kind in kinds else quoted


def _pg_reach(conn: Conn, names: list[tuple[str | None, str]]) -> dict[int, list[Rel]]:
    """By index of each name the catalog knows: the relation, then all it stands for.

    A view stands for the relations its query reads (``pg_rewrite`` and ``pg_depend``, views
    over views included); a partitioned table or an inheritance parent for its partitions
    and children (``pg_inherits``). A write through the name can change any of them, and a
    layer on the name shows their rows. A name without a schema is resolved with the
    connection's search path, as the server would.

    Not followed: what a function called in a view reads, and a materialized view's base
    tables (it keeps its own copy of their rows).
    """
    if not names:
        return {}
    values = ", ".join(
        f"({i}, {_lit(sch) if sch else 'NULL'}::text, {_lit(name)}::text)"
        for i, (sch, name) in enumerate(names)
    )
    sql = f"""
WITH RECURSIVE want(i, s, t) AS (VALUES {values}),
root(i, oid) AS (
  SELECT w.i, c.oid FROM want w JOIN pg_class c ON c.relname = w.t
    JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = w.s
  UNION ALL
  SELECT w.i, to_regclass(quote_ident(w.t))::oid FROM want w
  WHERE w.s IS NULL AND to_regclass(quote_ident(w.t)) IS NOT NULL),
reach(i, oid, step) AS (
  SELECT i, oid, 0 FROM root
  UNION
  SELECT r.i, x.oid, 1 FROM reach r CROSS JOIN LATERAL (
    SELECT d.refobjid AS oid FROM pg_rewrite w
      JOIN pg_class v ON v.oid = w.ev_class AND v.relkind = 'v'
      JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = w.oid
        AND d.refclassid = 'pg_class'::regclass
    WHERE w.ev_class = r.oid AND d.refobjid <> r.oid
    UNION ALL
    SELECT h.inhrelid FROM pg_inherits h WHERE h.inhparent = r.oid) x)
SELECT r.i, min(r.step), c.oid::bigint, n.nspname, c.relname, c.relkind
FROM reach r JOIN pg_class c ON c.oid = r.oid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
GROUP BY r.i, c.oid, n.nspname, c.relname, c.relkind ORDER BY r.i, min(r.step), c.oid"""
    groups: dict[int, list[Rel]] = {}
    for i, step, oid, schema, name, kind in run_rows(conn, _pg_read(conn, sql, 30)):
        rel = Rel(int(oid), str(schema), str(name), str(kind))
        if int(step) == 0:
            groups[int(i)] = [rel]
        elif int(i) in groups:
            groups[int(i)].append(rel)
    return groups


@dataclass
class Watch:
    """The relations a script must not change, for the server to check as the script runs.

    Args:
        rels: By oid: the relation, the protected layer that reads it, and the relation the
            layer names when that is another one (a view, a partitioned parent).
        counted: The server counts row changes per transaction (``track_counts``).
    """

    rels: dict[int, tuple[Rel, str, Rel | None]]
    counted: bool = True

    def refusal(self, index: int | None, oid: int, what: str, *, after: bool = False) -> ToolError:
        """The error for statement ``index`` (None: not a script) touching relation ``oid``.

        ``after`` says the change was seen as it happened, and rolled back.
        """
        rel, layer, root = self.rels[oid]
        via = f" through {root.label}" if root is not None else ""
        where = "" if index is None else f"Statement {index + 1}: "
        details: dict[str, Any] = {"table": f"{rel.schema}.{rel.name}", "layer": layer}
        if index is not None:
            details["statement"] = index + 1
        return ToolError(
            f"{where}{rel.label} {what}; the protected layer '{layer}' reads it{via}. "
            + ("The whole script was rolled back: nothing was kept." if after else "Nothing ran."),
            code="protected_layer",
            hint="Protected layers are set in the MCP for QGIS policy. Write to another table; if "
            "the statement does not name this one, a view, rule, trigger, function, "
            "foreign-key cascade or partition leads to it.",
            details=details,
        )


def _guard_pg_table(conn: Conn, schema: str, table: str) -> None:
    """Refuse to replace a PostgreSQL table that a protected layer reads.

    Directly, or as a partition, an inheritance child or the table under a view.

    Raises:
        ToolError: ``protected_layer``.
    """
    protected = _protected_tables(conn)
    if not protected:
        return
    watch = _pg_watch(conn, protected)
    for group in _pg_reach(conn, [(schema or None, table)]).values():
        for rel in group:
            if rel.oid in watch.rels:
                raise watch.refusal(None, rel.oid, "would be replaced")


def _pg_watch(conn: Conn, protected: list[tuple[str, str, str]]) -> Watch:
    """Everything protected layers read on this PostgreSQL database, as catalog relations."""
    reach = _pg_reach(conn, [(sch or None, table) for sch, table, _ in protected])
    rels: dict[int, tuple[Rel, str, Rel | None]] = {}
    for i, (_sch, _table, layer) in enumerate(protected):
        group = reach.get(i, [])
        for rel in group:
            rels.setdefault(rel.oid, (rel, layer, None if rel is group[0] else group[0]))
    counted = True
    try:
        counted = str(run_rows(conn, "SHOW track_counts")[0][0]).lower() == "on"
    except (ToolError, IndexError):
        counted = False
    return Watch(rels, counted)


def _head(text: str) -> str:
    one = " ".join(text.split())
    return one if len(one) <= 120 else one[:117] + "..."


PROTECTED = "mcp-for-qgis-protected"


def _pg_fingerprint(watch: Watch) -> str:
    """A query giving, per watched relation, what a change would alter (run by the server).

    One JSON object, oid -> ``inserted,updated,deleted,filenode,definition``:

    - the rows this transaction inserted, updated and deleted in it, from the server's own
      counters (``pg_stat_get_xact_tuples_*``), whoever issued the write: the statement, a
      rule, a trigger, a function, a foreign-key cascade, a partition's parent;
    - its file node, which TRUNCATE and rewrites replace (the counters do not count those);
    - a digest of its name, schema, columns, children and, for a view, its query.

    A dropped relation has no entry. Every name is schema-qualified and the oids are
    literals, so nothing the script created can stand in for a catalog table or function.
    """
    oids = ",".join(str(o) for o in sorted(watch.rels))
    cat = "pg_catalog"
    return f"""SELECT {cat}.jsonb_build_object('track', {cat}.current_setting('track_counts'))
  || coalesce({cat}.jsonb_object_agg(c.oid::{cat}.text, {cat}.concat_ws(',',
    {cat}.pg_stat_get_xact_tuples_inserted(c.oid),
    {cat}.pg_stat_get_xact_tuples_updated(c.oid),
    {cat}.pg_stat_get_xact_tuples_deleted(c.oid),
    coalesce({cat}.pg_relation_filenode(c.oid)::{cat}.text, '-'),
    {cat}.md5({cat}.concat_ws('|', c.relname, c.relnamespace, c.relkind, c.relpersistence,
      (SELECT {cat}.string_agg({cat}.concat_ws(':', a.attnum, a.attname, a.atttypid,
          a.atttypmod, a.attnotnull, a.attisdropped), ',' ORDER BY a.attnum)
       FROM {cat}.pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0),
      (SELECT {cat}.string_agg(h.inhrelid::{cat}.text, ',' ORDER BY h.inhrelid)
       FROM {cat}.pg_inherits h WHERE h.inhparent = c.oid),
      (SELECT {cat}.string_agg({cat}.md5(w.ev_action::{cat}.text), ',' ORDER BY w.oid)
       FROM {cat}.pg_rewrite w WHERE w.ev_class = c.oid AND w.ev_type = '1'))))),
    '{{}}'::{cat}.jsonb)
  FROM {cat}.pg_class c WHERE c.oid = ANY ('{{{oids}}}'::{cat}.oid[])"""


def _pg_compare(index: int) -> str:
    """PL/pgSQL that raises if a watched relation changed since ``_mcp_for_qgis_was`` was taken.

    The comparison runs with ``search_path`` set to ``pg_catalog`` (and restored after), so
    operators and functions are the server's own even if the script changed the path.
    """
    return (
        "_mcp_for_qgis_path := pg_catalog.current_setting('search_path'); "
        "PERFORM pg_catalog.set_config('search_path', 'pg_catalog', true); "
        "EXECUTE _mcp_for_qgis_fp INTO _mcp_for_qgis_now; "
        "IF _mcp_for_qgis_now IS DISTINCT FROM _mcp_for_qgis_was THEN "
        f"RAISE EXCEPTION '{PROTECTED} {index} %', (SELECT string_agg(k || '=' || "
        "coalesce(_mcp_for_qgis_was ->> k, '') || '>' || "
        "coalesce(_mcp_for_qgis_now ->> k, ''), ';') "
        "FROM jsonb_object_keys(_mcp_for_qgis_was) k "
        "WHERE (_mcp_for_qgis_was ->> k) IS DISTINCT FROM (_mcp_for_qgis_now ->> k)); END IF; "
        "PERFORM pg_catalog.set_config('search_path', _mcp_for_qgis_path, true);"
    )


def _pg_changed(watch: Watch, index: int, report: str) -> ToolError:
    """The refusal for the server's report ``oid=before>after;...`` after statement ``index``."""
    first: tuple[int, str] | None = None
    for item in report.split(";"):
        key, _, change = item.partition("=")
        before, _, after = change.partition(">")
        if key == "track":
            return ToolError(
                f"Statement {index + 1} switched off the server's row counters "
                "(track_counts), which the check on protected layers relies on. The whole "
                "script was rolled back: nothing was kept.",
                code="protected_layer",
                hint="Remove the SET track_counts from the script.",
            )
        if not key.isdigit() or int(key) not in watch.rels:
            continue
        was, now = before.split(","), after.split(",")
        if not after:
            what = "was dropped"
        elif len(was) != 5 or len(now) != 5:
            what = "was changed"
        else:
            rows = [
                f"{int(n) - int(w):,} row(s) {verb}"
                for w, n, verb in zip(
                    was[:3], now[:3], ("inserted", "updated", "deleted"), strict=True
                )
                if w.isdigit() and n.isdigit() and int(n) != int(w)
            ]
            what = "was changed (" + ", ".join(rows) + ")" if rows else ""
            if was[3] != now[3]:
                what = "was truncated or rewritten"
            elif was[4] != now[4]:
                what = "had its definition changed (name, columns, partitions or view query)"
            what = what or "was changed"
        first = first or (int(key), what)
    if first is None:
        return ToolError(
            f"Statement {index + 1} changed a table that a protected layer reads. The whole "
            "script was rolled back: nothing was kept.",
            code="protected_layer",
        )
    return watch.refusal(index, first[0], first[1], after=True)


def _pg_execute(
    conn: Conn,
    stmts: list[sqltext.Statement],
    *,
    dry_run: bool,
    timeout_s: float,
    alone: bool,
    watch: Watch | None = None,
) -> tuple[dict[int, int], bool]:
    """One PQexec = one implicit transaction; each statement runs by ``EXECUTE`` in a DO block.

    The statements are not spliced into the script: each is a dollar-quoted string with a
    random tag, run by PL/pgSQL's ``EXECUTE``, and its row count is read with ``GET
    DIAGNOSTICS``. Transaction commands cannot run there ("EXECUTE of transaction commands is
    not implemented"), so no text, however it was split, can commit part of the script or
    escape a dry run. The timeout covers the whole script.

    With a ``watch`` the block takes a fingerprint of the protected relations before the
    first statement (:func:`_pg_fingerprint`) and compares it after each one; a difference
    raises, which rolls the whole script back. This is the server reporting what the
    statements did, not MCP for QGIS reading what they say.

    What it cannot see: a write made outside this transaction (``dblink``, refused before
    it runs when it is named in the text), rows of a foreign table, and row changes when a
    superuser has switched ``track_counts`` off. A change made and undone inside the script
    (a rolled-back savepoint in a function) still counts, and is refused.

    A statement that must run alone (VACUUM, CREATE INDEX CONCURRENTLY...) has no
    transaction to roll back: for it only the names were checked.
    """
    from qgis.core import QgsProviderConnectionException

    if alone:
        run_rows(conn, stmts[0].text)
        return {}, True
    everything = "\n".join(s.text for s in stmts)
    block, quote = _tag(everything, "do"), _tag(everything, "q")
    guarded = watch is not None and bool(watch.rels)
    fingerprint = _pg_fingerprint(watch) if watch is not None and guarded else ""
    declare = "DECLARE _mcp_for_qgis_n bigint;"
    if guarded:
        declare += (
            " _mcp_for_qgis_was jsonb; _mcp_for_qgis_now jsonb; _mcp_for_qgis_path text;"
            f" _mcp_for_qgis_fp text := {quote}{fingerprint}{quote};"
        )
    lines = [
        f"SET LOCAL statement_timeout = {_timeout_ms(timeout_s)};",
        "CREATE TEMP TABLE _mcp_for_qgis_counts (i int, n bigint) ON COMMIT DROP;",
        f"DO {block} {declare} BEGIN",
    ]
    if guarded:
        lines.append(
            "_mcp_for_qgis_path := pg_catalog.current_setting('search_path'); "
            "PERFORM pg_catalog.set_config('search_path', 'pg_catalog', true); "
            "EXECUTE _mcp_for_qgis_fp INTO _mcp_for_qgis_was; "
            "PERFORM pg_catalog.set_config('search_path', _mcp_for_qgis_path, true);"
        )
    for i, s in enumerate(stmts):
        lines.append(f"EXECUTE {quote}{s.text}\n{quote};")
        if s.dml:
            lines.append(
                "GET DIAGNOSTICS _mcp_for_qgis_n = ROW_COUNT; "
                f"INSERT INTO _mcp_for_qgis_counts VALUES ({i}, _mcp_for_qgis_n);"
            )
        if guarded:
            lines.append(_pg_compare(i))
    if dry_run:
        lines.append(
            "RAISE EXCEPTION '" + DRY_RUN + " %', (SELECT "
            "coalesce(string_agg(i || '=' || n, ','), '') FROM _mcp_for_qgis_counts);"
        )
    lines += [f"END {block};", "SELECT i, n FROM _mcp_for_qgis_counts ORDER BY i;"]
    script = "\n".join(lines)
    try:
        rows = list(conn.qconn.executeSql(script))
    except QgsProviderConnectionException as e:
        msg = str(e)
        hit = re.search(r"ERROR:\s+" + PROTECTED + r" (\d+) ([0-9A-Za-z=,>;\-]*)", msg)
        if watch is not None and hit:
            raise _pg_changed(watch, int(hit.group(1)), hit.group(2)) from e
        m = re.search(r"ERROR:\s+" + DRY_RUN + r" ([0-9=,]*)", msg)
        if dry_run and m:
            pairs = [p.split("=") for p in m.group(1).split(",") if p]
            return {int(a): int(b) for a, b in pairs}, True
        raise ToolError(
            f"{_clean_error(msg)} Nothing was changed (the transaction was rolled back).",
            code="sql_error",
        ) from e
    return {int(r[0]): int(r[1]) for r in rows}, True


def _gdal_execute(
    conn: Conn, stmts: list[sqltext.Statement], *, dry_run: bool, alone: bool
) -> tuple[dict[int, int], bool]:
    from osgeo import gdal

    gdal.UseExceptions()
    ds = _gdal_open(conn, update=True)
    counts: dict[int, int] = {}
    if alone:
        _gdal_sql(ds, stmts[0].text)
        return counts, True
    ds.StartTransaction()
    try:
        for i, s in enumerate(stmts):
            _gdal_sql(ds, s.text)
            if s.dml:
                lyr = ds.ExecuteSQL("SELECT changes()")
                try:
                    counts[i] = int(lyr.GetNextFeature().GetField(0))
                finally:
                    ds.ReleaseResultSet(lyr)
    except ToolError as e:
        ds.RollbackTransaction()
        raise ToolError(f"{e.message} Nothing was changed (rolled back).", code="sql_error") from e
    if dry_run:
        ds.RollbackTransaction()
    else:
        ds.CommitTransaction()
    ds = None
    return counts, True


def _gdal_sql(ds: Any, sql: str) -> None:
    try:
        res = ds.ExecuteSQL(sql)
    except RuntimeError as e:
        raise ToolError(_clean_gdal(str(e)), code="sql_error") from e
    if res is not None:
        ds.ReleaseResultSet(res)


def _generic_execute(conn: Conn, stmts: list[sqltext.Statement]) -> tuple[dict[int, int], bool]:
    for s in stmts:
        run_rows(conn, s.text)
    return {}, False


def update_statistics(conn: Conn) -> None:
    """Refresh SpatiaLite's layer statistics: QGIS reads feature counts and extents from them.

    After an import they were empty, so the layer showed 0 features and no extent although the
    table had every row (found in testing).
    """
    if conn.spec.kind != "spatialite":
        return
    try:
        ds = _gdal_open(conn, update=True)
        _gdal_sql(ds, "SELECT InvalidateLayerStatistics()")  # Update alone left stale extents
        _gdal_sql(ds, "SELECT UpdateLayerStatistics()")
        ds = None
    except ToolError:
        pass


def reload_layers(conn: Conn) -> list[str]:
    """Reload project layers that read this database, so maps show the new data."""
    from qgis.core import QgsDataSourceUri, QgsProject, QgsProviderRegistry

    target = _db_identity(conn.spec.kind, conn.uri, conn.path)
    names = []
    for layer in QgsProject.instance().mapLayers().values():
        prov = layer.providerType()
        kind = {
            "postgres": "postgres",
            "postgresraster": "postgres",
            "spatialite": "spatialite",
            "mssql": "mssql",
            "oracle": "oracle",
            "hana": "hana",
        }.get(prov)
        path = None
        if prov in ("ogr", "gdal"):
            # decodeUri knows "file|layername=x" and "GPKG:file:table"; splitting on ":" by
            # hand cut a Windows path at its drive letter.
            parts = QgsProviderRegistry.instance().decodeUri(prov, layer.source())
            path = str(parts.get("path") or "") or layer.source().split("|", 1)[0]
            kind = "geopackage"
        if kind is None:
            continue
        uri = layer.source() if path is None else path
        if prov == "spatialite":
            path = QgsDataSourceUri(uri).database()
        if _db_identity(kind, uri, path) == target:
            layer.reload()
            layer.triggerRepaint()
            names.append(layer.name())
    return names


def _db_identity(kind: str, uri: str, path: str | None) -> tuple[str, ...]:
    from qgis.core import QgsDataSourceUri

    if path:
        try:
            return (kind, os.path.normcase(Path(path).resolve()))
        except OSError:
            return (kind, os.path.normcase(path))
    u = QgsDataSourceUri(uri)
    return (kind, u.service(), u.host(), u.port(), u.database())


# ----------------------------------------------------------------------------------------
# Layers from tables and queries
# ----------------------------------------------------------------------------------------


def table_layer(
    conn: Conn,
    t: Any,
    *,
    geometry_column: str | None,
    key: str | None,
    filter_sql: str | None,
    name: str,
) -> Any:
    """A QGIS layer of a database table (vector or raster); not added to the project.

    Raises:
        ToolError: ``open_failed`` with QGIS's reason.
    """
    from qgis.core import QgsRasterLayer, QgsVectorLayer

    schema, table = t.schema(), t.tableName()
    if _kind_of(t) == "raster":
        if conn.spec.kind == "geopackage":
            layer = QgsRasterLayer(f"GPKG:{conn.path}:{table}", name, "gdal")
        elif conn.spec.kind == "postgres":
            u = _layer_uri(conn)
            u.setDataSource(schema, table, t.geometryColumn() or "rast")
            layer = QgsRasterLayer(str(u.uri(False)), name, "postgresraster")
        else:
            raise ToolError(
                f"Raster tables in {conn.spec.label} cannot be loaded yet.", code="unsupported"
            )
    elif conn.spec.kind == "geopackage":
        layer = QgsVectorLayer(f"{conn.path}|layername={table}", name, "ogr")
        if filter_sql:
            layer.setSubsetString(filter_sql)
    else:
        u = _layer_uri(conn)
        geoms = _geometry_columns(t)
        geom = geometry_column or (geoms[0].name if geoms else "")
        pk = key or (",".join(t.primaryKeyColumns()) if _kind_of(t) == "table" else "")
        u.setDataSource(schema, table, geom, filter_sql or "", pk)
        if geoms and geom == geoms[0].name:
            g0 = t.geometryColumnTypes()[0]
            if g0.wkbType != _unknown_wkb():
                u.setWkbType(g0.wkbType)
            if g0.crs.isValid() and g0.crs.postgisSrid():
                u.setSrid(str(g0.crs.postgisSrid()))
        layer = QgsVectorLayer(str(u.uri(False)), name, conn.spec.provider)
    if not layer.isValid():
        err = layer.error().summary() if layer.error() else ""
        raise ToolError(
            f"QGIS could not open {quote_ident(conn, schema, table)}: "
            f"{_clean_error(err) or 'no reason given'}",
            code="open_failed",
            hint="Check the key column (views need one), the geometry column and the filter.",
        )
    return layer


def _layer_uri(conn: Conn) -> Any:
    """The connection's URI for a layer source, without a password an auth config supplies.

    A layer's source is written into the project file as it is. With an auth config the
    credentials stay in QGIS's encrypted auth database, so the user name and password are
    dropped from the source.
    """
    from qgis.core import QgsDataSourceUri

    u = QgsDataSourceUri(conn.uri)
    if u.authConfigId() and u.password():
        u.setPassword("")
        u.setUsername("")
    return u


def password_in_source(layer: Any) -> bool:
    """True if the layer's source holds a password (a project file would keep it as text)."""
    from qgis.core import QgsDataSourceUri

    return bool(QgsDataSourceUri(layer.source()).password())


KEY_NAMES = ("id", "gid", "fid", "objectid", "ogc_fid", "pk")
INTEGER_TYPES = {
    "int2",
    "int4",
    "int8",
    "integer",
    "bigint",
    "smallint",
    "int",
    "serial",
    "bigserial",
}


def guess_view_key(conn: Conn, t: Any) -> str | None:
    """A unique, non-NULL integer column of a view, verified in the database (PostgreSQL).

    QGIS cannot open a PostgreSQL view without a key column ("no reason given").
    """
    if conn.spec.kind != "postgres":
        return None
    try:
        fields = list(conn.qconn.fields(t.schema(), t.tableName()))
    except Exception:
        return None
    ints = [f.name() for f in fields if f.typeName().lower() in INTEGER_TYPES]
    ranked = [n for k in KEY_NAMES for n in ints if n.lower() == k]
    ranked += [n for n in ints if n.lower().endswith("_id") and n not in ranked]
    src = quote_ident(conn, t.schema(), t.tableName())
    for name in ranked[:3]:
        col = quote_ident(conn, name)
        try:
            row = run_rows(
                conn,
                _pg_read(
                    conn,
                    f"SELECT count(*) = count(DISTINCT {col}) AND "
                    f"count({col}) = count(*) FROM {src}",
                    30,
                ),
            )
        except ToolError:
            continue
        if row and row[0][0] in (True, "t", 1):
            return name
    return None


def integer_columns(conn: Conn, t: Any) -> list[str]:
    """Integer columns of a table or view (key candidates)."""
    try:
        return [
            f.name()
            for f in conn.qconn.fields(t.schema(), t.tableName())
            if f.typeName().lower() in INTEGER_TYPES
        ]
    except Exception:
        return []


def _unknown_wkb() -> Any:
    from qgis.core import Qgis, QgsWkbTypes

    owner = getattr(Qgis, "WkbType", None)
    return owner.Unknown if owner is not None else QgsWkbTypes.Unknown


def check_filter(conn: Conn, filter_sql: str, table: Any = None) -> None:
    """A WHERE clause must be one expression: no statements, no writes.

    QGIS splices a layer's filter into its own queries, which do not run read-only. So on
    PostgreSQL, when ``table`` (a ``TableProperty``) is given, the server is asked as well:
    ``SELECT ... WHERE <filter>`` must be exactly one statement to its own parser.

    Raises:
        ToolError: ``invalid_sql``.
    """
    hint = "E.g. \"area_km2 > 100 AND name LIKE 'A%'\"."
    try:
        toks = sqltext.tokenize(filter_sql, conn.spec.dialect)
    except sqltext.SqlLexError as e:
        raise ToolError(f"The filter could not be read: {e}", code="invalid_sql") from e
    bad = [
        t.text
        for t in toks
        if (t.kind == "punct" and t.text == ";")
        or (
            t.kind == "word"
            and t.low in sqltext.WRITE_WORDS | sqltext.DDL_WORDS | {"grant", "replace"}
            and not (t.low == "replace" and _is_call(toks, t))
        )
    ]
    if sqltext.transaction_words(toks) and not bad:
        bad = ["transaction control"]
    if bad or not toks:
        raise ToolError(
            f"The filter must be a WHERE condition only; found '{bad[0] if bad else 'nothing'}'.",
            code="invalid_sql",
            hint=hint,
        )
    if conn.spec.kind == "postgres":
        _refuse_side_effects(filter_sql, "db.add_layer")
    if conn.spec.kind == "postgres" and table is not None:
        source = quote_ident(conn, table.schema(), table.tableName())
        probe = f"SELECT 1 FROM {source} WHERE {filter_sql}"
        try:
            _pg_run_read(conn, probe, 30, offset=0, limit=0)
            _pg_guard_read(conn, sqltext.classify(probe, "postgres"), 30, purpose="db.add_layer")
        except ToolError as e:
            if e.code == "side_effect":
                raise
            raise ToolError(
                f"The server does not accept the filter as a WHERE condition: {e.message}",
                code="invalid_sql",
                hint=hint,
            ) from e


def _is_call(toks: list[sqltext.Token], t: sqltext.Token) -> bool:
    """True if the word ``t`` is followed by ``(``: ``replace(name, 'a', 'b')``."""
    k = toks.index(t)
    return k + 1 < len(toks) and toks[k + 1].text == "("


def _detect_geometry_column(conn: Conn, sql: str) -> str | None:
    """The geometry column of a query's result, from its first row (QGIS does not guess)."""
    try:
        if conn.spec.kind == "postgres":
            cols, rows = _pg_run_read(conn, sql, 60, offset=0, limit=1)
            for name, value in zip(cols, rows[0] if rows else [], strict=False):
                if isinstance(value, str) and _HEX_WKB.match(value):
                    return name
            return None
        if conn.spec.file:
            cols, rows, _ = _gdal_read(conn, sql, 0, 1)
            return cols[-1] if rows and isinstance(rows[0][-1], dict) else None
    except ToolError:
        return None
    return None


def query_layer(
    conn: Conn, sql: str, *, key: str | None, geometry_column: str | None, name: str
) -> Any:
    """A layer from a read-only SELECT (QGIS ``createSqlVectorLayer``)."""
    from qgis.core import QgsAbstractDatabaseProviderConnection

    stmt = _single_statement(conn, sql, purpose="add_layer")
    if not stmt.reads_only or stmt.verb not in ("select", "with"):
        raise ToolError("A query layer needs one SELECT statement.", code="not_read_only")
    if not _cap(conn.qconn, "SqlLayers"):
        raise ToolError(
            f"{conn.spec.label} connections cannot make query layers in QGIS.", code="unsupported"
        )
    if conn.spec.kind == "postgres":
        # QGIS wraps the text in its own queries, outside a read-only transaction: have the
        # server confirm first that it is exactly one statement returning rows, and look
        # for functions with side effects: QGIS runs the query again on every redraw.
        _pg_guard_read(conn, stmt, 60, purpose="db.add_layer")
        _pg_run_read(conn, stmt.text, 60, offset=0, limit=0)
    opts = QgsAbstractDatabaseProviderConnection.SqlVectorLayerOptions()
    opts.sql = stmt.text
    opts.layerName = name
    if key:
        opts.primaryKeyColumns = [key]
    geometry_column = geometry_column or _detect_geometry_column(conn, stmt.text)
    if geometry_column:
        opts.geometryColumn = geometry_column
    try:
        layer = conn.qconn.createSqlVectorLayer(opts)
    except Exception as e:
        raise ToolError(
            f"QGIS could not make a layer from the query: {_clean_error(str(e))}",
            code="open_failed",
        ) from e
    if layer is None or not layer.isValid():
        err = layer.error().summary() if layer is not None and layer.error() else ""
        raise ToolError(
            f"QGIS could not make a layer from the query: {_clean_error(err) or 'invalid'}",
            code="open_failed",
            hint="Select a geometry column and a unique key column (pass key).",
        )
    return layer


# ----------------------------------------------------------------------------------------
# Import a layer into a database
# ----------------------------------------------------------------------------------------


@dataclass
class ImportResult:
    """A layer written into a database table and counted there.

    Args:
        layer: Source layer.
        connection: Connection name.
        schema: Schema of the new table.
        table: Table name.
        rows: Rows in the table, counted after the import.
        source_rows: Features that were to be imported.
        geometry_column: Geometry column ("" for a table without geometry).
        geometry_type: Geometry type in the table.
        crs: CRS of the table.
        primary_key: Primary key column(s).
        spatial_index: A spatial index exists.
        columns: Column names and database types.
        renamed: Fields whose names changed (source name -> table column).
    """

    layer: str
    connection: str
    schema: str
    table: str
    rows: int | None
    source_rows: int
    geometry_column: str
    geometry_type: str | None
    crs: str | None
    primary_key: list[str]
    spatial_index: bool | None
    columns: list[ColumnInfo]
    renamed: dict[str, str] = field(default_factory=dict)


#: Default geometry and key column names (what QGIS 3.44+ connections report).
DEFAULT_COLUMNS = {"postgres": ("geom", "id"), "geopackage": ("geom", "pk"),
                   "spatialite": ("geom", "pk")}  # fmt: skip


def default_columns(conn: Conn) -> tuple[str, str]:
    """The connection's default geometry and primary key column names.

    The connection methods arrived in QGIS 3.44; older versions use the same defaults.
    """
    geom, pk = DEFAULT_COLUMNS.get(conn.spec.kind, ("geom", "id"))
    qconn = conn.qconn
    if hasattr(qconn, "defaultGeometryColumnName"):
        geom = qconn.defaultGeometryColumnName() or geom
    if hasattr(qconn, "defaultPrimaryKeyColumnName"):
        pk = qconn.defaultPrimaryKeyColumnName() or pk
    return geom, pk


def import_layer(
    conn: Conn,
    layer: Any,
    table: str,
    *,
    schema: str | None,
    overwrite: bool,
    geometry_column: str | None,
    primary_key: str | None,
    lowercase: bool,
    spatial_index: bool,
    crs: str | None,
    filter_expr: str | None,
) -> ToolResult[ImportResult]:
    """Write a project layer into a new table (see ``db.import_layer``)."""
    from qgis.core import (
        QgsFeatureRequest,
        QgsVectorLayer,
        QgsVectorLayerExporter,
    )

    result: ToolResult[ImportResult] = ToolResult()
    if not isinstance(layer, QgsVectorLayer):
        raise ToolError(
            "Only vector layers can be imported into a database table.", code="invalid_arguments"
        )
    if not _cap(conn.qconn, "CreateVectorTable"):
        raise ToolError(
            f"This {conn.spec.label} connection cannot create tables.", code="unsupported"
        )
    schema = conn.spec.schema if schema is None else schema
    if conn.spec.file:
        schema = ""
    if conn.spec.kind == "postgres" and lowercase:
        table = table.lower()
    exists = _table_exists(conn, schema, table)
    if exists and not overwrite:
        raise ToolError(
            f"The table {quote_ident(conn, schema, table)} already exists.",
            code="already_exists",
            hint="Choose another table name, or pass overwrite=true to replace it.",
        )
    if exists:
        _refuse_if_loaded(conn, schema, table)
        if conn.spec.kind == "postgres":
            _guard_pg_table(conn, schema, table)
    if conn.spec.file:
        from mcp_for_qgis_host.paths import guard_write

        guard_write(str(conn.path))  # allowed folder, not a protected layer's source; logged
    source = layer
    if filter_expr:
        source = layer.materialize(QgsFeatureRequest().setFilterExpression(filter_expr))
    source_rows = int(source.featureCount())
    dest_crs = refs.crs(crs) if crs else layer.crs()
    default_geom, default_pk = default_columns(conn)
    geom_col = (geometry_column or default_geom) if layer.isSpatial() else ""
    pk = primary_key or default_pk
    uri, provider, options = _export_target(
        conn, schema, table, geom_col, pk, overwrite=overwrite, lowercase=lowercase
    )
    err, msg = QgsVectorLayerExporter.exportLayer(source, uri, provider, dest_crs, False, options)[
        :2
    ]
    if int(getattr(err, "value", err)) != 0:
        raise ToolError(
            f"The import failed: {_clean_error(msg) or err}",
            code="import_failed",
            hint="Check that the user may create tables in this schema, and the field names.",
        )
    if conn.spec.kind == "postgres":
        run_rows(conn, f"ANALYZE {quote_ident(conn, schema, table)}")
    update_statistics(conn)
    t = find_table(_reopen(conn), table, schema if not conn.spec.file else None)
    geoms = _geometry_columns(t)
    index: bool | None = None
    if geoms:
        index = _ensure_index(conn, schema, table, geoms[0].name, create=spatial_index)
    rows = _count(conn, schema, table, timeout_s=300)
    cols = [
        ColumnInfo(
            f.name(),
            f.typeName(),
            f.length() if f.length() > 0 else None,
            f.precision() if f.precision() > 0 else None,
            f.comment() or None,
        )
        for f in conn.qconn.fields(schema, table)
    ]
    renamed = _renamed(source, {c.name for c in cols})
    if rows != source_rows:
        result.warn(
            "import_incomplete",
            f"The table has {rows if rows is not None else 'an unknown number of'} rows but "
            f"{source_rows:,} features were sent: some were not written (invalid geometries "
            "or values the column types refuse?).",
            Severity.CRITICAL,
            rows=rows,
            source_rows=source_rows,
        )
    if renamed:
        result.warn(
            "fields_renamed",
            f"{len(renamed)} field name(s) changed in the database: "
            + ", ".join(f"{a} -> {b}" for a, b in list(renamed.items())[:10]),
            Severity.INFO,
            renamed=renamed,
        )
    if geoms and index is False:
        result.warn("no_spatial_index", "The table has no spatial index.", Severity.WARNING)
    result.data = ImportResult(
        layer=layer.name(),
        connection=conn.name,
        schema=schema,
        table=t.tableName(),
        rows=rows,
        source_rows=source_rows,
        geometry_column=geoms[0].name if geoms else "",
        geometry_type=geoms[0].type if geoms else None,
        crs=geoms[0].crs if geoms else None,
        primary_key=list(t.primaryKeyColumns()),
        spatial_index=index,
        columns=cols,
        renamed=renamed,
    )
    return result


def _reopen(conn: Conn) -> Conn:
    """A fresh connection object (QGIS caches table lists per connection)."""
    return _open(conn.name, conn.spec, conn.uri, conn.path, saved=conn.saved)


def _table_exists(conn: Conn, schema: str, table: str) -> bool:
    try:
        return bool(conn.qconn.tableExists(schema, table))
    except Exception:
        return any(t.tableName() == table for t in conn.qconn.tables(schema))


def _refuse_if_loaded(conn: Conn, schema: str, table: str) -> None:
    from qgis.core import QgsDataSourceUri, QgsProject

    target = _db_identity(conn.spec.kind, conn.uri, conn.path)
    for layer in QgsProject.instance().mapLayers().values():
        src = layer.source()
        if conn.spec.kind == "geopackage":
            same = (
                layer.providerType() == "ogr"
                and f"layername={table}" in src
                and _db_identity("geopackage", "", src.split("|", 1)[0]) == target
            )
        else:
            u = QgsDataSourceUri(src)
            ident = _db_identity(conn.spec.kind, src, u.database() if conn.spec.file else None)
            same = (
                layer.providerType() == conn.spec.provider
                and ident == target
                and u.table() == table
                and u.schema() in (schema, "")
            )
        if same:
            raise ToolError(
                f"Layer '{layer.name()}' shows the table {table}; overwriting it would leave "
                "that layer broken.",
                code="output_in_use",
                hint="Import into a new table name, or remove the layer first (layers.remove).",
            )


def _export_target(
    conn: Conn, schema: str, table: str, geom: str, pk: str, *, overwrite: bool, lowercase: bool
) -> tuple[str, str, dict[str, Any]]:
    from qgis.core import QgsDataSourceUri

    options: dict[str, Any] = {"overwrite": overwrite}
    if conn.spec.kind == "geopackage":
        options.update({"layerName": table, "update": True, "driverName": "GPKG"})
        if geom:
            options["layerOptions"] = [f"GEOMETRY_NAME={geom}", f"FID={pk}"]
        return str(conn.path), "ogr", options
    u = QgsDataSourceUri(conn.uri)
    u.setDataSource(schema, table, geom, "", pk)
    if conn.spec.kind == "postgres":
        options["lowercaseFieldNames"] = lowercase
    return str(u.uri(False)), conn.spec.provider, options


def _ensure_index(conn: Conn, schema: str, table: str, geom: str, *, create: bool) -> bool | None:
    from qgis.core import QgsAbstractDatabaseProviderConnection

    try:
        if _cap(conn.qconn, "SpatialIndexExists") and conn.qconn.spatialIndexExists(
            schema, table, geom
        ):
            return True
        if create and _cap(conn.qconn, "CreateSpatialIndex"):
            opts = QgsAbstractDatabaseProviderConnection.SpatialIndexOptions()
            opts.geometryColumnName = geom
            conn.qconn.createSpatialIndex(schema, table, opts)
            return bool(conn.qconn.spatialIndexExists(schema, table, geom))
    except Exception:
        return None
    return False


def _renamed(source: Any, columns: set[str]) -> dict[str, str]:
    lower = {c.lower(): c for c in columns}
    out = {}
    for f in source.fields():
        name = f.name()
        if name in columns:
            continue
        hit = lower.get(name.lower()) or lower.get(re.sub(r"\W", "_", name).lower())
        out[name] = hit or "(not found)"
    return out
