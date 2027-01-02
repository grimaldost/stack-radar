"""A `match` glob that no list of inner calls can meet, beside a list that was lost.

The list of an `execute` call yields names of the form `<server>_<tool>` and no others, so a
glob such as `grep`, a tool of opencode's own, is met by no list, whatever it held. When every
glob is such a plain name, with no wildcard and no `_`, a lost list leaves the report as sure
as a written one. One glob that is not is enough to keep the care that is taken today.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import Radar
from opencode_fixture import T0, OpencodeStore, execute, inner, tool

WINDOW = ("--source", "opencode", "--since", "2026-12-10", "--until", "2026-12-31")
CRITERIA = "[pilot_exit]\nmin_sessions_with_use = 1\nmin_invocations = 1\n"
ENTRIES = {
    "of the use": (
        'match = ["grep"]\nexposed = ["grep"]\nopportunity_match_command = ["git"]',
        [tool("shell", input={"command": "git log"})],
    ),
    "of the occasion": (
        'match_command = ["make"]\nexposed = ["make"]\nopportunity_match = ["grep"]',
        [tool("grep")],
    ),
}
# What a list that was written could have held, a name without a server among them.
LISTS = {
    "nothing": [],
    "a server's tool": [inner("w.grep")],
    "functions of opencode's own": [inner("search"), inner("grep")],
}


@pytest.fixture
def store(radar: Radar) -> OpencodeStore:
    radar.write_environment(with_opencode=True)
    return radar.opencode_store()


def answers(radar: Radar) -> dict[str, Any]:
    doc = radar.report("widget", *WINDOW)
    m = doc["metrics"]
    return {
        "sessions_with_use_among_opportunity": m["sessions_with_use_among_opportunity"],
        "taken_ratio": m["taken_ratio"],
        "unused": m["exposure"]["unused"],
        "checks": [c["verdict"] for c in doc["checks"]],
        "warned": any("`execute` call(s)" in f for f in doc["findings"]),
        "cannot tell": any("cannot tell" in f for f in doc["findings"]),
    }


def declare(radar: Radar, telemetry: str) -> None:
    radar.tool(
        "widget",
        f'name = "widget"\nring = "pilot"\nartifact = "cli"\n\n'
        f'[telemetry]\nsince = "2026-12-10"\n{telemetry}\n{CRITERIA}',
    )


@pytest.mark.parametrize("held", LISTS)
@pytest.mark.parametrize("side", ENTRIES)
def test_a_lost_list_changes_no_answer_about_a_name_no_list_can_hold(radar, store, side, held):
    telemetry, calls = ENTRIES[side]
    declare(radar, telemetry)
    for id in ("ses_a", "ses_b"):
        store.session(id, time_created=T0, time_updated=T0, time_idle=T0 + 1)
    store.assistant("ses_a", 5, *calls)
    store.assistant("ses_b", 5, execute(*LISTS[held]))
    written = answers(radar)
    store.db.execute("DELETE FROM session_message WHERE session_id = 'ses_b'")
    store.assistant("ses_b", 5, tool("execute", "running", completed=None, metadata={}))
    assert answers(radar) == written


# The globs of one side, and whether a lost list leaves what they count known.
GLOBS = [
    (["grep"], True),
    (["grep", "read"], True),
    (["web-fetch"], True),
    (["grep", "w_*"], False),
    (["w_search"], False),
    (["*"], False),
    (["gre*"], False),
    (["gr?p"], False),
    (["gr[e]p"], False),
]


@pytest.mark.parametrize(("globs", "known"), GLOBS)
def test_which_globs_of_the_use_a_lost_list_unsettles(radar, store, globs, known):
    declare(radar, f"match = {json.dumps(globs)}\nopportunity_match_command = ['git']")
    store.session("ses_a", time_created=T0, time_updated=T0, time_idle=T0 + 1)
    lost = tool("execute", "running", completed=None, metadata={})
    # Every call here is under a name that only the widest globs meet, the lost one's too.
    store.assistant("ses_a", 5, tool("shell", input={"command": "git log"}), lost)
    said = answers(radar)
    assert said["warned"] != known
    assert said["taken_ratio"] == (0.0 if known else None)
    assert ("unevaluated" in said["checks"]) == (not known and globs != ["*"])


@pytest.mark.parametrize(("globs", "known"), GLOBS)
def test_which_globs_of_the_occasion_a_lost_list_unsettles(radar, store, globs, known):
    declare(radar, f"match_command = ['make']\nopportunity_match = {json.dumps(globs)}")
    store.session("ses_a", time_created=T0, time_updated=T0, time_idle=T0 + 1)
    store.assistant("ses_a", 5, tool("execute", "running", completed=None, metadata={}))
    said = answers(radar)
    assert said["warned"] != known
    assert said["sessions_with_use_among_opportunity"] == (0 if known else None)
    if globs != ["*"]:  # which meets the `execute` call itself, so an occasion was seen
        assert said["cannot tell"] != known


def test_a_plain_name_of_claudes_stays_unknown(radar, store):
    """It is unknown for another reason: no tool of opencode has that name."""
    declare(radar, 'match = ["NotebookEdit"]\nopportunity_match_command = ["git"]')
    store.session("ses_a", time_created=T0, time_updated=T0, time_idle=T0 + 1)
    lost = tool("execute", "running", completed=None, metadata={})
    store.assistant("ses_a", 5, tool("shell", input={"command": "git log"}), lost)
    said = answers(radar)
    assert said["taken_ratio"] is None and set(said["checks"]) == {"unevaluated"}
    assert said["cannot tell"]
