"""`radar economics --source opencode`: token economics from an opencode session store.

The document is the one `radar economics` prints for Claude Code, with a `source` object.
What is held here is which rows of a store are turns and which tokens belong to none, in
which window each falls, what is said where the store cannot tell, and that nothing printed
names the store, a folder or any text of a session. How a store is read is
tests/test_opencode_store.py's.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from conftest import REPO, Radar
from opencode_fixture import PLANTED, T0, OpencodeStore, tool, usage
from test_economics import assistant

DAY = 86_400_000
MIDNIGHT = T0 + DAY // 2  # T0 is at noon
WINDOW = ("--since", "2026-12-19", "--until", "2026-12-19")
NEXT_DAY = ("--since", "2026-12-20", "--until", "2026-12-20")
CLASSES = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "thinking_tokens",
)


@pytest.fixture
def store(radar: Radar) -> OpencodeStore:
    """The store the profile names."""
    radar.write_environment(with_opencode=True)
    return radar.opencode_store()


def run(radar: Radar, *args: str, window: tuple[str, ...] = WINDOW) -> Any:
    return radar.script("economics", "--source", "opencode", *window, *args)


def economics(radar: Radar, *args: str, window: tuple[str, ...] = WINDOW) -> dict[str, Any]:
    done = run(radar, "--json", *args, window=window)
    assert done.returncode == 0, (done.returncode, done.stdout, done.stderr)
    return json.loads(done.stdout)


def markdown(radar: Radar, *args: str, window: tuple[str, ...] = WINDOW) -> str:
    done = run(radar, *args, window=window)
    assert done.returncode == 0, (done.returncode, done.stdout, done.stderr)
    return done.stdout


def notes(done: Any) -> list[str]:
    """What went to stderr, without the line that names the data root."""
    return [line for line in done.stderr.splitlines() if not line.startswith("[NOTE] data root ")]


FLOOR = "[NOTE] a step cut short"
WHOLE = "[NOTE] of the whole sessions read"
COMPACTED = "[NOTE] of the window"
UNWRITTEN = "[NOTE] no cache write"


def openings(lines: list[str]) -> list[str]:
    """Which of the notes that economics words itself these are, in order."""
    return [o for line in lines for o in (FLOOR, WHOLE, COMPACTED, UNWRITTEN) if line.startswith(o)]


def classes(block: dict[str, Any]) -> tuple[int, ...]:
    """Input, output, cache read, cache creation and thinking."""
    return tuple(block[name] for name in CLASSES)


def totals(*tokens: int) -> dict[str, int]:
    """A session's own totals, in opencode's columns: input, output, reasoning, cache read
    and cache write."""
    names = ("input", "output", "reasoning", "cache_read", "cache_write")
    return {f"tokens_{name}": count for name, count in zip(names, tokens, strict=True)}


# ------------------------------------------------------------------------------- turns


def test_a_turn_is_an_own_assistant_row_with_tokens(radar, store):
    store.session("ses_a")
    store.message("ses_a", "user", 4, {"text": "hello"})
    store.assistant("ses_a", 5, tool("read"), tokens=usage(10, 5, 3, 4, 2))
    store.assistant("ses_a", 6, tokens=usage(100, 50, 30, 40, 20), at=T0 + 1000)
    store.assistant("ses_a", 7)  # the provider refused it, or it is still going
    store.idle("ses_a", 8)
    doc = economics(radar)
    assert doc["transcripts_read"] == doc["totals"]["transcripts"] == 1
    assert doc["totals"]["turns"] == 2
    # opencode's output leaves the reasoning out, and in this report thinking is part of it.
    assert classes(doc["totals"]) == (110, 88, 44, 22, 33)
    assert doc["totals"]["uncached_input_tokens"] == 132
    [row] = doc["per_transcript"]
    assert (row["session_id"], row["agent"], row["T"]) == ("ses_a", None, 2)
    assert (row["C0"], row["Cf"], row["g"]) == (16, 160, 144.0)


def test_a_step_that_was_stopped_is_a_turn_when_it_has_tokens(radar, store):
    store.session("ses_a")
    stopped = {"finish": "error", "error": {"type": "aborted", "message": "Step interrupted"}}
    store.assistant("ses_a", 5, tokens=usage(10, 5), **stopped)
    store.assistant("ses_a", 6, **stopped)  # cut while the provider answered: no tokens
    assert economics(radar)["totals"]["turns"] == 1


@pytest.mark.parametrize(
    ("kind", "own"),
    [("through", (9, 10)), ("before", (7, 8))],
    ids=["the whole session", "from a message on"],
)
def test_what_a_fork_copied_is_counted_once(radar, store, kind, own):
    """Also where the fork's own rows start below the message it was made from."""
    store.session("ses_a")
    for seq in (5, 6):
        store.assistant("ses_a", seq, tokens=usage(10, 1), id=f"msg_{seq}")
    store.idle("ses_a", 8, id="msg_8")
    boundary = json.dumps({"type": kind, "messageID": "msg_8"})
    store.session(
        "ses_f",
        fork_session_id="ses_a",
        fork_boundary=boundary,
        time_created=T0 + 5000,
        **totals(200, 2, 0, 0, 0),
    )
    copied = (5, 6, 8) if kind == "through" else (5, 6)
    for seq in copied:
        if seq == 8:
            store.idle("ses_f", seq, id="msg_x_8")
        else:
            store.assistant("ses_f", seq, tokens=usage(10, 1), id=f"msg_x_{seq}")
    for seq in own:
        store.assistant("ses_f", seq, tokens=usage(100, 1), at=T0 + 6000)
    doc = economics(radar)
    assert (doc["totals"]["turns"], doc["totals"]["input_tokens"]) == (4, 220)
    assert {r["session_id"]: r["T"] for r in doc["per_transcript"]} == {"ses_a": 2, "ses_f": 2}
    assert doc["source"]["fork_copies_skipped"] == len(copied)
    # The fork's own totals leave the copies out too.
    assert doc["source"]["unattributed"]["input_tokens"] == -20  # of ses_a, which states none


def test_a_model_is_named_with_its_provider(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 5))
    other = {"id": "model-a", "providerID": "provider-b"}
    store.assistant("ses_a", 6, tokens=usage(20, 7, 1), model=other, at=T0 + 1000)
    assert economics(radar)["by_model"] == {
        "provider-a/model-a": {
            "turns": 1,
            "output_tokens": 5,
            "uncached_input_tokens": 10,
            "cache_read_input_tokens": 0,
        },
        "provider-b/model-a": {
            "turns": 1,
            "output_tokens": 8,
            "uncached_input_tokens": 20,
            "cache_read_input_tokens": 0,
        },
    }


def test_no_turn_has_a_time_to_live(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 5, write=30))
    store.assistant("ses_a", 6, tokens=usage(10, 5), at=T0 + 1000)
    doc = economics(radar)
    assert doc["missing_fields"] == {
        "input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "ttl_breakdown": 2,
    }
    assert doc["ttl"] == {
        "ephemeral_5m_tokens": 0,
        "ephemeral_1h_tokens": 0,
        "unattributed_tokens": 30,
        "unattributed_turns": 1,
        "turns_with_creation": 1,
    }


def test_a_cache_written_again_is_an_event_by_the_same_rule(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(0, 1, write=1000))
    store.assistant("ses_a", 6, tokens=usage(0, 1, read=400, write=600), at=T0 + 400_000)
    store.assistant("ses_a", 7, tokens=usage(0, 1, read=500, write=500), at=T0 + 430_000)
    found = economics(radar)["recreation"]
    assert (found["events"], found["eligible_turns"], found["tokens"]) == (1, 2, 600)
    assert (found["gap_seconds_median"], found["gap_over_300s"]) == (400, 1)
    assert found["share_of_uncached_input"] == round(600 / 2100, 4)


# ------------------------------------------------------------------- subagents' sessions


def test_a_subagents_session_is_on_the_sidechain_side(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    store.session("ses_child", parent_id="ses_a")
    store.assistant("ses_child", 5, tokens=usage(20, 2))
    store.session("ses_grandchild", parent_id="ses_child")
    store.assistant("ses_grandchild", 5, tokens=usage(40, 4))
    doc = economics(radar)
    sides = {
        side: (b["transcripts"], b["turns"], b["input_tokens"])
        for side, b in doc["by_side"].items()
    }
    assert sides == {"main": (1, 1, 10), "sidechain": (2, 2, 60)}
    assert doc["totals"]["input_tokens"] == 70 and doc["transcripts_read"] == 3
    rows = {(r["session_id"], r["agent"], r["sidechain"]) for r in doc["per_transcript"]}
    assert rows == {
        ("ses_a", None, False),
        ("ses_a", "ses_child", True),
        ("ses_a", "ses_grandchild", True),
    }


def test_a_subagent_whose_parent_is_gone_stays_a_subagent(radar, store):
    store.session("ses_child", parent_id="ses_gone")
    store.assistant("ses_child", 5, tokens=usage(20, 2))
    doc = economics(radar)
    assert doc["by_side"]["sidechain"]["turns"] == 1 and doc["by_side"]["main"]["turns"] == 0
    [row] = doc["per_transcript"]
    assert (row["session_id"], row["agent"]) == ("ses_child", "ses_child")


# ------------------------------------------------------------------------------ window


def test_a_turn_is_in_the_window_of_its_own_day(radar, store):
    """The session starts before midnight and goes on after it, as its subagent does."""
    for id, more in (("ses_a", {}), ("ses_child", {"parent_id": "ses_a"})):
        store.session(id, **more)
        store.assistant(id, 5, tokens=usage(10, 1), at=MIDNIGHT - 1)
        store.assistant(id, 6, tokens=usage(20, 2), at=MIDNIGHT)
    for window, tokens in ((WINDOW, 20), (NEXT_DAY, 40)):
        doc = economics(radar, window=window)
        assert (doc["totals"]["turns"], doc["totals"]["input_tokens"]) == (2, tokens)
        assert doc["transcripts_read"] == 2


def test_a_step_of_a_message_begun_the_day_before_is_read(radar, store):
    """The row's own time is before midnight, and the step's after it."""
    store.session("ses_a")
    data = {"time": {"created": MIDNIGHT + 5}, "tokens": usage(10, 1), "content": []}
    model = {"id": "model-a", "providerID": "provider-a"}
    store.message("ses_a", "assistant", 5, {**data, "model": model}, at=MIDNIGHT - 5)
    assert economics(radar, window=NEXT_DAY)["totals"]["turns"] == 1
    assert run(radar).returncode == 1


def test_a_session_of_another_day_is_not_read(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    later = {"time_created": T0 + DAY, "time_updated": T0 + DAY}
    store.session("ses_b", version="2.2.4", **later, **totals(7, 7, 7, 7, 7))
    store.assistant("ses_b", 5, tokens=usage(20, 1), at=T0 + DAY)
    store.message("ses_b", "compaction", 6, {"tokens": usage(3, 1)}, at=T0 + DAY)
    doc = economics(radar)
    assert (doc["transcripts_read"], doc["totals"]["input_tokens"]) == (1, 10)
    assert doc["source"]["store_versions"] == ["2.2.5"]
    assert doc["source"]["compaction"] == {"rows": 0, **dict.fromkeys(CLASSES, 0)}
    assert classes(doc["source"]["unattributed"]) == (-10, -1, 0, 0, 0)


# ------------------------------------------------------------- tokens that are no turn's


def test_tokens_of_no_row_are_given_to_no_model(radar, store):
    """The call that writes a session's title is in its totals and has no row."""
    store.session("ses_a", **totals(17, 9, 4, 4, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 5, 3, 4, 0))
    store.session("ses_child", parent_id="ses_a", **totals(3, 1, 0, 0, 0))
    store.assistant("ses_child", 5, tokens=usage(1, 1))
    doc = economics(radar)
    # 7 input, 4 output and 1 reasoning of the first, 2 input of the second.
    assert doc["source"]["unattributed"] == dict(zip(CLASSES, (9, 5, 0, 0, 1), strict=True))
    assert classes(doc["totals"]) == (11, 9, 4, 0, 3)
    assert sum(m["output_tokens"] for m in doc["by_model"].values()) == 9


def test_a_compaction_is_reported_and_is_no_turn(radar, store):
    store.session("ses_a", **totals(111, 22, 3, 0, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    for seq, status in ((6, "completed"), (7, "failed")):
        row = {"status": status, "summary": PLANTED, "tokens": usage(50, 10, 1)}
        store.message("ses_a", "compaction", seq, row)
    doc = economics(radar)
    assert doc["source"]["compaction"] == {
        "rows": 2,
        **dict(zip(CLASSES, (100, 22, 0, 0, 2), strict=True)),
    }
    assert (doc["totals"]["turns"], classes(doc["totals"])) == (1, (10, 1, 0, 0, 0))
    assert classes(doc["source"]["unattributed"]) == (1, 2, 0, 0, 1)


def test_a_compaction_is_of_its_own_day_and_tokens_of_no_row_are_not(radar, store):
    """The store dates a compaction and no title."""
    store.session("ses_a", **totals(110, 0, 0, 0, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 0))
    store.message("ses_a", "compaction", 6, {"tokens": usage(30, 0)})
    store.assistant("ses_a", 7, tokens=usage(20, 0), at=T0 + DAY)
    store.message("ses_a", "compaction", 8, {"tokens": usage(40, 0)}, at=T0 + DAY)
    both = ("--since", "2026-12-19", "--until", "2026-12-20")
    for window, rows, tokens in ((WINDOW, 1, 30), (NEXT_DAY, 1, 40), (both, 2, 70)):
        source = economics(radar, window=window)["source"]
        assert (source["compaction"]["rows"], source["compaction"]["input_tokens"]) == (
            rows,
            tokens,
        )
        assert source["unattributed"]["input_tokens"] == 10
    md = markdown(radar)
    assert "Those in compactions are of the window" in md
    assert "Those of no row are of the whole sessions read" in md


@pytest.mark.parametrize(
    ("row", "tokens"),
    [({}, 0), ({"tokens": {"input": 7}}, 7)],
    ids=["no tokens", "part of the counts"],
)
def test_a_compaction_that_lacks_counts_is_still_a_row(radar, store, row, tokens):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    store.message("ses_a", "compaction", 6, row)
    found = economics(radar)["source"]["compaction"]
    assert found == {"rows": 1, **dict.fromkeys(CLASSES, 0), "input_tokens": tokens}


def test_a_compaction_is_dated_by_its_data_before_its_row(radar, store):
    """Also for which sessions are read: nothing else of this one is of the second day."""
    store.session("ses_a", **totals(50, 1, 0, 0, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    row = {"time": {"created": T0 + DAY}, "tokens": usage(40, 0)}
    store.message("ses_a", "compaction", 6, row)
    first = economics(radar)["source"]
    assert first["compaction"]["rows"] == 0
    done = run(radar, "--json", window=NEXT_DAY)
    assert done.returncode == 1 and "read 1 transcript(s)" in done.stdout
    [said] = [line for line in notes(done) if line.startswith(COMPACTED)]
    assert "1 compaction row(s) with 40 tokens" in said


def test_a_compaction_with_tokens_and_no_time_is_in_no_window(radar, store):
    """Two values are not known: the time of the row, and that the compaction has none."""
    store.session("ses_a", **totals(50, 1, 0, 0, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    store.message("ses_a", "compaction", 6, {"tokens": usage(40, 0)}, at="then")
    doc = economics(radar)
    assert doc["source"]["compaction"] == {"rows": 0, **dict.fromkeys(CLASSES, 0)}
    assert classes(doc["source"]["unattributed"]) == (0, 0, 0, 0, 0)
    assert doc["undated_records"] is None
    assert any("2 value(s) of a shape" in line for line in doc["source"]["notes"])


# ------------------------------------------------------------------------- the document


def test_the_document_is_the_claude_one_with_a_source(radar, store):
    usage_block = {"input_tokens": 10, "output_tokens": 5}
    radar.session("s1", [assistant("m1", "2026-12-19T12:00:00Z", **usage_block)])
    store.session("ses_a", **totals(10, 5, 0, 0, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 5))
    ours = economics(radar)
    claude = json.loads(radar.script("economics", *WINDOW, "--json").stdout)
    source = ours.pop("source")
    assert "source" not in claude and ours.keys() == claude.keys()
    assert ours["schema_version"] == 1 and ours["environment"] == "default"
    for key in ("totals", "by_side", "missing_fields", "ttl", "recreation", "distribution"):
        assert ours[key].keys() == claude[key].keys()
    assert ours["per_transcript"][0].keys() == claude["per_transcript"][0].keys()
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", source.pop("read_at"))
    assert source == {
        "kind": "opencode",
        "reader": "opencode-store/1",
        "store_versions": ["2.2.5"],
        "migrations": {"count": 59, "last": "20261030054400_job", "known_absent": 0},
        "fork_copies_skipped": 0,
        "compaction": {"rows": 0, **dict.fromkeys(CLASSES, 0)},
        "unattributed": dict.fromkeys(CLASSES, 0),
        "notes": source["notes"],
    }


def test_the_claude_report_does_not_change_with_the_flag(radar, store):
    radar.session("s1", [assistant("m1", "2026-12-19T12:00:00Z", input_tokens=1, output_tokens=1)])
    for form in ((), ("--json",)):
        plain = radar.script("economics", *WINDOW, *form)
        named = radar.script("economics", "--source", "claude", *WINDOW, *form)
        assert (plain.returncode, plain.stdout) == (named.returncode, named.stdout) and plain.stdout
        assert plain.stderr == named.stderr and "opencode" not in plain.stdout
        assert form or "- events: 0/0 (n/a) of the turns k >= 2" in plain.stdout


def test_the_markdown_says_what_the_store_keeps_of_no_turn(radar, store):
    store.session("ses_a", **totals(1111, 2, 0, 0, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    store.message("ses_a", "compaction", 6, {"tokens": usage(100, 1)})
    md = markdown(radar)
    assert "| input | 100 | 1,001 |" in md
    assert "| output | 1 | 0 |" in md
    assert "Compaction rows: 1." in md
    assert "opencode versions 2.2.5" in md
    for claude in ("message.id", "deduplicated", "malformed lines", "claude"):
        assert claude not in md, claude


def test_the_markdown_says_which_meanings_were_not_measured(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 1, write=5))
    md = markdown(radar)
    assert "measured with one provider" in md
    assert "stores no time to live" in md


def test_every_field_of_source_is_documented(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    text = (REPO / "docs" / "concepts.md").read_text(encoding="utf-8")
    section = text.split("### Token economics of opencode's sessions")[1].split("\n## ")[0]
    for key in (*economics(radar)["source"], "rows", "transcripts_read", "undated_records"):
        assert f"`{key}`" in section or f"`source.{key}`" in section, key


# ------------------------------------------------------- what the store cannot tell


def test_the_notes_are_the_same_in_the_three_places(radar, store):
    store.session("ses_a", time_idle=None, **totals(500, 1, 0, 0, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    store.message("ses_a", "a-new-type", 6, {})
    done, printed = run(radar, "--json"), run(radar)
    said = json.loads(done.stdout)["source"]["notes"]
    assert notes(done) == said and len(said) == 5
    assert [ln[2:] for ln in printed.stdout.splitlines() if ln[2:] in said] == said
    assert notes(printed) == []


def test_the_totals_are_always_called_a_floor(radar, store):
    """The store has no tokens for a step that was cut short, and nothing of how many."""
    assert openings(notes(run(radar))) == [FLOOR]  # no session at all
    store.session("ses_a")
    store.assistant("ses_a", 5, finish="error", error={"type": "aborted"})
    done = run(radar)
    assert (done.returncode, openings(notes(done))) == (1, [FLOOR])
    store.assistant("ses_a", 6, tokens=usage(0, 0, write=5))
    store.db.execute("UPDATE session_v2 SET tokens_cache_write = 5")
    [said] = economics(radar)["source"]["notes"]
    assert said.startswith(FLOOR) and "floor" in said


def test_figures_of_whole_sessions_are_not_for_adding_up(radar, store):
    """One session over three days gives its tokens of no row to the report of each, and its
    one compaction to the report of its day."""
    store.session("ses_a", **totals(5130, 300, 0, 0, 0))
    store.message("ses_a", "compaction", 4, {"tokens": usage(5000, 300)})
    for day in range(3):
        store.assistant("ses_a", 5 + day, tokens=usage(10, 0), at=T0 + day * DAY)
    for day, rows in (("2026-12-19", 1), ("2026-12-20", 0), ("2026-12-21", 0)):
        source = economics(radar, window=("--since", day, "--until", day))["source"]
        assert source["compaction"]["rows"] == rows
        [said] = [line for line in source["notes"] if line.startswith(WHOLE)]
        assert "inside the window or not" in said and "added up over several windows" in said
        assert "100 tokens of no row" in said and "compaction" not in said
        assert [line for line in source["notes"] if line.startswith(COMPACTED)] == [
            "[NOTE] of the window, as the turns are, and in no other figure: 1 compaction "
            "row(s) with 5,300 tokens"
        ] * rows


def test_a_compaction_alone_is_said_to_be_of_the_window(radar, store):
    store.session("ses_a", **totals(50, 0, 0, 0, 5))
    store.assistant("ses_a", 5, tokens=usage(write=5))
    store.message("ses_a", "compaction", 6, {"tokens": usage(50)})
    assert openings(economics(radar)["source"]["notes"]) == [FLOOR, COMPACTED]


def test_rows_a_fork_copied_are_of_whole_sessions_too(radar, store):
    store.session("ses_f", fork_session_id="ses_gone", **totals(0, 0, 0, 0, 5))
    store.assistant("ses_f", 5, tokens=usage(10), id="msg_x_5", at=T0 - DAY)
    store.assistant("ses_f", 6, tokens=usage(write=5))
    doc = economics(radar)
    assert openings(doc["source"]["notes"]) == [FLOOR, WHOLE]
    assert "and 1 row(s) that forks had copied" in doc["source"]["notes"][1]


def test_no_cache_write_is_not_called_a_measurement(radar, store):
    """opencode stores 0 for what a provider does not report."""
    store.session("ses_a", **totals(20, 2, 0, 0, 0))
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    store.assistant("ses_a", 6, tokens=usage(10, 1), at=T0 + 1000)
    [said] = [ln for ln in economics(radar)["source"]["notes"] if ln.startswith(UNWRITTEN)]
    assert "provider-a/model-a" in said and "no measurement" in said
    md = markdown(radar)
    assert "- events: not known" in md and "0/1 (0.0%) of the turns k >= 2" not in md
    assert "no measurement for the turns among them" not in md


def test_a_model_that_reports_writes_does_not_hide_one_that_does_not(radar, store):
    store.session("ses_a", **totals(30, 3, 0, 0, 5))
    silent = {"id": "quiet", "providerID": "provider-b"}
    store.assistant("ses_a", 4, tokens=usage(0, 0, write=7), model=silent, at=T0 - DAY)
    store.assistant("ses_a", 5, tokens=usage(10, 1, write=5))
    store.assistant("ses_a", 6, tokens=usage(10, 1), at=T0 + 1000)  # its model did write
    store.assistant("ses_a", 7, tokens=usage(10, 1), model=silent, at=T0 + 2000)
    [said] = [ln for ln in economics(radar)["source"]["notes"] if ln.startswith(UNWRITTEN)]
    assert "provider-b/quiet" in said and "model-a" not in said
    md = markdown(radar)
    assert "0/2 (0.0%) of the turns k >= 2" in md
    assert "- no measurement for the turns among them of: provider-b/quiet" in md


def test_a_session_in_progress_is_counted(radar, store):
    store.session("ses_a", time_idle=None, **totals(10, 1, 0, 0, 5))
    store.assistant("ses_a", 5, tokens=usage(10, 1, write=5))
    said = economics(radar)["source"]["notes"]
    assert len(said) == 2 and said[1].startswith("[NOTE] 1 of the sessions read was in progress")


def test_what_the_reader_could_not_count_is_said_without_the_place(radar, store):
    store.session("ses_a", parent_id="ses_gone")
    store.assistant("ses_a", 5, tokens=usage(10, 1, write=5))
    store.assistant("ses_a", 6, tokens=usage(500, 1), model=None)
    store.message("ses_a", "assistant", 7, "no object")
    store.idle("ses_a", 8)
    done = run(radar, "--json")
    said = notes(done)
    found = [line for line in said if not openings([line])]
    assert [line[: line.index("; ")] for line in found] == [
        "[WARN] the opencode store holds 1 value(s) of a shape this engine does not know",
        "[NOTE] the opencode store holds 1 message row(s) whose data is not a JSON object",
        "[NOTE] in the opencode store the rows of 1 session(s) hold more tokens than the "
        "session's own total",
        "[NOTE] the opencode store holds 1 anomaly: a subagent's session whose chain of parents "
        "breaks, or a row of a fork that may or may not be a copy",
    ]
    doc = json.loads(done.stdout)
    assert doc["malformed_lines"] == 1 and doc["totals"]["input_tokens"] == 10


@pytest.mark.parametrize(("time", "skipped"), [(T0, 0), (None, None)])
def test_a_step_without_a_time_cannot_be_counted_apart(radar, store, time, skipped):
    """It is one of the values of a shape not known, so their number is no count of these."""
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    odd = {"tokens": usage(500, 1), "time": {"created": time}, "content": []}
    model = {"id": "model-a", "providerID": "provider-a"}
    at = "noon" if time is None else time
    store.message("ses_a", "assistant", 6, {**odd, "model": model}, at=at)
    doc = economics(radar)
    assert doc["undated_records"] == skipped
    assert doc["totals"]["turns"] == (1 if time is None else 2)


def test_a_window_without_a_turn_is_said_and_is_no_report(radar, store):
    store.session("ses_a", **totals(60, 0, 0, 0, 0))
    store.message("ses_a", "compaction", 5, {"tokens": usage(40, 2, 1)})
    for form in ((), ("--json",)):
        done = run(radar, *form)
        assert (done.returncode, done.stdout.splitlines()) == (
            1,
            [
                "[WARN] read 1 transcript(s), found 0 assistant messages with usage between "
                "2026-12-19 and 2026-12-19"
            ],
        )
        assert openings(notes(done)) == [FLOOR, WHOLE, COMPACTED]
        assert "17 tokens of no row" in notes(done)[-2]
        assert "1 compaction row(s) with 43 tokens" in notes(done)[-1]


def test_an_empty_store_is_no_report(radar, store):
    done = run(radar)
    assert done.returncode == 1 and done.stdout.startswith("[WARN] read 0 transcript(s), ")
    assert openings(notes(done)) == [FLOOR]


# ---------------------------------------------------------------------- what gets out


def test_no_place_and_no_text_of_a_session_gets_out(radar, store):
    store.plant_credentials()
    folder = radar.root / "secret-folder"
    store.session("ses_a", title=PLANTED, directory=str(folder), slug=PLANTED, path=PLANTED)
    store.message("ses_a", "user", 4, {"text": PLANTED})
    said = {"type": "text", "text": PLANTED}
    store.assistant("ses_a", 5, said, tool("shell", input={"command": PLANTED}), tokens=usage(1, 1))
    store.message("ses_a", "compaction", 6, {"summary": PLANTED, "tokens": usage(1, 1)})
    store.message("ses_a", PLANTED, 7, f"{PLANTED} is no object")
    for id in ("ses_quiet", "ses_child"):
        store.session(id, parent_id=PLANTED, directory=str(folder), time_created=T0 - DAY)
    for form in ((), ("--json",)):
        done = run(radar, *form)
        assert done.returncode == 0 and notes(run(radar, "--json"))
        for text in (done.stdout, "\n".join(notes(done))):
            assert PLANTED not in text and "secret-folder" not in text
            for path in (radar.opencode_db, radar.opencode_db.parent, radar.root):
                for spelling in (str(path), path.as_posix(), json.dumps(str(path))[1:-1]):
                    assert spelling.lower() not in text.lower()
            assert "opencode.db" not in text


@pytest.mark.parametrize("odd", ["2.2.5-dev", "2.2.5\n", "planted | text", "", "2..5", "\u0662.2"])
def test_a_version_is_shown_only_in_its_own_form(radar, store, odd):
    for id, version in (("ses_a", "2.2.5"), ("ses_b", odd), ("ses_c", "2.10")):
        store.session(id, version=version)
        store.assistant(id, 5, tokens=usage(10, 1))
    assert economics(radar)["source"]["store_versions"] == ["(not shown)", "2.10", "2.2.5"]
    assert "opencode versions (not shown), 2.10, 2.2.5\n" in markdown(radar)


def test_a_models_name_is_shown_without_control_characters(radar, store):
    store.session("ses_a", **totals(60, 0, 0, 0, 0))
    names = [
        ("p", "a\nb"),
        ("p", "c\x1b[31m"),
        ("p\u2028q", "d"),
        ("p", "e\u202ef"),
        ("p", "a|b_\u00e9"),
    ]
    for seq, (provider, id) in enumerate(names, 5):
        model = {"providerID": provider, "id": id}
        store.assistant("ses_a", seq, tokens=usage(10), model=model, at=T0 + seq)
    doc = economics(radar)
    turns = {name: m["turns"] for name, m in doc["by_model"].items()}
    assert turns == {"p/(not shown)": 3, "(not shown)/d": 1, "p/a|b_\u00e9": 1}
    md = markdown(radar)
    assert "| p/a\\|b_\u00e9 | 1/5 (20.0%) |" in md and "a|b" not in md
    assert "p/a|b_\u00e9" in "".join(doc["source"]["notes"])
    assert all(line.isprintable() for line in doc["source"]["notes"])


def test_a_models_id_that_is_a_path_is_printed_as_it_is(radar, store):
    store.session("ses_a")
    model = {"providerID": "local", "id": "/models/small.gguf"}
    store.assistant("ses_a", 5, tokens=usage(10, 1), model=model)
    assert list(economics(radar)["by_model"]) == ["local//models/small.gguf"]


def test_the_store_is_only_read_and_nothing_is_written(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 1))

    def files() -> dict[str, bytes]:
        found = {p.as_posix(): p for p in radar.root.rglob("*") if p.is_file()}
        # SQLite's index of the log
        return {name: p.read_bytes() for name, p in found.items() if not name.endswith("-shm")}

    before = files()
    economics(radar)
    markdown(radar)
    assert files() == before


# ---------------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("args", "code", "line"),
    [
        (
            ("--source", "opencode"),
            1,
            "[FAIL] no opencode store: the default profile declares no [paths].opencode_db and no "
            "--opencode-db was given",
        ),
        (
            ("--source", "opencode", "--opencode-db", "nowhere.db"),
            1,
            "[FAIL] no opencode store at nowhere.db",
        ),
        (
            ("--source", "opencode", "--opencode-db", "tools"),
            1,
            "[FAIL] no opencode store at tools",
        ),
        (
            ("--source", "opencode", "--env", "absent"),
            1,
            "[FAIL] no environment named 'absent' and no --opencode-db",
        ),
        (
            ("--source", "opencode", "--claude-home", "home"),
            2,
            "[FAIL] --claude-home names a Claude Code home, which --source opencode does not read",
        ),
        (
            ("--source", "claude", "--opencode-db", "x.db"),
            2,
            "[FAIL] --opencode-db names an opencode store, which --source claude does not read",
        ),
        (
            ("--opencode-db", "x.db"),
            2,
            "[FAIL] --opencode-db names an opencode store, which --source claude does not read",
        ),
    ],
)
def test_what_is_refused(radar, args, code, line):
    for form in ((), ("--json",)):
        done = radar.script("economics", *WINDOW, *args, *form)
        assert (done.returncode, done.stdout.splitlines()) == (code, [line])
        assert notes(done) == []


def test_a_store_the_reader_refuses_ends_the_command_with_its_line(radar, store):
    store.insert("migration", id="20270101000000_a_new_one", time_completed=T0)
    done = run(radar)
    assert (done.returncode, done.stdout.splitlines()) == (
        1,
        [
            f"[FAIL] the opencode store at {radar.opencode_db} has unknown store migrations: "
            "20270101000000_a_new_one; this engine reads opencode 2.2.5's store"
        ],
    )


def test_there_is_no_invocation_table_to_check_against(radar, store):
    done = run(radar, "--reconcile")
    assert done.returncode == 2 and "unrecognized arguments: --reconcile" in done.stderr


def test_the_flag_goes_before_the_profile_and_needs_no_profile(radar, store):
    store.session("ses_a")
    store.assistant("ses_a", 5, tokens=usage(10, 1))
    other = radar.opencode_store(radar.root / "other" / "opencode-dev.db")
    other.session("ses_b")
    other.assistant("ses_b", 5, tokens=usage(77, 1))
    flag = ("--opencode-db", str(other.path))
    assert economics(radar, *flag)["totals"]["input_tokens"] == 77
    doc = economics(radar, *flag, "--env", "absent")
    assert (doc["totals"]["input_tokens"], doc["environment"]) == (77, None)
    assert "- environment: (none, --opencode-db given)" in markdown(radar, *flag, "--env", "absent")


def test_the_help_names_the_source(radar):
    done = radar.script("economics", "--help")
    assert "--source {claude,opencode}" in done.stdout and "[paths].opencode_db" in done.stdout
