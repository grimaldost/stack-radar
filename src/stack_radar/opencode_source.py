"""opencode's sessions, as `radar field` and `radar economics` ask for them.

`OpencodeSource` answers from one reading of the session store (`opencode_store`), made
when it is built: every window and every entry of a command is counted at one instant, and
what a report says of the store holds for all of it.

The store differs from a folder of transcripts in three ways that matter to a report. A
subagent is a session of its own with a parent, so it is read when its own interval meets
the window, and its calls are credited to the main session its parents lead to. A fork is
a session that says what it copied, so a copied call is known as one without comparing
ids. And no file has a time of its own, so the counts about file times are always zero.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .opencode_store import Compaction, StoreCall, StoreSession, open_store
from .sources import Census, SourceInfo, TurnGroup, Vocabulary

if TYPE_CHECKING:
    from .economics import Counters
    from .field_report import Plan

READER = "opencode-store/1"
# The classes a turn's `fields` has. Its output has the thinking in it.
TOKEN_CLASSES = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "thinking_tokens",
)
_VERSION = re.compile(r"[0-9]+(\.[0-9]+)*")
NOT_SHOWN = "(not shown)"  # stands for text of the store that has not the form of what it names
OPENCODE = Vocabulary(("shell",), ("command",), "skill", ("id",))
# The tools opencode 2.2.5 has of its own. An MCP tool is `<server>_<tool>` beside them.
TOOLS = (
    "edit",
    "execute",
    "glob",
    "grep",
    "opencode_worktree_remove",
    "patch",
    "question",
    "read",
    "shell",
    "skill",
    "subagent",
    "todowrite",
    "webfetch",
    "websearch",
    "write",
)


@dataclass(frozen=True)
class OpencodeCensus:
    """The sessions of one window, and what a report says of them."""

    sessions: set[str]  # the main sessions whose own interval meets the window
    scanned: list[StoreSession]  # those, and the subagents' sessions that do
    oldest_record_by_head_scan: dt.date | None  # of the whole store, and exact
    store_versions: list[str]
    sessions_in_progress: int
    fork_copies_skipped: int  # rows
    compactions: list[Compaction]  # of those sessions, the ones dated in the window
    unlisted_calls: int  # `execute` calls in the window without the list of what they called
    own_namespace_calls: Mapping[str, int]  # what the others called there, by namespace
    held_names: frozenset[str]  # of the calls of the whole store that succeeded, copies too
    findings: list[str]  # about the whole store
    transcripts_excluded_by_timestamp: int = 0
    dated_by_mtime: int = 0

    @property
    def n_scanned(self) -> int:
        return len(self.scanned)


class OpencodeSource:
    """The sessions in one opencode database. Raises StoreRefused when it is not read."""

    vocabulary = OPENCODE

    def __init__(self, db: Path) -> None:
        self.db = db
        self._store = open_store(db)
        self._labels = {s.id: s.label for s in self._store.sessions}
        self._ends = {s.id: self._end(s) for s in self._store.sessions}
        # A call is stored under the name the model typed, before opencode refuses one whose tool
        # does not exist. So a call that failed, or has no result, shows no tool of that name.
        self._held_names = frozenset(
            call.name
            for held in (self._store.calls, self._store.replayed)
            for calls in held.values()
            for call in calls
            if call.is_error is False
        )

    def info(self) -> SourceInfo:
        """`extra` is what holds whatever the window; the rest of a report's `source` is
        the census's."""
        store = self._store
        return SourceInfo(
            "opencode",
            self.db,
            len(store.sessions),
            {
                "reader": READER,
                "read_at": store.read_at.isoformat(timespec="seconds"),
                "migrations": store.migrations._asdict(),
                "unknown_shapes": store.unknown_shapes,
                "anomalies": store.anomalies,
            },
        )

    def _end(self, s: StoreSession) -> dt.datetime:
        """The last thing a session is known to have done. A call, a turn or a compaction can
        be dated later than its message's row. What a fork copied is not the fork's doing."""
        calls = [call.at for call in self._store.calls[s.id] if call.at]
        turns = [turn["ts"] for turn in self._store.turns[s.id]]
        compacted = [c.at for c in self._store.compaction[s.id] if c.at]
        return max([s.last, *calls, *turns, *compacted])

    def overlapping(self, since: dt.date, until: dt.date) -> list[StoreSession]:
        """The sessions, main and subagents', whose own interval meets the window, by start.
        Every report on a window reads these and no others."""
        return [
            s
            for s in self._store.sessions
            if s.first.date() <= until and self._ends[s.id].date() >= since
        ]

    def census(self, since: dt.date, until: dt.date) -> OpencodeCensus:
        store = self._store
        scanned = self.overlapping(since, until)
        in_window = [
            call
            for s in scanned
            for call in store.calls[s.id]
            if call.at is not None and since <= call.at.date() <= until
        ]
        return OpencodeCensus(
            sessions={s.id for s in scanned if not s.subagent},
            scanned=scanned,
            oldest_record_by_head_scan=min(
                (s.first.date() for s in store.sessions if not s.subagent), default=None
            ),
            store_versions=sorted({s.version for s in scanned}),
            sessions_in_progress=sum(s.in_progress for s in scanned),
            fork_copies_skipped=sum(store.fork_copies[s.id] for s in scanned),
            compactions=[
                c
                for s in scanned
                for c in store.compaction[s.id]
                if c.at is not None and since <= c.at.date() <= until
            ],
            unlisted_calls=sum(call.unlisted for call in in_window),
            own_namespace_calls=Counter(name for call in in_window for name in call.own_namespaces),
            held_names=self._held_names,
            findings=self._findings(),
        )

    def _findings(self) -> list[str]:
        store = self._store
        if not store.anomalies:
            return store.findings
        what = "anomaly" if store.anomalies == 1 else "anomalies"
        return [
            *store.findings,
            f"[NOTE] the opencode store at {self.db} holds {store.anomalies} {what}: a "
            "subagent's session whose chain of parents breaks, or a row of a fork that may or "
            "may not be a copy; its calls may be counted on the wrong side",
        ]

    def scan(self, plans: list[Plan], census: Census) -> None:
        if not isinstance(census, OpencodeCensus):
            raise TypeError("an opencode store is scanned with a census of its own")
        for s in census.scanned:
            for call in self._store.calls[s.id]:
                self._offer(call, s, plans, copied=False)
            for call in self._store.replayed[s.id]:
                self._offer(call, s, plans, copied=True)
        for p in plans:
            p.census(census)  # which counts every session as past the prescan there is not
            p.n_parsed = census.n_scanned
            p.malformed = self._store.malformed_assistant

    def turn_groups(
        self, since: dt.date, until: dt.date, counters: Counters
    ) -> Iterator[TurnGroup]:
        """One group for each session `census` reads. A malformed row has no session's window
        to be in, so the count of them is of the whole store, as `scan` gives it."""
        counters.malformed += self._store.malformed_assistant
        for s in self.overlapping(since, until):
            turns = [{**t, "model": _model(t["model"])} for t in self._store.turns[s.id]]
            yield TurnGroup(s.root, s.id if s.subagent else None, s.subagent, turns)

    def models_without_cache_write(self, since: dt.date, until: dt.date) -> list[str]:
        """The models none of whose turns in the window wrote to the cache, as far as the
        store shows: it has the same 0 for a provider that does not report it."""
        written: Counter[str] = Counter()
        for s in self.overlapping(since, until):
            for turn in self._store.turns[s.id]:
                if since <= turn["ts"].date() <= until:
                    written[_model(turn["model"])] += turn["fields"].get(
                        "cache_creation_input_tokens", 0
                    )
        return sorted(model for model, tokens in written.items() if not tokens)

    def economics_block(self, census: OpencodeCensus) -> dict[str, Any]:
        """What a report on turns says of the store, which it does not name.

        The compactions are those of the window. The tokens that a session's own total holds
        beyond its rows are of whole sessions: the store does not say when they were used.
        """
        store, extra = self._store, self.info().extra or {}
        versions = {v if _VERSION.fullmatch(v) else NOT_SHOWN for v in census.store_versions}
        return {
            "kind": "opencode",
            "reader": READER,
            "read_at": extra["read_at"],
            "store_versions": sorted(versions),
            "migrations": extra["migrations"],
            "fork_copies_skipped": census.fork_copies_skipped,
            "compaction": {
                "rows": len(census.compactions),
                **_sums(c.fields for c in census.compactions),
            },
            "unattributed": _sums(store.unattributed[s.id] for s in census.scanned),
        }

    @property
    def knows_every_shape(self) -> bool:
        """Whether the reader met no value of a shape it does not know."""
        return not self._store.unknown_shapes

    def findings_without_place(self, census: OpencodeCensus) -> list[str]:
        """The findings of a census, for a report that names no path."""
        placed = f"the opencode store at {self.db}"
        return [f.replace(placed, "the opencode store") for f in census.findings]

    def _offer(self, call: StoreCall, s: StoreSession, plans: list[Plan], *, copied: bool) -> None:
        """Give each plan the call if one of its matchers takes it, as a use and as an
        opportunity. A copy is no use and no opportunity: its source's session has both."""
        from .field_report import matched_name

        block = {"input": call.input}
        found: dict[str, Any] = {
            "at": call.at.isoformat() if call.at else None,
            "_ts": call.at,
            "session": s.root,
            "slug": self._labels[s.root],
            "subagent": s.subagent,
        }
        result = {
            "latency_ms": call.latency_ms,
            "is_error": call.is_error,
            "resolved": call.resolved,
        }
        for p in plans:
            used = matched_name(block, call.name, p.use, OPENCODE)
            if used is not None:
                (p.replayed if copied else p.invocations).append({"tool": used, **found, **result})
            chance = matched_name(block, call.name, p.opportunity, OPENCODE)
            if chance is not None and not copied:
                p.chances.append({"tool": chance, **found})


def _model(name: str) -> str:
    """A turn's model, without a provider or an id that has a control character in it."""
    provider, slash, id = name.partition("/")
    return slash.join(NOT_SHOWN if _has_control(part) else part for part in (provider, id))


def _has_control(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in text)


def _sums(blocks: Iterable[dict[str, int]]) -> dict[str, int]:
    """Tokens by class, over blocks that each have every class."""
    sums = dict.fromkeys(TOKEN_CLASSES, 0)
    for block in blocks:
        for name in sums:
            sums[name] += block[name]
    return sums


def source_block(
    info: SourceInfo, census: OpencodeCensus, claude_only_matchers: list[str]
) -> dict[str, Any]:
    """What a report says of the store it was made from."""
    extra = info.extra or {}
    return {
        "kind": info.kind,
        "reader": extra["reader"],
        "store": info.location.as_posix(),
        "read_at": extra["read_at"],
        "store_versions": census.store_versions,
        "migrations": extra["migrations"],
        "sessions_in_progress": census.sessions_in_progress,
        "fork_copies_skipped": census.fork_copies_skipped,
        "unknown_shapes": extra["unknown_shapes"],
        "anomalies": extra["anomalies"],
        "claude_only_matchers": claude_only_matchers,
    }


def exposed_name(name: str, declared: set[str]) -> str:
    """The declared tool that a reported name is, or the name itself.

    opencode names an MCP tool `<server>_<tool>`, and nothing in the name says where the
    server's part ends. So the name is held against the declared tools, and is the longest
    one it ends in.
    """
    if name.startswith(("cmd:", "skill:")):
        return name
    ends = [d for d in declared if d and (name == d or name.endswith(f"_{d}"))]
    return max(ends, key=len, default=name)
