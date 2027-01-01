"""Tests for isolated JsCoverageSummaryRunner and coverage-summary.json parsing."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

from waltz_smell_audit.coverage import COVERAGE_RUNNERS
from waltz_smell_audit.coverage.js_runner import _build_js_coverage_cmd, parse_coverage_summary
from waltz_smell_audit.profile import CoverageConfig, DeteriorationPolicy, RepoProfile
from waltz_smell_audit.stage0 import run_stage0


def _make_ts_cov_profile(repo: Path, **overrides) -> RepoProfile:
    base = RepoProfile(
        name="ts-cov-demo",
        repo_path=repo,
        languages=("typescript",),
        python_roots=(),
        javascript_roots=(),
        exclude_paths=("node_modules/**", "lib/generated/**"),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(),
        forbidden_external_imports={},
        forbid_runtime_cycles=True,
        max_file_loc=800,
        max_function_loc=120,
        max_frontend_component_loc=800,
        warn_cross_module_private_imports=False,
        security_patterns=(),
        test_mirror_rules=(),
        typescript_roots=("app", "lib"),
    )
    return replace(base, **overrides)


def test_build_js_coverage_cmd_vitest_jest_and_placeholder(tmp_path: Path) -> None:
    report_dir = tmp_path / "cov_out"
    rstr = str(report_dir)

    # Vitest flag injection
    assert _build_js_coverage_cmd(["npx", "vitest", "run", "--coverage"], report_dir) == [
        "npx",
        "vitest",
        "run",
        "--coverage",
        f"--coverage.reportsDirectory={rstr}",
        "--coverage.reporter=json-summary",
    ]

    # Jest flag injection
    assert _build_js_coverage_cmd(["npx", "jest", "--coverage"], report_dir) == [
        "npx",
        "jest",
        "--coverage",
        f"--coverageDirectory={rstr}",
        "--coverageReporters=json-summary",
    ]

    # Explicit {report_dir} placeholder substitution
    assert _build_js_coverage_cmd(
        ["pnpm", "test:cov", "--", "--out={report_dir}/custom", "{report_dir}"],
        report_dir,
    ) == [
        "pnpm",
        "test:cov",
        "--",
        f"--out={rstr}/custom",
        rstr,
    ]


def test_parse_coverage_summary_skips_total_unknown_excluded_and_non_prod(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.ts"

    payload = {
        "total": {"lines": {"total": 100, "covered": 80, "skipped": 0, "pct": 80}},
        str((repo / "app" / "page.tsx").resolve()): {"lines": {"pct": 92.346}},
        str((repo / "lib" / "empty.ts").resolve()): {"lines": {"pct": "Unknown"}},
        str((repo / "lib" / "util.test.ts").resolve()): {"lines": {"pct": 10}},
        str((repo / "lib" / "types.d.ts").resolve()): {"lines": {"pct": 0}},
        str((repo / "lib" / "__tests__" / "helper.ts").resolve()): {"lines": {"pct": 0}},
        str((repo / "lib" / "generated" / "schema.ts").resolve()): {"lines": {"pct": 5}},
        str(outside.resolve()): {"lines": {"pct": 12}},
        "lib/math.ts": {"lines": {"pct": 45}},
    }

    cov = parse_coverage_summary(
        payload,
        repo.resolve(),
        exclude_paths=("node_modules/**", "lib/generated/**"),
    )
    assert cov == {
        "app/page.tsx": 92.35,
        "lib/math.ts": 45.0,
    }


def test_js_coverage_runner_isolated_execution_and_stage0_integration(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "lib").mkdir(parents=True)
    low_file = repo / "lib" / "low.ts"
    high_file = repo / "lib" / "high.ts"
    low_file.write_text("export const low = (x: number) => x + 1;\n", encoding="utf-8")
    high_file.write_text("export const high = (x: number) => x * 2;\n", encoding="utf-8")

    runner = COVERAGE_RUNNERS["js_coverage_summary"]
    empty_profile = _make_ts_cov_profile(repo)
    assert runner.run(empty_profile, CoverageConfig(runner="js_coverage_summary", cmd=())) == {}

    # Fake vitest runner script outside target repo
    script = tmp_path / "fake_vitest.py"
    capture_file = tmp_path / "capture.json"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"capture = Path({str(capture_file)!r})\n"
        f"low_abs = {str(low_file.resolve())!r}\n"
        f"high_abs = {str(high_file.resolve())!r}\n"
        "dir_arg = [a for a in sys.argv[1:] if a.startswith('--coverage.reportsDirectory=')][0]\n"
        "out_dir = Path(dir_arg.split('=', 1)[1])\n"
        "capture.write_text(json.dumps({'CI': os.environ.get('CI', ''), 'out_dir': str(out_dir), 'argv': sys.argv[1:]}))\n"
        "summary = {\n"
        "    'total': {'lines': {'pct': 60}},\n"
        "    low_abs: {'lines': {'pct': 30.0}},\n"
        "    high_abs: {'lines': {'pct': 95.0}},\n"
        "    str(Path(low_abs).with_name('zero.ts')): {'lines': {'pct': 'Unknown'}},\n"
        "    str(Path(low_abs).with_name('low.test.ts')): {'lines': {'pct': 0}},\n"
        "}\n"
        "(out_dir / 'coverage-summary.json').write_text(json.dumps(summary), encoding='utf-8')\n",
        encoding="utf-8",
    )

    config = CoverageConfig(
        runner="js_coverage_summary",
        cmd=(sys.executable, str(script), "vitest", "run", "--coverage"),
        min_module_line_coverage=70.0,
        timeout_sec=30,
    )
    profile = _make_ts_cov_profile(repo, coverage=config)

    cov_map = runner.run(profile, config)
    assert cov_map == {
        "lib/high.ts": 95.0,
        "lib/low.ts": 30.0,
    }

    # Verify CI=1, isolated report dir outside repo, and zero pollution in target repo
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert captured["CI"] == "1"
    assert "--coverage.reporter=json-summary" in captured["argv"]
    out_dir = Path(captured["out_dir"])
    assert not out_dir.is_relative_to(repo.resolve())
    assert not (repo / "coverage").exists()

    # End-to-end Stage 0 --with-cov emits low-line-coverage for lib/low.ts only
    s0 = run_stage0(profile, with_cov=True)
    cov_findings = [f for f in s0.findings if f.rule_id == "low-line-coverage"]
    assert len(cov_findings) == 1
    assert cov_findings[0].file_path == "lib/low.ts"
    assert cov_findings[0].metric_value == 70.0
