"""Tests for profile extensions, legacy fallbacks, and bare-repo linked worktree auto-matching."""

from __future__ import annotations

import subprocess
from pathlib import Path

from waltz_smell_audit.profile import (
    CoverageConfig,
    DeteriorationPolicy,
    RepoProfile,
    load_profile,
    match_profile_for_repo,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_bare_repo_linked_worktree_auto_match_and_missing_profile_resilience(
    tmp_path: Path,
) -> None:
    bare_repo = tmp_path / "repos" / "demo.git"
    bare_repo.parent.mkdir(parents=True)
    _git(bare_repo.parent, "init", "--bare", "-b", "master", str(bare_repo))

    # Seed an initial commit via a temporary clone
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(bare_repo), str(seed))
    _git(seed, "config", "user.email", "test@example.com")
    _git(seed, "config", "user.name", "Test")
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")
    _git(seed, "push", "origin", "HEAD:master")

    wt_master = tmp_path / "worktrees" / "demo" / "master"
    wt_task = tmp_path / "worktrees" / "demo" / "task-1"
    wt_master.parent.mkdir(parents=True)
    _git(bare_repo, "worktree", "add", str(wt_master), "master")
    _git(bare_repo, "worktree", "add", "-b", "feat/task-1", str(wt_task), "master")

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    # Non-existent profile repo_path must NOT crash auto-matching
    (profiles_dir / "00-missing.yaml").write_text(
        f"name: missing\nrepo_path: {tmp_path / 'does_not_exist'}\n",
        encoding="utf-8",
    )
    (profiles_dir / "01-demo.yaml").write_text(
        f"name: demo\nrepo_path: {wt_master}\n",
        encoding="utf-8",
    )

    matched = match_profile_for_repo(wt_task, profiles_dir=profiles_dir)
    assert matched is not None
    assert matched.name == "demo"


def test_monorepo_subdir_tie_breaking_across_linked_worktrees(tmp_path: Path) -> None:
    repo = tmp_path / "monorepo"
    (repo / "apps" / "web").mkdir(parents=True)
    (repo / "services" / "api").mkdir(parents=True)
    (repo / "apps" / "web" / "index.ts").write_text("export {};\n", encoding="utf-8")
    (repo / "services" / "api" / "main.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    wt = tmp_path / "wt_feature"
    _git(repo, "worktree", "add", "-b", "feat/sub", str(wt), "master")

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "web.yaml").write_text(
        f"name: web\nrepo_path: {repo / 'apps' / 'web'}\n",
        encoding="utf-8",
    )
    (profiles_dir / "api.yaml").write_text(
        f"name: api\nrepo_path: {repo / 'services' / 'api'}\n",
        encoding="utf-8",
    )

    matched_api = match_profile_for_repo(wt / "services" / "api", profiles_dir=profiles_dir)
    matched_web = match_profile_for_repo(wt / "apps" / "web", profiles_dir=profiles_dir)
    assert matched_api is not None and matched_api.name == "api"
    assert matched_web is not None and matched_web.name == "web"


def test_profile_yaml_extensions_and_legacy_pytest_cmd_fallback(tmp_path: Path) -> None:
    yaml_path = tmp_path / "ext.yaml"
    yaml_path.write_text(
        f"""
name: multi
repo_path: {tmp_path}
languages: [python, go, typescript]
scan_roots:
  python: [src/app]
  go: [cmd, internal]
  typescript: [app, components]
architecture:
  nextjs:
    server_only_patterns: ["lib/db/**", "next/headers"]
security_boundaries:
  forbidden_patterns:
    - id: no-eval
      pattern: 'eval\\('
test_coverage:
  mirror_rules:
    - source_root: internal
      test_root: internal
      language: go
      test_pattern: "{{stem}}_test.go"
  pytest_cmd: ["pytest", "--cov=app"]
  min_module_line_coverage: 82.5
""",
        encoding="utf-8",
    )

    profile = load_profile(str(yaml_path))
    assert profile.go_roots == ("cmd", "internal")
    assert profile.typescript_roots == ("app", "components")
    assert profile.nextjs is not None
    assert profile.nextjs.server_only_patterns == ("lib/db/**", "next/headers")
    # Default security pattern paths changed from ["**/*.py"] to ["**/*"]
    assert profile.security_patterns[0].paths == ("**/*",)
    assert profile.test_mirror_rules[0].language == "go"
    assert profile.test_mirror_rules[0].test_pattern == "{stem}_test.go"

    # Legacy pytest_cmd fallback
    eff = profile.effective_coverage_config()
    assert eff == CoverageConfig(
        runner="pytest_json",
        cmd=("pytest", "--cov=app"),
        min_module_line_coverage=82.5,
        timeout_sec=300,
    )

    # Explicit coverage config overrides legacy pytest_cmd
    explicit = RepoProfile(
        name="direct",
        repo_path=tmp_path,
        languages=("go",),
        python_roots=(),
        javascript_roots=(),
        exclude_paths=(),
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
        pytest_cmd=("pytest",),
        coverage=CoverageConfig(
            runner="go_coverprofile",
            cmd=("go", "test", "./..."),
            min_module_line_coverage=75.0,
            timeout_sec=180,
        ),
    )
    assert explicit.effective_coverage_config() == explicit.coverage
