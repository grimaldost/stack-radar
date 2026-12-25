"""An option is written in full: an abbreviated one is a usage error.

The data root is also read from argv by its full name (`radar_lib._flag_value`), so a
parser that accepts `--data-r` as `--data-root` lets a command run on another catalogue
than the one it was given, and exit 0.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

from conftest import Radar

REPO = Path(__file__).resolve().parent.parent
SRC = Path(os.environ.get("RADAR_ENGINE_SRC") or (REPO / "src"))


def test_an_abbreviated_data_root_is_refused_and_nothing_is_written(
    radar: Radar, tmp_path: Path
) -> None:
    other = Radar(tmp_path / "other")

    done = radar.script("render", "--data-r", str(other.root))

    assert done.returncode == 2, done.stdout + done.stderr
    assert "unrecognized arguments: --data-r" in done.stderr
    assert not (radar.root / "README.md").exists()
    assert not (other.root / "README.md").exists()


def test_the_full_data_root_renders_the_catalogue_it_names(radar: Radar, tmp_path: Path) -> None:
    other = Radar(tmp_path / "other")

    done = radar.script("render", "--data-root", str(other.root))

    assert done.returncode == 0, done.stdout + done.stderr
    assert (other.root / "README.md").exists()
    assert not (radar.root / "README.md").exists()


def test_every_parser_is_built_by_the_one_factory() -> None:
    """A parser built directly accepts abbreviations unless it remembers not to."""
    built: list[str] = []

    def visit(node: ast.AST, module: str, function: str) -> None:
        if isinstance(node, ast.FunctionDef):
            function = node.name
        if isinstance(node, ast.Call):
            callee = node.func
            name = getattr(callee, "attr", getattr(callee, "id", None))
            if name == "ArgumentParser":
                built.append(f"{module}:{function}")
        for child in ast.iter_child_nodes(node):
            visit(child, module, function)

    for path in sorted((SRC / "stack_radar").rglob("*.py")):
        visit(ast.parse(path.read_text(encoding="utf-8")), path.name, "<module>")

    assert built == ["radar_lib.py:argument_parser"]
