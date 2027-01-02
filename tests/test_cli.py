"""End-to-end CLI tests for exit codes (0/2/1) and JSON output contract."""

from __future__ import annotations

import json
from pathlib import Path

from waltz_smell_audit.cli import main


def test_cli_scan_pending_triage_roundtrip(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text(
        "import subprocess\nsubprocess.run('ls', shell=True)\n", encoding="utf-8"
    )

    profile = tmp_path / "profile.yaml"
    profile.write_text(
        f"""
name: testrepo
repo_path: {repo}
scan_roots:
  python: [pkg]
security_boundaries:
  forbidden_patterns:
    - id: no-shell-true
      description: No shell=True
      pattern: 'shell\\s*=\\s*True'
      paths: ['pkg/**/*.py']
      severity: critical
""",
        encoding="utf-8",
    )
    db = tmp_path / "audit.db"

    # 1. Unknown profile -> exit 2
    assert main(["pending", "--profile", "does-not-exist", "--db", str(db), "--json"]) == 2
    capsys.readouterr()

    # 2. Scan -> exit 0
    assert main(["scan", "--profile", str(profile), "--arch-only", "--db", str(db), "--json"]) == 0
    scan_out = json.loads(capsys.readouterr().out)
    assert scan_out["pending_count"] == 1

    # 3. Pending -> exit 0
    assert main(["pending", "--profile", str(profile), "--db", str(db), "--json"]) == 0
    pending_out = json.loads(capsys.readouterr().out)
    finding = pending_out["findings"][0]
    assert finding["rule_id"] == "no-shell-true"

    # 4. Triage with wrong snapshot -> exit 2 (STALE_SNAPSHOT)
    assert (
        main(
            [
                "triage",
                "--id",
                finding["id"],
                "--snapshot",
                "wrong-sha",
                "--action",
                "ignore",
                "--reason",
                "test",
                "--db",
                str(db),
                "--json",
            ]
        )
        == 2
    )
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["code"] == "STALE_SNAPSHOT"

    # 5. Triage with matching snapshot -> exit 0
    assert (
        main(
            [
                "triage",
                "--id",
                finding["id"],
                "--snapshot",
                finding["snapshot_hash"],
                "--action",
                "ignore",
                "--reason",
                "accepted",
                "--db",
                str(db),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # 6. Pending now hides ignored item
    assert main(["pending", "--profile", str(profile), "--db", str(db), "--json"]) == 0
    pending_after = json.loads(capsys.readouterr().out)
    assert pending_after["pending_count"] == 0
    assert pending_after["ignored_hidden_count"] == 1


def _init_git_repo(repo: Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-b", "master"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_cli_review_skips_when_no_profile_matches(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "unmatched"
    repo.mkdir()
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()

    code = main(
        [
            "review",
            "--repo",
            str(repo),
            "--base",
            "master",
            "--profiles-dir",
            str(profiles_dir),
            "--json",
        ]
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "skipped"
    assert out["reason"] == "no_matching_profile"


def test_cli_review_worktree_auto_match_and_classification(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    import subprocess

    from waltz_smell_audit.models import RawFinding
    from waltz_smell_audit.stage12 import Stage12Result

    repo = tmp_path / "main_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    # Pre-existing violation in untouched file (must be filtered out of diff review)
    (repo / "pkg" / "untouched.py").write_text(
        "import subprocess\nsubprocess.run('ls', shell=True)\n", encoding="utf-8"
    )
    (repo / "pkg" / "a.py").write_text("from pkg import b\n", encoding="utf-8")
    (repo / "pkg" / "b.py").write_text("VALUE = 1\n", encoding="utf-8")
    _init_git_repo(repo)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Create a linked task worktree (as in 표준 PR 절차)
    wt = tmp_path / "wt_task"
    subprocess.run(
        ["git", "worktree", "add", "-b", "task/test", str(wt), "master"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    # Modify only pkg/b.py to introduce a runtime cycle with pkg/a.py (anchor is pkg.a)
    (wt / "pkg" / "b.py").write_text("from pkg import a\nVALUE = 2\n", encoding="utf-8")

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "demo.yaml").write_text(
        f"""
name: demo
repo_path: {repo}
scan_roots:
  python: [pkg]
security_boundaries:
  forbidden_patterns:
    - id: no-shell-true
      description: No shell=True
      pattern: 'shell\\s*=\\s*True'
      paths: ['pkg/**/*.py']
      severity: critical
test_coverage:
  mirror_rules:
    - source_root: pkg
      test_root: tests/pkg
      ignore_files: ['__init__.py']
""",
        encoding="utf-8",
    )

    def _fake_stage12(profile, current_snapshots, prev_snapshots, **kwargs):
        assert profile.repo_path == wt.resolve()
        assert kwargs["explicit_files"] == ["pkg/b.py"]
        assert kwargs["diff_base_ref"] == "master"
        return Stage12Result(
            findings=[
                RawFinding(
                    stage="code_smell",
                    rule_id="long-param-list",
                    category="structure",
                    severity="major",
                    confidence="high",
                    file_path="pkg/b.py",
                    symbol_name="fn",
                    summary="Too many parameters",
                    evidence_quote="VALUE = 2",
                ),
                RawFinding(
                    stage="code_smell",
                    rule_id="minor-naming-nit",
                    category="naming",
                    severity="style",
                    confidence="medium",
                    file_path="pkg/b.py",
                    symbol_name="VALUE",
                    summary="Style nit",
                    evidence_quote="VALUE = 2",
                ),
            ],
            scanned_files=["pkg/b.py"],
            stats={"changed_files": 1, "kept": 2},
        )

    monkeypatch.setattr("waltz_smell_audit.cli.run_stage1_and_stage2", _fake_stage12)

    nonexistent_db = tmp_path / "does_not_exist.db"
    code = main(
        [
            "review",
            "--repo",
            str(wt),
            "--base",
            "master",
            "--profiles-dir",
            str(profiles_dir),
            "--db",
            str(nonexistent_db),
            "--json",
        ]
    )
    assert code == 0
    # Strictly read-only: must never create DB or lock file
    assert not nonexistent_db.exists()
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["profile"] == "demo"
    assert out["changed_files"] == ["pkg/b.py"]
    assert out["ignored_hidden_count"] == 0

    # Untouched file's no-shell-true must NOT appear; runtime-cycle involving pkg/b.py MUST appear
    blocking_rules = {f["rule_id"] for f in out["blocking_findings"]}
    assert "runtime-cycle" in blocking_rules
    assert "no-shell-true" not in blocking_rules

    # Advisory has missing-mirror-test (Stage 0) + long-param-list (Stage 1/2 major); style is suppressed
    advisory_rules = {f["rule_id"] for f in out["advisory_findings"]}
    assert advisory_rules == {"missing-mirror-test", "long-param-list"}
    assert out["suppressed_count"] == 1


def test_cli_review_hides_ignored_and_resurfaces_on_deterioration(tmp_path: Path, capsys) -> None:
    import subprocess

    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    base_lines = "\n".join(f"LINE_{i} = {i}" for i in range(10))
    (repo / "pkg" / "mod.py").write_text(
        f'DOC = "without --yolo"\n{base_lines}\n',
        encoding="utf-8",
    )
    _init_git_repo(repo)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    profile = profiles_dir / "demo.yaml"
    profile.write_text(
        f"""
name: demo
repo_path: {repo}
scan_roots:
  python: [pkg]
security_boundaries:
  forbidden_patterns:
    - id: no-yolo-flag
      description: No --yolo
      pattern: '--yolo'
      paths: ['pkg/**/*.py']
      severity: critical
""",
        encoding="utf-8",
    )
    db = tmp_path / "audit.db"

    # 1. Seed audit.db via scan and ignore the false-positive no-yolo-flag (count=1)
    assert main(["scan", "--profile", str(profile), "--arch-only", "--db", str(db), "--json"]) == 0
    capsys.readouterr()
    assert main(["pending", "--profile", str(profile), "--db", str(db), "--json"]) == 0
    finding = json.loads(capsys.readouterr().out)["findings"][0]
    assert (
        main(
            [
                "triage",
                "--id",
                finding["id"],
                "--snapshot",
                finding["snapshot_hash"],
                "--action",
                "ignore",
                "--reason",
                "docstring mention only",
                "--db",
                str(db),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # 2. Modify pkg/mod.py without adding another --yolo hit (<20% LOC growth) -> stays hidden
    (repo / "pkg" / "mod.py").write_text(
        f'DOC = "without --yolo"\n{base_lines}\nX = 1\n',
        encoding="utf-8",
    )
    assert (
        main(
            [
                "review",
                "--repo",
                str(repo),
                "--base",
                "HEAD",
                "--profiles-dir",
                str(profiles_dir),
                "--db",
                str(db),
                "--arch-only",
                "--json",
            ]
        )
        == 0
    )
    out_hidden = json.loads(capsys.readouterr().out)
    assert out_hidden["blocking_count"] == 0
    assert out_hidden["ignored_hidden_count"] == 1

    # 3. Add a second --yolo occurrence (count 1 -> 2) -> resurfaces as blocking with reopen_reason
    (repo / "pkg" / "mod.py").write_text(
        f'DOC = "without --yolo"\n{base_lines}\nCMD = "hermes chat --yolo"\n',
        encoding="utf-8",
    )
    assert (
        main(
            [
                "review",
                "--repo",
                str(repo),
                "--base",
                "HEAD",
                "--profiles-dir",
                str(profiles_dir),
                "--db",
                str(db),
                "--arch-only",
                "--json",
            ]
        )
        == 0
    )
    out_reopened = json.loads(capsys.readouterr().out)
    assert out_reopened["blocking_count"] == 1
    assert out_reopened["ignored_hidden_count"] == 0
    assert out_reopened["blocking_findings"][0]["rule_id"] == "no-yolo-flag"
    assert "count increased from 1 to 2" in out_reopened["blocking_findings"][0]["reopen_reason"]


def test_profile_resolution_prefers_xdg_config_and_skips_examples(
    tmp_path: Path, monkeypatch
) -> None:
    from waltz_smell_audit.profile import match_profile_for_repo, resolve_profile_path

    repo = tmp_path / "target_repo"
    repo.mkdir()

    xdg_config = tmp_path / "xdg"
    user_profiles = xdg_config / "waltz-smell-audit" / "profiles"
    user_profiles.mkdir(parents=True)

    fallback_profiles = tmp_path / "repo_profiles"
    fallback_profiles.mkdir()

    # Example profile in fallback dir must be ignored by auto-match
    (fallback_profiles / "demo.example.yaml").write_text(
        f"name: demo-example\nrepo_path: {repo}\n",
        encoding="utf-8",
    )
    (fallback_profiles / "demo.yaml").write_text(
        f"name: demo-fallback\nrepo_path: {tmp_path / 'other'}\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("WALTZ_SMELL_AUDIT_PROFILES_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setattr("waltz_smell_audit.profile.DEFAULT_PROFILES_DIR", fallback_profiles)

    # Without a non-example match, auto-match returns None
    assert match_profile_for_repo(repo) is None

    # User profile in XDG config wins over fallback for same name and matches repo
    user_demo = user_profiles / "demo.yaml"
    user_demo.write_text(
        f"name: demo-user\nrepo_path: {repo}\n",
        encoding="utf-8",
    )
    assert resolve_profile_path("demo") == user_demo.resolve()
    matched = match_profile_for_repo(repo)
    assert matched is not None
    assert matched.name == "demo-user"

    # WALTZ_SMELL_AUDIT_PROFILES_DIR takes highest precedence
    env_profiles = tmp_path / "env_profiles"
    env_profiles.mkdir()
    env_demo = env_profiles / "demo.yaml"
    env_demo.write_text(
        f"name: demo-env\nrepo_path: {repo}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WALTZ_SMELL_AUDIT_PROFILES_DIR", str(env_profiles))
    assert resolve_profile_path("demo") == env_demo.resolve()


def test_cli_scan_full_preserves_findings_on_skill_excluded_files(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    from waltz_smell_audit.models import RawFinding
    from waltz_smell_audit.stage12 import Stage12Result

    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "legacy").mkdir(parents=True)
    (repo / "app" / "view.py").write_text("def render():\n    return 1\n", encoding="utf-8")
    (repo / "legacy" / "old.py").write_text("def legacy_fn():\n    return 2\n", encoding="utf-8")

    skill_md = tmp_path / "app_skill.md"
    skill_md.write_text("## Avoid Inline Logic\n- Keep views thin.\n", encoding="utf-8")

    profile = tmp_path / "profile.yaml"
    profile.write_text(
        f"""
name: partial-skill-repo
repo_path: {repo}
scan_roots:
  python: [app, legacy]
review_skills:
  packs:
    - id: app-only
      path: {skill_md}
      loader: generic_skill
      paths: ["app/**"]
      mode: merged
""",
        encoding="utf-8",
    )
    db = tmp_path / "audit.db"

    # Seed open findings on BOTH app/view.py and legacy/old.py (e.g. from an earlier config)
    from waltz_smell_audit.profile import DeteriorationPolicy
    from waltz_smell_audit.store import AuditStore

    store = AuditStore(db)
    seed_run = store.start_run("partial-skill-repo", str(repo), "seed123", "full")
    store.reconcile_findings(
        repo_name="partial-skill-repo",
        run_id=seed_run,
        git_sha="seed123",
        stages_scanned=("code_smell",),
        raw_findings=[
            RawFinding(
                stage="code_smell",
                rule_id="old-smell-app",
                category="structure",
                severity="major",
                confidence="high",
                file_path="app/view.py",
                symbol_name="render",
                summary="App finding to be resolved",
                evidence_quote="return 1",
                evidence_verified=True,
            ),
            RawFinding(
                stage="code_smell",
                rule_id="old-smell-legacy",
                category="structure",
                severity="major",
                confidence="high",
                file_path="legacy/old.py",
                symbol_name="legacy_fn",
                summary="Legacy finding excluded from current skill paths",
                evidence_quote="return 2",
                evidence_verified=True,
            ),
        ],
        file_locs={"app/view.py": 2, "legacy/old.py": 2},
        policy=DeteriorationPolicy(),
        resolve_missing=True,
        scanned_files={"app/view.py", "legacy/old.py"},
    )
    store.finish_run(seed_run, 0, {})

    def _fake_stage12(prof, current_snapshots, prev_snapshots, **kwargs):
        assert kwargs["full"] is True
        # Only app/view.py matches review_skills paths: ["app/**"]
        return Stage12Result(
            findings=[],
            scanned_files=["app/view.py"],
            stats={"changed_files": 2, "batches": 1, "kept": 0},
        )

    monkeypatch.setattr("waltz_smell_audit.cli.run_stage1_and_stage2", _fake_stage12)

    assert main(["scan", "--profile", str(profile), "--full", "--db", str(db), "--json"]) == 0
    capsys.readouterr()

    assert main(["pending", "--profile", str(profile), "--db", str(db), "--json"]) == 0
    pending = json.loads(capsys.readouterr().out)
    remaining_rules = {f["rule_id"] for f in pending["findings"]}
    # app/view.py was scanned and clean -> resolved; legacy/old.py was excluded -> preserved open
    assert "old-smell-app" not in remaining_rules
    assert "old-smell-legacy" in remaining_rules

    # Deleting legacy/old.py still auto-resolves its finding even when excluded by skill paths
    (repo / "legacy" / "old.py").unlink()
    assert main(["scan", "--profile", str(profile), "--full", "--db", str(db), "--json"]) == 0
    capsys.readouterr()
    assert main(["pending", "--profile", str(profile), "--db", str(db), "--json"]) == 0
    pending_after_delete = json.loads(capsys.readouterr().out)
    assert pending_after_delete["pending_count"] == 0


def test_cli_scan_worker_error_exits_1_without_mutating_code_smell_findings(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    from waltz_smell_audit.models import RawFinding
    from waltz_smell_audit.profile import DeteriorationPolicy
    from waltz_smell_audit.store import AuditStore
    from waltz_smell_audit.worker import WorkerError

    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    profile = tmp_path / "profile.yaml"
    profile.write_text(
        f"name: abort-repo\nrepo_path: {repo}\nscan_roots:\n  python: [pkg]\n",
        encoding="utf-8",
    )
    db = tmp_path / "audit.db"

    store = AuditStore(db)
    seed_run = store.start_run("abort-repo", str(repo), "seed", "full")
    store.reconcile_findings(
        repo_name="abort-repo",
        run_id=seed_run,
        git_sha="seed",
        stages_scanned=("code_smell",),
        raw_findings=[
            RawFinding(
                stage="code_smell",
                rule_id="existing-smell",
                category="structure",
                severity="major",
                confidence="high",
                file_path="pkg/mod.py",
                symbol_name="f",
                summary="Must remain open on Stage 1 abort",
                evidence_quote="return 1",
                evidence_verified=True,
            )
        ],
        file_locs={"pkg/mod.py": 2},
        policy=DeteriorationPolicy(),
        resolve_missing=True,
        scanned_files={"pkg/mod.py"},
    )
    store.finish_run(seed_run, 0, {})

    def _boom(*args, **kwargs):
        raise WorkerError("parallel worker failed")

    monkeypatch.setattr("waltz_smell_audit.cli.run_stage1_and_stage2", _boom)

    assert main(["scan", "--profile", str(profile), "--full", "--db", str(db), "--json"]) == 1
    capsys.readouterr()

    assert main(["pending", "--profile", str(profile), "--db", str(db), "--json"]) == 0
    pending = json.loads(capsys.readouterr().out)
    assert [f["rule_id"] for f in pending["findings"]] == ["existing-smell"]


def test_cli_review_surfaces_transitive_client_imports_server_when_helper_changes(
    tmp_path: Path, capsys
) -> None:
    import subprocess

    repo = tmp_path / "next_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "lib" / "db").mkdir(parents=True)
    (repo / "tsconfig.json").write_text(
        '{"compilerOptions": {"paths": {"@/*": ["./*"]}}}',
        encoding="utf-8",
    )
    (repo / "app" / "page.tsx").write_text(
        "'use client';\n"
        "import { getLabel } from '@/lib/helper';\n"
        "export const Page = () => <div>{getLabel()}</div>;\n",
        encoding="utf-8",
    )
    (repo / "lib" / "helper.ts").write_text(
        "export const getLabel = () => 'safe';\n",
        encoding="utf-8",
    )
    (repo / "lib" / "db" / "pool.ts").write_text(
        "export const queryLabel = () => 'from-db';\n",
        encoding="utf-8",
    )

    _init_git_repo(repo)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Modify ONLY intermediate helper.ts to introduce transitive leak from app/page.tsx -> lib/db/pool.ts
    (repo / "lib" / "helper.ts").write_text(
        "import { queryLabel } from '@/lib/db/pool';\n"
        "export const getLabel = () => queryLabel();\n",
        encoding="utf-8",
    )

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "next.yaml").write_text(
        f"""
name: next-demo
repo_path: {repo}
languages: [typescript]
scan_roots:
  typescript: [app, lib]
architecture:
  nextjs:
    server_only_patterns:
      - lib/db/**
""",
        encoding="utf-8",
    )

    code = main(
        [
            "review",
            "--repo",
            str(repo),
            "--base",
            "master",
            "--profiles-dir",
            str(profiles_dir),
            "--arch-only",
            "--json",
        ]
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["changed_files"] == ["lib/helper.ts"]
    assert out["blocking_count"] == 1
    hit = out["blocking_findings"][0]
    assert hit["rule_id"] == "client-imports-server"
    assert hit["severity"] == "critical"
    assert hit["file_path"] == "app/page.tsx"
    assert hit["symbol_name"] == "lib/db/pool.ts"


def test_cli_arch_only_then_incremental_scan_runs_stage12_once(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    from waltz_smell_audit.stage12 import run_stage1_and_stage2 as real_run_stage12
    from waltz_smell_audit.worker import WorkerResult

    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (repo / "pkg" / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")

    skill_md = tmp_path / "skill.md"
    skill_md.write_text("## Keep Functions Simple\n- Avoid dead code.\n", encoding="utf-8")

    profile = tmp_path / "profile.yaml"
    profile.write_text(
        f"""
name: arch-then-inc
repo_path: {repo}
scan_roots:
  python: [pkg]
review_skills:
  packs:
    - id: general
      path: {skill_md}
      loader: generic_skill
      paths: ["**/*"]
      mode: merged
""",
        encoding="utf-8",
    )
    db = tmp_path / "audit.db"

    worker_calls = 0

    def _fake_worker(*, prompt: str, schema: dict, model: str) -> WorkerResult:
        nonlocal worker_calls
        worker_calls += 1
        return WorkerResult(
            structured_output={"findings": []},
            usage={"input_tokens": 10, "output_tokens": 5},
            duration_seconds=0.01,
            model=model,
        )

    monkeypatch.setattr(
        "waltz_smell_audit.cli.run_stage1_and_stage2",
        lambda *args, **kwargs: real_run_stage12(*args, **kwargs, worker_fn=_fake_worker),
    )

    # 1. --arch-only records Stage 0 snapshots but leaves stage12_sha256 NULL
    assert main(["scan", "--profile", str(profile), "--arch-only", "--db", str(db), "--json"]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["stage12"] == {"skipped": True}
    assert worker_calls == 0

    # 2. Subsequent incremental scan MUST scan all files in Stage 1/2 (not 0 changed_files)
    assert main(["scan", "--profile", str(profile), "--db", str(db), "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["stage12"]["changed_files"] == 2
    assert out2["stage12"]["batches"] == 1
    assert worker_calls == 1

    # 3. Second incremental scan with unchanged files sees changed_files == 0
    assert main(["scan", "--profile", str(profile), "--db", str(db), "--json"]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["stage12"]["changed_files"] == 0
    assert out3["stage12"]["batches"] == 0
    assert worker_calls == 1
