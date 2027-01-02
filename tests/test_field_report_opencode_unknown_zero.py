"""When a zero of `radar field --source opencode` is known, and when it is not.

An `execute` call whose process was killed has no list of the tools its code called. Such a
list could only have held MCP tools, as `<server>_<tool>`, so its loss unsettles what a
`match` or `opportunity_match` glob counts and nothing that a command or a skill matcher
counts. Two errors are possible, and a guard against one can cause the other: to say that a
tool was not used, or an occasion not taken, when that is not known; and to say that it is
not known when no list could have changed it.

The tables below hold the answer for each combination, as the section "When a zero is not
known" of docs/concepts.md gives it.
"""

from __future__ import annotations

from typing import Any, NamedTuple

import pytest
from conftest import Radar
from opencode_fixture import T0, OpencodeStore, execute, inner, tool

DAY = 86_400_000
WINDOW = ("--source", "opencode", "--since", "2026-12-10", "--until", "2026-12-31")
STEM = "2026-12-10_2026-12-31"


def declare(radar: Radar, telemetry: str, criteria: str) -> None:
    radar.tool(
        "widget",
        f'name = "widget"\nring = "pilot"\nartifact = "cli"\n\n'
        f'[telemetry]\nsince = "2026-12-10"\n{telemetry}\n[pilot_exit]\n{criteria}\n',
    )


@pytest.fixture
def store(radar: Radar) -> OpencodeStore:
    radar.write_environment(with_opencode=True)
    return radar.opencode_store()


def lost(at: int = T0) -> dict[str, Any]:
    """An `execute` call whose process was killed: the list of its calls was never written."""
    return tool("execute", "running", created=at, completed=None, metadata={})


def session(store: OpencodeStore, id: str, *calls: dict[str, Any], at: int = T0) -> None:
    store.session(id, time_created=at, time_updated=at, time_idle=at + 1)
    store.assistant(id, 5, *calls, at=at)


def report(radar: Radar) -> dict[str, Any]:
    return radar.report("widget", *WINDOW)


def markdown(radar: Radar) -> str:
    path = radar.root / "field" / "widget" / "opencode" / f"{STEM}.md"
    return path.read_text(encoding="utf-8")


def shell(command: str) -> dict[str, Any]:
    return tool("shell", input={"command": command})


def skill(id: str) -> dict[str, Any]:
    return tool("skill", input={"id": id})


def verdicts(doc: dict[str, Any]) -> dict[str, str]:
    return {c["check"]: c["verdict"] for c in doc["checks"]}


def warned_of_lost_lists(doc: dict[str, Any]) -> bool:
    return any(f.startswith("[WARN]") and "`execute` call(s)" in f for f in doc["findings"])


def zero_note(doc: dict[str, Any]) -> str:
    """The one finding that says what the absence of any use means, or ''."""
    notes = [f for f in doc["findings"] if "zero measured use" in f]
    assert len(notes) <= 1
    return notes[0] if notes else ""


class Answer(NamedTuple):
    opportunity_sessions: int
    took: int | None  # sessions_with_use_among_opportunity
    ratio: float | None
    unused: list[str] | None  # without the `cmd:` or `skill:` of a command or a skill
    sessions: str  # the verdict of min_sessions_with_use = 1
    invocations: str  # the verdict of min_invocations = 2


def answer(doc: dict[str, Any]) -> Answer:
    m, v = doc["metrics"], verdicts(doc)
    unused = m["exposure"]["unused"]
    return Answer(
        m["opportunity_sessions"],
        m["sessions_with_use_among_opportunity"],
        m["taken_ratio"],
        None if unused is None else [name.split(":")[-1] for name in unused],
        v["min_sessions_with_use"],
        v["min_invocations"],
    )


CRITERIA = "min_sessions_with_use = 1\nmin_invocations = 2"
# The list is lost nowhere, in the session that had the occasion, or in another.
LOST = ["nowhere", "the same session", "another session"]


def fill(
    store: OpencodeStore,
    occasion: dict[str, Any] | None,
    use: dict[str, Any] | None,
    used_in: str | None,
    lost_in: str,
) -> None:
    """Session A, where the occasion arises if it does, and session B, which had none."""
    a = [c for c in (occasion, use if used_in == "A" else None) if c]
    b = [use] if use and used_in == "B" else []
    session(store, "ses_a", tool("read"), *a, *([lost()] if lost_in == LOST[1] else []))
    session(store, "ses_b", tool("read"), *b)
    if lost_in == LOST[2]:
        session(store, "ses_lost", lost())


# ------------------------------------------------------------- the matchers of the use

USES = {
    "name": ('match = ["w_*"]\nexposed = ["mcp__w__make"]', lambda: execute(inner("w.make"))),
    "command": ('match_command = ["make"]\nexposed = ["cmd:make"]', lambda: shell("make all")),
    "skill": ('match_skill = ["make"]\nexposed = ["skill:make"]', lambda: skill("make")),
}
NOT, MET, OPEN = "NOT met", "met", "unevaluated"
# (an occasion arose in A, the use was seen in) -> what to say when every use would have been
# seen, and when one may be among the calls of a lost list.
USE_TABLE = {
    (False, None): (
        Answer(0, 0, None, ["make"], NOT, NOT),
        Answer(0, None, None, None, OPEN, OPEN),
    ),
    (False, "B"): (Answer(0, 0, None, [], MET, NOT), Answer(0, None, None, None, MET, OPEN)),
    (True, None): (Answer(1, 0, 0.0, ["make"], NOT, NOT), Answer(1, None, None, None, OPEN, OPEN)),
    (True, "B"): (Answer(1, 0, 0.0, [], MET, NOT), Answer(1, None, None, None, MET, OPEN)),
    (True, "A"): (Answer(1, 1, 1.0, [], MET, NOT), Answer(1, None, None, None, MET, OPEN)),
}


@pytest.mark.parametrize("lost_in", LOST)
@pytest.mark.parametrize(("arose", "used_in"), USE_TABLE)
@pytest.mark.parametrize("kind", USES)
def test_what_is_said_of_the_use(radar, store, kind, arose, used_in, lost_in):
    """The occasion is a command, so whether it arose is always known."""
    matchers, call = USES[kind]
    declare(radar, f'{matchers}\nopportunity_match_command = ["git"]', CRITERIA)
    fill(store, shell("git log") if arose else None, call(), used_in, lost_in)
    doc = report(radar)
    unknown = kind == "name" and lost_in != "nowhere"
    assert answer(doc) == USE_TABLE[arose, used_in][unknown]
    assert warned_of_lost_lists(doc) == unknown
    assert any("not met" in f for f in doc["findings"]) == (not unknown)
    note = zero_note(doc)
    assert bool(note) == (used_in is None)
    assert ("cannot tell" in note) == (unknown and used_in is None)


# -------------------------------------------------------- the matchers of the occasion

OCCASIONS = {
    "name": ('opportunity_match = ["web_*"]', lambda: execute(inner("web.search"))),
    "command": ('opportunity_match_command = ["git"]', lambda: shell("git log")),
    "skill": ('opportunity_match_skill = ["kit:*"]', lambda: skill("kit:start")),
}


@pytest.mark.parametrize("lost_in", ["nowhere", "another session"])
@pytest.mark.parametrize(("arose", "used_in"), USE_TABLE)
@pytest.mark.parametrize("kind", OCCASIONS)
def test_what_is_said_of_the_occasion(radar, store, kind, arose, used_in, lost_in):
    """The use is a command, so what is said of the use alone always stands."""
    matchers, call = OCCASIONS[kind]
    declare(radar, f"{USES['command'][0]}\n{matchers}", CRITERIA)
    fill(store, call() if arose else None, shell("make all"), used_in, lost_in)
    doc = report(radar)
    unknown = kind == "name" and lost_in != "nowhere"
    known = USE_TABLE[arose, used_in][False]
    assert answer(doc) == (known._replace(took=None, ratio=None) if unknown else known)
    assert warned_of_lost_lists(doc) == unknown
    # Only an occasion that was not seen can have been missed.
    missed = unknown and not arose
    assert ("cannot tell whether an occasion arose" in markdown(radar)) == missed
    assert ("cannot tell" in zero_note(doc)) == (missed and used_in is None)


# ----------------------------------------------------------- the two cases as reported


@pytest.mark.parametrize("seen_elsewhere", [True, False])
def test_an_occasion_in_the_session_of_the_lost_list_is_not_said_to_be_missed(
    radar, store, seen_elsewhere
):
    """A use in another session says nothing of the one whose calls are not known."""
    declare(radar, 'match = ["w_*"]\nopportunity_match = ["grep"]', CRITERIA)
    session(store, "ses_a", tool("grep"), lost())
    if seen_elsewhere:
        session(store, "ses_b", execute(inner("w.search")))
    m = report(radar)["metrics"]
    assert (m["sessions_with_use"], m["opportunity_sessions"]) == (int(seen_elsewhere), 1)
    assert (m["sessions_with_use_among_opportunity"], m["taken_ratio"]) == (None, None)
    assert "0/1 (0%)" not in markdown(radar).split("## Per-tool")[0].split("opportunity |")[1]


@pytest.mark.parametrize(
    "occasion", ["", 'opportunity_match_command = ["git"]', 'opportunity_match_skill = ["kit:*"]']
)
@pytest.mark.parametrize("kind", ["command", "skill"])
def test_a_lost_list_changes_no_answer_that_rests_on_commands_and_skills(
    radar, store, kind, occasion
):
    declare(radar, f"{USES[kind][0]}\n{occasion}", CRITERIA)
    session(store, "ses_a", tool("read"))
    session(store, "ses_b", execute())
    before = report(radar)
    store.db.execute("DELETE FROM session_message WHERE session_id = 'ses_b'")
    store.assistant("ses_b", 5, lost())
    after = report(radar)
    assert after["metrics"] == before["metrics"] and after["checks"] == before["checks"]
    assert after["findings"] == before["findings"]
    assert set(verdicts(after).values()) == {NOT}


# -------------------------------------------------------------------------- neighbours


@pytest.mark.parametrize("other", ["command", "skill"])
def test_a_name_beside_a_command_or_a_skill_can_still_be_in_a_lost_list(radar, store, other):
    """One matcher that a list cannot meet does not vouch for the one it can."""
    extra = USES[other][0].split("\n")[0]
    exposed = 'exposed = ["mcp__w__search", "make"]'
    occasion = 'opportunity_match_command = ["git"]'
    declare(radar, f'match = ["w_*"]\n{extra}\n{exposed}\n{occasion}', CRITERIA)
    session(store, "ses_a", shell("git log"), lost())
    session(store, "ses_b", USES[other][1]())
    assert answer(report(radar)) == Answer(1, None, None, None, MET, OPEN)


@pytest.mark.parametrize(("kind", "flags"), [("name", 0), ("command", 1), ("skill", 1)])
def test_a_rare_use_is_flagged_when_every_use_was_seen(radar, store, kind, flags):
    declare(radar, USES[kind][0], CRITERIA)
    session(store, "ses_used", USES[kind][1]())
    session(store, "ses_lost", lost())
    for i in range(28):
        session(store, f"ses_{i}", tool("read"))
    doc = report(radar)
    assert sum("thin opportunity surface" in f for f in doc["findings"]) == flags


@pytest.mark.parametrize(
    ("kind", "verdict"), [("name", OPEN), ("command", "met"), ("skill", "met")]
)
def test_a_maximum_rate_is_judged_when_every_call_was_seen(radar, store, kind, verdict):
    declare(radar, USES[kind][0], "max_error_rate = 0.5")
    session(store, "ses_used", USES[kind][1]())
    session(store, "ses_lost", lost())
    assert verdicts(report(radar)) == {"max_error_rate": verdict}


def test_a_list_lost_before_the_window_unsettles_nothing_in_it(radar, store):
    declare(radar, f'{USES["name"][0]}\nopportunity_match_command = ["git"]', CRITERIA)
    session(store, "ses_old", lost(T0 - 20 * DAY), at=T0 - 20 * DAY)
    session(store, "ses_a", shell("git log"))
    assert answer(report(radar)) == Answer(1, 0, 0.0, ["make"], NOT, NOT)


def test_an_empty_list_is_a_list(radar, store):
    """The code ran to its end and called nothing: that is known."""
    declare(radar, f'{USES["name"][0]}\nopportunity_match_command = ["git"]', CRITERIA)
    session(store, "ses_a", shell("git log"), execute())
    assert answer(report(radar)) == Answer(1, 0, 0.0, ["make"], NOT, NOT)
