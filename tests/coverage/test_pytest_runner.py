"""Tests for isolated PytestJsonCoverageRunner."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

from waltz_smell_audit.coverage import COVERAGE_RUNNERS
from waltz_smell_audit.profile import CoverageConfig, DeteriorationPolicy, RepoProfile
from waltz_smell_audit.stage0 import run_stage0


def _make_profile(repo: Path, **overrides) -> RepoProfile:
    base = RepoProfile(
        name="cov-demo",
        repo_path=repo,
        languages=("python",),
        python_roots=("pkg",),
        javascript_roots=(),
        exclude_paths=("tests/**", "pkg/generated/**"),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(),
        forbidden_external_imports={},
        forbid_runtime_cycles=True,
        max_file_loc=800,
        max_function_loc=120,
        max_frontend_component_loc=800,
        warn_cross_module_private_imports=True,
        security_patterns=(),
        test_mirror_rules=(),
    )
    return replace(base, **overrides)


def test_pytest_json_runner_isolates_coverage_file_and_normalizes_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "low.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "pkg" / "high.py").write_text("y = 2\n", encoding="utf-8")

    # Fake pytest script placed outside target repo so repo stays completely clean
    script = tmp_path / "fake_pytest.py"
    env_capture = tmp_path / "env_capture.json"
    outside_file = (tmp_path / "external" / "lib.py").resolve()
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"env_capture = Path({str(env_capture)!r})\n"
        "cov_file = os.environ.get('COVERAGE_FILE', '')\n"
        "ci_val = os.environ.get('CI', '')\n"
        "env_capture.write_text(json.dumps({'COVERAGE_FILE': cov_file, 'CI': ci_val}))\n"
        "Path(cov_file).write_text('sqlite-cov-placeholder', encoding='utf-8')\n"
        "report_arg = [a for a in sys.argv[1:] if a.startswith('--cov-report=json:')][0]\n"
        "out_path = Path(report_arg.split('--cov-report=json:', 1)[1])\n"
        "repo = Path.cwd().resolve()\n"
        "payload = {\n"
        "    'files': {\n"
        "        str(repo / 'pkg' / 'low.py'): {'summary': {'percent_covered': 42.5}},\n"
        "        './pkg/high.py': {'summary': {'percent_covered': 95.0}},\n"
        "        'pkg/generated/auto.py': {'summary': {'percent_covered': 0.0}},\n"
        "        'tests/test_low.py': {'summary': {'percent_covered': 10.0}},\n"
        f"        {str(outside_file)!r}: {{'summary': {{'percent_covered': 0.0}}}},\n"
        "    }\n"
        "}\n"
        "out_path.write_text(json.dumps(payload), encoding='utf-8')\n",
        encoding="utf-8",
    )

    config = CoverageConfig(
        runner="pytest_json",
        cmd=(sys.executable, str(script), "--cov=pkg", "--cov-report=json"),
        min_module_line_coverage=70.0,
        timeout_sec=30,
    )
    profile = _make_profile(repo, coverage=config)

    runner = COVERAGE_RUNNERS["pytest_json"]
    cov_map = runner.run(profile, config)

    # Normalized repo-relative POSIX paths; excluded and outside paths filtered out
    assert cov_map == {"pkg/high.py": 95.0, "pkg/low.py": 42.5}

    # Verify COVERAGE_FILE was inside a temp directory outside repo, and repo has zero pollution
    captured = json.loads(env_capture.read_text(encoding="utf-8"))
    assert captured["CI"] == "1"
    cov_file_path = Path(captured["COVERAGE_FILE"])
    assert cov_file_path.name == ".coverage"
    assert not cov_file_path.is_relative_to(repo.resolve())
    assert not (repo / ".coverage").exists()
    assert not (repo / "cov.json").exists()

    # End-to-end Stage 0 --with-cov emits low-line-coverage for pkg/low.py only
    s0 = run_stage0(profile, with_cov=True)
    cov_findings = [f for f in s0.findings if f.rule_id == "low-line-coverage"]
    assert len(cov_findings) == 1
    assert cov_findings[0].file_path == "pkg/low.py"
    assert cov_findings[0].metric_value == 57.5
