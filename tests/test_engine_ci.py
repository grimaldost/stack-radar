"""This repository's own CI runs the checks the documentation says it runs.

`radar changelog-gate` and `radar check-version-sites` judge the repository they are run
from, and this repository is meant to be judged by them on every pull request. The suite
tests their rules against synthetic trees; only the workflow runs them over this one. A
job that quietly stops running a verb leaves every test green, so the workflow's shape is
asserted here.

The workflow that `radar init` writes is part of what this repository ships, so it is
scanned by the same auditor as this repository's own - rendered, because the rendered
file is what reaches a catalogue.

Read as text rather than parsed: the engine has no YAML parser and gains none for a test.
Each job is the block of lines under its two-space-indented name. The checkout is located
from `RADAR_ENGINE_SRC` when it is set, so the red proof reads an earlier commit's
workflow.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CHECKOUT = (
    Path(os.environ["RADAR_ENGINE_SRC"]).parent if os.environ.get("RADAR_ENGINE_SRC") else REPO
)
WORKFLOW = CHECKOUT / ".github" / "workflows" / "ci.yml"
VERSION_CHANGED = CHECKOUT / ".github" / "version_changed.py"

_JOB = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$", re.M)
_USES = re.compile(r"uses:\s*[\w.-]+/[\w.-]+@(\S+)")


def jobs() -> dict[str, str]:
    """`name -> the job's lines`, for every job under `jobs:`."""
    text = WORKFLOW.read_text(encoding="utf-8")
    body = text.split("\njobs:\n", 1)[1]
    marks = list(_JOB.finditer(body))
    return {
        m.group(1): body[m.end() : marks[i + 1].start() if i + 1 < len(marks) else len(body)]
        for i, m in enumerate(marks)
    }


def test_the_workflow_has_jobs():
    # Non-vacuity: every assertion below reads a job by name.
    assert {"checks", "zizmor"} <= set(jobs()), sorted(jobs())


def test_the_checks_job_runs_check_version_sites():
    assert "- run: uv run radar check-version-sites" in jobs()["checks"]


def test_a_pull_request_job_runs_the_changelog_gate():
    job = jobs().get("changelog-gate")
    assert job is not None, sorted(jobs())
    assert "if: github.event_name == 'pull_request'" in job, job
    assert 'run: uv run radar changelog-gate "origin/$BASE_REF"' in job, job
    assert "BASE_REF: ${{ github.base_ref }}" in job, job
    # The gate walks every commit since the merge base, which a shallow clone lacks.
    assert "fetch-depth: 0" in job, job
    assert "persist-credentials: false" in job, job


def test_the_zizmor_job_scans_the_workflow_init_writes():
    job = jobs()["zizmor"]
    rendered = re.search(r'uv run radar init "(\$RUNNER_TEMP/[^"]+)"', job)
    assert rendered, job
    assert re.search(rf'uvx zizmor==\S+ .*"{re.escape(rendered.group(1))}', job), job


def test_the_stranger_path_asks_discovery_for_help_from_the_wheel():
    # The suite imports the checkout's own src/, where a missing module or an import of a
    # package the wheel does not declare cannot show. The stranger path's venv holds the
    # built wheel alone, and the launcher imports a verb's module before its parser runs.
    job = jobs().get("stranger-path")
    assert job is not None, sorted(jobs())
    installed = job.find('uv pip install --python "$RUNNER_TEMP/stranger-venv" dist/*.whl')
    asked = job.find('output="$(radar discovery --help)"')
    assert 0 <= installed < asked, job
    assert 'grep -q "usage: radar discovery" <<< "$output"' in job, job


def test_every_action_is_pinned_to_a_commit():
    refs = _USES.findall(WORKFLOW.read_text(encoding="utf-8"))
    assert refs, "no `uses:` line found"
    assert all(re.fullmatch(r"[0-9a-f]{40}", ref) for ref in refs), refs


def test_setup_uv_pins_the_uv_version():
    # Without a `version:` input, setup-uv installs whatever uv release is current at run
    # time, so every later `uv` step drifts without a commit. Each setup-uv step pins it.
    text = WORKFLOW.read_text(encoding="utf-8")
    steps = text.count("astral-sh/setup-uv@")
    pins = len(re.findall(r"^\s+version: '\d[\w.]*'$", text, re.M))
    assert steps and pins == steps, f"{pins} version pins for {steps} setup-uv step(s)"


def test_no_job_widens_the_token():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"^permissions:\n  contents: read$", text, re.M), text
    assert "write" not in "".join(re.findall(r"permissions:[^\n]*(?:\n +[^\n]+)*", text))


def test_one_leg_runs_the_suite_with_every_command_in_a_real_process():
    # The default run calls most engine commands in-process (tests/engine_run.py). This
    # step keeps the end-to-end form of every such test running somewhere.
    job = jobs()["checks"]
    assert "RADAR_TEST_SUBPROCESS: '1'" in job, job


def test_windows_also_runs_the_suite_with_every_command_in_a_real_process():
    # Console encoding and argument quoting at a Windows process start are what the
    # in-process default and the Linux leg both miss.
    job = jobs().get("real-process-windows")
    assert job is not None, sorted(jobs())
    assert "runs-on: windows-latest" in job, job
    assert "RADAR_TEST_SUBPROCESS: '1'" in job, job
    assert "github.event_name == 'schedule'" in job, job


def test_a_pull_request_job_says_whether_the_version_changed():
    job = jobs().get("version-change")
    assert job is not None, sorted(jobs())
    assert "if: github.event_name == 'pull_request'" in job, job
    assert "runs-on: ubuntu-latest" in job, job
    # The merge base is in the history a shallow clone lacks.
    assert "fetch-depth: 0" in job, job
    assert "persist-credentials: false" in job, job
    assert "changed: ${{ steps.version.outputs.changed }}" in job, job
    assert "id: version" in job, job
    # Redirected, not piped: the default shell has no pipefail.
    assert 'run: python3 .github/version_changed.py "$BASE_SHA" >> "$GITHUB_OUTPUT"\n' in job, job
    assert "BASE_SHA: ${{ github.event.pull_request.base.sha }}" in job, job


def test_the_windows_run_also_judges_a_pull_request_that_changes_the_version():
    job = jobs()["real-process-windows"]
    assert "needs: version-change\n" in job, job
    # `!cancelled()` keeps the scheduled and manual runs, where `version-change` is skipped.
    assert (
        "if: ${{ !cancelled() && (github.event_name == 'schedule'"
        " || github.event_name == 'workflow_dispatch'"
        " || needs.version-change.outputs.changed == 'true') }}\n"
    ) in job, job


def test_no_condition_starts_with_a_yaml_tag():
    # A plain YAML value that starts with `!` is a tag, and the whole file is then invalid.
    text = WORKFLOW.read_text(encoding="utf-8")
    assert not re.findall(r"^\s*(?:- )?if:\s*!.*$", text, re.M)


def git(repo: Path, *args: str) -> str:
    """git in `repo`, reading no configuration of the machine's."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *identity, *args],  # noqa: S607
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", name)


def project(version: str) -> str:
    return f'[project]\nname = "x"\nversion = "{version}"\n'


@pytest.fixture
def branched(tmp_path: Path) -> Path:
    """A repository on a branch, whose base has released since the branch left it."""
    git(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path, "pyproject.toml", project("1.0.0"))
    git(tmp_path, "checkout", "-q", "-b", "work")
    git(tmp_path, "checkout", "-q", "main")
    commit(tmp_path, "pyproject.toml", project("1.1.0"))
    git(tmp_path, "checkout", "-q", "work")
    return tmp_path


def version_changed(repo: Path, base: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(VERSION_CHANGED), base],
        cwd=repo,
        capture_output=True,
        text=True,
    )


def test_a_branch_that_changes_the_version_is_said(branched: Path):
    commit(branched, "pyproject.toml", project("1.0.1"))
    done = version_changed(branched, "main")
    assert (done.returncode, done.stdout) == (0, "changed=true\n"), done.stderr


def test_a_branch_that_leaves_the_version_is_said(branched: Path):
    # Compared with the merge base: the base's own release is not this branch's change.
    commit(branched, "other.txt", "x\n")
    done = version_changed(branched, "main")
    assert (done.returncode, done.stdout) == (0, "changed=false\n"), done.stderr


@pytest.mark.parametrize(
    ("base", "tree"),
    [
        ("0" * 40, project("1.0.0")),
        ("main", "[project\n"),
        ("main", '[project]\nname = "x"\n'),
    ],
    ids=["unknown-base", "not-toml", "no-version"],
)
def test_a_version_that_cannot_be_read_fails(branched: Path, base: str, tree: str):
    (branched / "pyproject.toml").write_text(tree, encoding="utf-8")
    done = version_changed(branched, base)
    assert done.returncode != 0 and not done.stdout, done
    assert "version_changed:" in done.stderr, done.stderr


def test_the_build_backend_is_pinned_and_dependabot_moves_it():
    # A build from the git source - `uv build` in the stranger-path job, `uvx --from git+...`
    # in every catalogue's CI - fetches the build backend from the index. Pinned, it fetches
    # the version reviewed here; Dependabot's `uv` entry proposes the next one.
    import tomllib

    project = tomllib.loads((CHECKOUT / "pyproject.toml").read_text(encoding="utf-8"))
    requires = project["build-system"]["requires"]
    assert requires and all(re.fullmatch(r"[A-Za-z0-9_.-]+==\d[\w.]*", r) for r in requires), (
        requires
    )
    dependabot = (CHECKOUT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'package-ecosystem: "uv"' in dependabot, dependabot
