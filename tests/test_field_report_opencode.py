"""`radar field --source opencode`: the field report made from an opencode session store.

The report is the document `radar field` writes for Claude Code, with the differences
docs/concepts.md lists. What is held here is which sessions and calls it counts, what it
says about the store, that it is written apart from the Claude report, and that no text of
a session gets into it. How a store is read is tests/test_opencode_store.py's.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import pytest
from conftest import REPO, Radar, bash, note, tool_result
from opencode_fixture import PLANTED, T0, OpencodeStore, execute, inner, tool, usage

from stack_radar.field_report import Matchers, could_meet, unseen_matchers

DAY = 86_400_000
SINCE, UNTIL = "2026-12-10", "2026-12-31"
WINDOW = ("--since", SINCE, "--until", UNTIL)
OPENCODE = ("--source", "opencode", *WINDOW)
STEM = f"{SINCE}_{UNTIL}"


def entry(telemetry: str = 'match = ["*"]', *, name: str = "widget", extra: str = "") -> str:
    return (
        f'name = "{name}"\nring = "adopt"\nartifact = "cli"\n\n'
        f'[telemetry]\nsince = "{SINCE}"\n{telemetry}\n{extra}'
    )


@pytest.fixture
def store(radar: Radar) -> OpencodeStore:
    """The store the profile names, with one entry that matches every tool name."""
    radar.write_environment(with_opencode=True)
    radar.tool("widget", entry())
    return radar.opencode_store()


def session(store: OpencodeStore, id: str, *calls: Any, at: int = T0, **values: Any) -> str:
    """A session that starts at `at`, with one step that makes `calls` a second later. Their
    times, which `tool` counts from T0, are moved with it."""
    for call in calls:
        call["time"] = {k: ms + at - T0 for k, ms in call.get("time", {}).items()}
    store.session(id, **{"time_created": at, "time_updated": at, "time_idle": at + 1, **values})
    store.assistant(id, 5, *calls, at=at + 1000)
    return id


def report(radar: Radar, *args: str, tool: str = "widget") -> dict[str, Any]:
    return radar.report(tool, *OPENCODE, *args)


def written(radar: Radar, stem: str = STEM, tool: str = "widget") -> dict[str, str]:
    folder = radar.root / "field" / tool / "opencode"
    return {s: (folder / f"{stem}.{s}").read_text(encoding="utf-8") for s in ("json", "md")}


def said(doc: dict[str, Any], words: str) -> list[str]:
    return [f for f in doc["findings"] if words in f]


# ------------------------------------------------------------------------------ census


def test_a_main_session_is_in_the_window_when_its_own_interval_overlaps_it(radar, store):
    session(store, "ses_before", tool("read"), at=T0 - 20 * DAY)
    session(store, "ses_across", tool("read"), at=T0 - 20 * DAY)
    store.idle("ses_across", 6, at=T0 - 9 * DAY)  # 2026-12-10
    session(store, "ses_inside", tool("read"))
    session(store, "ses_after", tool("read"), at=T0 + 20 * DAY)
    doc = report(radar)
    assert doc["metrics"]["sessions_in_window"] == 2
    assert doc["metrics"]["transcripts_excluded_by_timestamp"] == 0
    assert doc["metrics"]["sessions_dated_by_mtime"] == 0
    scan = doc["scan"]
    assert scan["transcripts_on_disk"] == 4
    assert (scan["in_time_window"], scan["prescan_hits"], scan["parsed"]) == (2, 2, 2)
    assert scan["oldest_record_by_head_scan"] == "2026-11-29"


def test_a_call_outside_the_window_is_not_counted_though_its_session_is(radar, store):
    session(store, "ses_a", tool("read"), at=T0 - 20 * DAY)
    store.assistant("ses_a", 6, tool("write"), at=T0)
    assert [i["tool"] for i in report(radar)["invocations"]] == ["write"]


MIDNIGHT = T0 + DAY // 2  # the end of 2026-12-19
THE_19TH, THE_20TH = "2026-12-19", "2026-12-20"
# Each window over that midnight, and the calls of `across_midnight` it holds.
NIGHTS = [
    ((THE_19TH, THE_19TH), ["read"]),
    ((THE_20TH, THE_20TH), ["write"]),
    ((THE_19TH, THE_20TH), ["read", "write"]),
]


def across_midnight(store: OpencodeStore, id: str, **values: Any) -> str:
    """A session whose one message begins on the 19th and makes a call on each side."""
    calls = [tool("read", created=MIDNIGHT - 500), tool("write", created=MIDNIGHT + 500)]
    store.session(id, time_created=MIDNIGHT - 2000, time_idle=MIDNIGHT + 900, **values)
    store.assistant(id, 5, *calls, at=MIDNIGHT - 1000)
    return id


def over(radar: Radar, since: str, until: str) -> dict[str, Any]:
    return radar.report("widget", "--source", "opencode", "--since", since, "--until", until)


@pytest.mark.parametrize(("window", "tools"), NIGHTS)
def test_a_call_after_midnight_counts_in_the_new_day(radar, store, window, tools):
    across_midnight(store, "ses_a")
    doc = over(radar, *window)
    m = doc["metrics"]
    assert [i["tool"] for i in doc["invocations"]] == tools
    assert (m["sessions_in_window"], doc["scan"]["in_time_window"]) == (1, 1)
    assert m["sessions_with_use_outside_census"] == 0


@pytest.mark.parametrize(("window", "tools"), NIGHTS)
def test_so_does_a_subagents_which_moves_no_denominator(radar, store, window, tools):
    session(store, "ses_main", at=T0)
    across_midnight(store, "ses_child", parent_id="ses_main")
    doc = over(radar, *window)
    m = doc["metrics"]
    assert [i["tool"] for i in doc["invocations"]] == tools
    main = 0 if window == (THE_20TH, THE_20TH) else 1
    assert (m["sessions_in_window"], doc["scan"]["in_time_window"]) == (main, main + 1)
    assert m["sessions_with_use_outside_census"] == 1 - main


def test_a_turn_after_midnight_keeps_its_session_in_the_new_day(radar, store):
    store.session("ses_a", time_created=T0)
    times = {"created": MIDNIGHT + 500, "completed": MIDNIGHT + 900}
    store.assistant("ses_a", 5, tokens=usage(1, 1), at=T0, time=times)
    assert over(radar, THE_20TH, THE_20TH)["metrics"]["sessions_in_window"] == 1


def test_what_a_fork_copied_does_not_stretch_its_interval(radar, store):
    boundary = json.dumps({"type": "before", "messageID": "msg_gone"})
    store.session("ses_fork", fork_session_id="ses_gone", fork_boundary=boundary)
    late, times = MIDNIGHT + 500, {"created": MIDNIGHT + 500}
    copied = {"id": "msg_copy_5", "tokens": usage(1, 1), "time": times}
    store.assistant("ses_fork", 5, tool("read", created=late), at=T0 - 1000, **copied)
    store.assistant("ses_fork", 8, tool("edit"), at=T0)
    assert over(radar, THE_19TH, THE_19TH)["metrics"]["sessions_in_window"] == 1
    new_day = over(radar, THE_20TH, THE_20TH)
    assert new_day["metrics"]["sessions_in_window"] == new_day["scan"]["in_time_window"] == 0


def test_a_child_is_read_and_is_not_a_session_of_the_denominator(radar, store):
    session(store, "ses_main", tool("subagent"), directory="C:/work/alpha")
    session(store, "ses_child", tool("read"), parent_id="ses_main", directory="C:/work/beta")
    session(store, "ses_grand", tool("grep"), parent_id="ses_child")
    session(store, "ses_old_child", tool("read"), parent_id="ses_main", at=T0 - 20 * DAY)
    doc = report(radar)
    m = doc["metrics"]
    assert (m["sessions_in_window"], doc["scan"]["in_time_window"]) == (1, 3)
    assert doc["scan"]["transcripts_on_disk"] == 4
    assert (m["main_invocations"], m["subagent_invocations"]) == (1, 2)
    assert (m["sessions_with_use"], m["sessions_with_use_outside_census"]) == (1, 0)
    # A subagent's calls are its main session's, in that session's folder.
    assert {i["session"] for i in doc["invocations"]} == {"ses_main"}
    assert m["slugs"] == [{"slug": "C--work-alpha", "invocations": 3}]


@pytest.mark.parametrize("parent", ["ses_old", "ses_gone"])
def test_a_child_whose_main_session_is_not_in_the_window_is_outside_the_census(
    radar, store, parent
):
    session(store, "ses_old", tool("read"), at=T0 - 20 * DAY)
    session(store, "ses_child", tool("read"), parent_id=parent)
    doc = report(radar)
    m = doc["metrics"]
    assert (m["sessions_in_window"], m["sessions_with_use"]) == (0, 1)
    assert m["sessions_with_use_outside_census"] == 1
    [finding] = said(doc, "not in the window census")
    assert "transcript" not in finding


def forked(store: OpencodeStore) -> None:
    """A session of two calls, and a fork of it before its second message. The fork copied
    the first call and made one of its own, whose `seq` is not above the boundary's."""
    store.session("ses_source", time_created=T0, time_idle=T0 + 9)
    store.assistant("ses_source", 5, tool("read"), at=T0)
    store.assistant("ses_source", 9, tool("write", created=T0 + 1), id="msg_second", at=T0 + 1)
    boundary = json.dumps({"type": "before", "messageID": "msg_second"})
    store.session(
        "ses_fork",
        fork_session_id="ses_source",
        fork_boundary=boundary,
        time_created=T0 + DAY,
        time_idle=T0 + DAY + 9,
    )
    store.assistant("ses_fork", 5, tool("read"), id="msg_copy_5", at=T0)
    store.assistant("ses_fork", 8, tool("edit", created=T0 + DAY), at=T0 + DAY)


def test_a_fork_is_a_session_and_the_calls_it_copied_are_dropped(radar, store):
    forked(store)
    doc = report(radar)
    m = doc["metrics"]
    assert (m["sessions_in_window"], m["sessions_with_use"], m["invocations"]) == (2, 2, 3)
    assert [(i["session"], i["tool"]) for i in doc["invocations"]] == [
        ("ses_source", "read"),
        ("ses_source", "write"),
        ("ses_fork", "edit"),
    ]
    assert m["replayed_dropped"] == 1
    assert doc["source"]["fork_copies_skipped"] == 1


def test_a_copied_call_is_no_opportunity(radar, store):
    radar.tool("widget", entry('match = ["edit"]\nopportunity_match = ["read"]'))
    forked(store)
    m = report(radar)["metrics"]
    assert (m["opportunity_sessions"], m["opportunity_invocations"]) == (1, 1)
    assert (m["sessions_with_use_among_opportunity"], m["taken_ratio"]) == (0, 0.0)


def test_an_occasion_is_matched_by_opencodes_names_too(radar, store):
    occasions = 'opportunity_match_skill = ["web:*"]\nopportunity_match_command = ["curl"]'
    radar.tool("widget", entry(f'match = ["edit"]\n{occasions}'))
    session(store, "ses_a", tool("skill", input={"id": "web:read"}), tool("edit"))
    session(store, "ses_b", tool("shell", input={"command": "curl x | head"}))
    m = report(radar)["metrics"]
    assert [t["tool"] for t in m["opportunity_tools"]] == ["cmd:curl", "skill:web:read"]
    assert (m["opportunity_sessions"], m["taken_ratio"]) == (2, 0.5)


def test_a_session_in_progress_is_counted_and_said(radar, store):
    session(store, "ses_a", tool("read"))
    store.session("ses_live", time_idle=None)
    running = tool("shell", "running", completed=None, input={"command": "make"})
    store.assistant("ses_live", 5, running, time={"created": T0})
    session(store, "ses_live_before", at=T0 - 20 * DAY, time_idle=None)
    doc = report(radar)
    m = doc["metrics"]
    assert (m["sessions_in_window"], m["invocations"], m["unresolved"]) == (2, 2, 1)
    assert doc["source"]["sessions_in_progress"] == 1
    [finding] = said(doc, "in progress")
    assert finding.startswith("[NOTE] widget: 1 session(s)")
    [finding] = said(doc, "have no result")
    assert finding.startswith("[NOTE] widget: 1 call(s)") and "transcript" not in finding


def test_no_session_in_progress_is_not_said(radar, store):
    session(store, "ses_a", tool("read"))
    doc = report(radar)
    assert doc["source"]["sessions_in_progress"] == 0 and said(doc, "in progress") == []


# ---------------------------------------------------------------------------- matching


def test_a_shell_command_is_matched_by_the_chain_it_resolves_to(radar, store):
    radar.tool("widget", entry('match_command = ["uv"]'))
    radar.tool("other", entry('match_command = ["ruff"]', name="other"))
    run = {"command": "uv run ruff check"}
    session(store, "ses_a", tool("shell", input=run), tool("Bash", input=run))
    assert [i["tool"] for i in report(radar)["invocations"]] == ["cmd:uv"]
    assert [i["tool"] for i in report(radar, tool="other")["invocations"]] == ["cmd:ruff"]


def test_a_skill_load_is_matched_by_the_id_in_its_input(radar, store):
    radar.tool("widget", entry('match_skill = ["kit:*"]'))
    ids = [{"id": "kit:anchor"}, {"id": "other:thing"}, {"skill": "kit:x"}, {"id": 7}]
    session(store, "ses_a", *(tool("skill", input=i) for i in ids), tool("kit:read"))
    assert [i["tool"] for i in report(radar)["invocations"]] == ["skill:kit:anchor"]


def test_an_mcp_tool_is_matched_by_its_opencode_name(radar, store):
    radar.tool("widget", entry('match = ["widget_*"]'))
    session(store, "ses_a", tool("widget_search"), tool("read"))
    assert [i["tool"] for i in report(radar)["invocations"]] == ["widget_search"]


WIDGET = 'match = ["widget_*"]\nexposed = ["mcp__widget__search"]'


def test_a_servers_tool_called_from_inside_execute_is_a_use(radar, store):
    radar.tool("widget", entry(WIDGET))
    session(store, "ses_a", execute(inner("widget.search", query="x")))
    doc = report(radar)
    m = doc["metrics"]
    assert (m["invocations"], m["sessions_with_use"], m["errors"]) == (1, 1, 0)
    assert m["exposure"]["used"] == ["search"] and m["exposure"]["unused"] == []
    assert (m["latency_median_ms"], m["latency_p90_ms"]) == (None, None)
    assert said(doc, "zero measured use") == []


def test_a_direct_call_and_one_from_inside_execute_are_the_same_tool(radar, store):
    radar.tool("widget", entry(WIDGET))
    failed = execute(inner("widget.search", "error"), failed=True)
    session(store, "ses_a", tool("widget_search", completed=T0 + 80), failed)
    m = report(radar)["metrics"]
    assert m["per_tool"] == [
        {
            "tool": "widget_search",
            "invocations": 2,
            "sessions": 1,
            "errors": 1,
            "median_ms": 80.0,
            "p90_ms": 80.0,
        }
    ]


def test_two_servers_whose_names_share_a_beginning(radar, store):
    """The name says where the server's ends only before it is written with a `_`."""
    radar.tool("widget", entry('match = ["widget_search", "widget_break_it"]'))
    radar.tool("other", entry('match = ["widget_x_*"]', name="other"))
    calls = [inner("widget.search"), inner("widget_x.search"), inner("widget_x.break_it")]
    session(store, "ses_a", execute(*calls), tool("widget_x_search"))
    assert [i["tool"] for i in report(radar)["invocations"]] == ["widget_search"]
    other = report(radar, tool="other")["metrics"]["per_tool"]
    assert [(t["tool"], t["invocations"]) for t in other] == [
        ("widget_x_search", 2),
        ("widget_x_break_it", 1),
    ]


def test_an_execute_call_a_fork_copied_drops_what_it_called(radar, store):
    boundary = json.dumps({"type": "before", "messageID": "msg_gone"})
    store.session("ses_fork", fork_session_id="ses_gone", fork_boundary=boundary)
    store.assistant("ses_fork", 5, execute(inner("widget.search")), id="msg_copy_5")
    store.assistant("ses_fork", 8, execute(inner("widget.search"), inner("widget.fetch")))
    radar.tool("widget", entry(WIDGET))
    m = report(radar)["metrics"]
    assert (m["invocations"], m["replayed_dropped"]) == (2, 1)
    m = report(radar, "--match", "*")["metrics"]
    assert (m["invocations"], m["replayed_dropped"]) == (3, 2)


def test_what_code_calls_of_opencodes_own_is_no_call(radar, store):
    own = [inner("search"), inner("fetch"), inner("opencode.models"), inner("browser.tabs.list")]
    session(store, "ses_a", execute(*own))
    assert [i["tool"] for i in report(radar)["invocations"]] == ["execute"]


def test_a_probe_for_every_name_counts_every_call_that_is_no_copy(radar, store):
    radar.tool("widget", entry('match = ["mcp__widget__*"]'))
    forked(store)
    session(store, "ses_b", tool("shell", input={"command": "make"}), tool("skill"))
    doc = report(radar, "--match", "*")
    assert doc["metrics"]["invocations"] == 5
    assert doc["match_override"] is True and doc["source"]["claude_only_matchers"] == []
    assert set(written(radar, f"{STEM}-probe")) == {"json", "md"}


def test_nothing_is_said_of_a_prescan_there_is_not(radar, store):
    radar.tool("widget", entry('match_command = ["py*"]'))
    session(store, "ses_a", tool("shell", input={"command": "uv run -m pytest"}))
    for args in ((), ("--match", "*")):
        doc = report(radar, *args)
        assert said(doc, "prescan") == []
    assert doc["scan"]["prescan_hits"] == 1


def test_an_invocation_has_the_keys_and_types_of_a_claude_one(radar, store):
    radar.tool("widget", entry('match_command = ["make"]'))
    at = "2026-12-19T12:00:00.000Z"
    radar.session("s1", [bash("t1", at, "make"), tool_result("t1", "2026-12-19T12:00:00.250Z")])
    session(store, "ses_a", tool("shell", input={"command": "make"}))
    [ours] = report(radar)["invocations"]
    [theirs] = radar.report("widget", *WINDOW)["invocations"]
    assert ours == {**theirs, "session": "ses_a", "slug": "C--work-alpha"}
    assert list(ours) == list(theirs) and ours["at"] == "2026-12-19T12:00:00+00:00"


# -------------------------------------------------------------------- errors and latency


def test_errors_latency_and_calls_that_did_not_end(radar, store):
    session(
        store,
        "ses_a",
        tool("read", completed=T0 + 100),
        tool("read", "error", completed=T0 + 300),
        tool("shell", exit=0, completed=T0 + 500),
        tool("shell", exit=3, completed=T0 + 700),
        tool("read", "running", completed=None),
    )
    m = report(radar)["metrics"]
    assert (m["invocations"], m["resolved"], m["unresolved"], m["errors"]) == (5, 4, 1, 2)
    assert (m["error_rate"], m["latency_median_ms"], m["latency_p90_ms"]) == (0.5, 400.0, 700.0)


# ------------------------------------------------------------------ matchers of Claude's


CLAUDE_ONLY = (
    "[WARN] widget: every matcher is a Claude Code MCP name (mcp__...), which no tool has in "
    "opencode; a zero here is not evidence - add the opencode spelling <server>_<tool> to "
    "[telemetry].match"
)


def test_an_entry_with_only_claude_mcp_names_says_its_zero_is_no_evidence(radar, store):
    radar.tool("widget", entry('match = ["mcp__widget__*", "mcp__plugin_w_w__*"]'))
    session(store, "ses_a", tool("widget_search"))
    doc = report(radar)
    assert doc["metrics"]["invocations"] == 0
    assert doc["source"]["claude_only_matchers"] == ["mcp__widget__*", "mcp__plugin_w_w__*"]
    assert doc["findings"][0] == CLAUDE_ONLY


@pytest.mark.parametrize(
    "matchers",
    [
        'match = ["mcp__widget__*", "widget_*"]',
        'match = ["mcp__widget__*", "widget_*"]\nmatch_skill = ["widget:*"]',
        'match_skill = ["widget:*"]',
        'match_command = ["widget"]',
    ],
)
def test_an_entry_with_a_tool_name_opencode_can_meet_or_none_is_not_warned_about(
    radar, store, matchers
):
    radar.tool("widget", entry(matchers))
    session(store, "ses_a")
    doc = report(radar)
    assert doc["source"]["claude_only_matchers"] == [] and said(doc, "Claude Code") == []


OCCASIONS_CLAUDE_ONLY = (
    "[WARN] widget: every opportunity matcher is a name of Claude Code's (such as mcp__...), "
    "which no tool has in opencode; finding no occasion here is not evidence - add the opencode "
    "spelling, <server>_<tool> for an MCP tool, to [telemetry].opportunity_match"
)
NEVER_AROSE = "never arose"


def test_occasions_only_claude_could_show_are_not_said_never_to_have_arisen(radar, store):
    occasions = '["mcp__web__*", "NotebookEdit"]'
    radar.tool("widget", entry(f'match = ["widget_*"]\nopportunity_match = {occasions}'))
    session(store, "ses_a", tool("web_search"))
    doc = report(radar)
    assert doc["source"]["claude_only_matchers"] == ["mcp__web__*", "NotebookEdit"]
    assert doc["findings"][0] == OCCASIONS_CLAUDE_ONLY and CLAUDE_ONLY not in doc["findings"]
    [finding] = said(doc, "zero measured use")
    assert "this source cannot tell whether an occasion arose" in finding
    files = written(radar)
    assert all(NEVER_AROSE not in text for text in (json.dumps(doc), *files.values()))
    assert (
        "this source cannot tell whether an occasion arose" in files["md"].split("## Findings")[0]
    )


def test_both_kinds_of_matcher_are_listed_once_and_warned_about_apart(radar, store):
    uses, occasions = '["mcp__w__*", "mcp__v__*"]', '["mcp__w__*", "mcp__u__*"]'
    radar.tool("widget", entry(f"match = {uses}\nopportunity_match = {occasions}"))
    session(store, "ses_a", tool("read"))
    doc = report(radar)
    listed = ["mcp__w__*", "mcp__v__*", "mcp__u__*"]
    assert doc["source"]["claude_only_matchers"] == listed
    assert doc["findings"][:2] == [CLAUDE_ONLY, OCCASIONS_CLAUDE_ONLY]


@pytest.mark.parametrize(
    "occasions",
    [
        'opportunity_match = ["mcp__web__*", "web_*"]',
        'opportunity_match = ["mcp__web__*", "web_*"]\nopportunity_match_command = ["curl"]',
        'opportunity_match_skill = ["web:*"]\nopportunity_match_command = ["curl"]',
        'opportunity_match = ["webfetch"]',
    ],
)
def test_occasions_opencode_can_show_keep_the_note_of_today(radar, store, occasions):
    radar.tool("widget", entry(f'match = ["widget_*"]\n{occasions}'))
    session(store, "ses_a", tool("read"))
    doc = report(radar)
    assert doc["source"]["claude_only_matchers"] == [] and said(doc, "opportunity matcher is") == []
    [finding] = said(doc, "zero measured use")
    assert finding.endswith("which points at reading (1): the occasion never arose.")


@pytest.mark.parametrize(
    ("glob", "blind"),
    [
        ("mcp__web__fetch", True),
        ("NotebookEdit", True),
        ("*", False),
        ("Web*", False),
        ("Figma_get", False),
        ("grep", False),
        # Where names are matched whatever their case, as on Windows, this one finds `webfetch`.
        ("WebFetch", os.path.normcase("A") == "A"),
    ],
)
def test_which_names_no_opencode_call_can_meet(glob, blind):
    assert unseen_matchers(Matchers([glob], [], [])) == ([glob] if blind else [])


CANNOT_TELL_USE = "this source cannot tell whether the tool was used"
CONCLUSIONS = (
    "is settled",
    "already excluded",
    "what remains is",
    "points at reading",
    NEVER_AROSE,
)


@pytest.mark.parametrize("uses", ['["mcp__w__*"]', '["mcp__w__*", "NotebookEdit"]'])
@pytest.mark.parametrize(("seen", "occasions"), [("grep", 1), ("read", 0)])
def test_a_use_this_source_cannot_show_settles_no_reading(radar, store, uses, seen, occasions):
    """Occasions are seen here, or could be; whether one was taken is not."""
    extra = 'opportunity_match = ["grep"]\nalso_runs_in = ["a git hook"]'
    radar.tool("widget", entry(f"match = {uses}\n{extra}"))
    session(store, "ses_a", tool("w_search"), tool(seen))
    doc = report(radar)
    [finding] = said(doc, "zero measured use")
    assert CANNOT_TELL_USE in finding and f"{occasions} session(s) had an opportunity" in finding
    assert "a git hook" in finding
    assert [c for c in CONCLUSIONS if c in finding] == []
    m = doc["metrics"]
    assert (m["opportunity_sessions"], m["opportunity_invocations"]) == (occasions, occasions)
    assert m["taken_ratio"] is None and m["sessions_with_use_among_opportunity"] is None
    md = written(radar)["md"]
    assert "| of those, sessions that used the tool | n/a |" in md
    assert "| taken ratio | n/a |" in md


def test_neither_a_use_nor_an_occasion_this_source_can_show(radar, store):
    radar.tool("widget", entry('match = ["mcp__w__*"]\nopportunity_match = ["mcp__u__*"]'))
    session(store, "ses_a", tool("read"))
    [finding] = said(report(radar), "zero measured use")
    assert CANNOT_TELL_USE in finding
    assert "this source cannot tell whether an occasion arose" in finding
    assert [c for c in CONCLUSIONS if c in finding] == []


def test_a_use_this_source_could_show_keeps_the_ratio_and_the_note(radar, store):
    uses = 'match = ["mcp__w__*", "w_*"]\nopportunity_match = ["grep"]'
    radar.tool("widget", entry(uses))
    session(store, "ses_a", tool("grep"))
    doc = report(radar)
    assert doc["metrics"]["taken_ratio"] == 0.0
    assert doc["metrics"]["sessions_with_use_among_opportunity"] == 0
    [finding] = said(doc, "zero measured use")
    assert finding.endswith("reading (1) is settled and what remains is (2) against (3).")
    assert "| of those, sessions that used the tool | 0/1 (0%) |" in written(radar)["md"]


PLAIN_CLAUDE_ONLY = (
    "[WARN] widget: every matcher is a name of Claude Code's (such as mcp__...), which no tool has "
    "in opencode; a zero here is not evidence - add the opencode spelling, <server>_<tool> for "
    "an MCP tool, to [telemetry].match"
)


@pytest.mark.parametrize("uses", ['["NotebookEdit"]', '["mcp__w__*", "NotebookEdit"]'])
def test_an_entry_with_a_plain_name_of_claudes_is_warned_about_too(radar, store, uses):
    radar.tool("widget", entry(f"match = {uses}"))
    session(store, "ses_a", tool("edit"))
    doc = report(radar)
    assert doc["findings"][0] == PLAIN_CLAUDE_ONLY and CLAUDE_ONLY not in doc["findings"]
    assert doc["source"]["claude_only_matchers"] == json.loads(uses)


def pilot(telemetry: str) -> str:
    criteria = "[pilot_exit]\nmin_sessions_with_use = 2\nmin_invocations = 1\n"
    return entry(telemetry, extra=criteria).replace('ring = "adopt"', 'ring = "pilot"')


def verdicts(doc: dict[str, Any]) -> dict[str, str]:
    return {c["check"]: c["verdict"] for c in doc["checks"]}


NOT_KNOWN = {"min_sessions_with_use": "unevaluated", "min_invocations": "unevaluated"}


def test_what_no_call_could_show_is_neither_unused_nor_below_a_threshold(radar, store):
    radar.tool("widget", pilot('match = ["mcp__w__*"]\nexposed = ["mcp__w__search"]'))
    session(store, "ses_a", tool("w_search"))
    doc = report(radar)
    assert doc["metrics"]["exposure"]["unused"] is None
    assert verdicts(doc) == NOT_KNOWN and said(doc, "not met") == []
    assert all("is not known" in c["detail"] for c in doc["checks"])
    md = written(radar)["md"]
    assert "- never used (dead weight): n/a" in md and "  - `search`" not in md


def test_what_a_call_could_show_and_did_not_is_unused_and_below(radar, store):
    radar.tool("widget", pilot('match = ["w_*"]\nexposed = ["mcp__w__search"]'))
    session(store, "ses_a", tool("read"))
    doc = report(radar)
    assert doc["metrics"]["exposure"]["unused"] == ["search"]
    assert set(verdicts(doc).values()) == {"NOT met"}
    assert "- never used (dead weight): 1" in written(radar)["md"]


# ------------------------------------- tool names of Claude's beside a skill or a command


def floor(globs: str, key: str) -> str:
    return (
        f"[WARN] widget: every [telemetry].{key} glob is a name of Claude Code's ({globs}), which "
        "no tool has in opencode; calls of those tools under their opencode names are not in the "
        "counts here, which are a floor - add the opencode spelling, <server>_<tool> for an MCP "
        f"tool, to [telemetry].{key}"
    )


SKILL = 'match_skill = ["kit:*"]'
COMMAND = 'match_command = ["kit"]'


def kit_skill() -> dict[str, Any]:
    return tool("skill", input={"id": "kit:start"})


def kit_command() -> dict[str, Any]:
    return tool("shell", input={"command": "kit run"})


@pytest.mark.parametrize(
    ("other", "call", "name"),
    [(SKILL, kit_skill, "skill:kit:start"), (COMMAND, kit_command, "cmd:kit")],
)
def test_calls_that_only_claudes_names_mean_are_not_known(radar, store, other, call, name):
    """Three uses, of which the report can see one."""
    globs = '["mcp__kit__*", "NotebookEdit"]'
    exposed = 'exposed = ["mcp__kit__search", "mcp__kit__fetch"]\nopportunity_match = ["grep"]'
    extra = "[pilot_exit]\nmin_sessions_with_use = 1\nmin_invocations = 3\n"
    text = entry(f"match = {globs}\n{other}\n{exposed}", extra=extra)
    radar.tool("widget", text.replace('ring = "adopt"', 'ring = "pilot"'))
    session(store, "ses_a", tool("grep"), call(), tool("kit_search"), tool("kit_search"))
    doc = report(radar)
    m = doc["metrics"]
    # The counts are what they were.
    assert (m["invocations"], m["sessions_with_use"], m["opportunity_sessions"]) == (1, 1, 1)
    assert m["exposure"]["used"] == [name]
    # What was not seen is not known.
    assert m["exposure"]["unused"] is None
    assert (m["taken_ratio"], m["sessions_with_use_among_opportunity"]) == (None, None)
    assert verdicts(doc) == {"min_sessions_with_use": "met", "min_invocations": "unevaluated"}
    assert said(doc, "not met") == []
    warning = floor("`mcp__kit__*` or `NotebookEdit`", "match")
    assert doc["findings"][0] == warning and doc["findings"].count(warning) == 1
    assert doc["source"]["claude_only_matchers"] == json.loads(globs)
    md = written(radar)["md"]
    assert "- never used (dead weight): n/a" in md and "| taken ratio | n/a |" in md


@pytest.mark.parametrize("other", [SKILL, COMMAND])
@pytest.mark.parametrize("occasions", [1, 0])
def test_a_zero_beside_claudes_names_settles_nothing(radar, store, other, occasions):
    extra = 'opportunity_match = ["grep"]\nalso_runs_in = ["a git hook"]'
    radar.tool("widget", pilot(f'match = ["mcp__kit__*"]\n{other}\n{extra}'))
    session(store, "ses_a", tool("kit_search"), *[tool("grep")] * occasions)
    doc = report(radar)
    [finding] = said(doc, "zero measured use")
    assert finding.startswith("[NOTE] widget: zero measured use that settles nothing")
    assert "no tool in opencode has a name like `mcp__kit__*`" in finding
    assert CANNOT_TELL_USE in finding and "the finding" not in finding
    assert [c for c in CONCLUSIONS if c in finding] == []
    m = doc["metrics"]
    assert (m["invocations"], m["sessions_with_use"], m["opportunity_sessions"]) == (
        0,
        0,
        occasions,
    )
    assert m["taken_ratio"] is None and m["sessions_with_use_among_opportunity"] is None
    assert verdicts(doc) == NOT_KNOWN and said(doc, "not met") == []


@pytest.mark.parametrize(("uses", "flags"), [('["mcp__kit__*"]', 0), ('["kit_*"]', 1)])
def test_a_few_uses_beside_claudes_names_are_not_called_rare(radar, store, uses, flags):
    radar.tool("widget", entry(f"match = {uses}\n{SKILL}"))
    session(store, "ses_used", kit_skill())
    for i in range(29):
        session(store, f"ses_{i}", tool("read"))
    doc = report(radar)
    m = doc["metrics"]
    assert (m["sessions_in_window"], m["sessions_with_use"]) == (30, 1)
    assert len(said(doc, "thin opportunity surface")) == flags


WEB = 'opportunity_match = ["mcp__web__*"]'
WEB_SKILL = 'opportunity_match_skill = ["web:*"]'
WEB_COMMAND = 'opportunity_match_command = ["curl"]'
CANNOT_TELL_OCCASION = "this source cannot tell whether an occasion arose"


@pytest.mark.parametrize("other", [WEB_SKILL, WEB_COMMAND])
def test_occasions_that_only_claudes_names_mean_are_not_said_never_to_arise(radar, store, other):
    radar.tool("widget", entry(f'match = ["widget_*"]\n{WEB}\n{other}'))
    session(store, "ses_a", tool("web_search"))
    doc = report(radar)
    assert doc["findings"][0] == floor("`mcp__web__*`", "opportunity_match")
    assert doc["source"]["claude_only_matchers"] == ["mcp__web__*"]
    [finding] = said(doc, "zero measured use")
    assert "it is the finding" in finding  # a use would have been seen
    assert CANNOT_TELL_OCCASION in finding and "are all names" not in finding
    m = doc["metrics"]
    assert (m["opportunity_sessions"], m["opportunity_invocations"]) == (0, 0)
    assert m["taken_ratio"] is None and m["sessions_with_use_among_opportunity"] is None
    md = written(radar)["md"]
    before_findings = md.split("## Findings")[0]
    assert CANNOT_TELL_OCCASION in before_findings
    assert "no tool in opencode has a name like `mcp__web__*`" in before_findings
    assert "every matcher is a name" not in before_findings  # one of them is not
    assert all(NEVER_AROSE not in text for text in (json.dumps(doc), md))


def test_the_occasions_that_were_seen_are_a_floor_and_give_no_ratio(radar, store):
    radar.tool("widget", entry(f'match = ["widget_*"]\n{WEB}\n{WEB_COMMAND}'))
    curl = tool("shell", input={"command": "curl example.org"})
    session(store, "ses_a", curl, tool("widget_search"))
    session(store, "ses_b", tool("web_search"))
    doc = report(radar)
    m = doc["metrics"]
    assert (m["opportunity_sessions"], m["opportunity_invocations"]) == (1, 1)
    assert (m["taken_ratio"], m["sessions_with_use_among_opportunity"]) == (None, None)
    assert doc["findings"][0] == floor("`mcp__web__*`", "opportunity_match")
    # The uses are all seen, so what is said of them stands.
    assert m["sessions_with_use"] == 1 and m["exposure"]["unused"] == []


def test_an_occasion_that_was_seen_arose_whatever_else_was_not(radar, store):
    radar.tool("widget", entry(f'match = ["widget_*"]\n{WEB}\n{WEB_COMMAND}'))
    session(store, "ses_a", tool("shell", input={"command": "curl example.org"}))
    doc = report(radar)
    [finding] = said(doc, "zero measured use")
    assert "1 session(s) had an opportunity" in finding and CANNOT_TELL_OCCASION not in finding
    assert doc["metrics"]["taken_ratio"] is None


def test_occasions_of_nothing_but_claudes_names_give_no_count_of_those_taken(radar, store):
    radar.tool("widget", entry(f'match = ["widget_*"]\n{WEB}'))
    session(store, "ses_a", tool("widget_search"), tool("web_search"))
    m = report(radar)["metrics"]
    assert (m["opportunity_sessions"], m["taken_ratio"]) == (0, None)
    assert m["sessions_with_use_among_opportunity"] is None


def test_uses_and_occasions_beside_claudes_names_are_warned_about_apart(radar, store):
    uses = f'match = ["mcp__w__*", "mcp__v__*"]\n{SKILL}'
    radar.tool("widget", entry(f'{uses}\nopportunity_match = ["mcp__w__*"]\n{WEB_SKILL}'))
    session(store, "ses_a", tool("read"))
    doc = report(radar)
    assert doc["source"]["claude_only_matchers"] == ["mcp__w__*", "mcp__v__*"]
    assert doc["findings"][:2] == [
        floor("`mcp__w__*` or `mcp__v__*`", "match"),
        floor("`mcp__w__*`", "opportunity_match"),
    ]
    [finding] = said(doc, "zero measured use")
    assert CANNOT_TELL_USE in finding and CANNOT_TELL_OCCASION in finding


PLACES = ["in the window", "before it", "in a fork's copy"]


def placed(store: OpencodeStore, where: str, *calls: Any) -> None:
    """The calls in a session of their own: made in the window, twenty days before, or copied by
    a fork from a session that is gone."""
    if where == "in a fork's copy":
        boundary = json.dumps({"type": "before", "messageID": "msg_gone"})
        store.session("ses_fork", fork_session_id="ses_gone", fork_boundary=boundary)
        store.assistant("ses_fork", 5, *calls, id="msg_copy_5")
    else:
        session(store, "ses_placed", *calls, at=T0 - (20 * DAY if where == "before it" else 0))


@pytest.mark.parametrize("where", PLACES)
def test_a_name_like_claudes_that_the_store_holds_leaves_the_entry_as_it_was(radar, store, where):
    """A server can be named so that its tools read like Claude Code's, and then they are seen."""
    uses = f'match = ["mcp__w__*"]\n{SKILL}\nexposed = ["mcp__w__search", "mcp__w__fetch"]'
    occasions = 'opportunity_match = ["mcp__w__f*"]\nopportunity_match_command = ["make"]'
    radar.tool("widget", entry(f"{uses}\n{occasions}"))
    placed(store, where, tool("mcp__w__search"), tool("mcp__w__fetch"))
    session(store, "ses_b", tool("shell", input={"command": "make"}))
    doc = report(radar)
    used = where == "in the window"
    m = doc["metrics"]
    assert (m["invocations"], m["opportunity_sessions"]) == ((2, 2) if used else (0, 1))
    assert m["taken_ratio"] == (0.5 if used else 0.0)
    assert m["exposure"]["unused"] == ([] if used else ["fetch", "search"])
    assert doc["source"]["claude_only_matchers"] == [] and said(doc, "Claude Code") == []
    assert len(said(doc, "it is the finding")) == (0 if used else 1)


@pytest.mark.parametrize("where", PLACES)
def test_an_entry_of_nothing_but_claudes_names_is_judged_by_the_same_rule(radar, store, where):
    uses = 'match = ["mcp__w__*"]\nexposed = ["mcp__w__search", "mcp__w__fetch"]'
    radar.tool("widget", entry(f'{uses}\nopportunity_match = ["mcp__w__f*"]'))
    placed(store, where, tool("mcp__w__search"), tool("mcp__w__fetch"))
    session(store, "ses_b", tool("read"))
    doc = report(radar)
    used = where == "in the window"
    m = doc["metrics"]
    assert (m["invocations"], m["opportunity_sessions"]) == ((2, 1) if used else (0, 0))
    assert m["exposure"]["unused"] == ([] if used else ["fetch", "search"])
    assert m["sessions_with_use_among_opportunity"] == (1 if used else 0)
    assert doc["source"]["claude_only_matchers"] == [] and said(doc, "Claude Code") == []
    assert len(said(doc, "it is the finding")) == (0 if used else 1)
    assert ("Either the occasion never arose" in written(radar)["md"]) != used


def without_success(name: str, status: str) -> dict[str, Any]:
    """A call that opencode refused, or that was still being written or run when it was read."""
    return tool(name, status, **({} if status == "error" else {"completed": None}))


NO_SUCCESS = ["error", "streaming", "running"]


@pytest.mark.parametrize("where", PLACES)
@pytest.mark.parametrize("status", NO_SUCCESS)
@pytest.mark.parametrize("other", [SKILL, ""])
def test_a_call_that_did_not_succeed_is_no_evidence_of_a_name(radar, store, other, status, where):
    """opencode stores a call under the name the model typed, before it refuses one whose tool
    does not exist."""
    exposed = 'exposed = ["mcp__kit__search", "mcp__kit__fetch"]\nopportunity_match = ["grep"]'
    extra = "[pilot_exit]\nmin_sessions_with_use = 3\nmin_invocations = 4\nmax_error_rate = 0.9\n"
    text = entry(f'match = ["mcp__kit__*"]\n{other}\n{exposed}', extra=extra)
    radar.tool("widget", text.replace('ring = "adopt"', 'ring = "pilot"'))
    session(store, "ses_a", kit_skill(), tool("grep"), tool("kit_search"), tool("kit_search"))
    placed(store, where, without_success("mcp__kit__search", status))
    doc = report(radar)
    m = doc["metrics"]
    counted = where == "in the window"  # as a call, and as an error if it is one
    assert m["invocations"] == counted + bool(other)
    assert m["errors"] == (counted and status == "error")
    warning = floor("`mcp__kit__*`", "match") if other else CLAUDE_ONLY
    assert doc["findings"][0] == warning
    assert doc["source"]["claude_only_matchers"] == ["mcp__kit__*"]
    assert m["exposure"]["unused"] is None and m["taken_ratio"] is None
    assert set(verdicts(doc).values()) == {"unevaluated"} and said(doc, "not met") == []
    # No sentence denies the call that is in the counts.
    assert all("call carries" not in text for text in written(radar).values())


@pytest.mark.parametrize("where", PLACES)
@pytest.mark.parametrize("status", NO_SUCCESS)
@pytest.mark.parametrize("other", [WEB_SKILL, ""])
def test_nor_is_it_evidence_for_an_occasion(radar, store, other, status, where):
    radar.tool("widget", entry(f'match = ["widget_*"]\n{WEB}\n{other}'))
    session(store, "ses_a", tool("web_search"))
    placed(store, where, without_success("mcp__web__search", status))
    doc = report(radar)
    m = doc["metrics"]
    counted = where == "in the window"
    assert m["opportunity_sessions"] == counted and m["taken_ratio"] is None
    assert m["sessions_with_use_among_opportunity"] is None
    warning = floor("`mcp__web__*`", "opportunity_match")
    assert doc["findings"][0] == (warning if other else OCCASIONS_CLAUDE_ONLY)
    [finding] = said(doc, "zero measured use")
    assert (CANNOT_TELL_OCCASION in finding) != counted and NEVER_AROSE not in finding
    assert all("call carries" not in text for text in written(radar).values())


HIDDEN = {
    "beside Claude's names": (f'match = ["mcp__kit__*"]\n{SKILL}', True),
    "beside a lost list": (f'match = ["kit_*"]\n{SKILL}', True),
    "with every call seen": (f'match = ["kit_*"]\n{SKILL}', False),
}


@pytest.mark.parametrize(("status", "rate"), [("completed", 0.0), ("error", 1.0)])
@pytest.mark.parametrize("case", HIDDEN)
def test_a_rate_over_part_of_the_calls_settles_no_maximum(radar, store, case, status, rate):
    uses, hidden = HIDDEN[case]
    text = entry(uses, extra="[pilot_exit]\nmax_error_rate = 0.5\n")
    radar.tool("widget", text.replace('ring = "adopt"', 'ring = "pilot"'))
    session(store, "ses_a", tool("skill", status, input={"id": "kit:start"}))
    if case == "beside a lost list":
        killed(store, "ses_lost")
    doc = report(radar)
    assert doc["metrics"]["error_rate"] == rate
    [check] = doc["checks"]
    judged = "NOT met" if rate else "met"
    assert check["verdict"] == ("unevaluated" if hidden else judged)
    assert (f"is not known: {rate} over the calls that were seen" in check["detail"]) == hidden
    assert len(said(doc, "not met")) == (1 if rate and not hidden else 0)
    # What is said of the calls that were seen stays.
    assert len(said(doc, "error rate 100.0% over 1 resolved calls")) == (1 if rate else 0)


@pytest.mark.parametrize(
    ("uses", "hidden"),
    [
        (f'match = ["mcp__kit__*"]\n{SKILL}', True),
        ('match = ["mcp__kit__*"]', True),
        ('match = ["kit_*"]', True),
        (SKILL, False),
    ],
)
def test_the_markdown_does_not_say_there_was_no_call_that_it_cannot_see(radar, store, uses, hidden):
    radar.tool("widget", entry(uses))
    killed(store, "ses_lost")
    report(radar)
    md = written(radar)["md"]
    tools = md.split("## Per-tool breakdown")[1].split("## ")[0]
    places = md.split("## Where it appeared")[1].split("## ")[0]
    assert ("No individual tool under these matchers was invoked in the window." in tools) != hidden
    assert ("Nowhere." in places) != hidden
    for text in (tools, places):
        assert ("was seen" in text and "is not known" in text) == hidden


def test_a_name_like_claudes_of_another_server_says_nothing_of_this_one(radar, store):
    radar.tool("widget", entry(f'match = ["mcp__w__*"]\n{SKILL}'))
    session(store, "ses_a", tool("mcp__other__search"))
    doc = report(radar)
    assert doc["findings"][0] == floor("`mcp__w__*`", "match")
    assert len(said(doc, CANNOT_TELL_USE)) == 1


@pytest.mark.parametrize("other", [SKILL, COMMAND])
def test_the_claude_path_is_as_sure_of_a_mixed_entry_as_before(radar, other):
    uses = f'match = ["mcp__w__*"]\n{other}\nexposed = ["mcp__w__search"]'
    radar.tool("widget", entry(f"{uses}\n{WEB}\n{WEB_COMMAND}"))
    radar.session("s1", [bash("t1", "2026-12-19T12:00:00.000Z", "curl example.org")])
    doc = radar.report("widget", *WINDOW)
    assert doc["metrics"]["taken_ratio"] == 0.0
    assert doc["metrics"]["exposure"]["unused"] == ["search"]
    assert said(doc, "opencode") == [] and len(said(doc, "it is the finding")) == 1


def killed(store: OpencodeStore, id: str, at: int = T0, **values: Any) -> None:
    """A session whose process was killed inside an `execute` call: its list was never written."""
    store.session(id, **{"time_created": at, "time_updated": at, "time_idle": None, **values})
    lost = tool("execute", "running", created=at, completed=None, metadata={})
    store.assistant(id, 5, lost, at=at, time={"created": at})


@pytest.mark.parametrize("seen", [0, 1])
def test_a_list_that_was_never_written_settles_nothing(radar, store, seen):
    exposed = 'exposed = ["mcp__w__search"]\nalso_runs_in = ["a git hook"]'
    occasions = 'opportunity_match = ["grep", "web_*"]'
    radar.tool("widget", pilot(f'match = ["w_*"]\n{exposed}\n{occasions}'))
    killed(store, "ses_a")
    session(store, "ses_b", *[tool("grep")] * seen)
    doc = report(radar)
    [finding] = said(doc, "[WARN] widget: 1 `execute` call(s)")
    assert "are not known" in finding and "for example" in finding
    [finding] = said(doc, "zero measured use")
    assert CANNOT_TELL_USE in finding
    assert [c for c in CONCLUSIONS if c in finding] == []
    m = doc["metrics"]
    assert m["exposure"]["unused"] is None and m["taken_ratio"] is None
    assert (m["opportunity_sessions"], m["sessions_with_use_among_opportunity"]) == (seen, None)
    assert verdicts(doc) == NOT_KNOWN
    # An occasion can be among the lost calls too.
    unknown = "cannot tell whether an occasion arose"
    assert (unknown in finding) == (not seen)
    before_findings = written(radar)["md"].split("## Findings")[0]
    assert (unknown in before_findings) == (not seen)
    if not seen:
        assert NEVER_AROSE not in before_findings


@pytest.mark.parametrize("kind", ["command", "skill"])
def test_a_lost_list_hides_no_command_and_no_skill(radar, store, kind):
    """The code inside `execute` reaches neither the shell nor a skill."""
    uses = f'match_{kind} = ["make"]\nopportunity_match_command = ["git"]'
    radar.tool("widget", pilot(f'{uses}\nexposed = ["make"]'))
    killed(store, "ses_a")
    session(store, "ses_b", tool("shell", input={"command": "git log"}))
    doc = report(radar)
    assert said(doc, "`execute` call(s)") == []
    [finding] = said(doc, "zero measured use")
    assert "it is the finding" in finding and "reading (1) is settled" in finding
    assert doc["metrics"]["taken_ratio"] == 0.0
    assert doc["metrics"]["exposure"]["unused"] == ["make"]
    assert set(verdicts(doc).values()) == {"NOT met"}


def test_a_lost_list_can_hide_an_occasion_of_a_command(radar, store):
    radar.tool("widget", entry('match_command = ["make"]\nopportunity_match = ["w_*"]'))
    killed(store, "ses_a")
    doc = report(radar)
    assert len(said(doc, "[WARN] widget: 1 `execute` call(s)")) == 1
    [finding] = said(doc, "zero measured use")
    assert "it is the finding" in finding  # the use would have been seen
    assert "cannot tell whether an occasion arose" in finding and NEVER_AROSE not in finding


def test_a_few_uses_beside_a_lost_list_are_not_called_rare(radar, store):
    """The only occasion is in the very session whose list is lost."""
    radar.tool("widget", entry('match = ["w_*"]\nopportunity_match = ["grep"]'))
    killed(store, "ses_lost")
    store.assistant("ses_lost", 6, tool("grep"))
    session(store, "ses_used", execute(inner("w.search")))
    for i in range(28):
        session(store, f"ses_{i}", tool("read"))
    doc = report(radar)
    m = doc["metrics"]
    assert (m["sessions_in_window"], m["sessions_with_use"], m["opportunity_sessions"]) == (
        30,
        1,
        1,
    )
    assert m["taken_ratio"] is None and m["sessions_with_use_among_opportunity"] is None
    assert said(doc, "thin opportunity surface") == []
    assert "| of those, sessions that used the tool | n/a |" in written(radar)["md"]
    # The same store without the lost list is judged as before.
    store.db.execute("DELETE FROM session_message WHERE session_id = 'ses_lost' AND seq = 5")
    doc = report(radar)
    assert doc["metrics"]["taken_ratio"] == 0.0
    assert len(said(doc, "thin opportunity surface")) == 1


@pytest.mark.parametrize(
    ("glob", "browser", "opencode"),
    [
        ("browser_*", True, False),
        ("browser_navigate", True, False),
        ("*", True, True),
        ("*_search", True, True),
        ("b*", True, False),
        ("[a-c]rowser_x", True, False),
        ("open*", False, True),
        ("browser", False, False),
        ("browsers_*", False, False),
        ("widget_*", False, False),
        ("mcp__browser__*", False, False),
    ],
)
def test_which_globs_can_meet_a_name_of_opencodes_namespaces(glob, browser, opencode):
    assert (could_meet(glob, "browser_"), could_meet(glob, "opencode_")) == (browser, opencode)


def test_a_server_with_the_name_of_an_opencode_namespace_is_warned_about(radar, store):
    radar.tool("widget", pilot('match = ["browser_*"]\nexposed = ["mcp__browser__navigate"]'))
    calls = [inner("browser.navigate"), inner("browser.click"), inner("opencode.models")]
    session(store, "ses_a", execute(*calls))
    session(store, "ses_before", execute(*calls), at=T0 - 20 * DAY)
    doc = report(radar)
    [warning] = said(doc, "[WARN] widget: 2 call(s)")
    assert "`browser`" in warning and "`opencode`" not in warning
    assert "not told from opencode's own tools" in warning
    [finding] = said(doc, "zero measured use")
    assert CANNOT_TELL_USE in finding and [c for c in CONCLUSIONS if c in finding] == []
    assert doc["metrics"]["exposure"]["unused"] is None and verdicts(doc) == NOT_KNOWN


def test_an_entry_no_opencode_namespace_can_meet_is_not_warned_about_them(radar, store):
    radar.tool("widget", entry('match = ["widget_*"]\nexposed = ["mcp__widget__search"]'))
    session(store, "ses_a", execute(inner("browser.navigate"), inner("opencode.models")))
    doc = report(radar)
    assert said(doc, "not told from") == []
    assert doc["metrics"]["exposure"]["unused"] == ["search"]
    assert len(said(doc, "it is the finding")) == 1


def test_a_note_that_settles_nothing_does_not_call_the_zero_a_finding(radar, store):
    killed(store, "ses_a")
    for uses in ('match = ["w_*"]', 'match = ["mcp__w__*"]'):
        radar.tool("widget", entry(uses))
        [finding] = said(report(radar), "zero measured use")
        assert "the finding" not in finding and "none invoked" not in finding
        assert finding.startswith("[NOTE] widget: zero measured use that settles nothing")


def test_uses_that_were_seen_beside_a_lost_list_are_a_floor(radar, store):
    exposed = 'exposed = ["mcp__w__search", "mcp__w__fetch"]'
    radar.tool("widget", pilot(f'match = ["w_*"]\n{exposed}'))
    killed(store, "ses_a")
    session(store, "ses_b", execute(inner("w.search")))
    doc = report(radar)
    assert doc["metrics"]["invocations"] == 1 and doc["metrics"]["exposure"]["used"] == ["search"]
    assert doc["metrics"]["exposure"]["unused"] is None
    assert verdicts(doc) == NOT_KNOWN | {"min_invocations": "met"}


def test_only_lost_lists_of_the_window_and_of_the_session_itself_count(radar, store):
    radar.tool("widget", entry('match = ["w_*"]\nexposed = ["mcp__w__search"]'))
    killed(store, "ses_before", at=T0 - 20 * DAY)
    store.assistant("ses_before", 6, tool("read"), at=T0)
    boundary = json.dumps({"type": "before", "messageID": "msg_gone"})
    store.session("ses_fork", fork_session_id="ses_gone", fork_boundary=boundary)
    lost = tool("execute", "running", completed=None, metadata={})
    store.assistant("ses_fork", 5, lost, id="msg_copy_5")
    session(store, "ses_done", execute(failed=True), execute())
    doc = report(radar)
    assert said(doc, "`execute` call(s)") == []
    assert doc["metrics"]["exposure"]["unused"] == ["search"]


def test_a_use_that_was_seen_after_all_keeps_the_ratio(radar, store):
    """A server can be named so that its tools read like Claude Code's."""
    radar.tool("widget", entry('match = ["mcp__w__*"]\nopportunity_match = ["grep"]'))
    session(store, "ses_a", tool("grep"), tool("mcp__w__search"))
    m = report(radar)["metrics"]
    assert (m["invocations"], m["taken_ratio"]) == (1, 1.0)


def test_the_claude_path_keeps_its_ratio(radar):
    radar.tool("widget", entry('match = ["mcp__w__*"]\nopportunity_match = ["Bash"]'))
    radar.session("s1", [bash("t1", "2026-12-19T12:00:00.000Z", "make")])
    doc = radar.report("widget", *WINDOW)
    assert doc["metrics"]["taken_ratio"] == 0.0
    [finding] = said(doc, "zero measured use")
    assert "reading (1) is settled" in finding


def test_the_claude_path_keeps_its_note_on_occasions(radar):
    radar.tool("widget", entry('match = ["mcp__w__*"]\nopportunity_match = ["mcp__web__*"]'))
    radar.session("s1", [note("2026-12-19T12:00:00.000Z")])
    doc = radar.report("widget", *WINDOW)
    [finding] = said(doc, "zero measured use")
    assert finding.endswith("which points at reading (1): the occasion never arose.")
    assert said(doc, "opencode") == []


def test_the_warning_is_not_given_on_the_claude_path(radar):
    radar.tool("widget", entry('match = ["mcp__widget__*"]'))
    assert said(radar.report("widget", *WINDOW), "opencode") == []


def test_a_declared_surface_is_compared_with_opencodes_names(radar, store):
    """`<server>_<tool>` holds no mark of where the server's name ends."""
    exposed = '["mcp__w__search", "mcp__w__web_search", "mcp__w__fetch", "mcp__w__commit"]'
    radar.tool(
        "widget",
        entry(f'match = ["w_*"]\nmatch_command = ["pre_commit"]\nexposed = {exposed}'),
    )
    shell = tool("shell", input={"command": "pre_commit"})
    session(store, "ses_a", tool("w_web_search"), tool("w_fetch"), tool("w_other"), shell)
    exposure = report(radar)["metrics"]["exposure"]
    assert exposure["used"] == ["cmd:pre_commit", "fetch", "w_other", "web_search"]
    assert exposure["unused"] == ["commit", "search"]
    assert exposure["undeclared_used"] == ["cmd:pre_commit", "w_other"]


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
            ("--source", "opencode", "--reconcile"),
            2,
            "[FAIL] --reconcile cross-checks Claude Code transcripts only",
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
@pytest.mark.parametrize("which", ["widget", "--all"])
def test_what_is_refused(radar, which, args, code, line):
    radar.tool("widget", entry())
    done = radar.run(which, *WINDOW, *args)
    assert (done.returncode, done.stdout.splitlines()) == (code, [line])
    assert not (radar.root / "field").exists()


def test_an_empty_path_in_the_profile_is_none(radar):
    radar.tool("widget", entry())
    profile = radar.root / "environments" / "default.toml"
    profile.write_text(profile.read_text(encoding="utf-8") + 'opencode_db = ""\n', encoding="utf-8")
    done = radar.run("widget", *OPENCODE)
    assert done.returncode == 1 and "declares no [paths].opencode_db" in done.stdout


@pytest.mark.parametrize("which", ["widget", "--all"])
def test_a_store_the_reader_refuses_ends_the_command_with_its_line(radar, store, which):
    store.insert("migration", id="20270101000000_a_new_one", time_completed=T0)
    done = radar.run(which, *OPENCODE)
    assert done.returncode == 1 and done.stderr.count("Traceback") == 0
    assert done.stdout.splitlines() == [
        f"[FAIL] the opencode store at {radar.opencode_db} has unknown store migrations: "
        "20270101000000_a_new_one; this engine reads opencode 2.2.5's store"
    ]
    assert not (radar.root / "field").exists()


def test_a_name_with_half_a_character_is_still_reported(radar, store):
    session(store, "ses_a", tool("widget_\ud83d"))
    assert report(radar)["invocations"][0]["tool"] == "widget_?"
    assert "widget_?" in written(radar)["md"]


# ----------------------------------------------------------------- where the store is


def test_the_flag_goes_before_the_profile_and_needs_no_profile(radar, store):
    session(store, "ses_a", tool("read"))
    other = radar.opencode_store(radar.root / "other" / "opencode-dev.db")
    session(other, "ses_b", tool("read"), tool("read"))
    assert report(radar)["metrics"]["invocations"] == 1
    for args in ((), ("--env", "absent")):
        doc = report(radar, "--opencode-db", str(other.path), *args)
        assert doc["metrics"]["invocations"] == 2
        assert doc["source"]["store"] == other.path.as_posix()


def test_a_path_under_the_home_is_expanded_and_the_home_is_redacted(radar):
    """In both written files. What `--json` prints keeps the home, as for Claude Code."""
    radar.user_home = radar.root / "account"
    radar.write_environment()
    profile = radar.root / "environments" / "default.toml"
    path = 'opencode_db = "~/share/opencode.db"\n'
    profile.write_text(profile.read_text(encoding="utf-8") + path, encoding="utf-8")
    radar.tool("widget", entry())
    store = radar.opencode_store(radar.user_home / "share" / "opencode.db")
    session(store, "ses_a", tool("read"), directory=str(radar.user_home / "work"))
    session(store, "ses_odd", {"type": "a-new-item"})  # a finding that names the path
    doc = report(radar)
    assert doc["source"]["store"] == store.path.as_posix()
    files = written(radar)
    assert json.loads(files["json"])["source"]["store"] == "~/share/opencode.db"
    assert json.loads(files["json"])["metrics"]["slugs"] == [{"slug": "~-work", "invocations": 1}]
    assert "- store: `~/share/opencode.db`" in files["md"]
    home = radar.user_home
    slug = re.sub("[^A-Za-z0-9]", "-", str(home))
    for text in files.values():
        for spelling in (str(home), home.as_posix(), json.dumps(str(home))[1:-1], slug):
            assert spelling.lower() not in text.lower()


# -------------------------------------------------------------------------- the report


def shape(value: Any) -> Any:
    """The keys of a document, whatever its values."""
    return {k: shape(v) for k, v in value.items()} if isinstance(value, dict) else None


def test_the_document_is_the_claude_one_with_a_source(radar, store):
    radar.session("s1", [note("2026-12-19T12:00:00.000Z")])
    session(store, "ses_a", tool("read"))
    ours, theirs = report(radar), radar.report("widget", *WINDOW)
    source = ours.pop("source")
    assert shape(ours) == shape(theirs)
    assert ours["claude_home"] is None and "source" not in theirs
    assert source == {
        "kind": "opencode",
        "reader": "opencode-store/1",
        "store": radar.opencode_db.as_posix(),
        "read_at": source["read_at"],
        "store_versions": ["2.2.5"],
        "migrations": {"count": 59, "last": "20261030054400_job", "known_absent": 0},
        "sessions_in_progress": 0,
        "fork_copies_skipped": 0,
        "unknown_shapes": 0,
        "anomalies": 0,
        "claude_only_matchers": [],
    }
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", source["read_at"])


def test_every_field_of_source_is_documented():
    text = (REPO / "docs" / "concepts.md").read_text(encoding="utf-8")
    for key in (
        "kind reader store read_at store_versions migrations known_absent sessions_in_progress "
        "fork_copies_skipped unknown_shapes anomalies claude_only_matchers opencode_db"
    ).split():
        assert f"`{key}`" in text or f"].{key}`" in text, key


def test_the_report_is_written_apart_and_the_claude_one_is_left_alone(radar, store, tmp_path):
    radar.session("s1", [note("2026-12-19T12:00:00.000Z")])
    session(store, "ses_a", tool("read"))
    assert radar.run("widget", *WINDOW).returncode == 0
    folder = radar.root / "field" / "widget"
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    done = radar.run("widget", *OPENCODE)
    assert done.returncode == 0
    assert f"wrote {folder / 'opencode' / STEM}.json" in done.stdout
    assert {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()} == before
    assert sorted(p.name for p in (folder / "opencode").iterdir()) == [f"{STEM}.json", f"{STEM}.md"]
    assert radar.run("widget", *OPENCODE, "--out-dir", str(tmp_path / "out")).returncode == 0
    assert (tmp_path / "out" / "widget" / "opencode" / f"{STEM}.md").is_file()


def test_the_markdown_speaks_of_the_store(radar, store):
    # A home that does not hold the store, whose path is then written whole.
    radar.user_home = radar.root / "account"
    session(store, "ses_a", tool("read"))
    report(radar)
    md = written(radar)["md"]
    assert f"- store: `{radar.opencode_db.as_posix()}`" in md
    assert "| sessions in window | 1 |" in md and "opencode" in md
    for claude in ("claude_home", "transcript's", "byte prescan", "sidechain whose"):
        assert claude not in md, claude


def test_the_console_speaks_of_the_store(radar, store):
    session(store, "ses_a", tool("read"))
    session(store, "ses_old", tool("read"), at=T0 - 40 * DAY)
    out = radar.run("widget", *OPENCODE).stdout
    assert "widget: 1 invocations, 1/1 sessions with use" in out
    assert "read 1 of the store's 2 sessions" in out and "transcript" not in out


def test_no_text_of_a_session_gets_out(radar, store):
    """Not a prompt, an answer, a tool's input or output, a skill's body, a title, nor
    anything of the tables that hold credentials."""
    store.plant_credentials()
    store.session("ses_a", title=f"{PLANTED} title")
    store.message("ses_a", "user", 4, {"text": PLANTED, "time": {"created": T0}})
    output = {"content": [{"type": "text", "text": PLANTED}], "metadata": {"output": PLANTED}}
    calls = [
        tool("shell", input={"command": f"make {PLANTED}"}, **output),
        tool("skill", input={"id": "kit:anchor", "note": PLANTED}, **output),
        tool("read", "error", input={"path": PLANTED}, **output),
        execute(inner("widget.search", query=PLANTED), PLANTED, {"tool": 7, "x": PLANTED}),
        execute(inner(f"{PLANTED}.a.b"), {"tool": PLANTED, "status": PLANTED}),
        {"type": PLANTED},
    ]
    store.assistant("ses_a", 5, {"type": "text", "text": PLANTED}, *calls)
    store.message("ses_a", PLANTED, 6, f"{PLANTED} is no object")
    matchers = 'match = ["*"]\nmatch_command = ["make"]\nmatch_skill = ["*"]'
    radar.tool("widget", entry(matchers))
    done = radar.run("widget", *OPENCODE, "--json")
    assert json.loads(done.stdout)["metrics"]["invocations"] == 6
    console = radar.run("widget", *OPENCODE)
    for text in (
        done.stdout,
        done.stderr,
        console.stdout,
        console.stderr,
        *written(radar).values(),
    ):
        assert PLANTED not in text


def test_the_store_is_only_read(radar, store):
    session(store, "ses_a", tool("read"))
    before = {p.name: p.read_bytes() for p in radar.opencode_db.parent.iterdir()}
    report(radar)
    after = {p.name: p.read_bytes() for p in radar.opencode_db.parent.iterdir()}
    before.pop("opencode.db-shm"), after.pop("opencode.db-shm")  # SQLite's index of the log
    assert before == after


# ---------------------------------------------------------------------------- findings


def test_a_window_that_opens_before_the_store_does_is_said(radar, store):
    session(store, "ses_child", tool("read"), parent_id="ses_a", at=T0 - DAY)
    session(store, "ses_a", tool("read"))
    doc = report(radar)
    assert said(doc, "truncated by retention") == []
    [finding] = said(doc, "retention")
    assert finding.startswith("[NOTE] widget: ") and "2026-12-19" in finding
    assert doc["scan"]["oldest_record_by_head_scan"] == "2026-12-19"
    doc = radar.report("widget", "--source", "opencode", "--since", "2026-12-19", "--until", UNTIL)
    assert said(doc, "retention") == []


def test_what_the_reader_could_not_count_is_said(radar, store):
    store.session("ses_a", parent_id="ses_gone")
    store.message("ses_a", "assistant", 1, "no object")
    store.message("ses_a", "user", 2, "no object")
    store.message("ses_a", "a-new-type", 3, {})
    doc = report(radar)
    source = doc["source"]
    assert (source["unknown_shapes"], source["anomalies"]) == (1, 1)
    assert doc["scan"]["malformed_lines"] == 1
    path = radar.opencode_db
    assert len(said(doc, f"[WARN] the opencode store at {path} holds 1 value(s) of a shape")) == 1
    assert len(said(doc, f"[NOTE] the opencode store at {path} holds 2 message row(s)")) == 1
    assert len(said(doc, f"[NOTE] the opencode store at {path} holds 1 anomaly")) == 1
    assert said(doc, "transcript line") == []


def test_a_store_with_nothing_odd_says_nothing_of_itself(radar, store):
    session(store, "ses_a", tool("read"))
    assert said(report(radar), "the opencode store") == []


# --------------------------------------------------------------------------------- all


def but_the_clock(doc: dict[str, Any]) -> dict[str, Any]:
    doc["generated_at"] = doc["scan"]["wall_clock_s"] = doc["source"]["read_at"] = None
    return doc


def test_all_writes_the_reports_each_entry_gets_alone(radar, store):
    """Each over its own window, so what is said of the sessions read is of that window."""
    radar.tool("alpha", entry('match_command = ["make"]', name="alpha"))
    late = entry('match = ["mcp__beta__*"]', name="beta").replace(SINCE, "2026-12-21")
    radar.tool("beta", late)
    forked(store)
    make = tool("shell", input={"command": "make"})
    made = execute(inner("widget.search"), inner("widget.search", "error"))
    session(store, "ses_late", make, made, at=T0 + 3 * DAY, time_idle=None, version="2.2.4")
    killed(store, "ses_killed", version="2.2.4")
    done = radar.run("--all", "--source", "opencode", "--until", UNTIL)
    assert done.returncode == 0, done.stdout
    assert "3 entries with a matcher" in done.stdout
    stems = {"alpha": STEM, "beta": f"2026-12-21_{UNTIL}", "widget": STEM}
    shared = {t: json.loads(written(radar, s, t)["json"]) for t, s in stems.items()}
    facts = ("store_versions", "sessions_in_progress", "fork_copies_skipped")
    assert [shared["widget"]["source"][f] for f in facts] == [["2.2.4", "2.2.5"], 2, 1]
    lost = {t: len(said(doc, "`execute` call(s)")) for t, doc in shared.items()}
    assert lost == {"alpha": 0, "beta": 0, "widget": 1}
    assert [shared["beta"]["source"][f] for f in facts] == [["2.2.4"], 1, 0]
    for name, stem in stems.items():
        assert radar.run(name, "--source", "opencode", "--until", UNTIL).returncode == 0
        alone = json.loads(written(radar, stem, name)["json"])
        assert but_the_clock(alone) == but_the_clock(shared[name]), name


def test_all_with_json_names_where_the_reports_are(radar, store):
    done = radar.run("--all", "--json", *OPENCODE)
    assert done.returncode == 2 and "field/<tool>/opencode/*.json" in done.stdout


# -------------------------------------------------------------------------------- help


def test_the_help_names_opencodes_spelling(radar):
    text = " ".join(radar.run("--help").stdout.split())
    assert "--source {claude,opencode}" in text and "--opencode-db" in text
    assert "`skill` call's input.id" in text and "`shell`" in text
