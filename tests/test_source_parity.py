"""The reports made from Claude Code transcripts, held to golden files byte by byte.

THE CONTRACT. `radar field` and `radar economics` read their transcripts through a source
object. Whatever moves behind that object, the documents written for Claude Code stay the
same bytes: another tool parses the field report, and a reader compares one window's
report with the last.

THE GOLDEN FILES are `tests/data/golden/claude/<scenario>.json` and `<scenario>.md`: one
scenario, one document as the engine writes it, beside its Markdown. A scenario is a
miniature catalogue with its transcripts and one command line. Every one pins `--since`
and `--until`, because the default end of a window is today, and none has a pilot with
`review_after_days`, whose check reads the date.

THE NORMALISATION is `normalise`, applied to both sides. It covers the values that read
the wall clock and the temporary root the scenario ran in, and nothing else. That the list
is complete is shown by running every scenario in two roots: one outside the engine's
home, and one under it, where the home redaction rewrites the root before it is written.

TO WRITE THE FILES AGAIN, from the engine that is the reference and in a commit of their
own, never in the commit they judge:

    RADAR_ENGINE_SRC=<reference checkout>/src \\
        uv run python tests/test_source_parity.py tests/data/golden/claude
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import NamedTuple

import pytest
from conftest import Radar, bash, note, tool_result, tool_use

GOLDEN = Path(__file__).resolve().parent / "data" / "golden" / "claude"

SINCE, UNTIL = "2026-08-01", "2026-08-31"
WINDOW = ("--since", SINCE, "--until", UNTIL)


# ----------------------------------------------------------------------- normalisation

# Each value that reads the wall clock, by the line or phrase that carries it, and the
# fixed value of the same type it becomes. The JSON patterns include the indentation, so
# `reconcile.generated_at`, which is the table's own date and not a clock read, is kept.
CLOCK_READS = (
    (r'(?m)^(  "generated_at": )"[^"]*"', r'\1"2000-01-01T00:00:00+00:00"'),
    (r'(?m)^(    "wall_clock_s": )[\d.]+', r"\g<1>0.0"),
    (r"(skipped; )[\d.]+(s wall clock)", r"\g<1>0.0\2"),
    (r'(?m)^(    "age_hours": )[\d.]+', r"\g<1>0.0"),
    (r'(?m)^(    "age_days": )\d+', r"\g<1>0"),
    (r"(derived )[\d.]+(h ago)", r"\g<1>0.0\2"),
    (r"(\()[\d.]+(h ago\))", r"\g<1>0.0\2"),
)


def root_spellings(root: PurePath, home: PurePath) -> list[str]:
    """Every way a report spells `root`, longest first: native, with forward slashes and
    JSON-escaped, and the same three as the home redaction leaves them when it is under
    `home`: `~` and the path below the home."""
    native = [str(root), root.as_posix()]
    if root.is_relative_to(home):
        below = root.relative_to(home)
        native += [str(type(root)("~") / below), f"~/{below.as_posix()}"]
    spelled = {*native, *(json.dumps(s)[1:-1] for s in native)}
    return sorted(spelled, key=lambda s: (-len(s), s))


def normalise(text: str, root: PurePath, home: PurePath) -> str:
    """`text` with its clock reads fixed and `root` written `<tmp>`, the separators of the
    path after it made forward slashes."""
    for pattern, fixed in CLOCK_READS:
        text = re.sub(pattern, fixed, text)
    for spelling in root_spellings(root, home):
        text = re.sub(
            re.escape(spelling) + r"([^\s\"'`<>|]*)",
            lambda m: "<tmp>" + re.sub(r"\\+", "/", m.group(1)),
            text,
        )
    return text


# --------------------------------------------------------------------------- scenarios


def epoch(day: str) -> float:
    """Midday UTC on `day`, as an mtime."""
    d = dt.date.fromisoformat(day)
    return dt.datetime(d.year, d.month, d.day, 12, tzinfo=dt.UTC).timestamp()


def entry(name: str, telemetry: str, *, ring: str = "adopt", extra: str = "") -> str:
    return (
        f'name = "{name}"\nring = "{ring}"\nartifact = "cli"\n\n'
        f'[telemetry]\nsince = "{SINCE}"\n{telemetry}\n{extra}'
    )


def table_row(at: str, tool: str, **fields: object) -> dict:
    """One row of an invocation table (invocation table format, version 1)."""
    return {"timestamp": at, "tool": tool, "first_seen": True, **fields}


def single(radar: Radar) -> None:
    """One pilot with every matcher kind: errors, latencies, an unresolved call, a
    malformed line, exit criteria met and not met, and a declared exposed surface."""
    radar.tool(
        "widget",
        entry(
            "widget",
            'match = ["mcp__widget__*"]\nmatch_skill = ["widget:*"]\n'
            'match_command = ["widget-cli"]\n'
            'exposed = ["mcp__widget__search", "mcp__widget__fetch"]\n'
            'also_runs_in = ["a git hook"]',
            ring="pilot",
            extra=(
                '\n[pilot_exit]\nadopt_if = "used somewhere"\ndecline_if = "used nowhere"\n'
                "min_sessions_with_use = 5\nmin_invocations = 2\nmax_error_rate = 0.9\n"
                '\n[[history]]\ndate = "2026-08-01"\nring = "pilot"\nreason = "r"\n'
                'evidence = "e"\n'
            ),
        ),
    )
    path = radar.session(
        "s1",
        [
            note("2026-07-30T09:00:00.000Z"),
            bash("t1", "2026-08-05T10:00:00.000Z", "uv run widget-cli check ."),
            tool_result("t1", "2026-08-05T10:00:01.500Z"),
            bash("t2", "2026-08-05T10:01:00.000Z", "python -m widget_cli format ."),
            tool_result("t2", "2026-08-05T10:01:00.250Z", is_error=True),
            tool_use("t3", "Skill", "2026-08-05T10:02:00.000Z", skill="widget:setup"),
            tool_result("t3", "2026-08-05T10:02:03.000Z"),
            tool_use("t4", "Skill", "2026-08-05T10:03:00.000Z", skill="other:setup"),
        ],
        mtime=epoch("2026-08-05"),
    )
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write('{"type":"user","note":"widget-cli\n')
    radar.session(
        "s2",
        [
            tool_use("t5", "mcp__widget__search", "2026-08-06T10:00:00.000Z", q="x"),
            tool_result("t5", "2026-08-06T10:00:02.000Z"),
            tool_use("t6", "mcp__widget__other", "2026-08-06T10:01:00.000Z", q="y"),
        ],
        slug="C--Users-x-Documents-q",
        mtime=epoch("2026-08-06"),
    )


def powershell(radar: Radar) -> None:
    """The same command glob matched in a PowerShell call and in a Bash call."""
    radar.tool("widget", entry("widget", 'match_command = ["widget-cli"]'))
    radar.session(
        "s1",
        [
            note("2026-08-01T09:00:00.000Z"),
            tool_use(
                "t1", "PowerShell", "2026-08-05T10:00:00.000Z", command="uv run widget-cli check ."
            ),
            tool_result("t1", "2026-08-05T10:00:01.000Z"),
            bash("t2", "2026-08-05T10:01:00.000Z", "widget-cli format ."),
            tool_result("t2", "2026-08-05T10:01:02.000Z"),
        ],
        mtime=epoch("2026-08-05"),
    )


def sidechain(radar: Radar) -> None:
    """Calls made by subagents: one session with a main transcript, one without."""
    radar.tool("widget", entry("widget", 'match_command = ["widget-cli"]'))
    radar.session(
        "s1",
        [
            note("2026-08-01T09:00:00.000Z"),
            bash("t1", "2026-08-05T10:00:00.000Z", "widget-cli check ."),
            tool_result("t1", "2026-08-05T10:00:01.000Z"),
        ],
        mtime=epoch("2026-08-05"),
    )
    radar.session(
        "s1",
        [
            bash("t2", "2026-08-05T10:30:00.000Z", "widget-cli check tests"),
            tool_result("t2", "2026-08-05T10:30:04.000Z"),
        ],
        sub="subagents/agent-a.jsonl",
        mtime=epoch("2026-08-05"),
    )
    radar.session(
        "s2-parent-gone",
        [bash("t3", "2026-08-07T10:00:00.000Z", "widget-cli check docs")],
        sub="subagents/workflows/wf_1/agent-b.jsonl",
        mtime=epoch("2026-08-07"),
    )


def replay(radar: Radar) -> None:
    """A resumed session that carries the calls of the session it continues."""
    radar.tool("widget", entry("widget", 'match_command = ["widget-cli"]'))
    first = [
        note("2026-08-01T09:00:00.000Z"),
        bash("t1", "2026-08-05T10:00:00.000Z", "widget-cli check ."),
        tool_result("t1", "2026-08-05T10:00:01.000Z"),
    ]
    radar.session("a-original", first, mtime=epoch("2026-08-05"))
    radar.session(
        "b-resumed",
        [
            note("2026-08-06T09:00:00.000Z", "resumed"),
            *first,
            bash("t2", "2026-08-06T10:00:00.000Z", "widget-cli format ."),
            tool_result("t2", "2026-08-06T10:00:03.000Z"),
        ],
        mtime=epoch("2026-08-06"),
    )


def opportunity(radar: Radar) -> None:
    """Every kind of opportunity matcher, taken once and passed up twice; and a cross-check
    asked for against a table that was never derived, whose finding names the path."""
    radar.write_environment(with_index=True)
    radar.tool(
        "widget",
        entry(
            "widget",
            'match = ["mcp__widget__*"]\nopportunity_match = ["WebFetch"]\n'
            'opportunity_match_skill = ["web:*"]\nopportunity_match_command = ["curl"]',
        ),
    )
    radar.session(
        "s1-took-it",
        [
            note("2026-08-01T09:00:00.000Z"),
            tool_use("t1", "WebFetch", "2026-08-05T10:00:00.000Z", url="https://example.invalid"),
            tool_use("t2", "mcp__widget__fetch", "2026-08-05T10:01:00.000Z", q="x"),
            tool_result("t2", "2026-08-05T10:01:01.000Z"),
        ],
        mtime=epoch("2026-08-05"),
    )
    radar.session(
        "s2-shell",
        [bash("t3", "2026-08-06T10:00:00.000Z", "curl https://example.invalid | head")],
        mtime=epoch("2026-08-06"),
    )
    radar.session(
        "s3-skill",
        [tool_use("t4", "Skill", "2026-08-07T10:00:00.000Z", skill="web:read")],
        mtime=epoch("2026-08-07"),
    )


def reconcile(radar: Radar) -> None:
    """A second table that agrees on each matcher kind, up to the time it was derived."""
    radar.write_environment(with_index=True)
    radar.index_rows(
        [
            table_row("2026-08-05T10:00:00.000Z", "Bash", exe=["uv", "widget-cli"]),
            table_row("2026-08-05T10:01:00.000Z", "Skill", skill="widget:setup"),
            table_row("2026-08-05T10:02:00.000Z", "mcp__widget__search"),
        ],
        generated_at="2026-08-20T00:00:00Z",
    )
    radar.tool(
        "widget",
        entry(
            "widget",
            'match = ["mcp__widget__*"]\nmatch_skill = ["widget:*"]\n'
            'match_command = ["widget-cli"]',
        ),
    )
    radar.session(
        "s1",
        [
            note("2026-08-01T09:00:00.000Z"),
            bash("t1", "2026-08-05T10:00:00.000Z", "uv run widget-cli check ."),
            tool_result("t1", "2026-08-05T10:00:01.000Z"),
            tool_use("t2", "Skill", "2026-08-05T10:01:00.000Z", skill="widget:setup"),
            tool_result("t2", "2026-08-05T10:01:01.000Z"),
            tool_use("t3", "mcp__widget__search", "2026-08-05T10:02:00.000Z", q="x"),
            tool_result("t3", "2026-08-05T10:02:01.000Z"),
            bash("t4", "2026-08-25T10:00:00.000Z", "widget-cli check ."),
            tool_result("t4", "2026-08-25T10:00:01.000Z"),
        ],
        mtime=epoch("2026-08-25"),
    )


def retention(radar: Radar) -> None:
    """The oldest record starts after the window does; beside it, a transcript dated by
    its mtime alone and one whose mtime is in the window while its records are not."""
    radar.tool("widget", entry("widget", 'match_command = ["widget-cli"]'))
    radar.session(
        "s1",
        [
            note("2026-08-14T09:00:00.000Z", "resumed"),
            note("2026-08-10T08:00:00.000Z", "replayed from the earlier session"),
            bash("t1", "2026-08-14T10:00:00.000Z", "widget-cli check ."),
            tool_result("t1", "2026-08-14T10:00:01.000Z"),
        ],
        mtime=epoch("2026-08-14"),
    )
    radar.session(
        "s2-undated",
        [{"type": "user", "message": {"role": "user", "content": []}}],
        mtime=epoch("2026-08-15"),
    )
    radar.session(
        "s3-later",
        [note("2026-09-10T09:00:00.000Z"), note("2026-09-10T10:00:00.000Z")],
        mtime=epoch("2026-08-20"),
    )


# The home of the redaction scenario. It is a spelling and not a folder: nothing reads it.
OWN_HOME = Path("C:/Users/user")


def redaction(radar: Radar) -> None:
    """The home, another machine's declared home and a machine-local entry's name, each
    in a project folder's name, and the home once more as a path."""
    radar.user_home = OWN_HOME
    radar.tool(
        "widget",
        entry(
            "widget",
            f'match_command = ["widget-cli"]\nalso_runs_in = ["{OWN_HOME.as_posix()}/bin/nightly"]',
        ),
    )
    local = radar.root / "tools.local"
    local.mkdir()
    (local / "hushed.toml").write_text(
        'name = "hushed"\nring = "own"\nartifact = "cli"\nredact_as = "scoped-one"\n',
        encoding="utf-8",
    )
    (radar.root / "redact.local.toml").write_text('homes = ["/home/user"]\n', encoding="utf-8")
    slugs = ("C--Users-user-Documents-p", "-home-user-work-q", "D--work-hushed")
    for i, slug in enumerate(slugs, start=1):
        day = f"2026-08-0{i}"
        radar.session(
            f"s{i}",
            [
                bash(f"t{i}", f"{day}T10:00:00.000Z", "widget-cli check ."),
                tool_result(f"t{i}", f"{day}T10:00:01.000Z"),
            ],
            slug=slug,
            mtime=epoch(day),
        )


def board(radar: Radar) -> None:
    """Three entries read in one pass over the same transcripts, each by another matcher."""
    radar.tool("alpha", entry("alpha", 'match_command = ["alpha"]'))
    radar.tool("beta", entry("beta", 'match_skill = ["beta:*"]', ring="own"))
    radar.tool("gamma", entry("gamma", 'match = ["*__search"]'))
    radar.session(
        "s1",
        [
            note("2026-08-01T09:00:00.000Z"),
            bash("t1", "2026-08-05T10:00:00.000Z", "uv run alpha check ."),
            tool_result("t1", "2026-08-05T10:00:01.000Z"),
            tool_use("t2", "Skill", "2026-08-05T10:01:00.000Z", skill="beta:setup"),
            tool_result("t2", "2026-08-05T10:01:01.000Z", is_error=True),
        ],
        mtime=epoch("2026-08-05"),
    )
    path = radar.session(
        "s2",
        [
            tool_use("t3", "mcp__gamma__search", "2026-08-06T10:00:00.000Z", q="alpha"),
            tool_result("t3", "2026-08-06T10:00:02.000Z"),
        ],
        mtime=epoch("2026-08-06"),
    )
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write('{"type":"user","note":"alpha\n')


def assistant(msg_id: str, ts: str, model: str = "model-a", **usage: object) -> dict:
    """One assistant record carrying `usage`, as transcripts write it."""
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "id": msg_id,
            "model": model,
            "role": "assistant",
            "content": [{"type": "text", "text": "message content"}],
            "usage": usage,
        },
    }


def tokens(radar: Radar) -> None:
    """Turns of two models in a main transcript, a sidechain and a second session: a
    streamed message, a cache re-creation after a long gap, cache creation with and without
    a breakdown, turns that lack a field, a malformed line, an undated record, and a
    transcript last written before the window."""
    path = radar.session(
        "s1",
        [
            assistant("m1", "2026-08-05T10:00:00Z", input_tokens=100, output_tokens=10),
            assistant("m1", "2026-08-05T10:00:02Z", input_tokens=100, output_tokens=50),
            assistant(
                "m2",
                "2026-08-05T10:01:00Z",
                input_tokens=10,
                cache_creation_input_tokens=40,
                cache_read_input_tokens=100,
                output_tokens=7,
                output_tokens_details={"thinking_tokens": 3},
                cache_creation={"ephemeral_5m_input_tokens": 40, "ephemeral_1h_input_tokens": 0},
            ),
            assistant(
                "m3",
                "2026-08-05T10:20:00Z",
                "model-b",
                input_tokens=5,
                cache_creation_input_tokens=140,
                cache_read_input_tokens=0,
                output_tokens=9,
            ),
            assistant("m4", "2026-09-01T00:00:00Z", input_tokens=1000, output_tokens=1000),
            {**assistant("m5", "", input_tokens=1, output_tokens=1), "timestamp": None},
        ],
        mtime=epoch("2026-09-01"),
    )
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write('{"type":"assistant","message":{"usage":\n')
    radar.session(
        "s1",
        [assistant("a1", "2026-08-05T10:05:00Z", input_tokens=20, output_tokens=5)],
        sub="subagents/agent-a.jsonl",
        mtime=epoch("2026-08-05"),
    )
    radar.session(
        "s2",
        [assistant("m6", "2026-08-06T10:00:00Z", "model-b", input_tokens=30, output_tokens=6)],
        mtime=epoch("2026-08-06"),
    )
    radar.session("s3-empty", [note("2026-08-07T10:00:00Z")], mtime=epoch("2026-08-07"))
    radar.session(
        "s4-before",
        [assistant("m7", "2026-07-01T10:00:00Z", input_tokens=1, output_tokens=1)],
        mtime=epoch("2026-07-01"),
    )


class Scenario(NamedTuple):
    """A catalogue, the command run on it, and where the report it is held to is written
    (None for the economics verb, which writes nothing and prints each form)."""

    build: Callable[[Radar], None]
    args: tuple[str, ...]
    report: str | None


FIELD = f"field/widget/{SINCE}_{UNTIL}"

SCENARIOS = {
    "field-single": Scenario(single, ("widget", *WINDOW), FIELD),
    "field-powershell": Scenario(powershell, ("widget", *WINDOW), FIELD),
    "field-sidechain": Scenario(sidechain, ("widget", *WINDOW), FIELD),
    "field-replay": Scenario(replay, ("widget", *WINDOW), FIELD),
    "field-opportunity": Scenario(opportunity, ("widget", "--reconcile", *WINDOW), FIELD),
    "field-reconcile": Scenario(reconcile, ("widget", "--reconcile", *WINDOW), FIELD),
    "field-retention": Scenario(retention, ("widget", *WINDOW), FIELD),
    "field-redaction": Scenario(redaction, ("widget", *WINDOW), FIELD),
    "field-probe": Scenario(
        single, ("widget", "--match", "mcp__*__search", *WINDOW), f"{FIELD}-probe"
    ),
    "field-all-alpha": Scenario(board, ("--all", *WINDOW), f"field/alpha/{SINCE}_{UNTIL}"),
    "field-all-beta": Scenario(board, ("--all", *WINDOW), f"field/beta/{SINCE}_{UNTIL}"),
    "field-all-gamma": Scenario(board, ("--all", *WINDOW), f"field/gamma/{SINCE}_{UNTIL}"),
    "economics": Scenario(tokens, WINDOW, None),
}

# Where a scenario runs, as (its root, the engine's home), under one temporary directory.
PLACES = {
    "outside-the-home": ("one/radar", "elsewhere"),
    "under-the-home": ("account/work/radar", "account"),
}


class Run(NamedTuple):
    """One scenario's documents as the engine wrote them, by file suffix, and the root and
    home `normalise` needs to read them."""

    documents: dict[str, str]
    root: Path
    home: Path


def run_scenario(name: str, base: Path, place: str) -> Run:
    """A scenario that sets a home of its own keeps it; the others get the place's."""
    build, args, report = SCENARIOS[name]
    root, home = (base / p for p in PLACES[place])
    home.mkdir(parents=True, exist_ok=True)
    radar = Radar(root)
    radar.user_home = home
    build(radar)
    documents: dict[str, str] = {}
    if report is None:
        for suffix, extra in (("json", ("--json",)), ("md", ())):
            done = radar.script("economics", *args, *extra)
            assert done.returncode == 0, done.stdout + done.stderr
            documents[suffix] = done.stdout
    else:
        done = radar.run(*args)
        assert done.returncode == 0, done.stdout + done.stderr
        for suffix in ("json", "md"):
            documents[suffix] = (root / f"{report}.{suffix}").read_bytes().decode("utf-8")
    return Run(documents, root, radar.user_home)


# ------------------------------------------------------------------------------- tests


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("name", SCENARIOS)
def test_the_documents_equal_the_golden_files(name: str, place: str, tmp_path: Path) -> None:
    """Both places against one golden file, so a value that moves with the run or with
    the root, and that `normalise` does not cover, fails here."""
    documents, root, home = run_scenario(name, tmp_path, place)
    for suffix, text in documents.items():
        golden = (GOLDEN / f"{name}.{suffix}").read_bytes().decode("utf-8")
        assert normalise(text, root, home) == normalise(golden, root, home), f"{name}.{suffix}"


def test_every_golden_file_belongs_to_a_scenario() -> None:
    held = {p.relative_to(GOLDEN).as_posix() for p in GOLDEN.rglob("*") if p.is_file()}
    assert held == {f"{name}.{suffix}" for name in SCENARIOS for suffix in ("json", "md")}


@pytest.mark.parametrize(
    "root, home, spelled",
    [
        (
            PureWindowsPath("C:/tmp/run/radar"),
            PureWindowsPath("C:/tmp/elsewhere"),
            [
                r"C:\tmp\run\radar\home\x",
                "C:/tmp/run/radar/home/x",
                r"C:\\tmp\\run\\radar\\home\\x",
            ],
        ),
        (
            PureWindowsPath("C:/tmp/run/radar"),
            PureWindowsPath("C:/tmp"),
            [r"~\run\radar\home\x", "~/run/radar/home/x", r"~\\run\\radar\\home\\x"],
        ),
        (PurePosixPath("/tmp/run/radar"), PurePosixPath("/tmp"), ["~/run/radar/home/x"]),
        (PurePosixPath("/tmp/run/radar"), PurePosixPath("/srv"), ["/tmp/run/radar/home/x"]),
    ],
)
def test_the_root_is_normalised_in_every_spelling(root, home, spelled) -> None:
    for path in spelled:
        assert normalise(f'at "{path}" ok', root, home) == 'at "<tmp>/home/x" ok'


def test_nothing_but_the_clock_and_the_root_is_normalised() -> None:
    kept = (
        '    "generated_at": "2026-08-20T00:00:00Z",\n'
        '      "latency_ms": 1500.0,\n'
        r'  "pattern": "a\\b",' + "\n"
        "- derived at: 2026-08-20T00:00:00Z\n"
        "~/bin/nightly\n"
    )
    root = PurePosixPath("/tmp/run/radar")
    assert normalise(kept, root, PurePosixPath("/tmp")) == kept


if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for scenario in SCENARIOS:
        with tempfile.TemporaryDirectory() as tmp:
            written = run_scenario(scenario, Path(tmp), "outside-the-home")
            for kind, document in written.documents.items():
                (out / f"{scenario}.{kind}").write_text(
                    normalise(document, written.root, written.home), encoding="utf-8", newline="\n"
                )
