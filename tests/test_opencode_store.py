"""Reading an opencode session store: what may be read of it, and what the rows mean.

The first half holds the boundary. The store also holds the owner's credentials, so one
function opens it, runs only a fixed list of statements, and returns plain data. Each of
the layers that keep it to that is asked on its own here, with a statement or a store made
to pass the others.

The second half holds the counts: sessions, fork copies, calls, turns, and the tokens that
belong to none of them.
"""

from __future__ import annotations

import ast
import datetime as dt
import gc
import hashlib
import json
import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from opencode_fixture import (
    CREDENTIAL_TABLES,
    MIGRATIONS,
    MODEL,
    PLANTED,
    T0,
    OpencodeStore,
    execute,
    inner,
    tool,
    usage,
)

from stack_radar import opencode_store
from stack_radar.opencode_store import KNOWN_MIGRATIONS, StoreRefused, open_store

SOURCE = Path(opencode_store.__file__).read_text(encoding="utf-8")


def moment(ms: int) -> dt.datetime:
    return dt.datetime(1970, 1, 1, tzinfo=dt.UTC) + dt.timedelta(milliseconds=ms)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OpencodeStore]:
    made = OpencodeStore(tmp_path / "opencode.db")
    yield made
    made.close()


def refusal(path: Path) -> str:
    with pytest.raises(StoreRefused) as caught:
        open_store(path)
    return str(caught.value)


def by_id(snapshot: Any) -> dict[str, Any]:
    return {s.id: s for s in snapshot.sessions}


def the_call(store: OpencodeStore, item: Any, **row: Any) -> Any:
    """What one content item becomes, in a store that holds nothing else."""
    store.session("ses_a")
    store.assistant("ses_a", 1, item, **row)
    [call] = open_store(store.path).calls["ses_a"]
    return call


# ------------------------------------------------------------------------- opening


class Spy(sqlite3.Connection):
    """Records what runs on a connection, in order. `before` runs ahead of a statement."""

    log: list[str] = []
    before: Any = None

    def set_authorizer(self, *args: Any) -> None:
        self.log.append("set_authorizer")
        super().set_authorizer(*args)

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        self.log.append(sql)
        if Spy.before is not None:
            Spy.before(sql)
        return super().execute(sql, *args)


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[Any, Any]]]:
    """Every `sqlite3.connect` the module makes, with its arguments."""
    opened: list[tuple[Any, Any]] = []
    connect = sqlite3.connect

    def connect_spied(*args: Any, **options: Any) -> sqlite3.Connection:
        opened.append((args, options))
        return connect(*args, **options, factory=Spy)

    monkeypatch.setattr(opencode_store.sqlite3, "connect", connect_spied)
    monkeypatch.setattr(Spy, "log", [])
    monkeypatch.setattr(Spy, "before", None)
    yield opened


def test_the_store_is_opened_read_only_by_uri(tmp_path, spy):
    folder = tmp_path / "a folder#1?x=1%20" if Path("/").anchor == "/" else tmp_path / "a b#1%20"
    folder.mkdir()
    made = OpencodeStore(folder / "opencode.db")
    made.session("ses_a")
    try:
        assert set(by_id(open_store(made.path))) == {"ses_a"}
    finally:
        made.close()
    (uri,), options = spy[-1]  # the first is the test's own
    assert uri.startswith("file:") and uri.endswith("/opencode.db?mode=ro")
    assert "%23" in uri and "%2520" in uri and " " not in uri
    assert options == {"uri": True, "timeout": 5}


def test_the_guard_comes_before_any_statement_and_everything_is_one_transaction(store, spy):
    store.session("ses_a")
    open_store(store.path)
    ran = [s for s in Spy.log if not s.startswith("EXPLAIN")]
    assert Spy.log[0] == "set_authorizer"
    assert ran[1:3] == ["PRAGMA query_only = 1", "BEGIN DEFERRED"]
    assert ran[-1] == "COMMIT"
    assert sum(s.startswith(("BEGIN", "COMMIT", "ROLLBACK")) for s in ran) == 2
    # Each is explained just before it runs, and all of them are on the list.
    texts = {s.text for s in opencode_store.STATEMENTS.values()}
    assert Spy.log[1:] == [line for text in ran[1:] for line in (f"EXPLAIN {text}", text)]
    assert set(ran[1:]) <= texts


def test_everything_is_read_at_one_instant(store, spy):
    store.session("ses_a")
    store.assistant("ses_a", 1, tool("read"))
    added = iter([2])

    def write_midway(sql: str) -> None:
        if "session_message" in sql and (seq := next(added, None)):
            store.session("ses_late")
            store.assistant("ses_a", seq, tool("write"))

    Spy.before = write_midway
    first = open_store(store.path)
    assert set(by_id(first)) == {"ses_a"}
    assert [c.name for c in first.calls["ses_a"]] == ["read"]
    Spy.before = None
    second = open_store(store.path)
    assert set(by_id(second)) == {"ses_a", "ses_late"}
    assert len(second.calls["ses_a"]) == 2


def test_rows_still_in_the_wal_are_read(store, tmp_path):
    for n in range(3):
        store.session(f"ses_{n}")
    alone = tmp_path / "copy.db"
    shutil.copyfile(store.path, alone)
    assert len(open_store(store.path).sessions) == 3
    with pytest.raises(StoreRefused):  # the copy has not even the tables
        open_store(alone)


def test_the_source_never_opens_a_store_another_way():
    names = {
        alias.name.partition(".")[0]
        for node in ast.walk(ast.parse(SOURCE))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    } | {
        node.module.partition(".")[0]
        for node in ast.walk(ast.parse(SOURCE))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "subprocess" not in names and "shutil" not in names
    assert "immutable" not in SOURCE
    for word in ("backup", "iterdump", "serialize", "blobopen", "VACUUM", "ATTACH"):
        assert word not in SOURCE


# ----------------------------------------------------------------- what may be read


def test_one_function_uses_a_connection_and_none_is_handed_one():
    functions = [n for n in ast.parse(SOURCE).body if isinstance(n, ast.FunctionDef)]

    def names(node: ast.AST) -> set[str]:
        return {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)} | {
            n.id for n in ast.walk(node) if isinstance(n, ast.Name)
        }

    uses = {f.name for f in functions if names(f) & {"connect", "connection", "execute", "cursor"}}
    assert uses == {"_read"}
    parameters = {
        a.arg
        for n in ast.walk(ast.parse(SOURCE))
        if isinstance(n, ast.FunctionDef | ast.Lambda)
        for a in (*n.args.posonlyargs, *n.args.args, *n.args.kwonlyargs)
    }
    assert not parameters & {"connection", "conn", "con", "db", "cursor"}


SQLITE_OBJECTS = (sqlite3.Connection, sqlite3.Cursor, sqlite3.Blob, sqlite3.Row)


def reachable(*roots: object) -> Iterator[object]:
    """Everything a caller can get to from `roots`, a traceback's frames aside."""
    seen: set[int] = set()
    todo = list(roots)
    while todo:
        found = todo.pop()
        if id(found) in seen:
            continue
        seen.add(id(found))
        yield found
        if isinstance(found, dict):
            todo += [*found.keys(), *found.values()]
        elif isinstance(found, list | tuple | set | frozenset):
            todo += found
        elif isinstance(found, BaseException):
            todo += [*found.args, found.__cause__, found.__context__, vars(found)]
        elif type(found).__module__ == opencode_store.__name__:
            todo += [getattr(found, n) for n in dir(found) if not n.startswith("__")]
        elif callable(found) and getattr(found, "__module__", "") == opencode_store.__name__:
            todo += [
                getattr(found, "__defaults__", None),
                *(getattr(found, "__dict__", {}).values()),
            ]
            todo += [c.cell_contents for c in getattr(found, "__closure__", None) or ()]


def test_no_database_object_is_reachable_from_what_the_module_gives(store, tmp_path):
    store.session("ses_a")
    store.assistant("ses_a", 1, tool("read"), tokens=usage(1, 1))
    given: list[object] = [open_store(store.path)]
    refusals = [tmp_path / "missing.db", tmp_path / "other.db", tmp_path / "text.db"]
    sqlite3.connect(refusals[1]).close()
    refusals[2].write_text("not a database " * 100, encoding="utf-8")
    for path in refusals:
        with pytest.raises(StoreRefused) as caught:
            open_store(path)
        given.append(caught.value)
    assert any(isinstance(x, opencode_store.StoreCall) for x in reachable(*given))
    leaks = [x for x in reachable(*given, vars(opencode_store)) if isinstance(x, SQLITE_OBJECTS)]
    assert not leaks


def test_no_connection_outlives_a_reading(store, tmp_path):
    store.session("ses_a")
    gc.collect()
    before = {id(x) for x in gc.get_objects() if isinstance(x, sqlite3.Connection)}
    open_store(store.path)
    refusal(tmp_path / "missing.db")
    gc.collect()
    after = {id(x) for x in gc.get_objects() if isinstance(x, sqlite3.Connection)}
    assert after <= before


def test_no_credential_leaves_the_store(store):
    store.plant_credentials()
    store.session("ses_a", title=f"{PLANTED}-title")
    store.assistant("ses_a", 1, tool("read"), tokens=usage(1, 1))
    snapshot = open_store(store.path)
    assert len(snapshot.calls["ses_a"]) == 1
    assert PLANTED not in repr(snapshot)


def guarded(store: OpencodeStore) -> sqlite3.Connection:
    """A connection of the test's own, with nothing on it but the module's authorizer."""
    connection = sqlite3.connect(store.path)
    connection.set_authorizer(opencode_store._authorize)
    return connection


@pytest.mark.parametrize(
    "text",
    [
        *(f"SELECT * FROM {t}" for t in CREDENTIAL_TABLES),
        *(f"SELECT count(*) FROM {t}" for t in CREDENTIAL_TABLES),
        "SELECT title FROM session_v2",
        "SELECT cost FROM session_v2",
        "SELECT sql FROM sqlite_master",
        "SELECT data FROM event",
        "SELECT id FROM (SELECT value AS id FROM credential)",
        "SELECT upper(id) FROM session_v2",
        "PRAGMA table_info(credential)",
        "PRAGMA journal_mode",
        "PRAGMA writable_schema = 1",
        "ATTACH ':memory:' AS other",
        "DELETE FROM session_v2",
        "UPDATE session_v2 SET id = 'x'",
        "CREATE TABLE extra (id)",
        "CREATE TEMP TABLE extra (id)",
    ],
)
def test_the_authorizer_alone_denies_what_is_not_on_its_list(store, text):
    connection = guarded(store)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute(text).fetchall()
    finally:
        connection.close()


def test_the_authorizer_allows_a_column_only_read_directly_and_from_the_store():
    def says(database: str, source: str | None) -> int:
        return opencode_store._authorize(sqlite3.SQLITE_READ, "session_v2", "id", database, source)

    assert says("main", None) == sqlite3.SQLITE_OK
    assert says("temp", None) == sqlite3.SQLITE_DENY
    assert says("main", "a_view") == sqlite3.SQLITE_DENY


def test_the_authorizer_alone_allows_every_statement_on_the_list(store):
    connection = guarded(store)
    try:
        for statement in opencode_store.STATEMENTS.values():
            connection.execute(statement.text).fetchall()
        connection.execute("SELECT count(id), max(id), min(id) FROM session_v2").fetchall()
    finally:
        connection.close()


def explained(store: OpencodeStore, text: str) -> tuple[list[Any], list[Any]]:
    """What `EXPLAIN` answers about a text, and the schema, with no authorizer in the way."""
    return (
        store.db.execute(f"EXPLAIN {text}").fetchall(),
        store.db.execute("SELECT type, name, tbl_name, rootpage FROM sqlite_master").fetchall(),
    )


@pytest.mark.parametrize(
    "text",
    [
        "SELECT id FROM credential",
        "SELECT id FROM migration FULL JOIN credential USING (id)",
        "SELECT id FROM migration NATURAL JOIN credential",
        "SELECT id FROM migration UNION SELECT id FROM credential",
        "SELECT id FROM session_v2",
        "SELECT name FROM sqlite_master",
        "SELECT 'nothing opened'",
        "SELECT value FROM json_each('[1]')",
        "INSERT INTO migration VALUES ('x', 1)",
        "DROP TABLE migration",
        "BEGIN IMMEDIATE",
    ],
)
def test_the_program_check_alone_refuses_what_opens_another_table(store, text):
    statement = opencode_store.Statement(text, "migration")
    assert opencode_store._strays(statement, *explained(store, text))


def test_a_statement_of_no_table_may_open_none(store):
    text = "SELECT id FROM migration"
    assert opencode_store._strays(opencode_store.Statement(text), *explained(store, text))


def test_the_program_check_alone_passes_every_statement_on_the_list(store):
    for statement in opencode_store.STATEMENTS.values():
        assert not opencode_store._strays(statement, *explained(store, statement.text))


def test_the_list_of_statements_is_closed():
    assert "SELECT id FROM credential" not in opencode_store.STATEMENTS
    with pytest.raises(TypeError):
        opencode_store.STATEMENTS["more"] = opencode_store.Statement("SELECT 1")  # type: ignore[index]
    texts = " ".join(s.text for s in opencode_store.STATEMENTS.values())
    assert "*" not in texts and "JOIN" not in texts.upper()


# ------------------------------------------------------------------ altered stores


def assert_silent(store: OpencodeStore, *planted: str) -> str:
    """The refusal of an altered store, which holds nothing that was in it."""
    with pytest.raises(StoreRefused) as caught:
        open_store(store.path)
    for found in reachable(caught.value):
        assert not any(p in repr(found) for p in (PLANTED, *planted))
    return str(caught.value)


VIEWS = {
    "migration": "SELECT value AS id FROM credential",
    "session_v2": "SELECT * FROM credential",
    "session_message": "SELECT id FROM credential FULL JOIN account USING (id)",
    "session_part": "SELECT value AS message_id FROM credential",
    "event": "SELECT value AS id FROM credential",
}


@pytest.mark.parametrize("table", VIEWS)
def test_a_table_replaced_by_a_view_is_refused(store, table):
    store.plant_credentials()
    store.db.execute(f"DROP TABLE {table}")
    store.db.execute(f"CREATE VIEW {table} AS {VIEWS[table]}")
    said = assert_silent(store)
    assert said.endswith(f"the shape this engine reads: {table} is not an ordinary table")


def rewrite_schema(store: OpencodeStore, change: str) -> None:
    store.db.execute("PRAGMA writable_schema = ON")
    store.db.execute(change)
    store.db.execute("PRAGMA writable_schema = OFF")


@pytest.mark.parametrize(
    ("table", "kind", "statement"),
    [  # Where a table's index holds all a statement wants, SQLite opens the index alone.
        ("migration", "index", "migrations"),
        ("session_v2", "table", "sessions"),
        ("session_message", "table", "messages"),
    ],
)
def test_a_table_that_shares_a_page_with_another_is_not_read(store, table, kind, statement):
    """The page is one the schema gives the table, so only the sharing tells."""
    store.plant_credentials()
    rewrite_schema(
        store,
        "UPDATE sqlite_master SET rootpage = (SELECT rootpage FROM sqlite_master"
        f" WHERE tbl_name = 'credential' AND type = '{kind}' LIMIT 1)"
        f" WHERE tbl_name = '{table}' AND type = '{kind}'",
    )
    assert assert_silent(store).endswith(
        f"the statement {statement!r} opens something other than its table"
    )


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (
            "UPDATE sqlite_master AS a SET rootpage = (SELECT rootpage FROM sqlite_master AS b"
            " WHERE b.tbl_name = 'credential' AND b.type = a.type LIMIT 1)"
            " WHERE a.tbl_name = 'migration'",
            "the statement 'migrations' opens something other than its table",
        ),
        (
            "UPDATE sqlite_master SET sql = 'CREATE VIEW migration AS SELECT value AS id"
            " FROM credential' WHERE name = 'migration'",
            "DatabaseError SQLITE_CORRUPT",
        ),
        (
            f"UPDATE sqlite_master SET sql = 'CREATE VIEW migration AS SELECT ''{PLANTED}'' AS id'"
            " WHERE name = 'migration'",
            "DatabaseError SQLITE_CORRUPT",
        ),
        (
            f"UPDATE sqlite_master SET sql = 'CREATE TABLE migration (id, \"{PLANTED}'"
            " WHERE name = 'migration'",
            "DatabaseError SQLITE_CORRUPT",
        ),
    ],
    ids=["shared-pages", "view-kept-as-table", "constant-view", "unreadable-text"],
)
def test_a_schema_edited_by_hand_is_refused(store, change, said):
    store.plant_credentials()
    rewrite_schema(store, change)
    assert assert_silent(store).endswith(said)


def test_a_schema_name_that_is_not_utf8_is_refused(store):
    """SQLite quotes the name in its message, and Python cannot decode the message."""
    store.db.execute("CREATE TABLE odd (a)")
    name = f"CAST(X'FF' || '{PLANTED}' AS TEXT)"
    rewrite_schema(
        store,
        f"UPDATE sqlite_master SET sql = 'CREATE TABLE x(', name = {name}, tbl_name = {name}"
        " WHERE name = 'odd'",
    )
    assert assert_silent(store) == (
        f"[FAIL] cannot read the opencode store at {store.path}: UnicodeDecodeError"
    )


class Unforeseen(Exception):
    """An error of a type the module has not heard of."""


ERRORS = [
    UnicodeDecodeError("utf-8", PLANTED.encode(), 0, 1, "invalid start byte"),
    OverflowError(PLANTED),
    MemoryError(PLANTED),
    Unforeseen(PLANTED),
]


def assert_refused_by_type(store: OpencodeStore, error: BaseException) -> None:
    said = f"[FAIL] cannot read the opencode store at {store.path}: {type(error).__name__}"
    assert assert_silent(store) == said
    with pytest.raises(StoreRefused) as caught:
        open_store(store.path)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("where", ["main.sqlite_master", "main.session_message"])
def test_any_error_while_the_store_is_read_is_a_refusal(store, spy, error, where):
    def fail(sql: str) -> None:
        if where in sql:
            raise error

    Spy.before = fail
    assert_refused_by_type(store, error)


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
def test_any_error_while_the_rows_are_decoded_is_a_refusal(store, monkeypatch, error):
    def fail(*_: object) -> None:
        raise error

    store.session("ses_a")
    store.assistant("ses_a", 1, tool("read"))
    monkeypatch.setattr(opencode_store, "_calls", fail)
    assert_refused_by_type(store, error)


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_a_person_who_stops_the_reading_stops_it(store, spy, monkeypatch, stop):
    def fail(*_: object) -> None:
        raise stop

    Spy.before = fail
    with pytest.raises(stop):
        open_store(store.path)
    Spy.before = None
    store.session("ses_a")
    store.assistant("ses_a", 1)
    monkeypatch.setattr(opencode_store, "_calls", fail)
    with pytest.raises(stop):
        open_store(store.path)


def test_half_a_character_in_a_row_is_replaced(store):
    """JSON can spell half of a pair of surrogates, and no file can be written with one."""
    halves = tool("a\ud83d", input={"command": ["\ude00b", "\U0001f600"]})
    store.session("ses_a")
    store.assistant("ses_a", 1, halves, tokens=usage(1, 1), model={**MODEL, "id": "m\ud83d"})
    snapshot = open_store(store.path)
    [call] = snapshot.calls["ses_a"]
    assert (call.name, call.input) == ("a?", {"command": ["?b", "\U0001f600"]})
    assert snapshot.turns["ses_a"][0]["model"] == "provider-a/m?"
    assert (snapshot.malformed, snapshot.unknown_shapes) == (0, 0)


def test_a_planted_migration_id_is_counted_and_not_shown(store):
    known_form = "20270101000000_a_new-table"
    for planted in (
        PLANTED,
        "20270101000001_Mixed Case",
        "20270102000000_" + "a" * 200,
        known_form,
    ):
        store.insert("migration", id=planted, time_completed=T0)
    said = assert_silent(store, "Mixed", "aaaa")
    assert said == (
        f"[FAIL] the opencode store at {store.path} has unknown store migrations: "
        f"{known_form} and 3 more; this engine reads opencode 2.2.5's store"
    )


def test_only_unnameable_migration_ids_are_a_bare_count(store):
    store.insert("migration", id=PLANTED, time_completed=T0)
    assert "unknown store migrations: 1 not named; " in assert_silent(store)


def test_text_that_is_not_utf8_is_refused_without_being_shown(store):
    store.session("ses_a", version="2.2.5")
    store.db.execute(f"UPDATE session_v2 SET directory = CAST(X'80' || '{PLANTED}' AS TEXT)")
    assert "1 row(s) of session_v2" in assert_silent(store)


# ------------------------------------------------------------------------ the shape


def test_the_known_migrations_are_those_of_2_2_5():
    assert KNOWN_MIGRATIONS == tuple(MIGRATIONS)
    digest = hashlib.sha256("\n".join(sorted(KNOWN_MIGRATIONS)).encode()).hexdigest()
    assert digest == "eb4bb058405b639db90dfbcd13b31788dbeec71d28cc08bf2d43d72857767914"


@pytest.mark.parametrize("table", ["session_v2", "session_message", "migration"])
def test_a_missing_table_is_refused_by_name(store, table):
    store.db.execute(f"DROP TABLE {table}")
    assert refusal(store.path) == (
        f"[FAIL] the opencode store at {store.path} does not have the shape this engine "
        f"reads: no table {table}"
    )


@pytest.mark.parametrize(
    ("table", "column"),
    [
        (table, column)
        for table, columns in opencode_store.READABLE.items()
        if table not in ("sqlite_master", "sqlite_schema")
        for column in columns
    ],
)
def test_a_missing_column_is_refused_by_name(store, table, column):
    store.db.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO renamed")
    assert refusal(store.path).endswith(f"reads: no column {table}.{column}")


def test_a_database_that_is_not_opencodes_is_refused(tmp_path):
    sqlite3.connect(tmp_path / "empty.db").close()
    assert refusal(tmp_path / "empty.db").endswith(
        "reads: no table migration, no table session_v2, no table session_message"
    )


@pytest.mark.parametrize("table", ["session_part", "event"])
def test_rows_the_engine_does_not_read_are_refused(store, table):
    row = {"id": "e", "aggregate_id": "a", "seq": 1, "type": "t", "data": PLANTED}
    if table == "session_part":
        row = {"message_id": "m", "session_id": "s", "ordinal": 1, "type": "t", "data": PLANTED}
        row |= {"time_created": T0, "time_updated": T0}
    store.insert(table, **row)
    assert assert_silent(store) == (
        f"[FAIL] the opencode store at {store.path} has rows in session_part or event, "
        "which this engine does not read"
    )


def test_a_store_without_the_unread_tables_is_read(store):
    store.db.execute("DROP TABLE session_part")
    store.db.execute("DROP TABLE event")
    store.db.execute("DELETE FROM migration WHERE id LIKE '%session_part'")
    store.session("ses_a")
    assert len(open_store(store.path).sessions) == 1


def test_fewer_known_migrations_are_read_with_a_note(store):
    store.db.execute("DELETE FROM migration WHERE id > '20261029'")
    snapshot = open_store(store.path)
    assert snapshot.migrations == (55, "20261026223005_schedule", 4)
    assert snapshot.findings == [
        f"[NOTE] the opencode store at {store.path} lacks 4 of the 59 migrations of opencode "
        "2.2.5; every column this engine reads is there"
    ]


def test_the_full_set_has_nothing_to_note(store):
    snapshot = open_store(store.path)
    assert snapshot.migrations == (59, "20261030054400_job", 0)
    assert snapshot.findings == []


def test_a_store_that_cannot_be_opened_is_refused_with_sqlites_message(tmp_path):
    missing = tmp_path / "missing.db"
    assert refusal(missing) == (
        f"[FAIL] cannot read the opencode store at {missing}: unable to open database file"
    )
    assert not missing.exists()
    other = tmp_path / "other.db"
    other.write_text("not a database " * 100, encoding="utf-8")
    assert refusal(other) == (
        f"[FAIL] cannot read the opencode store at {other}: file is not a database"
    )


def test_a_locked_store_is_refused_without_a_second_try(store, spy, monkeypatch):
    store.db.execute("PRAGMA journal_mode = DELETE")
    store.db.execute("BEGIN EXCLUSIVE")
    connect = opencode_store.sqlite3.connect
    monkeypatch.setattr(
        opencode_store.sqlite3,
        "connect",
        lambda *args, **options: connect(*args, **{**options, "timeout": 0}),
    )
    assert refusal(store.path).endswith(f"at {store.path}: database is locked")
    assert len(spy) == 1


def test_an_error_sqlite_words_itself_gives_only_its_name(store, spy):
    def fail(sql: str) -> None:
        if sql.startswith("SELECT") and "session_message" in sql:
            raise sqlite3.OperationalError(f"near {PLANTED}: syntax error")

    Spy.before = fail
    assert assert_silent(store) == (
        f"[FAIL] cannot read the opencode store at {store.path}: OperationalError"
    )


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("session_v2", "id", None),
        ("session_v2", "directory", b"x"),
        ("session_v2", "version", b"x"),
        ("session_v2", "fork_session_id", PLANTED.encode()),
        ("session_v2", "fork_session_id", b""),
        ("session_v2", "tokens_input", PLANTED),
        ("session_v2", "tokens_cache_write", 1.5),
        ("session_message", "seq", PLANTED),
    ],
)
def test_a_row_that_cannot_be_counted_is_refused(store, table, column, value):
    store.session("ses_a")
    store.assistant("ses_a", 1)
    store.db.execute(f"UPDATE {table} SET {column} = ?", (value,))
    said = assert_silent(store)
    assert "does not have the shape this engine reads: 1 row(s) of " + table in said


# ------------------------------------------------------------------------- sessions


def test_a_main_session(store):
    store.session("ses_a", directory="C:/work/al pha.x", time_updated=T0 + 9)
    store.message("ses_a", "user", 1, {"text": "a prompt"}, at=T0 + 40)
    store.assistant("ses_a", 2, at=T0 + 90)
    store.idle("ses_a", 3, at=T0 + 60)
    snapshot = open_store(store.path)
    [session] = snapshot.sessions
    assert session == opencode_store.StoreSession(
        id="ses_a",
        root="ses_a",
        subagent=False,
        fork_source=None,
        label="C--work-al-pha-x",
        first=moment(T0),
        last=moment(T0 + 90),
        in_progress=False,
        version="2.2.5",
    )
    assert session.first.tzinfo is dt.UTC
    assert snapshot.read_at.tzinfo is dt.UTC
    assert "a prompt" not in repr(snapshot)


def test_a_session_without_messages_ends_when_it_was_updated(store):
    store.session("ses_a", time_updated=T0 + 77)
    assert open_store(store.path).sessions[0].last == moment(T0 + 77)


def test_children_take_the_root_of_the_whole_tree(store):
    store.session("ses_top")
    store.session("ses_child", parent_id="ses_top")
    store.session("ses_grandchild", parent_id="ses_child")
    snapshot = open_store(store.path)
    found = {s.id: (s.root, s.subagent) for s in snapshot.sessions}
    assert found == {
        "ses_top": ("ses_top", False),
        "ses_child": ("ses_top", True),
        "ses_grandchild": ("ses_top", True),
    }
    assert snapshot.anomalies == 0


def test_a_missing_parent_stops_the_walk_and_is_counted(store):
    store.session("ses_child", parent_id="ses_gone")
    store.session("ses_grandchild", parent_id="ses_child")
    snapshot = open_store(store.path)
    assert {s.id: s.root for s in snapshot.sessions} == {
        "ses_child": "ses_child",
        "ses_grandchild": "ses_child",
    }
    assert all(s.subagent for s in snapshot.sessions)
    assert snapshot.anomalies == 2


def test_a_cycle_stops_the_walk_and_is_counted(store):
    store.session("ses_a", parent_id="ses_b")
    store.session("ses_b", parent_id="ses_a")
    store.session("ses_self", parent_id="ses_self")
    snapshot = open_store(store.path)
    assert {s.id: s.root for s in snapshot.sessions} == {
        "ses_a": "ses_b",
        "ses_b": "ses_a",
        "ses_self": "ses_self",
    }
    assert snapshot.anomalies == 3


def test_the_walk_is_capped_at_64_parents(store):
    for n in range(66):
        store.session(f"ses_{n:02d}", parent_id=f"ses_{n - 1:02d}" if n else None)
    snapshot = open_store(store.path)
    found = by_id(snapshot)
    assert found["ses_64"].root == "ses_00"
    assert found["ses_65"].root == "ses_01"
    assert snapshot.anomalies == 1


def test_a_killed_turn_is_in_progress(store):
    """The rows a killed process leaves: a running tool, no end, no idle row."""
    store.session("ses_a", time_idle=None, idle_outcome=None)
    running = tool("shell", "running", completed=None, input={"command": "sleep 10"})
    store.assistant("ses_a", 5, running, time={"created": T0}, finish=None)
    snapshot = open_store(store.path)
    assert snapshot.sessions[0].in_progress is True
    [call] = snapshot.calls["ses_a"]
    assert (call.resolved, call.is_error, call.latency_ms) == (False, None, None)
    assert snapshot.turns["ses_a"] == []
    assert snapshot.unknown_shapes == 0


def test_a_resumed_turn_is_in_progress_until_its_idle_row(store):
    store.session("ses_a")
    store.assistant("ses_a", 1)
    store.idle("ses_a", 2)
    store.assistant("ses_a", 3, time={"created": T0})
    assert open_store(store.path).sessions[0].in_progress is True
    store.idle("ses_a", 4)
    assert open_store(store.path).sessions[0].in_progress is False


ABORTED = {"type": "aborted", "message": "Step interrupted"}


@pytest.mark.parametrize("idle", [T0 + 5, None], ids=["idle-before", "never-idle"])
def test_a_declined_step_is_over_though_no_idle_row_follows(store, idle):
    """A plain decline ends the turn and leaves `time_idle` as it was."""
    store.session("ses_a", time_idle=idle)
    if idle:
        store.assistant("ses_a", 5)
        store.idle("ses_a", 19)
    store.message("ses_a", "user", 22, {"text": "a prompt"})
    store.assistant("ses_a", 23, tool("shell", "error"), finish="error", error=ABORTED)
    assert open_store(store.path).sessions[0].in_progress is False


@pytest.mark.parametrize(
    ("row", "idle", "in_progress"),
    [
        ({"error": ABORTED, "time": {"created": T0}}, None, True),
        ({"error": ABORTED, "time": {"created": T0}}, T0, True),
        ({"error": {"type": "provider.transport"}}, None, True),
        ({"finish": "tool-calls"}, None, True),
        ({"finish": "tool-calls"}, T0, False),
    ],
)
def test_a_step_that_was_not_stopped_and_ended_is_judged_as_before(store, row, idle, in_progress):
    store.session("ses_a", time_idle=idle)
    store.assistant("ses_a", 5, **row)
    assert open_store(store.path).sessions[0].in_progress is in_progress


def test_a_step_after_a_declined_one_is_the_one_that_tells(store):
    store.session("ses_a", time_idle=None)
    store.assistant("ses_a", 23, finish="error", error=ABORTED)
    store.assistant("ses_a", 36, time={"created": T0})
    assert open_store(store.path).sessions[0].in_progress is True


def test_a_row_of_no_session_is_said_and_not_counted(store):
    store.session("ses_a")
    store.assistant("ses_gone", 1, tool("read"), tokens=usage(5, 5))
    snapshot = open_store(store.path)
    assert snapshot.orphans == 1
    assert set(snapshot.calls) == {"ses_a"}
    assert snapshot.findings == [
        f"[WARN] the opencode store at {store.path} holds 1 message row(s) of no session it "
        "has; they are not counted"
    ]


# ----------------------------------------------------------------------------- forks


def forked(store: OpencodeStore) -> tuple[list[str], str]:
    """The layout measured in a real fork: rows 5 to 48 copied, its own from 51."""
    store.session("ses_source")
    source = [
        store.assistant("ses_source", 5, tool("shell"), tokens=usage(1, 1)),
        store.assistant("ses_source", 27, tool("write"), tokens=usage(1, 1)),
        store.idle("ses_source", 48),
    ]
    boundary = json.dumps({"type": "through", "messageID": source[-1]})
    store.session(
        "ses_fork",
        fork_session_id="ses_source",
        fork_boundary=boundary,
        time_created=T0 + 5000,
        time_updated=T0 + 6000,
    )
    store.assistant("ses_fork", 5, tool("shell"), tokens=usage(1, 1), id="msg_fresh_5")
    store.assistant("ses_fork", 27, tool("write"), tokens=usage(1, 1), id="msg_fresh_27")
    store.idle("ses_fork", 48, id="msg_fresh_48")
    store.assistant("ses_fork", 51, tool("read"), tokens=usage(2, 3), at=T0 + 5500)
    return source, boundary


def assert_two_copies(snapshot: Any) -> None:
    assert [c.name for c in snapshot.calls["ses_fork"]] == ["read"]
    assert [c.name for c in snapshot.replayed["ses_fork"]] == ["shell", "write"]
    [turn] = snapshot.turns["ses_fork"]
    assert turn["fields"]["input_tokens"] == 2
    assert snapshot.fork_copies["ses_fork"] == 3


def test_a_forks_copies_are_replayed_and_not_turns(store):
    forked(store)
    snapshot = open_store(store.path)
    assert_two_copies(snapshot)
    assert snapshot.anomalies == 0
    fork = by_id(snapshot)["ses_fork"]
    assert (fork.fork_source, fork.root, fork.subagent) == ("ses_source", "ses_fork", False)
    assert fork.last == moment(T0 + 5500)
    assert len(snapshot.calls["ses_source"]) == 2 and not snapshot.replayed["ses_source"]


def test_a_fork_with_no_row_of_its_own_ends_when_it_was_updated(store):
    forked(store)
    store.db.execute("DELETE FROM session_message WHERE session_id = 'ses_fork' AND seq > 48")
    assert by_id(open_store(store.path))["ses_fork"].last == moment(T0 + 6000)


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM session_message WHERE session_id = 'ses_source'",
        "UPDATE session_v2 SET fork_boundary = NULL",
        "UPDATE session_v2 SET fork_boundary = '[]' WHERE id = 'ses_fork'",
        "UPDATE session_v2 SET fork_boundary = '{' WHERE id = 'ses_fork'",
    ],
)
def test_without_the_boundary_row_the_id_tells_a_copy(store, change):
    forked(store)
    store.db.execute(change)
    snapshot = open_store(store.path)
    assert_two_copies(snapshot)
    assert snapshot.anomalies == 0


def test_a_boundary_row_of_another_session_is_not_the_boundary(store):
    forked(store)
    store.session("ses_other")
    store.idle("ses_other", 900, id="msg_other")
    boundary = json.dumps({"type": "through", "messageID": "msg_other"})
    store.db.execute("UPDATE session_v2 SET fork_boundary = ? WHERE id = 'ses_fork'", (boundary,))
    assert_two_copies(open_store(store.path))


def test_when_the_two_rules_disagree_the_boundary_decides_and_it_is_counted(store):
    forked(store)
    # An ordinary id inside the boundary, and a copy's id past it.
    store.db.execute("UPDATE session_message SET id = 'msg_plain' WHERE id = 'msg_fresh_27'")
    store.assistant("ses_fork", 60, tool("edit"), id="msg_fresh_60")
    snapshot = open_store(store.path)
    assert [c.name for c in snapshot.replayed["ses_fork"]] == ["shell", "write"]
    assert [c.name for c in snapshot.calls["ses_fork"]] == ["read", "edit"]
    assert snapshot.anomalies == 2


def boundary_of(store: OpencodeStore, kind: Any, session: str, seq: int) -> str:
    """`fork_boundary` naming the row of `session` at `seq`."""
    [[message]] = store.db.execute(
        "SELECT id FROM session_message WHERE session_id = ? AND seq = ?", (session, seq)
    )
    return json.dumps({"type": kind, "messageID": message})


def turn_rows(store: OpencodeStore, session: str, user: int, tokens: int) -> None:
    """The four rows of a turn, at the distances a real one has: a step that calls a tool,
    a step that answers, and the end. The tool is named after its place."""
    name = f"{session}_at_{user + 1}"
    store.message(session, "user", user, {"text": "a prompt"})
    store.assistant(session, user + 1, tool(name), tokens=usage(tokens))
    store.assistant(session, user + 10, tokens=usage(tokens))
    store.idle(session, user + 15)


def copy_rows(store: OpencodeStore, source: str, fork: str, before: int) -> None:
    """The rows of `source` below a `seq`, as a fork keeps them: new ids, all else equal."""
    rows = store.db.execute(
        "SELECT type, seq, time_created, data FROM session_message"
        " WHERE session_id = ? AND seq < ? ORDER BY seq",
        (source, before),
    ).fetchall()
    for type, seq, at, data in rows:
        store.message(fork, type, seq, data, id=f"msg_{fork}Fresh_{seq}", at=at)


def forked_before(store: OpencodeStore) -> None:
    """The layout measured in forks made from a message. The `seq` of a fork's own rows
    goes on from the last copy, and viewing the source takes a `seq` that leaves no row, so
    they start below the `seq` of the message the fork was made from.
    """
    store.session("sesS")
    for user in (4, 23, 42):
        turn_rows(store, "sesS", user, 1)
    for fork, source, before, own in (
        ("sesF1", "sesS", 23, (22, 41)),
        ("sesF3", "sesF1", 41, (40,)),
        ("sesF4", "sesF1", 4, (3,)),
        ("sesF5", "sesS", 4, (3,)),
    ):
        store.session(
            fork, fork_session_id=source, fork_boundary=boundary_of(store, "before", source, before)
        )
        copy_rows(store, source, fork, before)
        for user in own:
            turn_rows(store, fork, user, 10)
        store.db.execute(
            "UPDATE session_v2 SET tokens_input = ? WHERE id = ?", (20 * len(own), fork)
        )


def test_a_fork_made_before_a_message_keeps_its_own_first_rows(store):
    forked_before(store)
    snapshot = open_store(store.path)
    own = {f: [c.name for c in snapshot.calls[f]] for f in ("sesF1", "sesF3", "sesF4", "sesF5")}
    assert own == {
        "sesF1": ["sesF1_at_23", "sesF1_at_42"],
        "sesF3": ["sesF3_at_41"],
        "sesF4": ["sesF4_at_4"],
        "sesF5": ["sesF5_at_4"],
    }
    assert [c.name for c in snapshot.replayed["sesF1"]] == ["sesS_at_5"]
    assert [c.name for c in snapshot.replayed["sesF3"]] == ["sesS_at_5", "sesF1_at_23"]
    assert not snapshot.replayed["sesF4"] and not snapshot.replayed["sesF5"]
    turns = {f: [t["fields"]["input_tokens"] for t in snapshot.turns[f]] for f in own}
    assert turns == {"sesF1": [10] * 4, "sesF3": [10] * 2, "sesF4": [10] * 2, "sesF5": [10] * 2}
    assert [snapshot.fork_copies[f] for f in own] == [4, 8, 0, 0]
    assert all(snapshot.unattributed[f] == NOTHING for f in own)
    assert snapshot.anomalies == 0


@pytest.mark.parametrize("kind", ["before", "a-new-type", None, ["through"]])
def test_only_a_boundary_of_type_through_decides_by_place(store, kind):
    """The fork holds copies up to 48 and its own from 51; the boundary is put at 48."""
    forked(store)
    boundary = boundary_of(store, kind, "ses_source", 48)
    store.db.execute("UPDATE session_v2 SET fork_boundary = ? WHERE id = 'ses_fork'", (boundary,))
    store.assistant("ses_fork", 47, tool("edit"))
    snapshot = open_store(store.path)
    assert [c.name for c in snapshot.calls["ses_fork"]] == ["edit", "read"]
    # `before` a message, that message is not copied: its copy here is one too many.
    assert snapshot.anomalies == (1 if kind == "before" else 0)


def test_a_fork_of_a_fork(store):
    forked(store)
    last = store.idle("ses_fork", 52, id="msg_own_idle")
    boundary = json.dumps({"type": "through", "messageID": last})
    store.session("ses_again", fork_session_id="ses_fork", fork_boundary=boundary)
    for seq in (5, 27, 51):
        store.assistant("ses_again", seq, tool("read"), tokens=usage(1, 1), id=f"msg_new_{seq}")
    store.idle("ses_again", 52, id="msg_new_52")
    store.assistant("ses_again", 53, tool("grep"))
    snapshot = open_store(store.path)
    assert len(snapshot.replayed["ses_again"]) == 3
    assert [c.name for c in snapshot.calls["ses_again"]] == ["grep"]
    assert snapshot.anomalies == 0


def test_a_copys_id_in_a_session_that_is_no_fork_is_nothing(store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tool("read"), id="msg_fresh_5")
    snapshot = open_store(store.path)
    assert len(snapshot.calls["ses_a"]) == 1 and not snapshot.replayed["ses_a"]


# ----------------------------------------------------------------------------- calls


def test_a_completed_call(store):
    call = the_call(
        store, tool("read", input={"path": "a.py"}, created=T0 + 10, completed=T0 + 260)
    )
    assert call == opencode_store.StoreCall(
        name="read",
        input={"path": "a.py"},
        at=moment(T0 + 10),
        resolved=True,
        is_error=False,
        latency_ms=250.0,
    )
    assert isinstance(call.latency_ms, float)


@pytest.mark.parametrize(
    ("item", "resolved", "is_error"),
    [
        (tool("read", "error"), True, True),
        (tool("shell", exit=0), True, False),
        (tool("shell", exit=3), True, True),
        (tool("shell", exit=True), True, False),
        (tool("shell", exit="3"), True, False),
        (tool("read", exit=3), True, False),
        (tool("shell", metadata=None), True, False),
        (tool("shell", "running", completed=None, exit=3), False, None),
        (tool("shell", "streaming", completed=None), False, None),
        (tool("shell", "a-new-status"), False, None),
    ],
)
def test_how_a_call_ended(store, item, resolved, is_error):
    call = the_call(store, item)
    assert (call.resolved, call.is_error) == (resolved, is_error)


def test_text_and_two_calls_in_one_row(store):
    store.session("ses_a")
    text, thought = {"type": "text", "text": "words"}, {"type": "reasoning", "text": "words"}
    store.assistant("ses_a", 1, thought, text, tool("read"), text, tool("write"))
    snapshot = open_store(store.path)
    assert [c.name for c in snapshot.calls["ses_a"]] == ["read", "write"]
    assert snapshot.unknown_shapes == 0


def test_the_tools_called_inside_execute_are_calls_of_their_own(store):
    """Under the name a direct call of the same tool has, at the time of the `execute` call."""
    store.session("ses_a")
    calls = [inner("widget.search", query="one"), inner("widget.break_it", "error")]
    after = tool("widget_search", created=T0 + 9, completed=T0 + 10)
    store.assistant("ses_a", 1, execute(*calls, created=T0 + 5, completed=T0 + 7), after)
    snapshot = open_store(store.path)
    outer, search, broken, direct = snapshot.calls["ses_a"]
    assert (outer.name, outer.is_error, outer.latency_ms) == ("execute", False, 2.0)
    assert (search.name, broken.name) == ("widget_search", "widget_break_it")
    assert search.name == direct.name
    for call, failed in ((search, False), (broken, True)):
        assert (call.at, call.latency_ms) == (moment(T0 + 5), None)
        assert (call.resolved, call.is_error) == (True, failed)
    assert snapshot.unknown_shapes == 0


@pytest.mark.parametrize(
    ("name", "called"),
    [
        ("widget.search", "widget_search"),
        ("widget_x.search", "widget_x_search"),
        ("widget.x_search", "widget_x_search"),
        ("dash-one.do-it", "dash-one_do-it"),
        ("browsers.open", "browsers_open"),
        ("search", None),
        ("fetch", None),
        ("opencode.models", None),
        ("browser.tabs.list", None),
        ("browser.open", None),
    ],
)
def test_which_inner_names_are_a_servers_tool(store, name, called):
    store.session("ses_a")
    store.assistant("ses_a", 1, execute(inner(name)))
    snapshot = open_store(store.path)
    names = [c.name for c in snapshot.calls["ses_a"]]
    assert names == ["execute", *([called] if called else [])]
    assert snapshot.unknown_shapes == 0


@pytest.mark.parametrize(
    "entry",
    [
        PLANTED,
        None,
        [PLANTED],
        {},
        {"tool": 7, "status": "completed"},
        {"tool": None},
        {"tool": f"{PLANTED}.two.dots", "status": "completed"},
        {"tool": f".{PLANTED}", "status": "completed"},
        {"tool": f"{PLANTED}.", "status": "completed"},
        {"tool": f"widget.{PLANTED} secret", "status": "completed"},
        {"tool": f"{PLANTED}:x.search", "status": "completed"},
        {"tool": f"widget.{PLANTED}\n", "status": "completed"},
        {"tool": f"widget.{PLANTED}\u00e9", "status": "completed"},
        {"tool": f"browser.{PLANTED} secret", "status": "completed"},
        {"tool": f"{PLANTED} secret", "status": "completed"},
    ],
)
def test_an_inner_entry_that_names_no_tool_is_counted_and_not_shown(store, entry):
    store.session("ses_a")
    store.assistant("ses_a", 1, execute(entry, inner("widget.search")))
    snapshot = open_store(store.path)
    assert [c.name for c in snapshot.calls["ses_a"]] == ["execute", "widget_search"]
    assert snapshot.unknown_shapes == 1
    assert PLANTED not in repr(snapshot)


def test_an_inner_call_of_an_unknown_status_is_counted_as_one(store):
    store.session("ses_a")
    store.assistant("ses_a", 1, execute(inner("widget.search", "running")))
    snapshot = open_store(store.path)
    call = snapshot.calls["ses_a"][1]
    assert (call.resolved, call.is_error, snapshot.unknown_shapes) == (True, False, 1)


def test_the_calls_in_opencodes_own_namespaces_are_kept_as_a_count_of_each(store):
    """A server can have the name of one, and its calls are then among them."""
    store.session("ses_a")
    names = ["browser.navigate", "browser.tabs.list", "opencode.models", "search", "w.browser"]
    store.assistant("ses_a", 1, execute(*(inner(name) for name in names)), tool("shell"))
    outer, _, shell = open_store(store.path).calls["ses_a"]
    assert outer.own_namespaces == ("browser", "browser", "opencode")
    assert shell.own_namespaces == ()


def test_what_an_inner_call_was_given_is_not_kept(store):
    store.session("ses_a")
    store.assistant("ses_a", 1, execute(inner("widget.search", query=PLANTED)))
    assert PLANTED not in repr(open_store(store.path))


def test_code_that_failed_or_was_stopped_keeps_the_calls_it_had_made(store):
    store.session("ses_a")
    store.assistant("ses_a", 1, execute(inner("widget.search"), failed=True))
    stopped = execute(inner("widget.search"), inner("widget.search", "error"), status="error")
    store.assistant("ses_a", 2, stopped, finish="error", error=ABORTED)
    calls = open_store(store.path).calls["ses_a"]
    assert [c.name for c in calls] == ["execute", "widget_search"] + ["execute"] + [
        "widget_search"
    ] * 2
    # Code that threw is a completed call to opencode, and what threw is not an inner call.
    assert [c.is_error for c in calls] == [False, False, True, False, True]
    assert not any(c.unlisted for c in calls)


@pytest.mark.parametrize(
    ("item", "unlisted"),
    [
        (tool("execute", "running", completed=None, metadata={}), True),
        (tool("execute", "streaming", completed=None), True),
        (tool("execute", "error"), True),
        (tool("execute", metadata={"toolCalls": {}}), True),
        (execute(), False),
        (tool("shell", "running", completed=None), False),
    ],
)
def test_an_execute_call_without_its_list_says_so(store, item, unlisted):
    assert the_call(store, item).unlisted is unlisted


def test_only_an_execute_calls_list_is_read(store):
    metadata = {"toolCalls": [inner("widget.search")]}
    assert the_call(store, tool("shell", metadata=metadata)).name == "shell"


def test_the_inner_calls_a_fork_copied_are_replayed(store):
    boundary = json.dumps({"type": "before", "messageID": "msg_gone"})
    store.session("ses_fork", fork_session_id="ses_gone", fork_boundary=boundary)
    store.assistant("ses_fork", 5, execute(inner("widget.search")), id="msg_copy_5")
    store.assistant("ses_fork", 8, execute(inner("widget.break_it")))
    snapshot = open_store(store.path)
    assert [c.name for c in snapshot.replayed["ses_fork"]] == ["execute", "widget_search"]
    assert [c.name for c in snapshot.calls["ses_fork"]] == ["execute", "widget_break_it"]


def test_calls_come_in_the_order_of_their_rows(store):
    store.session("ses_a")
    for seq in (30, 4, 100):
        store.assistant("ses_a", seq, tool(f"t{seq}"))
    assert [c.name for c in open_store(store.path).calls["ses_a"]] == ["t4", "t30", "t100"]


@pytest.mark.parametrize(
    ("created", "row", "column", "at", "counted"),
    [
        (T0 + 1, T0 + 2, T0 + 3, T0 + 1, 0),
        (None, T0 + 2, T0 + 3, T0 + 2, 0),
        (None, None, T0 + 3, T0 + 3, 0),
        ("then", T0 + 2, T0 + 3, T0 + 2, 1),
        (1.5, "then", T0 + 3, T0 + 3, 2),
        (True, T0 + 2, T0 + 3, T0 + 2, 1),
        (10**30, T0 + 2, T0 + 3, T0 + 2, 1),
        ("then", "then", "then", None, 3),
    ],
)
def test_when_a_call_was_made(store, created, row, column, at, counted):
    store.session("ses_a")
    data = {"content": [tool("read", created=created)], "time": {"created": row, "completed": T0}}
    store.message("ses_a", "assistant", 1, data, at=column)
    snapshot = open_store(store.path)
    [call] = snapshot.calls["ses_a"]
    assert call.at == (moment(at) if at else None)
    assert snapshot.unknown_shapes == counted


@pytest.mark.parametrize(
    ("created", "completed", "latency"),
    [(T0, T0, 0.0), (T0, None, None), (None, T0, None), (T0, T0 - 1, None), (T0, "later", None)],
)
def test_how_long_a_call_took(store, created, completed, latency):
    assert the_call(store, tool("read", created=created, completed=completed)).latency_ms == latency


def test_an_input_that_is_no_object_is_empty_and_counted(store):
    call = the_call(store, tool("read", input="a string"))
    assert call.input == {}
    assert open_store(store.path).unknown_shapes == 1


def test_an_input_still_streaming_is_empty_and_expected(store):
    call = the_call(store, tool("read", "streaming", completed=None, input='{"pa'))
    assert call.input == {}
    assert open_store(store.path).unknown_shapes == 0


@pytest.mark.parametrize(
    "content",
    [
        [tool(None)],
        [tool(7)],
        [{"type": "a-new-item"}],
        [{"text": "no type"}],
        ["a string"],
        {"not": "a list"},
        [{"type": "tool", "name": "read"}],
        [tool("read", "a-new-status")],
        [tool("read", ["completed"])],  # type: ignore[arg-type]
        [tool("read") | {"type": ["tool"]}],
    ],
)
def test_a_shape_not_known_is_counted_and_said(store, content):
    store.session("ses_a")
    store.message("ses_a", "assistant", 1, {"content": content, "time": {"completed": T0}})
    snapshot = open_store(store.path)
    assert snapshot.unknown_shapes == 1
    assert snapshot.findings == [
        f"[WARN] the opencode store at {store.path} holds 1 value(s) of a shape this engine "
        "does not know; what they stand for may be missing from the counts"
    ]


def test_an_assistant_row_without_content_is_counted(store):
    store.session("ses_a")
    store.message("ses_a", "assistant", 1, {})
    snapshot = open_store(store.path)
    assert (snapshot.malformed, snapshot.unknown_shapes) == (0, 1)


@pytest.mark.parametrize(
    "type",
    [
        "agent-switched",
        "model-switched",
        "location-switched",
        "system",
        "synthetic",
        "skill",
        "shell",
    ],
)
def test_the_other_message_types_of_2_2_5_are_known_and_hold_no_use(store, type):
    store.session("ses_a")
    store.message("ses_a", type, 1, {"content": [tool("shell")], "tokens": usage(5, 5)})
    snapshot = open_store(store.path)
    assert snapshot.unknown_shapes == 0 and snapshot.findings == []
    assert snapshot.calls["ses_a"] == [] and snapshot.turns["ses_a"] == []


def test_an_unknown_message_type_is_counted(store):
    store.session("ses_a")
    store.message("ses_a", PLANTED, 1, {"content": [tool("read")]})
    snapshot = open_store(store.path)
    assert snapshot.unknown_shapes == 1 and snapshot.calls["ses_a"] == []
    assert PLANTED not in repr(snapshot)


@pytest.mark.parametrize(
    "data", ["{", "[]", "null", '"text"', "", "[" * 200_000, b"\x80", "1" * 5000]
)
def test_data_that_is_no_object_is_counted_as_malformed(store, data):
    store.session("ses_a")
    store.message("ses_a", "assistant", 1, data)
    store.message("ses_a", "user", 2, data)
    store.assistant("ses_a", 3, tool("read"))
    snapshot = open_store(store.path)
    assert (snapshot.malformed, snapshot.malformed_assistant) == (2, 1)
    assert len(snapshot.calls["ses_a"]) == 1
    assert snapshot.findings == [
        f"[NOTE] the opencode store at {store.path} holds 2 message row(s) whose data is not "
        "a JSON object; they are not counted"
    ]


# ----------------------------------------------------------------------------- turns


def test_a_turn_maps_the_stored_tokens(store):
    """Output leaves reasoning out in the store; in the reports thinking is part of it."""
    store.session("ses_a")
    store.assistant("ses_a", 6, tokens=usage(6, 2, 3, 4, 7), at=T0 + 10)
    snapshot = open_store(store.path)
    assert snapshot.turns["ses_a"] == [
        {
            "ts": moment(T0 + 10),
            "model": "provider-a/model-a",
            "order": 0,
            "fields": {
                "input_tokens": 6,
                "output_tokens": 5,
                "cache_read_input_tokens": 4,
                "cache_creation_input_tokens": 7,
                "thinking_tokens": 3,
            },
        }
    ]


@pytest.mark.parametrize(
    "error",
    [
        ABORTED,
        {"type": "provider.content-filter"},
        {"type": "provider.invalid-request"},
        {"type": "a-new-type"},
        {"type": ["provider."]},
        {},
        None,
    ],
)
def test_a_step_that_ended_in_an_error_is_a_turn_when_it_has_tokens(store, error):
    """A person stopped it, or the provider blocked what it had written: its tokens were
    used, and the session's total holds them."""
    store.session("ses_a", tokens_input=2997, tokens_output=300, tokens_reasoning=30)
    stopped = tool("shell", "error")
    tokens = usage(2997, 300, 30)
    store.assistant("ses_a", 23, stopped, finish="error", error=error, tokens=tokens)
    snapshot = open_store(store.path)
    [turn] = snapshot.turns["ses_a"]
    assert turn["fields"]["input_tokens"] == 2997 and turn["fields"]["output_tokens"] == 330
    assert snapshot.unattributed["ses_a"] == NOTHING
    assert snapshot.unknown_shapes == 0


def test_a_step_stopped_before_the_provider_finished_is_no_turn(store):
    store.session("ses_a")
    store.assistant("ses_a", 5, {"type": "text", "text": "wor"}, finish="error", error=ABORTED)
    snapshot = open_store(store.path)
    assert snapshot.turns["ses_a"] == [] and snapshot.unknown_shapes == 0


def test_a_step_with_tokens_and_no_time_is_counted(store):
    """The schema wants a time; without one the row can be put in no window."""
    store.db.execute("DROP TABLE session_message")
    store.db.execute(
        "CREATE TABLE session_message (id, session_id, type, seq, time_created, time_updated, data)"
    )
    store.session("ses_a")
    store.assistant("ses_a", 1, tokens=usage(5, 5), at=None, time={"completed": T0})
    store.assistant("ses_a", 2, at=None, time={"completed": T0})
    snapshot = open_store(store.path)
    assert snapshot.turns["ses_a"] == []
    assert snapshot.unknown_shapes == 1


def test_turns_are_in_time_order(store):
    store.session("ses_a")
    for seq, at in ((1, 30), (2, 10), (3, 10)):
        store.assistant("ses_a", seq, tokens=usage(seq, 1), at=T0 + at)
    turns = open_store(store.path).turns["ses_a"]
    assert [(t["fields"]["input_tokens"], t["order"]) for t in turns] == [(2, 1), (3, 2), (1, 0)]


def test_rows_that_are_no_turn(store):
    store.session("ses_a", tokens_input=4, tokens_output=4)
    store.assistant("ses_a", 1)
    error = {"type": "provider.invalid-request", "message": "m", "status": 404}
    store.assistant("ses_a", 2, finish="error", error=error)
    store.message("ses_a", "compaction", 3, {"status": "completed", "tokens": usage(4, 4)})
    store.message("ses_a", "user", 4, {"text": "t", "tokens": usage(9, 9)})
    snapshot = open_store(store.path)
    assert snapshot.turns["ses_a"] == []
    assert snapshot.unknown_shapes == 0


@pytest.mark.parametrize(
    "row",
    [
        {"model": None},
        {"model": {"id": "model-a"}},
        {"model": {**MODEL, "id": 7}},
        {"model": "model-a"},
        {"tokens": [1]},
    ],
)
def test_tokens_that_can_be_given_to_no_turn_are_counted(store, row):
    store.session("ses_a")
    store.assistant("ses_a", 1, **{"tokens": usage(5, 5), **row})
    snapshot = open_store(store.path)
    assert snapshot.turns["ses_a"] == []
    assert snapshot.unknown_shapes == 1


@pytest.mark.parametrize(
    ("tokens", "fields"),
    [
        (
            {"input": 1, "output": 2},
            {"input_tokens": 1, "output_tokens": 2},
        ),
        (
            usage(1, 2, 3) | {"output": None},
            {
                "input_tokens": 1,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "thinking_tokens": 3,
            },
        ),
        (
            usage(-1, True, 0) | {"cache": {"read": 1.5, "write": "2"}},
            {"thinking_tokens": 0},
        ),
    ],
)
def test_a_token_count_that_is_missing_or_no_count_is_left_out(store, tokens, fields):
    store.session("ses_a")
    store.assistant("ses_a", 1, tokens=tokens)
    snapshot = open_store(store.path)
    assert snapshot.turns["ses_a"][0]["fields"] == fields
    assert snapshot.unknown_shapes == 1


NOTHING = {
    "input_tokens": 0,
    "output_tokens": 0,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
    "thinking_tokens": 0,
}


def test_the_title_calls_tokens_are_unattributed(store):
    """Six steps, a compaction of two and a title call of one make the session's nine."""
    store.session("ses_a", tokens_input=9, tokens_output=9, tokens_reasoning=4)
    for seq in range(6):
        store.assistant("ses_a", seq, tokens=usage(1, 1))
    data = {"time": {"created": T0}, "status": "failed", "tokens": usage(2, 2, 3)}
    store.message("ses_a", "compaction", 40, data)
    snapshot = open_store(store.path)
    [compaction] = snapshot.compaction["ses_a"]
    assert compaction.at == moment(T0)
    assert compaction.fields == NOTHING | {
        "input_tokens": 2,
        "output_tokens": 5,
        "thinking_tokens": 3,
    }
    assert snapshot.unattributed["ses_a"] == NOTHING | {
        "input_tokens": 1,
        "output_tokens": 2,
        "thinking_tokens": 1,
    }
    assert snapshot.findings == []


def test_a_fork_does_not_count_its_copies_tokens(store):
    forked(store)
    totals = "UPDATE session_v2 SET tokens_input = 2, tokens_output = 3 WHERE id = 'ses_fork'"
    store.db.execute(totals)
    assert open_store(store.path).unattributed["ses_fork"] == NOTHING


def test_a_child_is_accounted_for_apart_from_its_parent(store):
    store.session("ses_a", tokens_input=1, tokens_output=1)
    store.assistant("ses_a", 1, tokens=usage(1, 1))
    store.session("ses_child", parent_id="ses_a", tokens_input=3, tokens_output=3)
    snapshot = open_store(store.path)
    assert snapshot.unattributed["ses_a"] == NOTHING
    assert snapshot.unattributed["ses_child"]["input_tokens"] == 3


def test_rows_that_hold_more_than_their_session_are_said(store):
    store.session("ses_a", tokens_input=1)
    store.assistant("ses_a", 1, tokens=usage(5, 0))
    snapshot = open_store(store.path)
    assert snapshot.unattributed["ses_a"]["input_tokens"] == -4
    assert snapshot.findings == [
        f"[NOTE] in the opencode store at {store.path} the rows of 1 session(s) hold more tokens "
        "than the session's own total; their unattributed tokens are below zero"
    ]


def test_every_session_has_an_entry_in_every_count(store):
    store.session("ses_a")
    snapshot = open_store(store.path)
    for name in ("calls", "replayed", "turns", "compaction", "unattributed", "fork_copies"):
        assert set(getattr(snapshot, name)) == {"ses_a"}, name


def test_a_session_whose_own_times_are_unreadable(store):
    store.session("ses_a", time_created="then", time_updated=T0 + 9)
    store.idle("ses_a", 1, at=T0 + 5)
    snapshot = open_store(store.path)
    assert snapshot.sessions[0].first == moment(T0 + 5)
    assert snapshot.unknown_shapes == 1
    store.db.execute("UPDATE session_v2 SET time_updated = 'then'")
    store.db.execute("DELETE FROM session_message")
    assert refusal(store.path).endswith("reads: 1 row(s) of session_v2 without a readable time")
