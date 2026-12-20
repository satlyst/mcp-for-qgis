# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""SQL text handling for the database tools: split, classify, inspect.

A lexer, not a parser. It knows quoting and comments well enough to split scripts and to find
keywords outside strings, following each database's own rules:

- ``'...'`` strings with ``''`` escapes; ``E'...'`` strings with backslash escapes (PostgreSQL);
- ``"..."`` identifiers;
- ``$tag$...$tag$`` dollar quoting (PostgreSQL);
- ``[...]`` (SQL Server, SQLite) and backtick identifiers (SQLite);
- ``--`` comments, which PostgreSQL ends at a carriage return as well as at a line feed;
- ``/* */`` comments, nested on PostgreSQL and SQL Server only.

Text that two servers (or two settings of one server) would read differently is refused
instead of guessed: a backslash before a quote in a plain PostgreSQL string (its meaning
depends on ``standard_conforming_strings``), a lone carriage return in a ``--`` comment
outside PostgreSQL, ``/*`` inside a comment and Oracle ``q'[...]'`` quoting on the databases
MCP for QGIS has not been tested against, a NUL character (the client library cuts the text
there) and unbalanced parentheses.

The lexer is not the guard. On PostgreSQL the server itself runs the user's text as exactly
one statement inside a read-only transaction (see :mod:`mcp_for_qgis_host.db`); file databases are
read through a read-only handle. Only SQL Server, Oracle and HANA rest on this lexer alone,
and the database tools say so in their results. For those three the rules are stricter and
follow each vendor's grammar (:data:`LEXICAL_RULES`): a read starts with SELECT or WITH, and
words that can only begin another statement, run a procedure or dynamic SQL, lock rows or
advance a sequence make it a write.

It also names what a read-only transaction does not stop on PostgreSQL
(:data:`PG_SIDE_EFFECTS`): functions that act outside the transaction or on the session.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Dialect = Literal["postgres", "sqlite", "mssql", "oracle", "hana", "generic"]
#: Dialects whose read-only check is this lexer alone (no server-side guard).
LEXICAL_DIALECTS = ("mssql", "oracle", "hana", "generic")

#: First words of statements that only read.
READ_VERBS = {"select", "with", "values", "table", "show", "explain", "pragma", "describe"}
#: Statements that manage transactions: ``db.execute`` runs each call in its own transaction.
TRANSACTION_VERBS = {
    "begin",
    "commit",
    "rollback",
    "start",
    "end",
    "savepoint",
    "release",
    "abort",
    "prepare",
}
#: Words that end or split a transaction wherever they stand (``ON COMMIT DROP``, SQLite's
#: ``OR ROLLBACK`` and ``RAISE(ABORT, ...)`` are not statements and are left alone).
TRANSACTION_WORDS = {"commit", "rollback", "abort", "savepoint"}
#: Two-word forms: ``BEGIN``, ``END``, ``SET`` and ``RELEASE`` alone are too common in SQL
#: (``CASE ... END``, trigger bodies, ``UPDATE ... SET``) to refuse.
TRANSACTION_PAIRS = {
    "start": {"transaction"},
    "begin": {"transaction", "work", "isolation", "deferred", "immediate", "exclusive"},
    "end": {"transaction", "work"},
    "prepare": {"transaction"},
    "release": {"savepoint"},
    "set": {"transaction", "transaction_read_only", "default_transaction_read_only"},
}
#: Words that write. REPLACE is not here: it is a write as the statement's verb (``REPLACE
#: INTO``, which also has INTO) but a function in ``SELECT replace(name, 'a', 'b')``.
WRITE_WORDS = {"insert", "update", "delete", "merge", "upsert", "into"}
DDL_WORDS = {"create", "drop", "alter", "truncate"}
#: What a ``WITH ...`` statement can go on to do.
MAIN_VERBS = {"select", "insert", "update", "delete", "merge", "values", "table", "replace"}
ROW_READERS = {"select", "values", "table"}
DML_VERBS = {"insert", "update", "delete", "merge", "replace"}
#: SQLite PRAGMAs that only report. Every other PRAGMA, and any of these given a value,
#: counts as a write (``PRAGMA user_version(7)`` sets the version).
READ_PRAGMAS = {
    "application_id",
    "collation_list",
    "compile_options",
    "data_version",
    "database_list",
    "encoding",
    "foreign_key_check",
    "foreign_key_list",
    "foreign_keys",
    "freelist_count",
    "function_list",
    "index_info",
    "index_list",
    "index_xinfo",
    "integrity_check",
    "journal_mode",
    "module_list",
    "page_count",
    "page_size",
    "pragma_list",
    "quick_check",
    "schema_version",
    "table_info",
    "table_list",
    "table_xinfo",
    "user_version",
}
#: Read PRAGMAs whose parenthesis names what to report on (a table, an index, a row limit).
PRAGMAS_WITH_ARGUMENT = {
    "foreign_key_check",
    "foreign_key_list",
    "index_info",
    "index_list",
    "index_xinfo",
    "integrity_check",
    "quick_check",
    "table_info",
    "table_list",
    "table_xinfo",
}
#: Functions whose results are in CRS units, i.e. degrees on a geographic CRS.
METRIC_FUNCTIONS = {
    "st_area",
    "st_length",
    "st_length2d",
    "st_length3d",
    "st_perimeter",
    "st_perimeter2d",
    "st_distance",
    "st_dwithin",
    "st_buffer",
    "st_expand",
    "st_maxdistance",
    "st_hausdorffdistance",
    "st_frechetdistance",
    "st_offsetcurve",
    "st_shortestline",
    "st_longestline",
    "glength",
}
#: Words that show the query measures on the ellipsoid (ST_Transform is judged by its target).
GEODETIC_WORDS = {
    "geography",
    "st_distancesphere",
    "st_distancespheroid",
    "st_lengthspheroid",
    "st_length_spheroid",
    "st_perimeterspheroid",
    "geodesiclength",
    "greatcirclelength",
    "st_geodesic",
}
#: Statements PostgreSQL refuses inside a transaction block.
NON_TRANSACTIONAL = (
    ("vacuum",),
    ("create", "database"),
    ("drop", "database"),
    ("alter", "system"),
    ("create", "tablespace"),
    ("drop", "tablespace"),
)

#: A read on a database with no server-side guard starts with one of these (``EXPLAIN PLAN``
#: writes a plan table on Oracle and HANA; ``VALUES`` alone is not a statement there).
LEXICAL_READ_VERBS = {"select", "with"}
#: Words that join two SELECTs into one statement; any other top-level SELECT after the
#: first begins a second statement (Transact-SQL needs no semicolon between statements).
SET_OPERATORS = {"union", "all", "except", "intersect", "minus", "distinct"}
_ANOTHER = "begins another statement (Transact-SQL needs no semicolon between statements)"
_SERVER = "changes the server, its permissions or its data"
#: Transact-SQL reserved keywords that cannot be part of one SELECT, and why. Being
#: reserved, none can be an unquoted column or table name, so a plain query never has them.
#: (Microsoft Learn: "Reserved Keywords (Transact-SQL)", "EXECUTE", "OPENROWSET".)
MSSQL_NOT_READ = {
    "exec": "runs a procedure or dynamic SQL",
    "execute": "runs a procedure or dynamic SQL",
    "openrowset": "sends a statement to another data source or reads a file",
    "openquery": "sends a statement, which may write, to a linked server",
    "opendatasource": "opens another data source",
    **dict.fromkeys(
        ("declare", "set", "if", "while", "begin", "goto", "return", "print", "raiserror",
         "waitfor", "break", "continue", "use"),
        _ANOTHER,
    ),
    **dict.fromkeys(
        ("grant", "revoke", "deny", "backup", "restore", "dbcc", "kill", "shutdown",
         "reconfigure", "checkpoint", "bulk", "writetext", "updatetext", "readtext", "setuser",
         "revert", "load", "dump"),
        _SERVER,
    ),
}  # fmt: skip
#: Words that begin a statement in a Transact-SQL batch: where a WHERE clause stops counting.
#: SET is left out: it is also the middle of every UPDATE.
MSSQL_STARTERS = (set(MSSQL_NOT_READ) - {"set"}) | {
    "select", "insert", "update", "delete", "merge", "truncate", "drop", "create", "alter",
}  # fmt: skip
#: Oracle-supplied packages that run SQL text, reach the network or the server's files, or
#: start jobs: a SELECT calling them is not a read. (Oracle "PL/SQL Packages and Types
#: Reference".)
ORACLE_PACKAGES = {
    "dbms_sql", "dbms_xmlgen", "dbms_xmlquery", "dbms_xmlstore", "dbms_xmlsave",
    "dbms_scheduler", "dbms_job", "dbms_pipe", "dbms_alert", "dbms_lock", "dbms_java",
    "dbms_ldap", "dbms_aq", "dbms_aqadm", "dbms_session", "dbms_stats", "dbms_mview",
    "dbms_flashback", "dbms_network_acl_admin", "dbms_redefinition", "dbms_utility",
    "utl_file", "utl_http", "utl_tcp", "utl_smtp", "utl_mail", "utl_inaddr",
    "httpuritype",
}  # fmt: skip
#: What the lexical check covers, per dialect, for results and the ADR.
LEXICAL_RULES = {
    "mssql": "one statement that starts with SELECT or WITH; no INTO, no second statement in "
    "the batch, no EXEC, OPENROWSET/OPENQUERY/OPENDATASOURCE, NEXT VALUE FOR or "
    "data-changing keyword",
    "oracle": "one statement that starts with SELECT or WITH; no FOR UPDATE, no NEXTVAL, no "
    "PL/SQL declared in WITH, no call to a package that runs SQL text or reaches files or "
    "the network (DBMS_SQL, DBMS_XMLGEN, UTL_FILE, UTL_HTTP...), no data-changing keyword",
    "hana": "one statement that starts with SELECT or WITH; no INTO, no FOR UPDATE or FOR "
    "SHARE LOCK, no NEXTVAL, no data-changing keyword",
}
LEXICAL_RULES["generic"] = LEXICAL_RULES["oracle"]
#: What no text check can see, per dialect.
LEXICAL_GAPS = {
    "mssql": "what a view, a synonym, a CLR or user-defined function or a trigger does",
    "oracle": "what a view, a synonym or a user-defined function does (a function with "
    "PRAGMA AUTONOMOUS_TRANSACTION can write and commit from inside a SELECT)",
    "hana": "what a view, a synonym or a user-defined function does",
}
LEXICAL_GAPS["generic"] = LEXICAL_GAPS["oracle"]

_OTHER_CONNECTION = (
    "runs SQL over another connection, outside this transaction: what it writes is neither "
    "read-only nor rolled back"
)
_SERVER_FILES = "reads or writes files on the database server"
_LARGE_OBJECT = "writes a large object, which PostgreSQL 14 allows in a read-only transaction"
_SESSION = "changes the session, which QGIS keeps open and reuses for later calls and layers"
_CONTROL = "acts on the server or on other sessions, not on data, and is not rolled back"
_DYNAMIC = "runs SQL text built at run time, which cannot be checked before it runs"
#: PostgreSQL functions whose effect a read-only transaction does not stop (each verified on
#: PostgreSQL 14: it ran inside ``SET TRANSACTION READ ONLY``), and why they are refused in
#: reads. ``nextval`` and ``setval`` are not here: the server refuses them itself ("cannot
#: execute nextval() in a read-only transaction").
PG_SIDE_EFFECTS = {
    **dict.fromkeys(("lo_import", "lo_export", "pg_read_file", "pg_read_binary_file",
                     "pg_ls_dir", "pg_ls_logdir", "pg_ls_waldir", "pg_ls_tmpdir",
                     "pg_ls_archive_statusdir", "pg_stat_file", "pg_file_write",
                     "pg_file_sync", "pg_file_rename", "pg_file_unlink", "pg_logdir_ls"),
                    _SERVER_FILES),
    **dict.fromkeys(("lo_create", "lo_creat", "lo_from_bytea", "lo_put", "lowrite",
                     "lo_unlink", "lo_truncate", "lo_truncate64"), _LARGE_OBJECT),
    **dict.fromkeys(("set_config", "pg_advisory_lock", "pg_advisory_lock_shared",
                     "pg_try_advisory_lock", "pg_try_advisory_lock_shared",
                     "pg_advisory_unlock", "pg_advisory_unlock_shared",
                     "pg_advisory_unlock_all", "pg_advisory_xact_lock",
                     "pg_advisory_xact_lock_shared", "pg_try_advisory_xact_lock",
                     "pg_try_advisory_xact_lock_shared"), _SESSION),
    **dict.fromkeys(("pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf",
                     "pg_rotate_logfile", "pg_promote", "pg_switch_wal",
                     "pg_create_restore_point", "pg_start_backup", "pg_stop_backup",
                     "pg_backup_start", "pg_backup_stop", "pg_wal_replay_pause",
                     "pg_wal_replay_resume", "pg_logical_emit_message", "pg_notify",
                     "pg_stat_reset", "pg_stat_reset_shared",
                     "pg_stat_reset_single_table_counters",
                     "pg_stat_reset_single_function_counters", "pg_stat_reset_slru",
                     "pg_stat_reset_replication_slot", "pg_stat_statements_reset",
                     "pg_create_physical_replication_slot",
                     "pg_create_logical_replication_slot", "pg_drop_replication_slot",
                     "pg_copy_physical_replication_slot", "pg_copy_logical_replication_slot",
                     "pg_replication_slot_advance", "pg_logical_slot_get_changes",
                     "pg_logical_slot_get_binary_changes", "pg_replication_origin_create",
                     "pg_replication_origin_drop", "pg_replication_origin_advance",
                     "pg_replication_origin_session_setup",
                     "pg_import_system_collations", "pg_log_backend_memory_contexts"),
                    _CONTROL),
    **dict.fromkeys(("query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema",
                     "cursor_to_xml", "cursor_to_xmlschema"), _DYNAMIC),
}  # fmt: skip
#: What to do instead, by reason.
PG_ALTERNATIVES = {
    _OTHER_CONNECTION: "Open the other database with db.connect and query it with db.query.",
    _SERVER_FILES: "Server files are outside the database tools; read tables instead.",
    _LARGE_OBJECT: "Large objects can only be changed with db.execute.",
    _SESSION: "Read settings with current_setting('name') or SHOW name. Settings and locks "
    "cannot be changed from a read.",
    _CONTROL: "This is server administration, not a read; a database administrator runs it "
    "outside MCP for QGIS.",
    _DYNAMIC: "Write the inner query as the statement itself (or as a subquery).",
}


def pg_side_effect(name: str) -> str | None:
    """Why the PostgreSQL function ``name`` is not a read, or None if it is not listed."""
    low = name.lower()
    if low == "dblink" or low.startswith("dblink_"):
        return _OTHER_CONNECTION
    return PG_SIDE_EFFECTS.get(low)


#: Functions that write files on the server: a rollback does not take the file back.
PG_FILE_WRITERS = {"lo_export", "pg_file_write", "pg_file_sync", "pg_file_rename", "pg_file_unlink"}


def escapes_transaction(name: str) -> bool:
    """True for functions whose writes a rollback cannot undo (another connection, files)."""
    return pg_side_effect(name) == _OTHER_CONNECTION or name.lower() in PG_FILE_WRITERS


@dataclass
class Token:
    """One lexical token.

    Args:
        kind: ``word``, ``number``, ``string``, ``ident`` (quoted identifier), ``punct``.
        text: Its text; for ``ident`` without the quotes; for ``word`` lower-cased in ``low``.
        depth: Parenthesis depth (0 = top level).
        start: Offset in the statement.
    """

    kind: str
    text: str
    depth: int
    start: int

    @property
    def low(self) -> str:
        """Lower-cased text."""
        return self.text.lower()


class SqlLexError(ValueError):
    """Text that cannot be read safely: unterminated or ambiguous quoting or comments."""


#: PostgreSQL's whitespace. Python's ``str.isspace`` also accepts characters (no-break space,
#: U+0085, ...) that the servers read as part of an identifier.
_SPACE = " \t\n\r\f\v"
_DIGITS = "0123456789"


def _ident_start(c: str) -> bool:
    """Letters, ``_`` and every non-ASCII character start an identifier (PostgreSQL, SQLite)."""
    return c == "_" or ("a" <= c.lower() <= "z") or ord(c) >= 128


def _ident_part(c: str) -> bool:
    return _ident_start(c) or c in _DIGITS or c == "$"


def tokenize(sql: str, dialect: Dialect = "generic") -> list[Token]:  # noqa: PLR0912, PLR0915
    """Tokens of ``sql`` outside comments.

    Raises:
        SqlLexError: For an unterminated or ambiguous quote or comment, a NUL character or
            unbalanced parentheses.
    """
    if "\x00" in sql:
        # libpq and SQLite take C strings: the server would see only the text before the NUL.
        raise SqlLexError("The SQL contains a NUL character.")
    if dialect in ("oracle", "hana"):
        dialect = "generic"  # the same quoting and comment rules; the grammar differs later
    out: list[Token] = []
    i, n, depth = 0, len(sql), 0
    while i < n:
        c = sql[i]
        if c in _SPACE:
            i += 1
        elif sql.startswith("--", i):
            i = _skip_line_comment(sql, i, dialect)
        elif sql.startswith("/*", i):
            i = _skip_block_comment(sql, i, dialect)
        elif c == "'":
            j = _end_of_string(sql, i, dialect)
            out.append(Token("string", sql[i + 1 : j - 1], depth, i))
            i = j
        elif c in "eE" and dialect == "postgres" and sql.startswith("'", i + 1):
            # Only PostgreSQL has E'...' strings; elsewhere this is a name and then a string.
            j = _end_of_quoted(sql, i + 1, "'", backslash=True)
            out.append(Token("string", sql[i + 2 : j - 1], depth, i))
            i = j
        elif c == '"':
            j = _end_of_quoted(sql, i, '"', backslash=False)
            out.append(Token("ident", sql[i + 1 : j - 1].replace('""', '"'), depth, i))
            i = j
        elif c == "`" and dialect in ("sqlite", "generic"):
            j = _end_of_quoted(sql, i, "`", backslash=False)
            out.append(Token("ident", sql[i + 1 : j - 1], depth, i))
            i = j
        elif c == "[" and dialect in ("mssql", "sqlite"):
            j = _end_of_bracket(sql, i, doubled=dialect == "mssql")
            out.append(Token("ident", sql[i + 1 : j - 1], depth, i))
            i = j
        elif c == "$" and dialect == "postgres" and (tag := _dollar_tag(sql, i)):
            j = sql.find(tag, i + len(tag))
            if j < 0:
                raise SqlLexError(f"Unterminated dollar quote {tag} at offset {i}.")
            out.append(Token("string", sql[i + len(tag) : j], depth, i))
            i = j + len(tag)
        elif _ident_start(c):
            j = i + 1
            while j < n and _ident_part(sql[j]):
                j += 1
            if dialect == "generic" and sql[i:j].lower() in ("q", "nq") and sql.startswith("'", j):
                raise SqlLexError(
                    f"Oracle q'...' quoting at offset {i} is not supported; use a plain string."
                )
            out.append(Token("word", sql[i:j], depth, i))
            i = j
        elif c in _DIGITS:
            j = _end_of_number(sql, i)
            out.append(Token("number", sql[i:j], depth, i))
            i = j
        else:
            if c == ")":
                if depth == 0:
                    raise SqlLexError(f"Unbalanced ')' at offset {i}.")
                depth -= 1
            out.append(Token("punct", c, depth, i))
            if c == "(":
                depth += 1
            i += 1
    if depth:
        raise SqlLexError("Unbalanced '(': a parenthesis is never closed.")
    return out


def _end_of_number(sql: str, i: int) -> int:
    """Offset just past ``12``, ``1.5`` or ``1.5e-3``; letters after a number are a new token."""
    n, j = len(sql), i
    while j < n and sql[j] in _DIGITS:
        j += 1
    if j < n and sql[j] == ".":
        j += 1
        while j < n and sql[j] in _DIGITS:
            j += 1
    if j < n and sql[j] in "eE":
        k = j + 1
        if k < n and sql[k] in "+-":
            k += 1
        if k < n and sql[k] in _DIGITS:
            while k < n and sql[k] in _DIGITS:
                k += 1
            j = k
    return j


def _skip_line_comment(sql: str, i: int, dialect: Dialect) -> int:
    """Offset of the line end that closes the ``--`` comment at ``i``.

    PostgreSQL ends the comment at a carriage return or a line feed; SQLite only at a line
    feed. A lone carriage return would hide the rest of the line from one and show it to the
    other, so outside PostgreSQL it is refused.
    """
    n, j = len(sql), i
    while j < n and sql[j] not in "\r\n":
        j += 1
    if j < n and sql[j] == "\r" and dialect != "postgres" and not sql.startswith("\n", j + 1):
        raise SqlLexError(
            f"A carriage return inside the -- comment at offset {i} is ambiguous; "
            "end the line with a line feed."
        )
    return j


def _skip_block_comment(sql: str, i: int, dialect: Dialect) -> int:
    """Offset just past the ``/* */`` comment at ``i``.

    PostgreSQL and SQL Server nest comments; SQLite does not, so there the first ``*/`` ends
    it. For the other databases (Oracle, HANA) a ``/*`` inside a comment is refused: read
    one way it hides what follows, read the other way it does not.
    """
    nested = dialect in ("postgres", "mssql")
    level, j, n = 1, i + 2, len(sql)
    while j < n:
        if sql.startswith("*/", j):
            level -= 1
            j += 2
            if level == 0:
                return j
        elif sql.startswith("/*", j):
            if nested:
                level += 1
                j += 2
                continue
            if dialect == "generic":
                raise SqlLexError(
                    f"'/*' inside the comment at offset {i} is ambiguous on this database; "
                    "remove the inner comment."
                )
            j += 1  # SQLite: "/*/" inside a comment ends it
        else:
            j += 1
    raise SqlLexError(f"Unterminated /* comment at offset {i}.")


def _end_of_string(sql: str, i: int, dialect: Dialect) -> int:
    """Offset just past the plain ``'...'`` string starting at ``i``.

    PostgreSQL reads a backslash in a plain string as an escape when
    ``standard_conforming_strings`` is off. A string that would end at different places under
    the two settings is refused, so the result does not depend on the setting.
    """
    end = _end_of_quoted(sql, i, "'", backslash=False)
    if dialect == "postgres" and "\\" in sql[i:end]:
        try:
            other = _end_of_quoted(sql, i, "'", backslash=True)
        except SqlLexError:
            other = -1
        if other != end:
            raise SqlLexError(
                f"The string at offset {i} has a backslash before a quote, which PostgreSQL "
                "reads differently depending on standard_conforming_strings; write it as "
                "E'...' with \\\\ and \\' escapes."
            )
    return end


def _end_of_quoted(sql: str, i: int, quote: str, *, backslash: bool) -> int:
    """Offset just past the closing ``quote`` of the quoted text starting at ``i``."""
    j = i + 1
    while j < len(sql):
        ch = sql[j]
        if backslash and ch == "\\":
            j += 2
            continue
        if ch == quote:
            if j + 1 < len(sql) and sql[j + 1] == quote:
                j += 2
                continue
            return j + 1
        j += 1
    what = "string" if quote == "'" else "identifier"
    raise SqlLexError(f"Unterminated {what} starting at offset {i}.")


def _end_of_bracket(sql: str, i: int, *, doubled: bool) -> int:
    """Offset just past ``[identifier]``; SQL Server writes a ``]`` inside it as ``]]``."""
    j = i + 1
    while j < len(sql):
        if sql[j] == "]":
            if doubled and sql.startswith("]", j + 1):
                j += 2
                continue
            return j + 1
        j += 1
    raise SqlLexError(f"Unterminated [identifier] at offset {i}.")


def _dollar_tag(sql: str, i: int) -> str | None:
    """``$tag$`` (or ``$$``) starting at ``i``; None for ``$1`` parameters."""
    j = i + 1
    if j < len(sql) and sql[j] in _DIGITS:
        return None
    while j < len(sql) and (_ident_start(sql[j]) or sql[j] in _DIGITS):
        j += 1
    if j < len(sql) and sql[j] == "$":
        return sql[i : j + 1]
    return None


def split_statements(sql: str, dialect: Dialect = "generic") -> list[str]:
    """Split a script into statements at top-level semicolons; empty ones are dropped.

    A SQLite ``CREATE TRIGGER ... BEGIN ...; END`` stays whole: its body ends at ``; END``,
    as SQLite itself decides it.

    Raises:
        SqlLexError: For text :func:`tokenize` refuses.
    """
    toks = tokenize(sql, dialect)
    cuts, first = [], 0
    for k, t in enumerate(toks):
        if t.kind != "punct" or t.text != ";" or t.depth:
            continue
        if dialect == "sqlite" and _is_trigger(toks[first:k]):
            closed = k - 2 >= first and toks[k - 1].low == "end" and toks[k - 2].text == ";"
            if not closed:
                continue
        cuts.append(t.start)
        first = k + 1
    parts, prev = [], 0
    for cut in [*cuts, len(sql)]:
        piece = sql[prev:cut].strip()
        if tokenize(piece, dialect):
            parts.append(piece)
        prev = cut + 1
    return parts


def _is_trigger(toks: list[Token]) -> bool:
    words = [t.low for t in toks[:3] if t.kind == "word"]
    return words[:2] == ["create", "trigger"] or (
        len(words) == 3
        and words[0] == "create"
        and words[1] in ("temp", "temporary")
        and words[2] == "trigger"
    )


@dataclass
class Statement:
    """What one statement does.

    Args:
        text: The statement, without a trailing semicolon.
        verb: Its first word, lower case (``select``, ``with``, ``update``, ...).
        reads_only: True if nothing in it writes (lexically).
        why_not_read: For a statement that looks like a read but is not one: the word that
            makes it a write and why (``EXEC runs a procedure or dynamic SQL``).
        batch: More than one statement without a semicolon between them (Transact-SQL).
        action: What it does once ``WITH ...`` and ``EXPLAIN ANALYZE`` are looked through:
            ``delete`` for ``WITH a AS (...) DELETE FROM t``.
        data_loss: Why it can destroy data (``DROP TABLE``, ``DELETE without WHERE``, ...).
        transaction_control: BEGIN / COMMIT / ROLLBACK and friends, as the statement or as
            words inside it.
        non_transactional: PostgreSQL refuses it inside a transaction (VACUUM, ...).
        dml: INSERT / UPDATE / DELETE / MERGE / REPLACE (rows affected can be counted).
        has_returning: A top-level RETURNING clause.
        tables: (schema, table) pairs it reads or writes.
        write_targets: (schema, table) pairs it changes, drops or alters.
        drops_schemas: Schemas a ``DROP SCHEMA`` removes.
        files: Files it writes or opens (SQLite ``VACUUM INTO``, ``ATTACH``); None for a
            target that is not a plain string.
        metric_functions: Functions whose results are in CRS units.
        geodetic: It uses geography or measures on the ellipsoid (spheroid functions).
        transform_targets: Target SRIDs of ``ST_Transform(geom, <srid>)`` calls; a
            projected target makes metric functions return metres, a geographic one degrees.
    """

    text: str
    verb: str
    reads_only: bool
    why_not_read: str | None = None
    batch: bool = False
    action: str = ""
    data_loss: str | None = None
    transaction_control: bool = False
    non_transactional: bool = False
    dml: bool = False
    has_returning: bool = False
    tables: list[tuple[str | None, str]] = field(default_factory=list)
    write_targets: list[tuple[str | None, str]] = field(default_factory=list)
    drops_schemas: list[str] = field(default_factory=list)
    files: list[str | None] = field(default_factory=list)
    metric_functions: list[str] = field(default_factory=list)
    geodetic: bool = False
    transform_targets: list[int] = field(default_factory=list)


def classify(sql: str, dialect: Dialect = "generic") -> Statement:
    """Describe one statement (see :class:`Statement`).

    Raises:
        SqlLexError: For text :func:`tokenize` refuses.
        ValueError: For an empty statement.
    """
    text = sql.strip().rstrip(";").strip()
    toks = tokenize(text, dialect)
    words = [t for t in toks if t.kind == "word"]
    if not words:
        raise ValueError("The statement is empty.")
    verb = words[0].low
    lows = {t.low for t in words}
    # EXPLAIN without ANALYZE runs nothing; with it, the statement after it really runs.
    body, analyze = explained(toks) if verb == "explain" else (toks, False)
    runs = verb != "explain" or analyze
    action, main = _action(body)
    top = [t.low for t in body if t.kind == "word" and t.depth == 0]
    stmt = Statement(text=text, verb=verb, reads_only=False, action=action)
    stmt.transaction_control = verb in TRANSACTION_VERBS or transaction_words(toks)
    stmt.non_transactional = any(top[: len(seq)] == list(seq) for seq in NON_TRANSACTIONAL) or (
        "concurrently" in top and verb in ("create", "drop", "reindex", "refresh")
    )
    lexical = dialect in LEXICAL_DIALECTS
    if verb in (LEXICAL_READ_VERBS if lexical else READ_VERBS):
        stmt.reads_only = _reads_only(verb, action, lows, toks, runs=runs)
        if lexical:
            stmt.batch = _second_select(toks)
            stmt.why_not_read = _lexical_write(toks, dialect)
            stmt.reads_only = stmt.reads_only and not stmt.batch and not stmt.why_not_read
    stmt.dml = verb != "explain" and action in DML_VERBS
    stmt.has_returning = "returning" in top
    if runs:
        batch = dialect == "mssql"
        stmt.data_loss = _data_loss(action, top, body, main, batch=batch)
        stmt.write_targets, stmt.drops_schemas = _write_targets(body, main, batch=batch)
        if dialect == "sqlite":
            stmt.files = _file_targets(body)
    stmt.tables = _tables(toks)
    stmt.metric_functions = sorted(
        {
            t.low
            for i, t in enumerate(toks)
            if t.kind == "word"
            and t.low in METRIC_FUNCTIONS
            and i + 1 < len(toks)
            and toks[i + 1].text == "("
        }
    )
    stmt.geodetic = bool(lows & GEODETIC_WORDS)
    stmt.transform_targets = _transform_targets(toks)
    return stmt


def _second_select(toks: list[Token]) -> bool:
    """True if a top-level SELECT follows the first without a set operator before it.

    ``SELECT 1 SELECT 2`` is two statements to SQL Server, which needs no semicolon between
    them; ``SELECT 1 UNION ALL SELECT 2`` is one.
    """
    seen = False
    for i, t in enumerate(toks):
        if t.kind != "word" or t.depth or t.low != "select":
            continue
        prev = toks[i - 1] if i else None
        joined = prev is not None and prev.kind == "word" and prev.low in SET_OPERATORS
        if seen and not joined:
            return True
        seen = True
    return False


def _lexical_write(toks: list[Token], dialect: Dialect) -> str | None:
    """Why a SELECT is not a read on a database without a server-side guard, or None."""

    def word(j: int) -> str:
        return toks[j].low if 0 <= j < len(toks) and toks[j].kind == "word" else ""

    for i, t in enumerate(toks):
        if t.kind != "word":
            continue
        low, nxt = t.low, word(i + 1)
        if low == "for" and nxt in ("update", "share"):
            return f"FOR {nxt.upper()} locks the rows it selects"
        if dialect == "mssql":
            if low == "use" and t.depth:
                continue  # OPTION (USE HINT (...)) is part of a SELECT
            if low in MSSQL_NOT_READ:
                return f"{t.text.upper()} {MSSQL_NOT_READ[low]}"
            if (low, nxt, word(i + 2)) == ("next", "value", "for"):
                return "NEXT VALUE FOR advances a sequence"
            continue
        if low in ("nextval", "currval") and i and toks[i - 1].text == ".":
            if low == "nextval":
                return "NEXTVAL advances a sequence"
            continue
        if dialect != "hana":
            if low == "with" and nxt in ("function", "procedure"):
                return (
                    f"WITH {nxt.upper()} declares PL/SQL inside the statement, which can "
                    "write through dynamic SQL or an autonomous transaction"
                )
            after = toks[i + 1].text if i + 1 < len(toks) else ""
            if low in ORACLE_PACKAGES and after in (".", "("):
                return (
                    f"{t.text.upper()} runs SQL text, reaches files or the network, or "
                    "changes the session"
                )
    return None


def calls(toks: list[Token]) -> list[str]:
    """Names of the functions a statement calls: a name followed by ``(``, lower-cased.

    For ``public.dblink_exec(...)`` the name is ``dblink_exec``. Keywords followed by a
    parenthesis (``IN (``, ``VALUES (``) come out as well; callers look names up in a list.
    """
    out = []
    for i, t in enumerate(toks[:-1]):
        nxt = toks[i + 1]
        if t.kind in ("word", "ident") and nxt.kind == "punct" and nxt.text == "(":
            out.append(t.low)
    return list(dict.fromkeys(out))


def embedded_statements(toks: list[Token], dialect: Dialect) -> list[list[Token]]:
    """Tokens of string literals that are themselves statements (SELECT ..., WITH ...).

    Functions such as pgRouting's ``pgr_dijkstra('SELECT id, source, target, cost FROM
    ways', ...)`` take a query as text. A literal that reads as a statement is looked into;
    one that does not (``'nextval(%'`` in a LIKE) is left alone.
    """
    out = []
    for t in toks:
        if t.kind != "string" or len(t.text) < 8:
            continue
        try:
            inner = tokenize(t.text.replace("''", "'"), dialect)
        except SqlLexError:
            continue
        first = next((x.low for x in inner if x.kind == "word"), "")
        if inner and inner[0].kind == "word" and first in ("select", "with", "values", "table"):
            out.append(inner)
            out += embedded_statements(inner, dialect)
    return out


def explained(toks: list[Token]) -> tuple[list[Token], bool]:
    """The statement after ``EXPLAIN [ANALYZE] [VERBOSE] | EXPLAIN (options)``, and ANALYZE."""
    k = next(i for i, t in enumerate(toks) if t.kind == "word") + 1
    analyze = False
    if k < len(toks) and toks[k].text == "(" and toks[k].kind == "punct":
        depth = toks[k].depth
        k += 1
        while k < len(toks) and toks[k].depth > depth:
            analyze = analyze or toks[k].low in ("analyze", "analyse")
            k += 1
        k += 1  # the closing parenthesis
    else:
        options = ("analyze", "analyse", "verbose", "query", "plan")
        while k < len(toks) and toks[k].kind == "word" and toks[k].low in options:
            analyze = analyze or toks[k].low in ("analyze", "analyse")
            k += 1
    return toks[k:], analyze


def _action(body: list[Token]) -> tuple[str, int]:
    """What the statement does, and the index of that word: the verb after ``WITH ...``."""
    first = next((i for i, t in enumerate(body) if t.kind == "word"), None)
    if first is None:
        return "", -1
    if body[first].low != "with":
        return body[first].low, first
    depth = body[first].depth
    for i in range(first + 1, len(body)):
        t = body[i]
        if t.kind == "word" and t.depth == depth and t.low in MAIN_VERBS:
            return t.low, i
    return "with", first


def transaction_words(toks: list[Token]) -> bool:
    """COMMIT, ROLLBACK, SAVEPOINT, START TRANSACTION ... anywhere outside strings."""
    for i, t in enumerate(toks):
        if t.kind != "word":
            continue
        nxt = toks[i + 1].low if i + 1 < len(toks) and toks[i + 1].kind == "word" else ""
        if nxt in TRANSACTION_PAIRS.get(t.low, ()):
            return True
        after = toks[i + 2].low if i + 2 < len(toks) else ""
        if (t.low, nxt) == ("set", "session") and after in ("characteristics", "authorization"):
            return True
        if t.low in TRANSACTION_WORDS and i:
            prev = toks[i - 1]
            clause = prev.kind == "word" and prev.low in ("on", "or", "conflict")
            if not clause and prev.text != "(":
                return True
    return False


def _transform_targets(toks: list[Token]) -> list[int]:
    """The last numeric argument of each ``ST_Transform(...)`` call (its target SRID)."""
    out = []
    for i, t in enumerate(toks):
        if t.kind != "word" or t.low != "st_transform" or i + 1 >= len(toks):
            continue
        if toks[i + 1].text != "(":
            continue
        depth = toks[i + 1].depth
        last: int | None = None
        for j in range(i + 2, len(toks)):
            tj = toks[j]
            if tj.kind == "punct" and tj.text == ")" and tj.depth == depth:
                break
            if (
                tj.kind == "number"
                and tj.depth == depth + 1
                and toks[j - 1].text == ","
                and tj.text.isdigit()
            ):
                last = int(tj.text)
        if last is not None:
            out.append(last)
    return out


def _reads_only(verb: str, action: str, lows: set[str], toks: list[Token], *, runs: bool) -> bool:
    if verb == "pragma":
        return _read_pragma(toks)
    if verb == "show" or not runs:
        return True
    if verb in ("with", "explain") and action not in ROW_READERS:
        return False
    return not (lows & WRITE_WORDS) and not (lows & DDL_WORDS)


def _read_pragma(toks: list[Token]) -> bool:
    """``PRAGMA [schema.]name`` or ``name(argument)`` for a PRAGMA that only reports."""
    if any(t.kind == "punct" and t.text == "=" for t in toks):
        return False
    k = 1
    if len(toks) > k + 1 and toks[k + 1].text == ".":
        k += 2
    if k >= len(toks) or toks[k].kind not in ("word", "ident"):
        return False
    name, rest = toks[k].low, toks[k + 1 :]
    if name not in READ_PRAGMAS:
        return False
    return not rest or (name in PRAGMAS_WITH_ARGUMENT and rest[0].text == "(")


def _data_loss(
    action: str, top: list[str], body: list[Token], main: int, *, batch: bool = False
) -> str | None:
    """Why the statement can destroy data.

    With ``batch`` (Transact-SQL, where statements need no semicolon between them) a
    TRUNCATE or DROP TABLE anywhere in the text counts, not only as the first word.
    """
    if action == "truncate":
        return "TRUNCATE removes every row"
    if batch:
        for k, word in enumerate(top[:-1]):
            if word == "truncate" and top[k + 1] == "table":
                return "TRUNCATE removes every row"
            if word == "drop" and top[k + 1] in ("table", "schema", "database"):
                return f"DROP {top[k + 1].upper()} deletes data"
    if (
        action == "drop"
        and len(top) > 1
        and top[1] in ("table", "schema", "database", "owned", "extension")
    ):
        what = top[1].upper()
        cascade = " (CASCADE also drops dependent objects)" if "cascade" in top else ""
        return f"DROP {what} deletes data{cascade}"
    unfiltered = _unfiltered(body, main, batch=batch)
    if unfiltered:
        return f"{unfiltered.upper()} without WHERE changes every row"
    if action == "alter" and "drop" in top:
        k = top.index("drop")
        nxt = top[k + 1] if k + 1 < len(top) else ""
        if nxt not in (
            "constraint",
            "default",
            "not",
            "index",
            "expression",
            "identity",
            "trigger",
            "rule",
            "policy",
            "owned",
        ):
            return "ALTER TABLE ... DROP removes a column and its data"
    return None


def _unfiltered(body: list[Token], main: int, *, batch: bool = False) -> str | None:
    """``delete`` or ``update`` if one runs without WHERE: as the statement or inside a CTE.

    With ``batch`` (Transact-SQL) every DELETE and UPDATE that is not a clause of another
    statement counts, and its WHERE must come before the next statement begins.
    """
    for k, t in enumerate(body):
        if t.kind != "word" or t.low not in ("delete", "update"):
            continue
        # A statement starts the text, follows WITH's definitions, or opens a parenthesis.
        opens = bool(k and body[k - 1].kind == "punct" and body[k - 1].text == "(")
        prev = body[k - 1] if k else None
        clause = prev is not None and (
            (prev.kind == "word" and prev.low in _UPDATE_CLAUSES | {"then", "instead"})
            or prev.text == ","
            or (k + 1 < len(body) and body[k + 1].text == "(")
        )
        if k != main and not opens and not (batch and not clause):
            continue
        where = False
        for later in body[k + 1 :]:
            if later.depth < t.depth:
                break
            if later.depth != t.depth or later.kind != "word":
                continue
            if later.low == "where":
                where = True
                break
            if batch and later.low in MSSQL_STARTERS:
                break
        if not where:
            return t.low
    return None


#: Words before UPDATE that make it a clause, not a statement (FOR UPDATE, ON UPDATE, ...).
_UPDATE_CLAUSES = {"for", "do", "on", "key", "or", "before", "after", "of"}
_OBJECT_WORDS = {"table", "view", "materialized", "foreign", "index", "sequence", "only"}


def _write_targets(
    body: list[Token], main: int, *, batch: bool = False
) -> tuple[list[tuple[str | None, str]], list[str]]:
    """Tables the statement changes, drops or alters, and schemas it drops.

    With ``batch`` (Transact-SQL) TRUNCATE, DROP and ALTER count wherever they stand.
    """
    found: list[tuple[str | None, str]] = []
    schemas: list[str] = []

    def low(j: int) -> str:
        return body[j].low if 0 <= j < len(body) and body[j].kind == "word" else ""

    def names(j: int) -> None:
        """Comma-separated names from ``j``, after object words and IF EXISTS."""
        while low(j) in _OBJECT_WORDS or low(j) in ("if", "exists", "concurrently"):
            j += 1
        while True:
            parts: list[str] = []
            while j < len(body) and body[j].kind in ("word", "ident"):
                parts.append(body[j].text if body[j].kind == "ident" else body[j].low)
                j += 1
                if j < len(body) and body[j].kind == "punct" and body[j].text == ".":
                    j += 1
                    continue
                break
            if not parts:
                return
            found.append((parts[-2] if len(parts) > 1 else None, parts[-1]))
            if j >= len(body) or body[j].text != ",":
                return
            j += 1

    for k, t in enumerate(body):
        if t.kind != "word":
            continue
        if t.low == "into" or (t.low == "update" and low(k - 1) not in _UPDATE_CLAUSES):
            names(k + 1)
        elif t.low == "delete" and low(k + 1) == "from":
            names(k + 2)
        elif (k == main or batch) and t.low == "drop" and low(k + 1) == "schema":
            j = k + 2
            while low(j) in ("if", "exists"):
                j += 1
            while j < len(body) and body[j].kind in ("word", "ident"):
                schemas.append(body[j].text if body[j].kind == "ident" else body[j].low)
                if j + 1 >= len(body) or body[j + 1].text != ",":
                    break
                j += 2
        elif (k == main or batch) and t.low in ("truncate", "drop", "alter", "refresh", "copy"):
            names(k + 1)
    keep = [n for n in dict.fromkeys(found) if n[1].lower() not in ("select", "values", "set")]
    return keep, schemas


def _file_targets(body: list[Token]) -> list[str | None]:
    """Files a SQLite statement writes or opens: ``VACUUM INTO 'f'``, ``ATTACH 'f' AS x``."""
    words = [(i, t.low) for i, t in enumerate(body) if t.kind == "word"]
    if not words:
        return []
    first, verb = words[0]
    target: int | None = None
    if verb == "vacuum":
        target = next((i + 1 for i, w in words if w == "into"), None)
    elif verb == "attach":
        target = first + 2 if len(words) > 1 and words[1] == (first + 1, "database") else first + 1
    if target is None:
        return []
    tok = body[target] if target < len(body) else None
    last = target + 1 == len(body) or body[target + 1].low == "as"
    if tok is None or tok.kind != "string" or not last:
        return [None]
    return [tok.text.replace("''", "'")]


def _tables(toks: list[Token]) -> list[tuple[str | None, str]]:
    """Names following FROM / JOIN / UPDATE / INTO / TABLE, as (schema, table)."""
    found: list[tuple[str | None, str]] = []
    for i, t in enumerate(toks):
        if t.kind != "word" or t.low not in ("from", "join", "update", "into", "table"):
            continue
        j = i + 1
        if j < len(toks) and toks[j].kind == "word" and toks[j].low in ("only", "lateral"):
            j += 1
        name = _dotted(toks, j)
        if name and name[1].lower() not in ("select", "values", "if", "exists"):
            found.append(name)
    return list(dict.fromkeys(found))


def _dotted(toks: list[Token], j: int) -> tuple[str | None, str] | None:
    parts: list[str] = []
    while j < len(toks) and toks[j].kind in ("word", "ident"):
        parts.append(toks[j].text if toks[j].kind == "ident" else toks[j].low)
        if j + 1 < len(toks) and toks[j + 1].text == ".":
            j += 2
            continue
        break
    if not parts:
        return None
    return (parts[-2] if len(parts) > 1 else None, parts[-1])


def with_returning(stmt: Statement) -> str:
    """The statement with ``RETURNING 1`` so its rows can be counted (INSERT/UPDATE/DELETE)."""
    return stmt.text if stmt.has_returning else f"{stmt.text}\nRETURNING 1"
