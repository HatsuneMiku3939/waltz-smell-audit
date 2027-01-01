"""Tests for isolated GoCoverprofileRunner and Go coverprofile parsing."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

from waltz_smell_audit.coverage import COVERAGE_RUNNERS
from waltz_smell_audit.coverage.go_runner import _build_coverprofile_cmd, parse_coverprofile
from waltz_smell_audit.languages.go import GoModuleInfo
from waltz_smell_audit.profile import CoverageConfig, DeteriorationPolicy, RepoProfile
from waltz_smell_audit.stage0 import run_stage0


def _make_profile(repo: Path, **overrides) -> RepoProfile:
    base = RepoProfile(
        name="go-cov-demo",
        repo_path=repo,
        languages=("go",),
        python_roots=(),
        javascript_roots=(),
        exclude_paths=("vendor/**", "internal/generated/**"),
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
        go_roots=("internal",),
    )
    return replace(base, **overrides)


def test_build_coverprofile_cmd_insertion_and_replacement(tmp_path: Path) -> None:
    cover_out = tmp_path / "cover.out"
    flag = f"-coverprofile={cover_out}"

    assert _build_coverprofile_cmd(["go", "test", "./..."], cover_out) == [
        "go",
        "test",
        flag,
        "./...",
    ]
    assert _build_coverprofile_cmd(
        ["/usr/local/go/bin/go", "test", "-race", "./..."], cover_out
    ) == [
        "/usr/local/go/bin/go",
        "test",
        flag,
        "-race",
        "./...",
    ]
    assert _build_coverprofile_cmd(["go", "test", "-coverprofile=old.out", "./..."], cover_out) == [
        "go",
        "test",
        flag,
        "./...",
    ]
    assert _build_coverprofile_cmd(
        ["go", "test", "-coverprofile", "old.out", "./..."], cover_out
    ) == ["go", "test", flag, "./..."]
    assert _build_coverprofile_cmd(
        ["go", "test", "--coverprofile=old.out", "./..."], cover_out
    ) == ["go", "test", flag, "./..."]
    assert _build_coverprofile_cmd(["python", "fake_go.py", "./..."], cover_out) == [
        "python",
        "fake_go.py",
        "./...",
        flag,
    ]


def test_parse_coverprofile_merging_zero_stmts_subdir_and_filtering(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    modules = [
        GoModuleInfo(module_path="github.com/acme/svc/backend", go_mod_dir="backend"),
        GoModuleInfo(module_path="github.com/acme/svc", go_mod_dir="."),
    ]
    content = (
        "mode: atomic\n"
        # Duplicate block across -coverpkg runs: 0 + 3 => covered!
        "github.com/acme/svc/internal/app.go:10.1,14.2 3 0\n"
        "github.com/acme/svc/internal/app.go:10.1,14.2 3 3\n"
        "github.com/acme/svc/internal/app.go:16.1,18.2 1 0\n"
        # Subdirectory go.mod file: 2 of 4 statements covered => 50.0%
        "github.com/acme/svc/backend/internal/store.go:5.1,9.2 2 1\n"
        "github.com/acme/svc/backend/internal/store.go:11.1,15.2 2 0\n"
        # Zero statements guard: must not raise ZeroDivisionError or emit 0%
        "github.com/acme/svc/internal/empty.go:1.1,2.1 0 0\n"
        # Non-production and excluded files must be filtered out
        "github.com/acme/svc/internal/app_test.go:1.1,5.1 4 0\n"
        "github.com/acme/svc/internal/api.pb.go:1.1,5.1 4 0\n"
        "github.com/acme/svc/internal/wire_gen.go:1.1,5.1 4 0\n"
        "github.com/acme/svc/internal/generated/code.go:1.1,5.1 4 0\n"
        "github.com/acme/svc/vendor/dep/x.go:1.1,5.1 4 0\n"
        # External module path must be ignored
        "github.com/other/dep/util.go:1.1,5.1 4 0\n"
    )

    cov = parse_coverprofile(
        content,
        repo.resolve(),
        modules,
        exclude_paths=("vendor/**", "internal/generated/**"),
    )
    assert cov == {
        "backend/internal/store.go": 50.0,
        "internal/app.go": 75.0,
    }


def test_go_coverprofile_runner_isolated_execution_and_stage0_integration(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "backend" / "internal").mkdir(parents=True)
    (repo / "backend" / "go.mod").write_text(
        "module github.com/acme/backend\n\ngo 1.23\n", encoding="utf-8"
    )
    (repo / "backend" / "internal" / "low.go").write_text(
        "package internal\n\nfunc Low() int { return 1 }\n", encoding="utf-8"
    )
    (repo / "backend" / "internal" / "high.go").write_text(
        "package internal\n\nfunc High() int { return 2 }\n", encoding="utf-8"
    )

    # Empty cmd returns {}
    runner = COVERAGE_RUNNERS["go_coverprofile"]
    empty_profile = _make_profile(repo, go_roots=("backend/internal",))
    assert runner.run(empty_profile, CoverageConfig(runner="go_coverprofile", cmd=())) == {}

    # Fake go test script placed outside the target repo so repo remains spotless
    script = tmp_path / "fake_go_test.py"
    capture_file = tmp_path / "capture.json"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"capture = Path({str(capture_file)!r})\n"
        "cp_arg = [a for a in sys.argv[1:] if a.startswith('-coverprofile=')][0]\n"
        "out_path = Path(cp_arg.split('=', 1)[1])\n"
        "capture.write_text(json.dumps({'CI': os.environ.get('CI', ''), 'out': str(out_path)}))\n"
        "out_path.write_text(\n"
        "    'mode: count\\n'\n"
        "    'github.com/acme/backend/internal/low.go:3.1,4.2 1 1\\n'\n"
        "    'github.com/acme/backend/internal/low.go:5.1,7.2 3 0\\n'\n"
        "    'github.com/acme/backend/internal/high.go:3.1,5.2 4 2\\n'\n"
        "    'github.com/acme/backend/internal/low.pb.go:1.1,5.2 5 0\\n',\n"
        "    encoding='utf-8',\n"
        ")\n",
        encoding="utf-8",
    )

    config = CoverageConfig(
        runner="go_coverprofile",
        cmd=(sys.executable, str(script), "-coverprofile=should_be_replaced.out", "./..."),
        min_module_line_coverage=70.0,
        timeout_sec=30,
    )
    profile = _make_profile(repo, go_roots=("backend/internal",), coverage=config)

    cov_map = runner.run(profile, config)
    assert cov_map == {
        "backend/internal/high.go": 100.0,
        "backend/internal/low.go": 25.0,
    }

    # Verify CI=1, cover.out lived outside repo, and zero pollution in target repo
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert captured["CI"] == "1"
    out_path = Path(captured["out"])
    assert out_path.name == "cover.out"
    assert not out_path.is_relative_to(repo.resolve())
    assert not (repo / "cover.out").exists()
    assert not (repo / "should_be_replaced.out").exists()

    # End-to-end Stage 0 --with-cov emits low-line-coverage for backend/internal/low.go only
    s0 = run_stage0(profile, with_cov=True)
    cov_findings = [f for f in s0.findings if f.rule_id == "low-line-coverage"]
    assert len(cov_findings) == 1
    assert cov_findings[0].file_path == "backend/internal/low.go"
    assert cov_findings[0].metric_value == 75.0
