"""Tests for the language-neutral ArchitectureEvaluator and finding deduplication."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from waltz_smell_audit.cli import _filter_stage0_for_diff
from waltz_smell_audit.evaluator import deduplicate_findings, evaluate_architecture
from waltz_smell_audit.languages.base import (
    FileIR,
    FunctionMetric,
    ImportRef,
    LanguageIR,
    SyntaxErrorRecord,
)
from waltz_smell_audit.models import RawFinding
from waltz_smell_audit.profile import DeteriorationPolicy, LayerRule, RepoProfile


def _make_profile(tmp_path: Path, **overrides) -> RepoProfile:
    base = RepoProfile(
        name="eval-test",
        repo_path=tmp_path,
        languages=("python", "typescript"),
        python_roots=("pkg",),
        javascript_roots=(),
        exclude_paths=(),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(
            LayerRule(name="api", match=("pkg.api", "pkg.api.*"), allow=("domain",)),
            LayerRule(name="domain", match=("pkg.domain", "pkg.domain.*"), allow=()),
            LayerRule(
                name="ui",
                match=("app/components/**",),
                allow=("lib/utils",),
            ),
            LayerRule(name="server", match=("lib/server/**",), allow=()),
        ),
        forbidden_external_imports={
            "domain": ("urllib", "net/http", "fastapi"),
        },
        forbid_runtime_cycles=True,
        max_file_loc=50,
        max_function_loc=20,
        max_frontend_component_loc=30,
        warn_cross_module_private_imports=True,
        security_patterns=(),
        test_mirror_rules=(),
    )
    return replace(base, **overrides)


def test_evaluate_loc_and_frontend_rules(tmp_path: Path) -> None:
    profile = _make_profile(tmp_path)

    py_ir = LanguageIR(
        language="python",
        files={
            "pkg/domain/big.py": FileIR(
                rel_path="pkg/domain/big.py",
                unit_id="pkg.domain.big",
                loc=75,
                is_frontend=False,
                functions=(
                    FunctionMetric(
                        symbol_name="huge_fn",
                        loc=45,
                        lineno=3,
                        quote="def huge_fn():",
                    ),
                    FunctionMetric(
                        symbol_name="medium_fn",
                        loc=25,
                        lineno=50,
                        quote="def medium_fn():",
                    ),
                ),
            )
        },
        unit_to_files={"pkg.domain.big": ["pkg/domain/big.py"]},
        file_snapshots={},
        syntax_errors=[SyntaxErrorRecord(rel_path="pkg/broken.py", message="bad syntax")],
    )
    findings = evaluate_architecture(profile, py_ir)
    by_rule_sym = {(f.rule_id, f.symbol_name): f for f in findings}

    assert ("syntax-error", "") in by_rule_sym
    assert by_rule_sym[("god-file-loc", "pkg.domain.big")].metric_value == 75.0
    assert by_rule_sym[("god-function-loc", "huge_fn")].severity == "major"
    assert by_rule_sym[("god-function-loc", "medium_fn")].severity == "minor"

    ts_ir = LanguageIR(
        language="typescript",
        files={
            "ui/BigView.mjs": FileIR(
                rel_path="ui/BigView.mjs",
                unit_id="ui/BigView.mjs",
                loc=35,
                is_frontend=True,
            )
        },
        unit_to_files={"ui/BigView.mjs": ["ui/BigView.mjs"]},
        file_snapshots={},
        syntax_errors=[],
    )
    ts_findings = evaluate_architecture(profile, ts_ir)
    assert len(ts_findings) == 1
    assert ts_findings[0].rule_id == "god-frontend-component"
    assert ts_findings[0].symbol_name == "BigView"


def test_evaluate_layer_violation_and_boundary_aware_forbidden_externals(tmp_path: Path) -> None:
    profile = _make_profile(tmp_path)
    ir = LanguageIR(
        language="python",
        files={
            "pkg/domain/service.py": FileIR(
                rel_path="pkg/domain/service.py",
                unit_id="pkg.domain.service",
                loc=10,
                imports=(
                    ImportRef(target_internal_unit="pkg.api.routes", external_pkg=None),
                    ImportRef(target_internal_unit=None, external_pkg="urllib.request"),
                    ImportRef(target_internal_unit=None, external_pkg="urllib3"),
                    ImportRef(target_internal_unit=None, external_pkg="net/http/httptest"),
                    ImportRef(target_internal_unit=None, external_pkg="net/http2"),
                    ImportRef(
                        target_internal_unit=None,
                        external_pkg="fastapi",
                        is_type_only=True,
                    ),
                ),
            ),
            "pkg/api/routes.py": FileIR(
                rel_path="pkg/api/routes.py",
                unit_id="pkg.api.routes",
                loc=10,
            ),
        },
        unit_to_files={
            "pkg.domain.service": ["pkg/domain/service.py"],
            "pkg.api.routes": ["pkg/api/routes.py"],
        },
        file_snapshots={},
        syntax_errors=[],
    )

    findings = evaluate_architecture(profile, ir)
    layer_findings = [f for f in findings if f.rule_id == "layer-violation"]
    assert len(layer_findings) == 1
    assert layer_findings[0].symbol_name == "pkg.domain.service->pkg.api.routes"

    ext_findings = [f for f in findings if f.rule_id == "forbidden-external-import"]
    # urllib.request -> symbol_name="urllib"; net/http/httptest -> symbol_name="net/http"
    # urllib3, net/http2, and type-only fastapi must NOT trigger.
    assert sorted(f.symbol_name for f in ext_findings) == ["net/http", "urllib"]


def test_evaluate_layer_allows_slash_and_dot_suffixes(tmp_path: Path) -> None:
    profile = _make_profile(
        tmp_path,
        layers=(
            LayerRule(name="ui", match=("app/**",), allow=("utils", "db/read")),
            LayerRule(name="lib", match=("src/lib/**",), allow=()),
        ),
    )
    ir = LanguageIR(
        language="typescript",
        files={
            "app/page.tsx": FileIR(
                rel_path="app/page.tsx",
                unit_id="app/page.tsx",
                loc=5,
                is_frontend=True,
                imports=(
                    ImportRef(target_internal_unit="src/lib/utils", external_pkg=None),
                    ImportRef(target_internal_unit="src/lib/db/read", external_pkg=None),
                    ImportRef(target_internal_unit="src/lib/secret", external_pkg=None),
                ),
            ),
            "src/lib/utils": FileIR(
                rel_path="src/lib/utils", unit_id="src/lib/utils", loc=5, is_frontend=True
            ),
            "src/lib/db/read": FileIR(
                rel_path="src/lib/db/read", unit_id="src/lib/db/read", loc=5, is_frontend=True
            ),
            "src/lib/secret": FileIR(
                rel_path="src/lib/secret", unit_id="src/lib/secret", loc=5, is_frontend=True
            ),
        },
        unit_to_files={
            "app/page.tsx": ["app/page.tsx"],
            "src/lib/utils": ["src/lib/utils"],
            "src/lib/db/read": ["src/lib/db/read"],
            "src/lib/secret": ["src/lib/secret"],
        },
        file_snapshots={},
        syntax_errors=[],
    )
    findings = evaluate_architecture(profile, ir)
    violations = [f for f in findings if f.rule_id == "layer-violation"]
    assert len(violations) == 1
    assert violations[0].symbol_name == "app/page.tsx->src/lib/secret"


def test_runtime_cycle_populates_modules_and_files_and_filters_in_diff(tmp_path: Path) -> None:
    profile = _make_profile(tmp_path)
    ir = LanguageIR(
        language="go",
        files={
            "internal/a/a1.go": FileIR(
                rel_path="internal/a/a1.go",
                unit_id="internal/a",
                loc=10,
                imports=(
                    ImportRef(target_internal_unit="internal/b", external_pkg=None),
                    ImportRef(target_internal_unit="internal/a", external_pkg=None),
                    ImportRef(target_internal_unit="internal/missing", external_pkg=None),
                ),
            ),
            "internal/a/a2.go": FileIR(rel_path="internal/a/a2.go", unit_id="internal/a", loc=5),
            "internal/b/b1.go": FileIR(
                rel_path="internal/b/b1.go",
                unit_id="internal/b",
                loc=10,
                imports=(ImportRef(target_internal_unit="internal/a", external_pkg=None),),
            ),
        },
        unit_to_files={
            "internal/a": ["internal/a/a1.go", "internal/a/a2.go"],
            "internal/b": ["internal/b/b1.go"],
        },
        file_snapshots={},
        syntax_errors=[],
    )

    findings = evaluate_architecture(profile, ir)
    cycles = [f for f in findings if f.rule_id == "runtime-cycle"]
    assert len(cycles) == 1
    cycle = cycles[0]
    assert cycle.file_path == "internal/a/a1.go"
    assert cycle.details["modules"] == ["internal/a", "internal/b"]
    assert cycle.details["files"] == ["internal/a/a1.go", "internal/a/a2.go", "internal/b/b1.go"]

    # Diff filter matches any participating file in details["files"]
    assert _filter_stage0_for_diff(findings, ["internal/b/b1.go"]) == cycles
    assert _filter_stage0_for_diff(findings, ["internal/unrelated.go"]) == []


def test_deduplicate_findings_deterministic_tie_breaking() -> None:
    f_minor = RawFinding(
        stage="arch",
        rule_id="dup",
        category="layering",
        severity="minor",
        confidence="high",
        file_path="a.py",
        symbol_name="x",
        summary="minor finding",
        metric_value=10.0,
    )
    f_major_med = RawFinding(
        stage="arch",
        rule_id="dup",
        category="layering",
        severity="major",
        confidence="medium",
        file_path="a.py",
        symbol_name="x",
        summary="major medium",
        metric_value=5.0,
    )
    f_major_high_low_metric = RawFinding(
        stage="arch",
        rule_id="dup",
        category="layering",
        severity="major",
        confidence="high",
        file_path="a.py",
        symbol_name="x",
        summary="a summary",
        metric_value=2.0,
    )
    f_major_high_high_metric_b = RawFinding(
        stage="arch",
        rule_id="dup",
        category="layering",
        severity="major",
        confidence="high",
        file_path="a.py",
        symbol_name="x",
        summary="b summary",
        metric_value=8.0,
    )
    f_major_high_high_metric_a = RawFinding(
        stage="arch",
        rule_id="dup",
        category="layering",
        severity="major",
        confidence="high",
        file_path="a.py",
        symbol_name="x",
        summary="a summary",
        metric_value=8.0,
    )
    f_other = RawFinding(
        stage="arch",
        rule_id="other",
        category="structure",
        severity="minor",
        confidence="high",
        file_path="b.py",
        symbol_name="y",
        summary="other finding",
    )

    deduped = deduplicate_findings(
        [
            f_minor,
            f_major_med,
            f_major_high_low_metric,
            f_major_high_high_metric_b,
            f_major_high_high_metric_a,
            f_other,
        ]
    )
    assert len(deduped) == 2
    assert deduped[0] is f_major_high_high_metric_a
    assert deduped[1] is f_other
