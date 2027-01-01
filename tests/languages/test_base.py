"""Tests for language analyzer registry and shared IR helpers."""

from __future__ import annotations

from pathlib import Path

from waltz_smell_audit.languages.base import ANALYZER_REGISTRY, bound_lines, get_analyzer_for_path


def test_analyzer_registry_and_path_lookup() -> None:
    assert "python" in ANALYZER_REGISTRY
    assert "go" in ANALYZER_REGISTRY
    assert "typescript" in ANALYZER_REGISTRY

    py = get_analyzer_for_path(Path("src/app.py"))
    go = get_analyzer_for_path(Path("internal/service.go"))
    ts = get_analyzer_for_path(Path("ui/View.tsx"))
    mjs = get_analyzer_for_path(Path("ui/BigView.mjs"))
    unknown = get_analyzer_for_path(Path("README.md"))

    assert py is not None and py.name == "python"
    assert go is not None and go.name == "go"
    assert ts is not None and ts.name == "typescript"
    assert mjs is not None and mjs.name == "typescript"
    assert unknown is None


def test_bound_lines_truncates_middle() -> None:
    short = [f"L{i}" for i in range(5)]
    assert bound_lines(short, max_lines=10) == "\n".join(short)

    long_lines = [f"L{i}" for i in range(20)]
    bounded = bound_lines(long_lines, max_lines=8)
    assert "L0" in bounded
    assert "L19" in bounded
    assert "... (12 lines omitted) ..." in bounded
