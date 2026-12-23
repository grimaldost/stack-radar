"""The seam between the two transcript verbs and what they read, and the Claude source
behind it.

What the reports say through the seam is held by tests/test_source_parity.py. These tests
hold the parts: a source gives the census, the calls and the turns the verbs read before
there was one, and the vocabulary alone decides which call names and input keys count.
"""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import pytest
from conftest import bash, note, tool_result, tool_use

from stack_radar import economics, field_report
from stack_radar.field_report import Index, Matchers, Transcript, discover, matched_name
from stack_radar.sources import CLAUDE, ClaudeSource, SourceInfo, Vocabulary

SINCE, UNTIL = dt.date(2026, 8, 1), dt.date(2026, 8, 31)


def epoch(day: str) -> float:
    """Midday UTC on `day`, as an mtime."""
    d = dt.date.fromisoformat(day)
    return dt.datetime(d.year, d.month, d.day, 12, tzinfo=dt.UTC).timestamp()


def assistant(msg_id: str, ts: str, **usage: int) -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {"id": msg_id, "model": "model-a", "content": [], "usage": usage},
    }


@pytest.fixture
def home(radar) -> Path:
    """One transcript for each way the census and the turn reading treat a file."""
    radar.session(
        "a-in-window",
        [
            note("2026-08-05T09:00:00.000Z"),
            bash("t1", "2026-08-05T10:00:00.000Z", "ruff check ."),
            tool_result("t1", "2026-08-05T10:00:01.000Z"),
            assistant("m1", "2026-08-05T10:00:02.000Z", input_tokens=5, output_tokens=7),
            assistant("m1", "2026-08-05T10:00:03.000Z", input_tokens=5, output_tokens=9),
        ],
        mtime=epoch("2026-08-05"),
    )
    radar.session(
        "a-in-window",
        [assistant("m2", "2026-08-05T10:01:00.000Z", input_tokens=1, output_tokens=2)],
        sub="subagents/agent-a.jsonl",
        mtime=epoch("2026-08-05"),
    )
    radar.session(
        "b-undated",
        [{"type": "user", "message": {"role": "user", "content": []}}],
        mtime=epoch("2026-08-06"),
    )
    radar.session("c-touched", [note("2026-06-01T09:00:00.000Z")], mtime=epoch("2026-08-07"))
    radar.session(
        "d-before",
        [assistant("m3", "2026-07-01T09:00:00.000Z", input_tokens=1, output_tokens=1)],
        mtime=epoch("2026-07-01"),
    )
    # A directory with a transcript's name: it is listed, and opening it raises OSError.
    unreadable = radar.home / "projects" / "C--Users-x-Documents-p" / "e-unreadable.jsonl"
    unreadable.mkdir()
    os.utime(unreadable, (epoch("2026-08-08"), epoch("2026-08-08")))
    return radar.home


def test_the_info_names_the_home_and_counts_the_transcripts_on_disk(home) -> None:
    assert ClaudeSource(home).info() == SourceInfo("claude", home, 6, None)


def test_the_census_is_the_index_field_by_field(home) -> None:
    def fields(index: Index) -> dict:
        read = {k: v for k, v in vars(index).items() if k != "transcripts"}
        read["transcripts"] = [
            tuple(getattr(t, slot) for slot in Transcript.__slots__) for t in index.transcripts
        ]
        return read

    want = Index(discover(home / "projects"), SINCE, UNTIL)
    got = ClaudeSource(home).census(SINCE, UNTIL)
    assert fields(got) == fields(want)
    assert got.sessions == {"a-in-window", "b-undated", "e-unreadable"}
    assert (got.transcripts_excluded_by_timestamp, got.dated_by_mtime) == (1, 2)
    assert got.n_scanned == len(want.transcripts) == 4


def test_the_turn_groups_are_the_turns_of_each_file_past_the_window_start(home) -> None:
    counters = economics.Counters()
    groups = list(ClaudeSource(home).turn_groups(SINCE, UNTIL, counters))
    projects = home / "projects" / "C--Users-x-Documents-p"

    def turns(name: str) -> list[dict]:
        return economics.read_turns(projects / name, economics.Counters())

    assert sorted(groups, key=lambda g: (g.session_id, g.agent or "")) == [
        ("a-in-window", None, False, turns("a-in-window.jsonl")),
        ("a-in-window", "agent-a", True, turns("a-in-window/subagents/agent-a.jsonl")),
        ("b-undated", None, False, []),
        ("c-touched", None, False, []),
    ]
    assert [len(g.turns) for g in groups if g.session_id == "a-in-window"] == [1, 1]
    # The unreadable file is counted and gives no group.
    assert counters.malformed == 1


def test_analyse_reads_the_groups_and_what_the_source_counted(home) -> None:
    counters = economics.Counters()
    groups = ClaudeSource(home).turn_groups(SINCE, UNTIL, counters)
    body = economics.analyse(groups, SINCE, UNTIL, counters)
    assert (body["transcripts_read"], body["malformed_lines"]) == (4, 1)
    assert body["totals"]["turns"] == 2
    assert [(r["session_id"], r["agent"], r["sidechain"]) for r in body["per_transcript"]] == [
        ("a-in-window", None, False),
        ("a-in-window", "agent-a", True),
    ]


# ------------------------------------------------------------------ the vocabulary

ALL_KINDS = Matchers(["mcp__ctx__*", "Skill", "Bash"], ["widget:*"], ["ruff", "tool.py"])
AT = "2026-08-05T10:00:00.000Z"


def block(record: dict) -> dict:
    [only] = record["message"]["content"]
    return only


@pytest.mark.parametrize(
    "record, matchers, want",
    [
        (bash("t", AT, "uv run ruff check ."), ALL_KINDS, "cmd:ruff"),
        (bash("t", AT, "uv run python tool.py run"), ALL_KINDS, "cmd:tool.py"),
        (tool_use("t", "PowerShell", AT, command="ruff check ."), ALL_KINDS, "cmd:ruff"),
        # A shell call no command glob matches is not then tried under its own name.
        (bash("t", AT, "git commit -m 'ruff'"), ALL_KINDS, None),
        (tool_use("t", "Bash", AT, command=7), ALL_KINDS, None),
        (tool_use("t", "Bash", AT), ALL_KINDS, None),
        (bash("t", AT, "ruff check ."), Matchers(["Bash"], [], []), "Bash"),
        (tool_use("t", "Skill", AT, skill="widget:setup"), ALL_KINDS, "skill:widget:setup"),
        (tool_use("t", "Skill", AT, skill="other:anchor"), ALL_KINDS, None),
        (tool_use("t", "Skill", AT, skill=None), ALL_KINDS, None),
        (tool_use("t", "Skill", AT, skill="x"), Matchers(["Skill"], [], []), "Skill"),
        (tool_use("t", "mcp__ctx__search", AT, q="x"), ALL_KINDS, "mcp__ctx__search"),
        (tool_use("t", "WebFetch", AT, url="https://example.invalid"), ALL_KINDS, None),
        (bash("t", AT, "ruff check ."), field_report.EMPTY, None),
        # Another harness's names mean nothing to this vocabulary.
        (tool_use("t", "run", AT, command="ruff check ."), ALL_KINDS, None),
        (tool_use("t", "load", AT, skill="widget:setup"), ALL_KINDS, None),
    ],
)
def test_the_claude_vocabulary_reports_a_call_as_before(record, matchers, want) -> None:
    b = block(record)
    assert matched_name(b, b["name"], matchers, CLAUDE) == want
    assert matched_name(b, b["name"], matchers) == want


@pytest.mark.parametrize(
    "name, given, want",
    [
        ("run", {"spec": {"line": "ruff check ."}}, "cmd:ruff"),
        ("run", {"line": "ruff check ."}, None),
        ("run", {}, None),
        ("load", {"id": "widget:setup"}, "skill:widget:setup"),
        ("load", {"skill": "widget:setup"}, None),
        ("Bash", {"command": "ruff check ."}, "Bash"),
    ],
)
def test_another_vocabulary_reads_its_own_names_and_keys(name, given, want) -> None:
    other = Vocabulary(("run",), ("spec", "line"), "load", ("id",))
    assert matched_name({"input": given}, name, ALL_KINDS, other) == want


# --------------------------------------------------------------------- the scan's clock


def test_each_window_has_one_census_and_its_time_is_in_the_wall_clock(monkeypatch) -> None:
    """The figure a report gives for the scan has always included the census, which is a
    source's to build; so the time is taken around both, whatever the source is."""
    now = [100.0]
    monkeypatch.setattr(field_report.time, "monotonic", lambda: now[0])
    asked: list[object] = []

    class Slow:
        def census(self, since, until):
            asked.append(("census", since))
            now[0] += 5.0
            return since

        def scan(self, plans, census):
            asked.append(("scan", census, [p.name for p in plans]))
            now[0] += 2.0

    def plan(name: str, since: dt.date) -> field_report.Plan:
        nothing = field_report.EMPTY
        return field_report.Plan(
            {}, name, name, None, [], nothing, nothing, [], since, UNTIL, [], []
        )

    late = dt.date(2026, 8, 15)
    plans = [plan("a", SINCE), plan("b", late), plan("c", SINCE)]
    field_report.scan_windows(Slow(), plans)
    assert asked == [
        ("census", SINCE),
        ("scan", SINCE, ["a", "c"]),
        ("census", late),
        ("scan", late, ["b"]),
    ]
    assert [p.scan_seconds for p in plans] == [7.0, 7.0, 7.0]
