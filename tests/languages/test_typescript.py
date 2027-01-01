"""Tests for TypeScriptAnalyzer (Milestone 1 regex scanner, root merging, snippets)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from waltz_smell_audit.languages.typescript import TypeScriptAnalyzer
from waltz_smell_audit.profile import DeteriorationPolicy, RepoProfile, TestMirrorRule
from waltz_smell_audit.stage0 import run_stage0


def _make_ts_profile(repo: Path, **overrides) -> RepoProfile:
    base = RepoProfile(
        name="ts-demo",
        repo_path=repo,
        languages=("javascript", "typescript", "sql"),
        python_roots=(),
        javascript_roots=("ui",),
        exclude_paths=(),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(),
        forbidden_external_imports={},
        forbid_runtime_cycles=True,
        max_file_loc=800,
        max_function_loc=120,
        max_frontend_component_loc=10,
        warn_cross_module_private_imports=True,
        security_patterns=(),
        test_mirror_rules=(),
        typescript_roots=("ui", "ui/sub"),
    )
    return replace(base, **overrides)


def test_merged_js_and_ts_roots_deduplication_and_frontend_findings(tmp_path: Path) -> None:
    (tmp_path / "ui" / "sub").mkdir(parents=True)
    # Oversized .mjs view (> 10 LOC)
    (tmp_path / "ui" / "BigView.mjs").write_text(
        "\n".join(f"export const v{i} = {i};" for i in range(15)),
        encoding="utf-8",
    )
    # Cycle between two TS/JSX files inside overlapping root ui/sub
    (tmp_path / "ui" / "sub" / "a.tsx").write_text(
        "import { b } from './b.jsx';\nexport const a = b;\n",
        encoding="utf-8",
    )
    (tmp_path / "ui" / "sub" / "b.jsx").write_text(
        "import { a } from './a.tsx';\nexport const b = a;\n",
        encoding="utf-8",
    )

    profile = _make_ts_profile(tmp_path)
    res = run_stage0(profile)

    # Overlapping roots ("ui" in both js/ts + "ui/sub") must not double-count files
    assert res.stats["js_files"] == 2  # BigView.mjs + b.jsx
    assert res.stats["ts_files"] == 1  # a.tsx
    assert res.stats["go_files"] == 0
    assert res.stats["python_files"] == 0

    by_rule = {f.rule_id: f for f in res.findings}
    assert "god-frontend-component" in by_rule
    assert by_rule["god-frontend-component"].symbol_name == "BigView"
    assert by_rule["god-frontend-component"].file_path == "ui/BigView.mjs"

    assert "frontend-cycle" in by_rule
    assert by_rule["frontend-cycle"].details["files"] == ["ui/sub/a.tsx", "ui/sub/b.jsx"]


def test_typescript_snippet_mirror_and_test_names(tmp_path: Path) -> None:
    analyzer = TypeScriptAnalyzer()
    profile = _make_ts_profile(tmp_path)

    rule = TestMirrorRule(source_root="ui", test_root="ui", language="typescript")
    assert analyzer.resolve_mirror_test(profile, rule, Path("ui/sub/Page.tsx")) == Path(
        "ui/sub/Page.test.tsx"
    )

    test_file = tmp_path / "Page.test.tsx"
    test_file.write_text(
        "test('renders header', () => {});\nit(\"handles click\", () => {});\n",
        encoding="utf-8",
    )
    assert analyzer.list_test_names(test_file) == ["renders header", "handles click"]

    src_file = tmp_path / "Page.tsx"
    src_file.write_text(
        "import React from 'react';\nexport const Page = () => {\n  return <div>Hello</div>;\n};\n",
        encoding="utf-8",
    )
    snippet = analyzer.extract_symbol_snippet(src_file, "Page")
    assert "export const Page" in snippet
    assert "<div>Hello</div>" in snippet

    outline = analyzer.extract_symbol_snippet(src_file, "NonExistent")
    assert "import React" in outline
    assert "export const Page" in outline
