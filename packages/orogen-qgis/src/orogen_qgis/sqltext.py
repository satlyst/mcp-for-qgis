# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""SQL text handling for the database tools: split, classify, inspect.

A lexer, not a parser. It knows quoting and comments well enough to split scripts and to find
keywords outside strings. It handles:

- ``'...'`` strings with ``''`` escapes, and ``E'...'`` strings with backslash escapes;
- ``"..."`` identifiers;
- ``$tag$...$tag$`` dollar quoting (PostgreSQL);
- ``[...]`` and backtick identifiers (SQL Server, SQLite);
- ``--`` comments and nested ``/* */`` comments.

Wherever a guess matters, a server-side guard backs it up: read-only transactions,
read-only file handles. The guesses that have no such backup are the lexical read-only check
for databases without one (SQL Server, Oracle, HANA) and the degree-units warning. The
database tools say so in their results.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Dialect = Literal["postgres", "sqlite", "mssql", "generic"]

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
WRITE_WORDS = {"insert", "update", "delete", "merge", "upsert", "replace", "into"}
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
    """Unterminated string, identifier, dollar quote or comment."""


def tokenize(sql: str, dialect: Dialect = "generic") -> list[Token]:
    """Tokens of ``sql`` outside comments.

    Raises:
        SqlLexError: For an unterminated quote or comment.
    """
    out: list[Token] = []
    i, n, depth = 0, len(sql), 0
    while i < n:
        c = sql[i]
        if c.isspace():
            i += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
        elif sql.startswith("/*", i):
            i = _skip_block_comment(sql, i, nested=dialect in ("postgres", "generic"))
        elif c == "'":
            j = _end_of_quoted(sql, i, "'", backslash=False)
            out.append(Token("string", sql[i + 1 : j - 1], depth, i))
            i = j
        elif c in "eE" and i + 1 < n and sql[i + 1] == "'" and not _word_before(sql, i):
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
            j = sql.find("]", i + 1)
            if j < 0:
                raise SqlLexError(f"Unterminated [identifier] at offset {i}.")
            out.append(Token("ident", sql[i + 1 : j], depth, i))
            i = j + 1
        elif c == "$" and dialect in ("postgres", "generic") and (tag := _dollar_tag(sql, i)):
            j = sql.find(tag, i + len(tag))
            if j < 0:
                raise SqlLexError(f"Unterminated dollar quote {tag} at offset {i}.")
            out.append(Token("string", sql[i + len(tag) : j], depth, i))
            i = j + len(tag)
        elif c.isalpha() or c == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in "_$"):
                j += 1
            out.append(Token("word", sql[i:j], depth, i))
            i = j
        elif c.isdigit():
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "."):
                j += 1
            out.append(Token("number", sql[i:j], depth, i))
            i = j
        else:
            if c == ")":
                depth = max(depth - 1, 0)
            out.append(Token("punct", c, depth, i))
            if c == "(":
                depth += 1
            i += 1
    return out


def _word_before(sql: str, i: int) -> bool:
    return i > 0 and (sql[i - 1].isalnum() or sql[i - 1] == "_")


def _skip_block_comment(sql: str, i: int, *, nested: bool) -> int:
    level, j = 0, i
    while j < len(sql):
        if sql.startswith("/*", j):
            level = level + 1 if nested or level == 0 else level
            j += 2
        elif sql.startswith("*/", j):
            level -= 1
            j += 2
            if level == 0:
                return j
        else:
            j += 1
    raise SqlLexError(f"Unterminated /* comment at offset {i}.")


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


def _dollar_tag(sql: str, i: int) -> str | None:
    """``$tag$`` (or ``$$``) starting at ``i``; None for ``$1`` parameters."""
    j = i + 1
    if j < len(sql) and sql[j].isdigit():
        return None
    while j < len(sql) and (sql[j].isalnum() or sql[j] == "_"):
        j += 1
    if j < len(sql) and sql[j] == "$":
        return sql[i : j + 1]
    return None


def split_statements(sql: str, dialect: Dialect = "generic") -> list[str]:
    """Split a script into statements at top-level semicolons; empty ones are dropped.

    Raises:
        SqlLexError: For an unterminated quote or comment.
    """
    cuts = [t.start for t in tokenize(sql, dialect) if t.kind == "punct" and t.text == ";"]
    parts, prev = [], 0
    for cut in [*cuts, len(sql)]:
        piece = sql[prev:cut].strip()
        if tokenize(piece, dialect):
            parts.append(piece)
        prev = cut + 1
    return parts


@dataclass
class Statement:
    """What one statement does.

    Args:
        text: The statement, without a trailing semicolon.
        verb: Its first word, lower case (``select``, ``with``, ``update``, ...).
        reads_only: True if nothing in it writes (lexically).
        data_loss: Why it can destroy data (``DROP TABLE``, ``DELETE without WHERE``, ...).
        transaction_control: BEGIN / COMMIT / ROLLBACK and friends.
        non_transactional: PostgreSQL refuses it inside a transaction (VACUUM, ...).
        dml: INSERT / UPDATE / DELETE at the top (rows affected can be counted).
        has_returning: A top-level RETURNING clause.
        tables: (schema, table) pairs it reads or writes.
        metric_functions: Functions whose results are in CRS units.
        geodetic: It uses geography or measures on the ellipsoid (spheroid functions).
        transform_targets: Target SRIDs of ``ST_Transform(geom, <srid>)`` calls; a
            projected target makes metric functions return metres, a geographic one degrees.
    """

    text: str
    verb: str
    reads_only: bool
    data_loss: str | None = None
    transaction_control: bool = False
    non_transactional: bool = False
    dml: bool = False
    has_returning: bool = False
    tables: list[tuple[str | None, str]] = field(default_factory=list)
    metric_functions: list[str] = field(default_factory=list)
    geodetic: bool = False
    transform_targets: list[int] = field(default_factory=list)


def classify(sql: str, dialect: Dialect = "generic") -> Statement:
    """Describe one statement (see :class:`Statement`).

    Raises:
        SqlLexError: For an unterminated quote or comment.
        ValueError: For an empty statement.
    """
    text = sql.strip().rstrip(";").strip()
    toks = tokenize(text, dialect)
    words = [t for t in toks if t.kind == "word"]
    if not words:
        raise ValueError("The statement is empty.")
    verb = words[0].low
    lows = {t.low for t in words}
    top = [t.low for t in words if t.depth == 0]
    stmt = Statement(text=text, verb=verb, reads_only=False)
    stmt.transaction_control = verb in TRANSACTION_VERBS
    stmt.non_transactional = any(top[: len(seq)] == list(seq) for seq in NON_TRANSACTIONAL) or (
        "concurrently" in top and verb in ("create", "drop", "reindex", "refresh")
    )
    if verb in READ_VERBS:
        stmt.reads_only = _reads_only(verb, lows, toks)
    stmt.dml = verb in ("insert", "update", "delete")
    stmt.has_returning = "returning" in top
    stmt.data_loss = _data_loss(verb, top)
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


def _reads_only(verb: str, lows: set[str], toks: list[Token]) -> bool:
    if verb == "pragma":
        return not any(t.kind == "punct" and t.text == "=" for t in toks)
    if verb == "explain":
        return not ({"analyze", "analyse"} & lows and lows & WRITE_WORDS)
    if verb == "show":
        return True
    return not (lows & WRITE_WORDS) and not ({"create", "drop", "alter", "truncate"} & lows)


def _data_loss(verb: str, top: list[str]) -> str | None:
    if verb == "truncate":
        return "TRUNCATE removes every row"
    if (
        verb == "drop"
        and len(top) > 1
        and top[1] in ("table", "schema", "database", "owned", "extension")
    ):
        what = top[1].upper()
        cascade = " (CASCADE also drops dependent objects)" if "cascade" in top else ""
        return f"DROP {what} deletes data{cascade}"
    if verb in ("delete", "update") and "where" not in top:
        return f"{verb.upper()} without WHERE changes every row"
    if verb == "alter" and "drop" in top:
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
