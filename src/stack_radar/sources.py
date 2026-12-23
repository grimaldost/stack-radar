"""Where the transcript verbs read sessions from.

`radar field` and `radar economics` ask three things of a machine's session history: which
sessions a window holds, which tool calls they made, and what their turns cost. A source
answers the three for one harness, and the verbs report on the answers without knowing
where they came from. `ClaudeSource` is the one for Claude Code's transcripts.

THE SEAM IS AT THE VERBS, not at the record. A source fills the same intermediate products
the reports are computed from - a census, a plan's invocations, lists of turns - by
whatever reading suits its store. A common record format under both would put a conversion
into the hot loop of a scan that is fast because it parses almost nothing.

THE READING CODE STAYS WITH ITS VERB. `ClaudeSource` delegates to `field_report` and
`economics`, which import this module for the vocabulary and the types, so it imports them
inside its methods.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Iterator
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

if TYPE_CHECKING:
    from .economics import Counters
    from .field_report import Index, Plan


class Vocabulary(NamedTuple):
    """How one harness spells the two kinds of call whose input says what was used.

    Every other call is identified by its name alone. A key is a path into the call's
    input, so an input that nests the value can be named too.
    """

    shell_tools: tuple[str, ...]  # tools whose input carries a shell command line
    shell_key: tuple[str, ...]  # where in the input the command line is
    skill_tool: str  # the tool that loads a skill
    skill_key: tuple[str, ...]  # where in the input the skill's id is


# Both shell tools exist in transcripts.
CLAUDE = Vocabulary(("Bash", "PowerShell"), ("command",), "Skill", ("skill",))


class Census(Protocol):
    """What a report reads of a window's sessions. `field_report.Index` is the Claude one,
    and says what each count means."""

    @property
    def sessions(self) -> set[str]: ...
    @property
    def transcripts_excluded_by_timestamp(self) -> int: ...
    @property
    def dated_by_mtime(self) -> int: ...
    @property
    def oldest_record_by_head_scan(self) -> dt.date | None: ...
    @property
    def n_scanned(self) -> int: ...


class SourceInfo(NamedTuple):
    """What a report says about where its sessions came from."""

    kind: str
    location: Path
    on_disk: int  # everything the source holds, in the window or not
    extra: dict[str, Any] | None  # what only this kind of source has to say


class TurnGroup(NamedTuple):
    """The turns of one transcript, in time order. Empty when it was read and had none."""

    session_id: str
    agent: str | None  # the subagent's own id; None for a main session
    is_subagent: bool
    turns: list[dict[str, Any]]


class TranscriptSource(Protocol):
    """One harness's sessions, as the two verbs ask for them."""

    @property
    def vocabulary(self) -> Vocabulary: ...

    def info(self) -> SourceInfo: ...

    def census(self, since: dt.date, until: dt.date) -> Census:
        """The sessions of one window. Built anew on each call; the caller asks once per
        window."""
        ...

    def scan(self, plans: list[Plan], census: Census) -> None:
        """Fill each plan with its calls in the window. The plans share one window, and
        `census` is that window's."""
        ...

    def turn_groups(
        self, since: dt.date, until: dt.date, counters: Counters
    ) -> Iterable[TurnGroup]:
        """One group for each transcript read, which may hold turns outside the window.
        What was read and was not a turn is added to `counters` as the groups are taken."""
        ...


class ClaudeSource:
    """The transcripts under a Claude Code home, `<home>/projects/**/*.jsonl`."""

    vocabulary = CLAUDE

    def __init__(self, home: Path) -> None:
        self.home = home

    @cached_property
    def _files(self) -> list[tuple[Path, str, str, bool]]:
        """The transcripts on disk, listed once, so every count in a command is of one
        listing."""
        from .field_report import discover

        return discover(self.home / "projects")

    def info(self) -> SourceInfo:
        return SourceInfo("claude", self.home, len(self._files), None)

    def census(self, since: dt.date, until: dt.date) -> Index:
        from .field_report import Index

        return Index(self._files, since, until)

    def scan(self, plans: list[Plan], census: Census) -> None:
        from .field_report import scan_plan, scan_shared

        built = {p.key: census for p in plans}
        if len(plans) == 1:
            scan_plan(plans[0], self._files, built)
        else:
            scan_shared(plans, self._files, built)

    def turn_groups(
        self, since: dt.date, until: dt.date, counters: Counters
    ) -> Iterator[TurnGroup]:
        from .economics import read_turns

        # A transcript last written before the window opened holds no record inside it.
        floor = dt.datetime.combine(since, dt.time(), tzinfo=dt.UTC).timestamp()
        for path, session_id, _slug, is_subagent in self._files:
            try:
                if path.stat().st_mtime < floor:
                    continue
                turns = read_turns(path, counters)
            except OSError:
                counters.malformed += 1
                continue
            yield TurnGroup(session_id, path.stem if is_subagent else None, is_subagent, turns)
