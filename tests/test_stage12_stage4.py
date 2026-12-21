"""Mocked tests for Stage 1/2 (incremental batching, evidence check, verifier) and Stage 4 planner."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from waltz_smell_audit.profile import DeteriorationPolicy, RepoProfile, TestMirrorRule
from waltz_smell_audit.stage4 import (
    _extract_source_snippet,
    _resolve_mirror_test_context,
    generate_plan,
)
from waltz_smell_audit.stage12 import (
    run_stage1_and_stage2,
    select_changed_files,
    select_git_changed_files,
    verify_evidence_mechanically,
)
from waltz_smell_audit.worker import WorkerResult


def _sample_profile(repo: Path) -> RepoProfile:
    return RepoProfile(
        name="demo",
        repo_path=repo,
        languages=("python",),
        python_roots=("pkg",),
        javascript_roots=(),
        exclude_paths=(),
        models={
            "stage1_scan": "gemini-4-hydrogen-low",
            "stage2_verify": "gemini-4-neon-medium",
            "stage4_plan": "gemini-4-neon-high",
        },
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
        code_smells={"batch_max_tokens": 35000},
    )


def test_incremental_file_selection() -> None:
    cur = {"a.py": ("sha_a2", 50), "b.py": ("sha_b1", 40), "c.py": ("sha_c1", 20)}
    prev = {
        "a.py": {"content_sha256": "sha_a1"},
        "b.py": {"content_sha256": "sha_b1"},
    }
    assert select_changed_files(cur, prev, full=False) == ["a.py", "c.py"]
    assert select_changed_files(cur, prev, full=True) == ["a.py", "b.py", "c.py"]


def test_stage12_mechanical_evidence_and_verifier_filter(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "calc.py").write_text(
        "def compute(x):\n    if x == 9999:\n        return None\n    return x * 2\n",
        encoding="utf-8",
    )
    assert verify_evidence_mechanically(tmp_path, "pkg/calc.py", "if x == 9999:") is True
    assert verify_evidence_mechanically(tmp_path, "pkg/calc.py", "nonexistent_code()") is False

    calls: list[str] = []

    def fake_worker(
        *, prompt: str, schema: dict[str, Any], model: str, **kwargs: Any
    ) -> WorkerResult:
        calls.append(model)
        if model == "gemini-4-hydrogen-low":
            return WorkerResult(
                structured_output={
                    "findings": [
                        {
                            "smell_id": "Magic Numbers",
                            "category": "data",
                            "severity": "minor",
                            "confidence": "high",
                            "file_path": "pkg/calc.py",
                            "symbol_name": "compute",
                            "evidence_quote": "if x == 9999:",
                            "summary": "Sentinel 9999 used inline",
                        },
                        {
                            "smell_id": "Hallucinated Smell",
                            "category": "data",
                            "severity": "major",
                            "confidence": "high",
                            "file_path": "pkg/calc.py",
                            "symbol_name": "compute",
                            "evidence_quote": "this_line_does_not_exist()",
                            "summary": "Fabricated finding",
                        },
                        {
                            "smell_id": "Trivial Nit",
                            "category": "naming",
                            "severity": "style",
                            "confidence": "low",
                            "file_path": "pkg/calc.py",
                            "symbol_name": "compute",
                            "evidence_quote": "return x * 2",
                            "summary": "Nitpicky variable name",
                        },
                    ]
                },
                usage={"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100},
                duration_seconds=1.2,
                model=model,
            )
        # Stage 2 verifier receives only the 2 mechanically verified items (index 0 and 1)
        return WorkerResult(
            structured_output={
                "verdicts": [
                    {
                        "index": 0,
                        "keep": True,
                        "severity": "minor",
                        "confidence": "high",
                        "refined_summary": "Extract sentinel 9999 into a named constant.",
                        "reject_reason": "",
                    },
                    {
                        "index": 1,
                        "keep": False,
                        "severity": "style",
                        "confidence": "low",
                        "refined_summary": "",
                        "reject_reason": "Trivial style nit",
                    },
                ]
            },
            usage={"input_tokens": 500, "output_tokens": 80, "total_tokens": 580},
            duration_seconds=0.8,
            model=model,
        )

    res = run_stage1_and_stage2(
        _sample_profile(tmp_path),
        current_snapshots={"pkg/calc.py": ("sha1", 4)},
        prev_snapshots={},
        worker_fn=fake_worker,
    )
    assert calls == ["gemini-4-hydrogen-low", "gemini-4-neon-medium"]
    assert res.stats["raw_candidates"] == 3
    assert res.stats["evidence_rejected"] == 1
    assert res.stats["verifier_rejected"] == 1
    assert res.stats["kept"] == 1
    assert res.findings[0].rule_id == "magic-numbers"
    assert res.stats["usage"]["total_tokens"] == 1680


def test_stage4_plan_generates_local_markdown_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plans_dir = tmp_path / "plans"

    def fake_planner(
        *, prompt: str, schema: dict[str, Any], model: str, **kwargs: Any
    ) -> WorkerResult:
        assert model == "gemini-4-neon-high"
        return WorkerResult(
            structured_output={
                "title": "Break kernel payload/briefing cycle",
                "executive_summary": "Extract shared text sanitization helpers to break the 3-way cycle.",
                "safety_net_tests": [
                    {
                        "finding_ids": ["f_ff12cb58"],
                        "target_test_file": "tests/waltz/kernel/test_payload_characterization.py",
                        "behaviors_to_lock": [
                            "Lock wake payload output format before extracting helpers"
                        ],
                        "run_before_refactor": "pytest -rs tests/waltz/kernel/test_payload_characterization.py",
                    }
                ],
                "refactoring_proposals": [
                    {
                        "finding_ids": ["f_ff12cb58"],
                        "goal": "Remove runtime cycle between payload, briefing, and triage",
                        "affected_files": ["waltz/kernel/payload.py", "waltz/kernel/briefing.py"],
                        "steps": [
                            "Create waltz/kernel/text_sanitize.py",
                            "Remove deferred imports",
                        ],
                        "pr_sizing": "1 small PR (~150 LOC diff)",
                    }
                ],
                "guardrail_designs": [
                    {
                        "finding_ids": ["f_ff12cb58"],
                        "guardrail_type": "AST architecture unit test",
                        "target_test_or_config": "tests/waltz/test_architecture_guardrails.py",
                        "enforcement_rule": "Fail pytest if any runtime SCC exists in waltz/kernel",
                    }
                ],
                "risks_and_verification": ["Run pytest -rs and mypy strict after extraction"],
            },
            usage={"input_tokens": 800, "output_tokens": 250, "total_tokens": 1050},
            duration_seconds=2.1,
            model=model,
        )

    res = generate_plan(
        profile=_sample_profile(repo),
        git_sha="abc123",
        planned_findings=[
            {
                "id": "f_ff12cb58",
                "status": "planned_refactor",
                "with_guardrail": True,
                "with_safety_net": True,
                "severity": "critical",
                "rule_id": "runtime-cycle",
                "file_path": "waltz/kernel/briefing.py",
                "symbol_name": "briefing<->payload<->triage",
                "summary": "3-way runtime cycle",
                "triage_reason": "break cycle first",
            }
        ],
        plans_dir=plans_dir,
        worker_fn=fake_planner,
    )
    assert res.output_path.is_file()
    md = res.output_path.read_text(encoding="utf-8")
    assert "Break kernel payload/briefing cycle" in md
    assert "## Safety-Net Tests (Pre-Refactor)" in md
    assert "tests/waltz/kernel/test_payload_characterization.py" in md
    assert "tests/waltz/test_architecture_guardrails.py" in md
    # Target repo remains untouched
    assert list(repo.iterdir()) == []


def test_git_since_selection_and_diff_hunk_injection(tmp_path: Path) -> None:
    repo = tmp_path / "gitrepo"
    (repo / "pkg").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

    (repo / "pkg" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (repo / "pkg" / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()

    # Modify only pkg/a.py
    (repo / "pkg" / "a.py").write_text("def a():\n    return 9999\n", encoding="utf-8")
    snapshots = {"pkg/a.py": ("sha_a2", 2), "pkg/b.py": ("sha_b1", 2)}

    changed = select_git_changed_files(repo, base_sha, snapshots)
    assert changed == ["pkg/a.py"]

    seen_prompts: list[str] = []

    def capture_worker(
        *, prompt: str, schema: dict[str, Any], model: str, **kwargs: Any
    ) -> WorkerResult:
        seen_prompts.append(prompt)
        return WorkerResult(
            structured_output={"findings": []},
            usage={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
            duration_seconds=0.5,
            model=model,
        )

    res = run_stage1_and_stage2(
        _sample_profile(repo),
        current_snapshots=snapshots,
        prev_snapshots={},
        explicit_files=changed,
        diff_base_ref=base_sha,
        worker_fn=capture_worker,
    )
    assert res.scanned_files == ["pkg/a.py"]
    assert len(seen_prompts) == 1
    assert "DIFF FOCUS:" in seen_prompts[0]
    assert "+    return 9999" in seen_prompts[0]


def test_stage4_collects_ast_snippet_and_mirror_test_context(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests" / "pkg").mkdir(parents=True)
    (repo / "pkg" / "engine.py").write_text(
        "class Engine:\n"
        "    def bind_route(self, lock):\n"
        "        lock.acquire(timeout=10.0)\n"
        "        return 'bound'\n"
        "    def other(self):\n"
        "        return 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "pkg" / "test_engine.py").write_text(
        "def test_bind_route_ok():\n    assert True\n\ndef test_other():\n    assert True\n",
        encoding="utf-8",
    )

    profile = _sample_profile(repo)
    profile = RepoProfile(
        **{
            **profile.__dict__,
            "test_mirror_rules": (TestMirrorRule(source_root="pkg", test_root="tests/pkg"),),
        }
    )

    snippet = _extract_source_snippet(repo, "pkg/engine.py", "Engine.bind_route")
    assert "def bind_route" in snippet
    assert "lock.acquire(timeout=10.0)" in snippet
    assert "def other" not in snippet

    test_ctx = _resolve_mirror_test_context(profile, "pkg/engine.py")
    assert "tests/pkg/test_engine.py" in test_ctx
    assert "test_bind_route_ok" in test_ctx

    missing_ctx = _resolve_mirror_test_context(profile, "pkg/missing.py")
    assert "mirrored test missing (expected: tests/pkg/test_missing.py)" in missing_ctx

    captured: list[str] = []

    def capture_planner(
        *, prompt: str, schema: dict[str, Any], model: str, **kwargs: Any
    ) -> WorkerResult:
        captured.append(prompt)
        return WorkerResult(
            structured_output={
                "title": "Fix lock acquire",
                "executive_summary": "Check lock.acquire return value.",
                "safety_net_tests": [],
                "refactoring_proposals": [],
                "guardrail_designs": [],
                "risks_and_verification": [],
            },
            usage={"total_tokens": 200},
            duration_seconds=1.0,
            model=model,
        )

    generate_plan(
        profile=profile,
        git_sha="deadbeef",
        planned_findings=[
            {
                "id": "f_1",
                "status": "planned_refactor",
                "with_safety_net": True,
                "with_guardrail": False,
                "severity": "major",
                "rule_id": "unchecked-lock",
                "file_path": "pkg/engine.py",
                "symbol_name": "Engine.bind_route",
                "summary": "Unchecked lock.acquire",
                "triage_reason": "fix race",
            }
        ],
        plans_dir=tmp_path / "plans",
        worker_fn=capture_planner,
    )
    assert len(captured) == 1
    assert "lock.acquire(timeout=10.0)" in captured[0]
    assert "existing mirrored test: tests/pkg/test_engine.py" in captured[0]
