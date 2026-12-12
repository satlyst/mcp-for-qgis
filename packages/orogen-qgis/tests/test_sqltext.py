# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The SQL lexer against text written to make it disagree with the database.

Each case is something a server reads differently from a naive lexer: where the lexer sees
one harmless statement, the server would see several. The lexer must split the text as the
server does, or refuse it.
"""

from __future__ import annotations

import pytest

from orogen_qgis.sqltext import SqlLexError, classify, split_statements, tokenize

# Pure Python, but only the QGIS CI jobs collect this package's tests (see conftest.py).
pytestmark = pytest.mark.qgis


def words(sql: str, dialect: str = "postgres") -> list[str]:
    return [t.low for t in tokenize(sql, dialect) if t.kind == "word"]  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------
# Comments
# ----------------------------------------------------------------------------------------


def test_postgres_ends_a_line_comment_at_a_carriage_return() -> None:
    assert split_statements("select 1 -- x\r; drop table t", "postgres") == [
        "select 1 -- x",
        "drop table t",
    ]
    assert len(split_statements("select 1 -- x\r\n; drop table t", "postgres")) == 2
    # A form feed is white space, not a line end: the comment runs on.
    assert len(split_statements("select 1 -- x\f; drop table t", "postgres")) == 1
    # The audited bypass: one statement to the old lexer, four to the server once wrapped.
    with pytest.raises(SqlLexError):
        split_statements(
            "SELECT 1) AS q -- \r; COMMIT; DROP TABLE t; SELECT * FROM (SELECT 1", "postgres"
        )


@pytest.mark.parametrize("dialect", ["sqlite", "mssql", "generic"])
def test_a_lone_carriage_return_in_a_comment_is_refused_elsewhere(dialect: str) -> None:
    # SQLite ends the comment only at a line feed; another server may end it at the return.
    with pytest.raises(SqlLexError, match="carriage return"):
        split_statements("select 1 -- x\r; drop table t", dialect)  # type: ignore[arg-type]
    assert len(split_statements("select 1 -- x\r\n; select 2", dialect)) == 2  # type: ignore[arg-type]


def test_block_comments_nest_only_where_the_server_nests_them() -> None:
    hidden = "/* /* */ drop table t; */ select 1"
    assert [classify(p, "postgres").verb for p in split_statements(hidden, "postgres")] == [
        "select"
    ]
    assert [classify(p, "mssql").verb for p in split_statements(hidden, "mssql")] == ["select"]
    # SQLite closes at the first */: the DROP is real.
    assert classify("/* /* */ drop table t --*/", "sqlite").verb == "drop"
    # "/*/" inside a SQLite comment closes it.
    assert classify("/* a /*/ drop table t", "sqlite").verb == "drop"
    # Oracle and HANA: hidden by one reading, run by the other, so refused.
    with pytest.raises(SqlLexError, match="ambiguous"):
        classify("/* /* */ drop table t --*/ select 1", "generic")
    assert classify("/* plain */ select 1", "generic").verb == "select"


@pytest.mark.parametrize(
    "sql",
    [
        "select 1 /* never closed",
        "select 1 /* /* closed once */",
        "select 'never closed",
        'select "never closed',
        "select $a$ never closed $b$",
        "select E'never closed\\'",
    ],
)
def test_unterminated_text_is_refused(sql: str) -> None:
    with pytest.raises(SqlLexError):
        tokenize(sql, "postgres")


# ----------------------------------------------------------------------------------------
# Strings and identifiers
# ----------------------------------------------------------------------------------------


def test_a_nul_character_is_refused() -> None:
    # The client library sends a C string: the server would see only "drop table t ".
    with pytest.raises(SqlLexError, match="NUL"):
        split_statements("drop table t \x00 where nothing", "postgres")


def test_backslash_before_a_quote_is_refused_on_postgres() -> None:
    # One string with standard_conforming_strings on; a string, COMMIT and DROP with it off.
    with pytest.raises(SqlLexError, match="standard_conforming_strings"):
        split_statements("SELECT 'a\\'' ; COMMIT; DROP TABLE t; --'", "postgres")
    with pytest.raises(SqlLexError, match="standard_conforming_strings"):
        tokenize("select 'C:\\data\\'", "postgres")
    # The same text under either setting: allowed.
    assert len(tokenize("select 'C:\\data\\x', E'it\\'s', 'it''s'", "postgres")) == 6
    assert split_statements("select E'a\\'; select 2'", "postgres") == ["select E'a\\'; select 2'"]


def test_escape_strings_exist_only_on_postgres() -> None:
    # SQLite reads e'a\' as a column and a complete string: the DELETE is a statement.
    parts = split_statements("select e'a\\' from t; delete from t; --'", "sqlite")
    assert parts == ["select e'a\\' from t", "delete from t"]


def test_dollar_quotes_exist_only_on_postgres() -> None:
    sql = "select $a$ ; $b$ ; $a$; select 2"
    assert len(split_statements(sql, "postgres")) == 2
    assert len(split_statements("select $é$ ; $é$; select 2", "postgres")) == 2
    assert split_statements("select $$a$$$$b$$", "postgres") == ["select $$a$$$$b$$"]
    assert words("select a$b$ ; x") == ["select", "a$b$", "x"]  # $ inside a name is no quote
    # Oracle and HANA have no dollar quoting: nothing is hidden.
    assert len(split_statements("select 1 $$; drop table t; $$", "generic")) == 3


def test_unicode_escapes_and_odd_characters() -> None:
    assert len(split_statements("select U&'d\\0061t''a; x' ; select U&\"d;\"", "postgres")) == 2
    # A no-break space is part of a name to the server, not white space.
    assert words("select\u00a0x from t") == ["select\u00a0x", "from", "t"]
    assert words("select 1e'x'") == ["select"]  # E'x' after the number 1
    # U+0085 and U+2028 do not end a comment.
    assert len(split_statements("select 1 -- a\u0085; drop table t\u2028; x", "postgres")) == 1


def test_sql_server_brackets_and_oracle_quotes() -> None:
    # [x]]'y] is one name on SQL Server; the old lexer saw a string start and hid the DROP.
    assert len(split_statements("select [x]]'y] ; drop table t --'", "mssql")) == 2
    assert split_statements("select [a;b] from [t;1]", "sqlite") == ["select [a;b] from [t;1]"]
    with pytest.raises(SqlLexError, match="q'"):
        tokenize("select q'[it's]' from dual", "generic")


@pytest.mark.parametrize("sql", ["select 1)", "select (1", "select (1; select 2))"])
def test_unbalanced_parentheses_are_refused(sql: str) -> None:
    with pytest.raises(SqlLexError, match="Unbalanced"):
        split_statements(sql, "postgres")


def test_a_semicolon_inside_parentheses_does_not_split() -> None:
    rule = "create rule r as on insert to t do (insert into a values (1); notify x)"
    assert split_statements(rule + "; select 1", "postgres") == [rule, "select 1"]


def test_a_sqlite_trigger_body_stays_whole() -> None:
    trigger = (
        "create trigger tr after insert on t begin update t set n = "
        "(case when n then 2 end); delete from u where a = new.n; end"
    )
    assert split_statements(trigger + "; select 1;", "sqlite") == [trigger, "select 1"]
    temp = "create temp trigger tr after delete on t begin select 1; end"
    assert split_statements(temp, "sqlite") == [temp]
    assert classify(trigger, "sqlite").verb == "create"


# ----------------------------------------------------------------------------------------
# Classification
# ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "reads", "loss", "action"),
    [
        ("with a as (select 1) delete from t", False, "DELETE", "delete"),
        ("with a as (select 1) delete from t where id in (select * from a)", False, None, "delete"),
        ("with recursive a(n) as (select 1) update t set x = 1", False, "UPDATE", "update"),
        ("with x as (delete from a returning *) select * from x", False, "DELETE", "select"),
        ("with x as (delete from a where b returning *) select * from x", False, None, "select"),
        ("with x as (select 1) select * from x", True, None, "select"),
        ("explain analyze delete from t", False, "DELETE", "delete"),
        ("explain (analyze, verbose) delete from t", False, "DELETE", "delete"),
        ("explain analyze with a as (select 1) delete from t", False, "DELETE", "delete"),
        ("truncate t", False, "TRUNCATE", "truncate"),
        ("explain delete from t", True, None, "delete"),
        ("explain analyze select 1", True, None, "select"),
        ("select * from t for update", False, None, "select"),
        ("insert into t values (1) on conflict (id) do update set a = 1", False, None, "insert"),
    ],
)
def test_classify_looks_through_with_and_explain(
    sql: str, reads: bool, loss: str | None, action: str
) -> None:
    st = classify(sql, "postgres")
    assert st.reads_only is reads and st.action == action
    assert (st.data_loss is None) if loss is None else (loss in (st.data_loss or ""))


def test_counted_statements() -> None:
    assert classify("with a as (select 1) delete from t where true", "postgres").dml
    assert classify("replace into t values (1)", "sqlite").dml
    assert not classify("explain analyze delete from t", "postgres").dml
    assert not classify("select 1", "postgres").dml


@pytest.mark.parametrize(
    ("sql", "reads"),
    [
        ("pragma user_version", True),
        ("pragma user_version(7)", False),
        ("pragma user_version = 7", False),
        ("pragma table_info(basins)", True),
        ("pragma main.table_info('basins')", True),
        ("pragma journal_mode", True),
        ("pragma journal_mode(wal)", False),
        ("pragma writable_schema", False),
        ("pragma optimize", False),
    ],
)
def test_only_reporting_pragmas_are_read_only(sql: str, reads: bool) -> None:
    assert classify(sql, "sqlite").reads_only is reads


@pytest.mark.parametrize(
    ("sql", "reads"),
    [
        ("select replace(name, 'a', 'b') from t", True),
        ("with x as (select replace(a, 'x', 'y') as a from t) select * from x", True),
        ("replace into t values (1)", False),
        ("insert or replace into t values (1)", False),
        ("with x as (select 1) replace into t select * from x", False),
    ],
)
def test_replace_is_a_write_only_as_a_statement(sql: str, reads: bool) -> None:
    assert classify(sql, "sqlite").reads_only is reads


@pytest.mark.parametrize(
    ("sql", "dialect", "control"),
    [
        ("commit", "postgres", True),
        ("set transaction read write", "postgres", True),
        ("set session characteristics as transaction read write", "postgres", True),
        ("select 1 from t where a in (select 2) rollback", "postgres", True),
        ("select 1 union all select 2 commit", "postgres", True),
        ("select set_config('a', 'b', true) savepoint", "postgres", True),
        ("create temp table x (a int) on commit drop", "postgres", False),
        ("select case when a then 1 end, 'commit' as \"rollback\" from t", "postgres", False),
        ("update t set session = 1 where id = 2", "postgres", False),
        ("insert or rollback into t values (1)", "sqlite", False),
        (
            "create trigger tr before insert on t begin select raise(abort, 'no'); end",
            "sqlite",
            False,
        ),
    ],
)
def test_transaction_words_anywhere(sql: str, dialect: str, control: bool) -> None:
    assert classify(sql, dialect).transaction_control is control  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("sql", "targets"),
    [
        ("insert into public.pts (a) select a from other", [("public", "pts")]),
        ('update only "Hydro"."Basin" b set a = 1 from x where x.id = b.id', [("Hydro", "Basin")]),
        ("delete from pts using other o where o.id = pts.id", [(None, "pts")]),
        (
            "with d as (delete from a returning *) insert into b select * from d",
            [(None, "a"), (None, "b")],
        ),
        ("truncate table only a, s.b cascade", [(None, "a"), ("s", "b")]),
        ("drop table if exists a, s.b", [(None, "a"), ("s", "b")]),
        ("alter table if exists only s.a add column x int", [("s", "a")]),
        ("drop materialized view mv", [(None, "mv")]),
        ("select * from a for update of a", []),
        ("select a from b where c in (select d from e)", []),
        ("insert into a values (1) on conflict do update set x = 2", [(None, "a")]),
        ("explain delete from a", []),
        ("explain analyze delete from a", [(None, "a")]),
    ],
)
def test_write_targets(sql: str, targets: list[tuple[str | None, str]]) -> None:
    assert classify(sql, "postgres").write_targets == targets


def test_dropped_schemas_and_sqlite_files() -> None:
    assert classify('drop schema if exists a, "B" cascade', "postgres").drops_schemas == ["a", "B"]
    assert classify("vacuum into '/tmp/it''s.gpkg'", "sqlite").files == ["/tmp/it's.gpkg"]
    assert classify("vacuum main into '/tmp/x.gpkg'", "sqlite").files == ["/tmp/x.gpkg"]
    assert classify("vacuum", "sqlite").files == []
    assert classify("attach database '/tmp/x.db' as o", "sqlite").files == ["/tmp/x.db"]
    assert classify("attach '/tmp/x.db' as o", "sqlite").files == ["/tmp/x.db"]
    # A target built by an expression cannot be checked.
    assert classify("attach database '/tmp/' || 'x.db' as o", "sqlite").files == [None]
    assert classify("vacuum into (select path from p)", "sqlite").files == [None]
    assert classify("select 1", "sqlite").files == []
