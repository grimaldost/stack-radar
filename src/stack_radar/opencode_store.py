"""Reading opencode's session store: sessions, tool calls and turns, as plain data.

opencode keeps its sessions in one SQLite database in WAL mode, so the `.db` file alone is
not the data: the newest rows are in the `-wal` file beside it, and only SQLite reads the
two together. The same database holds the owner's credentials. Both facts shape this
module.

WHAT MAY BE READ. One function, `_read`, opens a store. Its connection is read-only and
never leaves it: it copies the rows it wants into plain tuples, closes, and returns those,
so no caller holds anything that could be asked for more. Three layers hold what it runs,
each a list of what is allowed:

1. It runs only `STATEMENTS`, by name: a closed set built at import from `READABLE`.
2. Before one runs, `EXPLAIN` says which pages it opens. Each must be the root of the one
   table the statement reads, or of an index of it, and of nothing else in the schema. A
   view or a virtual table that took a table's name is refused here, whatever it reads.
3. An authorizer denies every access SQLite asks about that is not a column in `READABLE`.
   Alone it would not do: SQLite does not ask about a column that a join merges.

Everything is read in one transaction, so all of it is of the same instant.

WHAT MAY BE SAID. A refusal and a finding give counts and names of this module's own, never
a value read from the store, whatever error a refusal comes from. The one exception is what
a new opencode version needs, the ids of the migrations not known here, and only those that
have the form of one.

WHAT IS COUNTED. The decoders below are pure. Where a row cannot be read as one of the
shapes measured in opencode 2.2.5 it is not guessed at: it is left out and counted, in
`malformed`, `unknown_shapes`, `anomalies` or `orphans`. Another version's store is
refused by its migrations.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import Any, NamedTuple, TypeGuard
from urllib.parse import quote

from .redact import slug_form

# The migrations of an opencode 2.2.5 store. Another set is another shape of the tables.
KNOWN_MIGRATIONS = (
    "20260127222353_familiar_lady_ursula",
    "20260211171708_add_project_commands",
    "20260213144116_wakeful_the_professor",
    "20260225215848_workspace",
    "20260227213759_add_session_workspace_id",
    "20260228203230_blue_harpoon",
    "20260303231226_add_workspace_fields",
    "20260309230000_move_org_to_state",
    "20260312043431_session_message_cursor",
    "20260323234822_events",
    "20260410174513_workspace-name",
    "20260413175956_chief_energizer",
    "20260423070820_add_icon_url_override",
    "20260427172553_slow_nightmare",
    "20260428004200_add_session_path",
    "20260501142318_next_venus",
    "20260504145000_add_sync_owner",
    "20260507164347_add_workspace_time",
    "20260510033149_session_usage",
    "20260511000411_data_migration_state",
    "20260511173437_session-metadata",
    "20260601010001_normalize_storage_paths",
    "20260601202201_amazing_prowler",
    "20260602002951_lowly_union_jack",
    "20260602182828_add_project_directories",
    "20260603001617_session_message_projection_indexes",
    "20260603040000_session_message_projection_order",
    "20260603141458_session_input_inbox",
    "20260603160727_jittery_ezekiel_stane",
    "20260604172448_event_sourced_session_input",
    "20260605003541_add_session_context_snapshot",
    "20260605042240_add_context_epoch_agent",
    "20260611035744_credential",
    "20260611192811_lush_chimera",
    "20260612174303_project_dir_strategy",
    "20260622142730_simplify_session_context_epoch",
    "20260622170816_reset_v2_session_state",
    "20260622202450_simplify_session_input",
    "20260804233008_loose_psylocke",
    "20260805200742_import_legacy_credentials",
    "20260808023530_workspace_domain",
    "20260811161259_execution_claim_attempts",
    "20260812181746_session_inbox",
    "20260812213948_worktree",
    "20260819222447_session_viewed_state",
    "20260823191254_nullable_workspace_binding",
    "20260910120000_clear_v1_session_permission",
    "20260923013825_project_time_active",
    "20261007190000_azure_cli_external_credential",
    "20261010180456_project_time_archived",
    "20261024002554_session_allowance",
    "20261024175301_drop_session_allowance",
    "20261025123711_blob",
    "20261025154125_drop_session_pending",
    "20261026223005_schedule",
    "20261029002625_session_part",
    "20261029073502_session_time_busy",
    "20261029165540_schedule_checks",
    "20261030054400_job",
)
_MIGRATION_ID = re.compile(r"[0-9]{14}_[a-z0-9]+([_-][a-z0-9]+)*")
_MIGRATION_ID_LENGTH = 80


class StoreRefused(Exception):
    """A store that cannot be read, or not by this engine. The text is one `[FAIL]` line."""


# ---------------------------------------------------------------------- what is read


class _SessionRow(NamedTuple):
    id: str
    parent_id: Any
    fork_session_id: Any
    fork_boundary: Any
    directory: str
    version: str
    time_created: Any
    time_updated: Any
    time_idle: Any
    idle_outcome: Any
    tokens_input: int
    tokens_output: int
    tokens_reasoning: int
    tokens_cache_read: int
    tokens_cache_write: int

    @property
    def totals(self) -> tuple[int, int, int, int, int]:
        return (
            self.tokens_input,
            self.tokens_output,
            self.tokens_reasoning,
            self.tokens_cache_read,
            self.tokens_cache_write,
        )


class _MessageRow(NamedTuple):
    id: Any
    session_id: Any
    type: Any
    seq: int
    time_created: Any
    data: Any


_SCHEMA_COLUMNS = ("type", "name", "tbl_name", "rootpage")
_REQUIRED = ("migration", "session_v2", "session_message")
# Tables that 2.2.5 has and leaves empty. A row in one may be a part of a message that the
# engine would miss, so they are asked for one key and nothing else.
_UNREAD = ("session_part", "event")

# Every column that may be read, by table. SQLite knows its schema under both names.
READABLE: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "migration": ("id",),
        "session_v2": _SessionRow._fields,
        "session_message": _MessageRow._fields,
        "session_part": ("message_id",),
        "event": ("id",),
        "sqlite_master": _SCHEMA_COLUMNS,
        "sqlite_schema": _SCHEMA_COLUMNS,
    }
)


class Statement(NamedTuple):
    text: str
    table: str | None = None  # the one table it reads


def _rows_of(table: str, then: str = "") -> Statement:
    return Statement(f"SELECT {', '.join(READABLE[table])} FROM main.{table}{then}", table)


STATEMENTS: Mapping[str, Statement] = MappingProxyType(
    {
        "read only": Statement("PRAGMA query_only = 1"),
        "begin": Statement("BEGIN DEFERRED"),
        "schema": _rows_of("sqlite_master"),
        **{
            f"columns of {table}": Statement(f"PRAGMA main.table_info({table})")
            for table in (*_REQUIRED, *_UNREAD)
        },
        "migrations": _rows_of("migration"),
        **{f"any row of {table}": _rows_of(table, " LIMIT 1") for table in _UNREAD},
        "sessions": _rows_of("session_v2"),
        "messages": _rows_of("session_message"),
        "commit": Statement("COMMIT"),
    }
)


def _authorize(
    action: int, arg1: str | None, arg2: str | None, database: str | None, source: str | None
) -> int:
    """SQLite asks this about each access of each statement it compiles. `source` names the
    view or trigger an access comes from, and nothing read here has one."""
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION):
        allowed = True
    elif action == sqlite3.SQLITE_READ:
        allowed = database == "main" and source is None and arg2 in READABLE.get(arg1 or "", ())
    elif action == sqlite3.SQLITE_FUNCTION:
        allowed = arg2 in ("count", "max", "min")
    elif action == sqlite3.SQLITE_PRAGMA:
        allowed = arg1 == "query_only" or (arg1 == "table_info" and arg2 in READABLE)
    else:
        allowed = False
    return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY


def _strays(
    statement: Statement, program: Iterable[Sequence[Any]], schema: Iterable[Sequence[Any]]
) -> bool:
    """Whether a statement's `EXPLAIN` opens anything but its own table and its indexes.

    One that reads a table and opens none strays too: a view of constants does that.
    """
    own = _own_pages(statement.table, schema)
    opened = 0
    for _, opcode, _, p2, p3, *_ in program:
        if opcode == "OpenRead":
            if p3 != 0 or p2 not in own:  # another database, or another table's page
                return True
            opened += 1
        elif opcode.startswith(("Open", "Reopen", "V")) or (opcode == "Transaction" and p2):
            return True  # a write, a virtual table, or a table of the statement's own
    return statement.table is not None and not opened


def _own_pages(table: str | None, schema: Iterable[Sequence[Any]]) -> set[Any]:
    """The root pages of a table and its indexes, less any that another entry names too."""
    if table == "sqlite_master":
        return {1}
    own: set[Any] = set()
    others: set[Any] = {1}
    for kind, name, owner, page in schema:
        ours = owner == table and (kind == "index" or (kind == "table" and name == table))
        (own if ours else others).add(page)
    return own - others


def _missing(schema: Sequence[Sequence[Any]]) -> list[str]:
    """The tables that are not there as ordinary tables, each as a refusal words it."""
    plain = {
        name
        for kind, name, owner, page in schema
        if kind == "table" and owner == name and isinstance(page, int) and page > 0
    }
    # SQLite finds a table whatever the case of its letters.
    named = {name.lower() for _, name, *_ in schema if isinstance(name, str)}
    return [
        f"{table} is not an ordinary table" if table in named else f"no table {table}"
        for table in (*_REQUIRED, *_UNREAD)
        if table not in plain and (table in _REQUIRED or table in named)
    ]


class _Rows(NamedTuple):
    """What one reading copied out of a store."""

    read_at: dt.datetime
    migrations: frozenset[str]
    sessions: list[_SessionRow]
    messages: list[_MessageRow]


def _read(path: Path) -> _Rows:
    """Read a store at one instant and close it, or refuse it.

    The only function that touches a connection, which is a local of it. The shape is
    checked before any session is read. `open_store` makes a refusal of any other error.
    """
    schema: list[tuple[Any, ...]] = []
    with closing(
        sqlite3.connect(f"file:{quote(path.as_posix())}?mode=ro", uri=True, timeout=5)
    ) as connection:
        connection.set_authorizer(_authorize)
        connection.text_factory = _text

        def ask(name: str) -> list[tuple[Any, ...]]:
            statement = STATEMENTS[name]
            program = connection.execute(f"EXPLAIN {statement.text}").fetchall()
            if _strays(statement, program, schema):
                what = f"the statement {name!r} opens something other than its table"
                raise _another_shape(path, what)
            return connection.execute(statement.text).fetchall()

        ask("read only")
        ask("begin")
        schema = ask("schema")
        read_at = dt.datetime.now(dt.UTC)
        if missing := _missing(schema):
            raise _another_shape(path, ", ".join(missing))
        tables = {name for _, name, *_ in schema}
        present = [t for t in (*_REQUIRED, *_UNREAD) if t in tables]
        for table in present:
            columns = {row[1] for row in ask(f"columns of {table}")}
            missing += [f"no column {table}.{c}" for c in READABLE[table] if c not in columns]
        if missing:
            raise _another_shape(path, ", ".join(missing))
        migrations = frozenset(id for (id,) in ask("migrations"))
        if unknown := migrations.difference(KNOWN_MIGRATIONS):
            raise StoreRefused(
                f"[FAIL] the opencode store at {path} has unknown store migrations: "
                f"{_named(unknown)}; this engine reads opencode 2.2.5's store"
            )
        if any(ask(f"any row of {table}") for table in _UNREAD if table in present):
            raise StoreRefused(
                f"[FAIL] the opencode store at {path} has rows in session_part or event, "
                "which this engine does not read"
            )
        sessions = [_SessionRow(*row) for row in ask("sessions")]
        messages = [_MessageRow(*row) for row in ask("messages")]
        ask("commit")
        return _Rows(read_at, migrations, sessions, messages)


def _text(raw: bytes) -> str | bytes:
    """A text value; its bytes when they are not UTF-8, since SQLite's own error for that
    quotes the value."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


# SQLite's messages that are the same whatever the store holds. It words others around names
# and text of the schema.
_FIXED_MESSAGES = frozenset(
    {
        "access permission denied",
        "attempt to write a readonly database",
        "database disk image is malformed",
        "database is locked",
        "database schema has changed",
        "database table is locked",
        "disk I/O error",
        "file is not a database",
        "locking protocol",
        "not authorized",
        "out of memory",
        "unable to open database file",
        "unsupported file format",
    }
)


def _error_says(exc: Exception) -> str:
    """SQLite's message when it is a fixed one, else only the kind of error."""
    if isinstance(exc, sqlite3.Error) and str(exc) in _FIXED_MESSAGES:
        return str(exc)
    return f"{type(exc).__name__} {getattr(exc, 'sqlite_errorname', '')}".strip()


def _another_shape(path: Path, what: str) -> StoreRefused:
    return StoreRefused(
        f"[FAIL] the opencode store at {path} does not have the shape this engine reads: {what}"
    )


def _named(ids: Iterable[object]) -> str:
    """The ids that have the form of a migration's, and only a count of the others."""
    ids = list(ids)
    named = sorted(
        id
        for id in ids
        if isinstance(id, str) and len(id) <= _MIGRATION_ID_LENGTH and _MIGRATION_ID.fullmatch(id)
    )
    more = len(ids) - len(named)
    if not named:
        return f"{more} not named"
    return ", ".join(named) + (f" and {more} more" if more else "")


# -------------------------------------------------------------------- what is returned


@dataclass(frozen=True)
class StoreSession:
    """One row of `session_v2`."""

    id: str
    root: str  # the session its chain of parents starts at; itself for a main session
    subagent: bool
    fork_source: str | None  # the session it was forked from
    label: str  # its working folder, spelled as Claude Code spells a project folder
    first: dt.datetime
    last: dt.datetime  # its own last message; a fork's copies are older than the fork
    in_progress: bool  # also true of a session whose process was killed
    version: str


@dataclass(frozen=True)
class StoreCall:
    """One tool call that the model made, or that the code of its `execute` call did."""

    name: str
    input: dict[str, Any]
    at: dt.datetime | None
    resolved: bool
    is_error: bool | None  # None while it is not resolved
    latency_ms: float | None  # the wait for a permission included
    # An `execute` call without the list of the calls its code made. They are not known, and
    # are lost for good when the process was killed.
    unlisted: bool = False
    # Of the calls an `execute` call's code made, the namespace of each that is in one of
    # opencode's own. A server can have the same name, and its calls are then among them.
    own_namespaces: tuple[str, ...] = ()


class Migrations(NamedTuple):
    count: int
    last: str | None
    known_absent: int


class Compaction(NamedTuple):
    """One compaction, which is not a turn."""

    at: dt.datetime | None  # None when nothing says when; it is then in no window
    fields: dict[str, int]  # every class, 0 for one the row lacks


@dataclass(frozen=True)
class StoreSnapshot:
    """A store at one instant. Every mapping has an entry for every session, by its id."""

    read_at: dt.datetime
    sessions: list[StoreSession]  # by start, then id
    calls: dict[str, list[StoreCall]]
    replayed: dict[str, list[StoreCall]]  # the calls in a fork's copies of its source's rows
    turns: dict[str, list[dict[str, Any]]]  # as `economics.read_turns` gives them
    compaction: dict[str, list[Compaction]]  # own rows only
    # The session's own totals less its assistant and compaction rows: the call that wrote
    # its title, and anything else opencode keeps no row of.
    unattributed: dict[str, dict[str, int]]
    fork_copies: dict[str, int]  # rows, of any type, a fork copied from its source
    migrations: Migrations
    malformed: int  # message rows whose data is not a JSON object
    malformed_assistant: int  # those of them that could have held calls or tokens
    unknown_shapes: int
    anomalies: int  # broken chains of parents, and rows a fork's two rules disagree on
    orphans: int  # message rows whose session is not in the store
    findings: list[str]


# -------------------------------------------------------------------------- decoding

_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_MAX_DEPTH = 64
_SHELL = "shell"
# The tool that runs code of the model's. By default the tools of an MCP server are called
# only from such code.
_EXECUTE = "execute"
# What that code can call of opencode's own, as `<namespace>.<name>`. Its other functions
# have no dot in their names.
OWN_NAMESPACES = ("browser", "opencode")
# Every other character opencode writes as `_`. The tool of a server has one dot.
_INNER_NAME = re.compile(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*")
# The last seven hold no call and no tokens.
_MESSAGE_TYPES = frozenset(
    {
        "user",
        "assistant",
        "idle",
        "compaction",
        "agent-switched",
        "model-switched",
        "location-switched",
        "system",
        "synthetic",
        "skill",
        "shell",
    }
)
_ENDED = ("completed", "error")
_UNDER_WAY = ("streaming", "running")


@dataclass
class _Tally:
    """What the decoders found and could not count as anything else."""

    malformed: int = 0
    malformed_assistant: int = 0
    unknown_shapes: int = 0
    anomalies: int = 0

    def moment(self, value: object) -> dt.datetime | None:
        """A stored time, in milliseconds. None for none, and for what is no time."""
        if value is None:
            return None
        if _is_int(value):
            try:
                return _EPOCH + dt.timedelta(milliseconds=value)
            except OverflowError:
                pass
        self.unknown_shapes += 1
        return None


@dataclass(frozen=True)
class _Message:
    """A row of `session_message`, read."""

    type: str
    at: dt.datetime | None  # the row's own time
    data: dict[str, Any] | None  # None when it is no object
    copied: bool


def open_store(path: Path) -> StoreSnapshot:
    """Everything the engine reads of the opencode store at `path`, or StoreRefused.

    An error of any type can carry the store's text: a schema name that is not UTF-8 makes
    Python fail on SQLite's message about it, with the message in the error. So each one
    becomes a refusal that gives its type, and is raised out of the handler, where nothing
    is chained to it.
    """
    try:
        return _snapshot(path)
    except StoreRefused:
        raise
    except Exception as exc:
        said = _error_says(exc)
    raise StoreRefused(f"[FAIL] cannot read the opencode store at {path}: {said}")


def _snapshot(path: Path) -> StoreSnapshot:
    rows = _read(path)
    if what := _uncountable(rows):
        raise _another_shape(path, what)

    tally = _Tally()
    roots = _roots({s.id: s.parent_id for s in rows.sessions}, tally)
    by_session: dict[str, list[_MessageRow]] = {s.id: [] for s in rows.sessions}
    orphans = 0
    for m in rows.messages:
        if m.session_id in by_session:
            by_session[m.session_id].append(m)
        else:
            orphans += 1
    seqs = {(m.session_id, m.id): m.seq for m in rows.messages}

    read: dict[str, _SessionRead] = {}
    for s in rows.sessions:
        boundary = _boundary(s, seqs)
        messages = [
            _message(m, _is_copy(s, m, boundary, tally), tally)
            for m in sorted(by_session[s.id], key=lambda m: m.seq)
        ]
        read[s.id] = _read_session(s, roots[s.id], messages, tally)
    sessions = [r.session for r in read.values() if r.session is not None]
    if undated := len(read) - len(sessions):
        raise _another_shape(path, f"{undated} row(s) of session_v2 without a readable time")

    absent = len(KNOWN_MIGRATIONS) - len(rows.migrations)
    overdrawn = sum(min(r.unattributed.values()) < 0 for r in read.values())
    return StoreSnapshot(
        read_at=rows.read_at,
        sessions=sorted(sessions, key=lambda s: (s.first, s.id)),
        calls={id: r.calls for id, r in read.items()},
        replayed={id: r.replayed for id, r in read.items()},
        turns={id: r.turns for id, r in read.items()},
        compaction={id: r.compaction for id, r in read.items()},
        unattributed={id: r.unattributed for id, r in read.items()},
        fork_copies={id: r.fork_copies for id, r in read.items()},
        migrations=Migrations(
            len(rows.migrations), max(rows.migrations, default=None), known_absent=absent
        ),
        malformed=tally.malformed,
        malformed_assistant=tally.malformed_assistant,
        unknown_shapes=tally.unknown_shapes,
        anomalies=tally.anomalies,
        orphans=orphans,
        findings=_findings(path, tally, absent, orphans, overdrawn),
    )


class _SessionRead(NamedTuple):
    """What one session's rows hold."""

    session: StoreSession | None  # None when nothing in the store says when it was
    calls: list[StoreCall]
    replayed: list[StoreCall]
    turns: list[dict[str, Any]]
    compaction: list[Compaction]
    unattributed: dict[str, int]
    fork_copies: int


def _read_session(
    row: _SessionRow, root: str, messages: Sequence[_Message], tally: _Tally
) -> _SessionRead:
    """One session, from its messages in `seq` order. Each row is judged, and what is wrong
    with it counted, once."""
    calls: list[StoreCall] = []
    replayed: list[StoreCall] = []
    turns: list[dict[str, Any]] = []
    steps, compacted = _no_tokens(), _no_tokens()
    compactions: list[Compaction] = []
    for m in messages:
        if m.type == "compaction" and not m.copied:
            compaction = _compaction(m, tally)
            compactions.append(compaction)
            _add(compacted, compaction.fields)
        if m.type != "assistant" or m.data is None:
            continue
        at = tally.moment(_dict(m.data.get("time")).get("created")) or m.at
        (replayed if m.copied else calls).extend(_calls(m.data, at, tally))
        if m.copied:
            continue
        fields = _token_fields(m.data, tally)
        _add(steps, fields)
        if turn := _turn(m.data, at, fields, len(turns), tally):
            turns.append(turn)
    total = _fields(*row.totals)
    return _SessionRead(
        session=_session(row, root, messages, tally),
        calls=calls,
        replayed=replayed,
        turns=sorted(turns, key=lambda t: (t["ts"], t["order"])),
        compaction=compactions,
        unattributed={key: total[key] - steps[key] - compacted[key] for key in total},
        fork_copies=sum(m.copied for m in messages),
    )


def _compaction(message: _Message, tally: _Tally) -> Compaction:
    """One compaction row, dated as a turn is. One with tokens and no time is counted as a
    shape not known, as such a step is."""
    data = _dict(message.data)
    at = tally.moment(_dict(data.get("time")).get("created")) or message.at
    found = _token_fields(data, tally)
    tally.unknown_shapes += found is not None and at is None
    fields = _no_tokens()
    _add(fields, found)
    return Compaction(at, fields)


def _findings(path: Path, tally: _Tally, absent: int, orphans: int, overdrawn: int) -> list[str]:
    """What a reader of the counts has to know about the store they came from."""
    store = f"the opencode store at {path}"
    said = [
        (
            absent,
            f"[NOTE] {store} lacks {absent} of the {len(KNOWN_MIGRATIONS)} migrations of "
            "opencode 2.2.5; every column this engine reads is there",
        ),
        (
            tally.unknown_shapes,
            f"[WARN] {store} holds {tally.unknown_shapes} value(s) of a shape this engine "
            "does not know; what they stand for may be missing from the counts",
        ),
        (
            orphans,
            f"[WARN] {store} holds {orphans} message row(s) of no session it has; they are not "
            "counted",
        ),
        (
            tally.malformed,
            f"[NOTE] {store} holds {tally.malformed} message row(s) whose data is not a JSON "
            "object; they are not counted",
        ),
        (
            overdrawn,
            f"[NOTE] in {store} the rows of {overdrawn} session(s) hold more tokens than the "
            "session's own total; their unattributed tokens are below zero",
        ),
    ]
    return [text for count, text in said if count]


def _is_int(value: object) -> TypeGuard[int]:
    # bool is an int to Python and never a count or a time.
    return isinstance(value, int) and not isinstance(value, bool)


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _uncountable(rows: _Rows) -> str | None:
    """Rows no count could be right with: a session without a name, a total or a folder, or
    a message without a place. The schema allows none of them, but SQLite would store them.
    """
    sessions = sum(
        not all(isinstance(v, str) for v in (s.id, s.directory, s.version))
        or not isinstance(s.fork_session_id, str | None)
        or not all(_is_int(v) for v in s.totals)
        for s in rows.sessions
    )
    messages = sum(not _is_int(m.seq) for m in rows.messages)
    found = [(sessions, "session_v2"), (messages, "session_message")]
    said = [f"{n} row(s) of {table} with a value of another type" for n, table in found if n]
    return ", ".join(said) or None


def _roots(parents: Mapping[str, object], tally: _Tally) -> dict[str, str]:
    """The root of each session, up its chain of parents. A parent that is not there, a
    cycle and a chain that is too long each stop the walk where it is, and are counted."""
    roots = {}
    for id in parents:
        root, seen = id, {id}
        while (parent := parents[root]) is not None:
            if parent not in parents or parent in seen or len(seen) > _MAX_DEPTH:
                tally.anomalies += 1
                break
            root = str(parent)
            seen.add(root)
        roots[id] = root
    return roots


class _Boundary(NamedTuple):
    """Where in its source a fork was made."""

    type: object
    seq: int


def _boundary(session: _SessionRow, seqs: Mapping[tuple[Any, Any], int]) -> _Boundary | None:
    """None when the row it names is gone from the source, or it names none."""
    said = _json_object(session.fork_boundary) or {}
    message = said.get("messageID")
    if session.fork_session_id is None or not isinstance(message, str):
        return None
    seq = seqs.get((session.fork_session_id, message))
    return None if seq is None else _Boundary(said.get("type"), seq)


def _is_copy(
    session: _SessionRow, message: _MessageRow, boundary: _Boundary | None, tally: _Tally
) -> bool:
    """Whether a fork's row is a copy of its source's.

    A copy keeps its `seq`, and its id ends in `_` and that `seq`. In a fork made `through`
    a message the copies are also the rows up to it, and that decides. In one made `before`
    a message it cannot: the fork's own rows go on from the last copy, and may start below
    the message. There the id decides, and a copy from the message on is a disagreement.
    """
    if session.fork_session_id is None:
        return False
    by_id = isinstance(message.id, str) and message.id.endswith(f"_{message.seq}")
    if boundary is None:
        return by_id
    if boundary.type == "through":
        by_place = message.seq <= boundary.seq
        tally.anomalies += by_place != by_id
        return by_place
    tally.anomalies += boundary.type == "before" and by_id and message.seq >= boundary.seq
    return by_id


# JSON can spell one half of a surrogate pair, as text cut inside an emoji leaves it. No file
# can be written with it, so it is replaced.
_MAYBE_HALF = re.compile(r"\\u[dD][89a-fA-F]")


def _json_object(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
        if _MAYBE_HALF.search(raw):
            whole = json.dumps(value, ensure_ascii=False).encode("utf-8", "replace")
            value = json.loads(whole)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _message(row: _MessageRow, copied: bool, tally: _Tally) -> _Message:
    known = row.type in _MESSAGE_TYPES
    data = _json_object(row.data)
    tally.unknown_shapes += not known
    tally.malformed += data is None
    tally.malformed_assistant += data is None and row.type == "assistant"
    return _Message(
        type=row.type if known else "",
        at=tally.moment(row.time_created),
        data=data,
        copied=copied,
    )


def _session(
    row: _SessionRow, root: str, messages: Sequence[_Message], tally: _Tally
) -> StoreSession | None:
    """The session, or None when nothing in the store says when it was."""
    created, updated = tally.moment(row.time_created), tally.moment(row.time_updated)
    own = [m.at for m in messages if m.at and not m.copied]
    first = created or min(own, default=updated)
    if first is None:
        return None
    return StoreSession(
        id=row.id,
        root=root,
        subagent=row.parent_id is not None,
        fork_source=row.fork_session_id,
        label=slug_form(PurePath(row.directory)),
        first=first,
        last=max(own, default=updated or first),
        in_progress=_in_progress(tally.moment(row.time_idle), messages),
        version=row.version,
    )


def _in_progress(idle: dt.datetime | None, messages: Sequence[_Message]) -> bool:
    """Whether a turn is under way, by `time_idle` and the last step.

    A session is idle from the end of its first turn, and its last step then either
    completed or has the idle row of a turn that ended. A turn that ends because the person
    declined a call leaves neither an idle row nor a new `time_idle`: its step says so.
    """
    idle_row = False
    for m in reversed(messages):
        if m.type == "idle":
            idle_row = True
        elif m.type == "assistant":
            data = _dict(m.data)
            completed = _is_int(_dict(data.get("time")).get("completed"))
            if completed and _error_type(data) == "aborted":
                return False
            return idle is None or not (completed or idle_row)
    return idle is None


def _error_type(data: dict[str, Any]) -> str:
    """The `type` of a step's error; empty when it has none."""
    type = _dict(data.get("error")).get("type")
    return type if isinstance(type, str) else ""


def _calls(data: dict[str, Any], row_at: dt.datetime | None, tally: _Tally) -> list[StoreCall]:
    """The tool calls of one assistant row, in the order of its content, each `execute` call
    before the ones its code made."""
    content = data.get("content")
    if not isinstance(content, list):
        tally.unknown_shapes += 1
        return []
    found = []
    for item in content:
        kind = _dict(item).get("type")
        if kind == "tool" and isinstance(item.get("name"), str):
            call = _call(item, row_at, tally)
            if call.name == _EXECUTE:
                inner, own = _inner_calls(item, call, tally)
                found += [replace(call, own_namespaces=tuple(own)), *inner]
            else:
                found.append(call)
        elif kind not in ("text", "reasoning"):
            tally.unknown_shapes += 1
    return found


def _call(item: dict[str, Any], row_at: dt.datetime | None, tally: _Tally) -> StoreCall:
    state, time = _dict(item.get("state")), _dict(item.get("time"))
    status, input = state.get("status"), state.get("input")
    resolved = status in _ENDED
    if not resolved and status not in _UNDER_WAY:
        tally.unknown_shapes += 1
    elif not isinstance(input, dict) and status != "streaming":  # its input is still coming
        tally.unknown_shapes += 1
    created, completed = tally.moment(time.get("created")), tally.moment(time.get("completed"))
    latency = None
    if created and completed and completed >= created:
        latency = round((completed - created) / dt.timedelta(milliseconds=1), 1)
    # A command that ran and failed is `completed` here, and an error to Claude Code.
    code = _dict(state.get("metadata")).get("exit")
    failed = item["name"] == _SHELL and _is_int(code) and code != 0
    return StoreCall(
        name=item["name"],
        input=_dict(input),
        at=created or row_at,
        resolved=resolved,
        is_error=(status == "error" or failed) if resolved else None,
        latency_ms=latency,
        unlisted=item["name"] == _EXECUTE and _tool_calls(item) is None,
    )


def _tool_calls(item: dict[str, Any]) -> list[Any] | None:
    listed = _dict(_dict(item.get("state")).get("metadata")).get("toolCalls")
    return listed if isinstance(listed, list) else None


def _inner_calls(
    item: dict[str, Any], outer: StoreCall, tally: _Tally
) -> tuple[list[StoreCall], list[str]]:
    """The calls of MCP tools that the code of an `execute` call made, in the order they
    started, each under the name `<server>_<tool>` that a direct call of the tool has; and
    the namespaces of its calls in opencode's own.

    opencode writes the list when the step ends, with a name and a status for each and no
    time. What the code called of opencode's own is no call of a tool that anyone declares.
    """
    found: list[StoreCall] = []
    own: list[str] = []
    for entry in _tool_calls(item) or []:
        name = _dict(entry).get("tool")
        if not isinstance(name, str) or not _INNER_NAME.fullmatch(name):
            tally.unknown_shapes += 1
            continue
        server, *tool = name.split(".")
        if not tool:
            continue
        if server in OWN_NAMESPACES:
            own.append(server)
            continue
        if len(tool) > 1:
            tally.unknown_shapes += 1
            continue
        status = entry.get("status")
        tally.unknown_shapes += status not in _ENDED
        found.append(
            StoreCall(
                name=f"{server}_{tool[0]}",
                input={},
                at=outer.at,
                resolved=True,
                is_error=status == "error",
                latency_ms=None,
            )
        )
    return found, own


def _fields(
    input: int | None,
    output: int | None,
    reasoning: int | None,
    read: int | None,
    write: int | None,
) -> dict[str, int]:
    """opencode's five token counts under the names the reports add up, without those that
    are None. Its output leaves the reasoning out; in the reports thinking is part of it."""
    named = {
        "input_tokens": input,
        "output_tokens": None if output is None else output + (reasoning or 0),
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write,
        "thinking_tokens": reasoning,
    }
    return {name: count for name, count in named.items() if count is not None}


def _no_tokens() -> dict[str, int]:
    return _fields(0, 0, 0, 0, 0)


def _add(sums: dict[str, int], fields: dict[str, int] | None) -> None:
    for name, count in (fields or {}).items():
        sums[name] += count


def _token_fields(data: dict[str, Any], tally: _Tally) -> dict[str, int] | None:
    """The tokens of one row, or None when it has none: a step that did not end, or one the
    provider refused. opencode writes all five counts or none, so a row that lacks one, or
    holds what is no count, is counted as a shape not known."""
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        tally.unknown_shapes += tokens is not None
        return None
    cache = _dict(tokens.get("cache"))
    counts = [
        value if _is_int(value) and value >= 0 else None
        for value in (
            *(tokens.get(name) for name in ("input", "output", "reasoning")),
            *(cache.get(name) for name in ("read", "write")),
        )
    ]
    tally.unknown_shapes += None in counts
    return _fields(*counts)


def _turn(
    data: dict[str, Any],
    at: dt.datetime | None,
    fields: dict[str, int] | None,
    order: int,
    tally: _Tally,
) -> dict[str, Any] | None:
    """One step of the model that used tokens, however it ended: one that the person stopped
    or the provider's filter blocked had used them, and the session's total holds them.

    Tokens of a step that names no model or that has no time belong to no turn, and are
    counted as a shape not known.
    """
    if fields is None:
        return None
    model = _dict(data.get("model"))
    provider, name = model.get("providerID"), model.get("id")
    named = isinstance(provider, str) and isinstance(name, str)
    if not named or at is None:
        tally.unknown_shapes += 1
        return None
    return {"ts": at, "model": f"{provider}/{name}", "order": order, "fields": fields}
