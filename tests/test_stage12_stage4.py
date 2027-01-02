"""Mocked tests for Stage 1/2 (incremental batching, evidence check, verifier) and Stage 4 planner."""

from __future__ import annotations

import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from waltz_smell_audit.profile import (
    DeteriorationPolicy,
    RepoProfile,
    ReviewSkillPack,
    ReviewSkillsConfig,
    TestMirrorRule,
    WorkerConfig,
)
from waltz_smell_audit.stage4 import (
    STAGE4_SCHEMA,
    _extract_source_snippet,
    _resolve_mirror_test_context,
    generate_plan,
)
from waltz_smell_audit.stage12 import (
    STAGE1_SCHEMA,
    STAGE2_SCHEMA,
    run_stage1_and_stage2,
    select_changed_files,
    select_git_changed_files,
    verify_evidence_mechanically,
)
from waltz_smell_audit.worker import WorkerError, WorkerResult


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


def test_stage12_merged_multi_skill_single_worker_prompt_and_path_filtering(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "lib").mkdir(parents=True)
    (repo / "app" / "page.tsx").write_text(
        "export default function Page() { return fetch('/api/a'); }\n",
        encoding="utf-8",
    )
    (repo / "lib" / "util.py").write_text(
        "def helper(x):\n    return x + 42\n",
        encoding="utf-8",
    )

    smells_dir = tmp_path / "smells"
    smells_dir.mkdir()
    (smells_dir / "SKILL.md").write_text(
        "## Quick Smell Index\n- Magic Numbers\n",
        encoding="utf-8",
    )
    nextjs_md = tmp_path / "nextjs.md"
    nextjs_md.write_text(
        "## Avoid Waterfall Fetches\n- Batch independent fetches in parallel.\n",
        encoding="utf-8",
    )

    profile = replace(
        _sample_profile(repo),
        languages=("python", "typescript"),
        review_skills=ReviewSkillsConfig(
            max_parallel_workers=2,
            batch_max_tokens=35000,
            packs=(
                ReviewSkillPack(
                    id="code-smells",
                    path=smells_dir,
                    loader="code_smells_v1",
                    paths=("**/*",),
                    mode="merged",
                ),
                ReviewSkillPack(
                    id="nextjs-bp",
                    path=nextjs_md,
                    loader="generic_skill",
                    paths=("app/**",),
                    mode="merged",
                ),
            ),
        ),
    )

    stage1_prompts: list[str] = []

    def fake_worker(
        *, prompt: str, schema: dict[str, Any], model: str, **kwargs: Any
    ) -> WorkerResult:
        if model == "gemini-4-hydrogen-low":
            stage1_prompts.append(prompt)
            return WorkerResult(
                structured_output={
                    "findings": [
                        {
                            # Omit skill_id to verify `<pack.id>/` inference
                            "smell_id": "nextjs-bp/avoid-waterfall-fetches",
                            "category": "performance",
                            "severity": "major",
                            "confidence": "high",
                            "file_path": "app/page.tsx",
                            "symbol_name": "Page",
                            "evidence_quote": "return fetch('/api/a');",
                            "summary": "Sequential fetch in page",
                        },
                        {
                            # Wrong path for nextjs-bp (applies only to app/**) -> mechanically rejected
                            "skill_id": "nextjs-bp",
                            "smell_id": "nextjs-bp/avoid-waterfall-fetches",
                            "category": "performance",
                            "severity": "minor",
                            "confidence": "medium",
                            "file_path": "lib/util.py",
                            "symbol_name": "helper",
                            "evidence_quote": "return x + 42",
                            "summary": "Out-of-scope finding",
                        },
                    ]
                },
                usage={"input_tokens": 1200, "output_tokens": 150, "total_tokens": 1350},
                duration_seconds=1.0,
                model=model,
            )
        return WorkerResult(
            structured_output={
                "verdicts": [
                    {
                        "index": 0,
                        "keep": True,
                        "severity": "major",
                        "confidence": "high",
                        "refined_summary": "Parallelize fetches in Page.",
                        "reject_reason": "",
                    }
                ]
            },
            usage={"input_tokens": 400, "output_tokens": 60, "total_tokens": 460},
            duration_seconds=0.5,
            model=model,
        )

    res = run_stage1_and_stage2(
        profile,
        current_snapshots={
            "app/page.tsx": ("sha_page", 1),
            "lib/util.py": ("sha_util", 2),
        },
        prev_snapshots={},
        worker_fn=fake_worker,
    )

    # Single merged Stage 1 worker call for both packs
    assert len(stage1_prompts) == 1
    assert "### Skill: code-smells (Applies ONLY to files matching: **/*)" in stage1_prompts[0]
    assert "### Skill: nextjs-bp (Applies ONLY to files matching: app/**)" in stage1_prompts[0]
    assert "nextjs-bp/avoid-waterfall-fetches" in stage1_prompts[0]

    assert res.scanned_files == ["app/page.tsx", "lib/util.py"]
    assert res.stats["batches"] == 1
    assert res.stats["evidence_rejected"] == 1
    assert res.stats["by_skill"]["merged:code-smells+nextjs-bp"]["total_tokens"] == 1350
    assert len(res.findings) == 1
    assert res.findings[0].details["skill_id"] == "nextjs-bp"
    assert res.findings[0].rule_id == "nextjs-bp/avoid-waterfall-fetches"


def test_stage12_parallel_execution_and_cross_skill_stage2_chunk_grouping(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    # Create 16 files so two parallel skills generate > 30 candidates total,
    # with file pkg/m_overlap.py sitting right across the 30-item boundary.
    snapshots: dict[str, tuple[str, int]] = {}
    for idx in range(16):
        name = f"pkg/f_{idx:02d}.py"
        (repo / name).write_text(
            f"def fn_{idx}():\n    val = {idx + 100}\n    return val\n",
            encoding="utf-8",
        )
        snapshots[name] = (f"sha_{idx}", 3)
    # Add an extra file excluded by both skills' path globs
    (repo / "ignored.py").write_text("X = 1\n", encoding="utf-8")
    snapshots["ignored.py"] = ("sha_ignored", 1)

    skill_a = tmp_path / "skill_a.md"
    skill_a.write_text("## Broad Smell\n- Detect general issues.\n", encoding="utf-8")
    skill_b = tmp_path / "skill_b.md"
    skill_b.write_text("## Specialist Smell\n- Detect specialist issues.\n", encoding="utf-8")

    profile = replace(
        _sample_profile(repo),
        review_skills=ReviewSkillsConfig(
            max_parallel_workers=2,
            batch_max_tokens=35000,
            packs=(
                ReviewSkillPack(
                    id="skill-a",
                    path=skill_a,
                    loader="generic_skill",
                    paths=("pkg/**",),
                    mode="parallel",
                    model="model-skill-a",
                ),
                ReviewSkillPack(
                    id="skill-b",
                    path=skill_b,
                    loader="generic_skill",
                    paths=("pkg/**",),
                    mode="parallel",
                    model="model-skill-b",
                ),
            ),
        ),
    )

    both_started = threading.Barrier(2)
    stage2_chunks: list[str] = []

    def fake_worker(
        *, prompt: str, schema: dict[str, Any], model: str, **kwargs: Any
    ) -> WorkerResult:
        if model in ("model-skill-a", "model-skill-b"):
            # Prove both parallel skill workers run concurrently in the ThreadPoolExecutor
            both_started.wait(timeout=5.0)
            skill_id = "skill-a" if model == "model-skill-a" else "skill-b"
            findings = []
            for idx in range(16):
                # Skill A emits 2 candidates per file for f_00..f_14 (30 items) plus 1 for f_15;
                # Skill B emits 1 overlapping candidate on f_14 and f_15 -> total 33 candidates (>30)
                if skill_id == "skill-a":
                    findings.append(
                        {
                            "skill_id": skill_id,
                            "smell_id": "skill-a/broad-smell",
                            "category": "structure",
                            "severity": "minor",
                            "confidence": "medium",
                            "file_path": f"pkg/f_{idx:02d}.py",
                            "symbol_name": f"fn_{idx}",
                            "evidence_quote": f"val = {idx + 100}",
                            "summary": f"Broad finding {idx}",
                        }
                    )
                    if idx < 15:
                        findings.append(
                            {
                                "skill_id": skill_id,
                                "smell_id": "skill-a/broad-smell-extra",
                                "category": "structure",
                                "severity": "minor",
                                "confidence": "low",
                                "file_path": f"pkg/f_{idx:02d}.py",
                                "symbol_name": f"fn_{idx}_b",
                                "evidence_quote": "return val",
                                "summary": f"Extra finding {idx}",
                            }
                        )
                elif idx >= 14:
                    findings.append(
                        {
                            "skill_id": skill_id,
                            "smell_id": "skill-b/specialist-smell",
                            "category": "security",
                            "severity": "major",
                            "confidence": "high",
                            "file_path": f"pkg/f_{idx:02d}.py",
                            "symbol_name": f"fn_{idx}",
                            "evidence_quote": f"val = {idx + 100}",
                            "summary": f"Specialist finding {idx}",
                        }
                    )
            return WorkerResult(
                structured_output={"findings": findings},
                usage={"input_tokens": 500, "output_tokens": 100, "total_tokens": 600},
                duration_seconds=0.4,
                model=model,
            )

        # Stage 2 verifier chunk
        stage2_chunks.append(prompt)
        cand_lines = [line for line in prompt.splitlines() if line.startswith("[")]
        verdicts = []
        for idx, line in enumerate(cand_lines):
            # Reject cross-skill broad duplicates when specialist exists on f_14/f_15
            is_dup = "[skill=skill-a] skill-a/broad-smell " in line and (
                "pkg/f_14.py" in line or "pkg/f_15.py" in line
            )
            verdicts.append(
                {
                    "index": idx,
                    "keep": not is_dup,
                    "severity": "major" if "skill-b" in line else "minor",
                    "confidence": "high",
                    "refined_summary": f"Verified item {idx}",
                    "reject_reason": "Duplicate of specialist finding" if is_dup else "",
                }
            )
        return WorkerResult(
            structured_output={"verdicts": verdicts},
            usage={"input_tokens": 300, "output_tokens": 50, "total_tokens": 350},
            duration_seconds=0.3,
            model=model,
        )

    res = run_stage1_and_stage2(
        profile,
        current_snapshots=snapshots,
        prev_snapshots={},
        worker_fn=fake_worker,
    )

    # ignored.py was not matched by any skill pack
    assert "ignored.py" not in res.scanned_files
    assert len(res.scanned_files) == 16

    # Usage tracked separately per parallel skill
    assert res.stats["by_skill"]["skill-a"]["total_tokens"] == 600
    assert res.stats["by_skill"]["skill-b"]["total_tokens"] == 600
    assert res.stats["raw_candidates"] == 33
    assert res.stats["verifier_rejected"] == 2

    # >30 candidates split into 2 Stage 2 chunks, and same-file candidates for f_14 and f_15
    # from skill-a and skill-b MUST land together in chunk 2 (never split across chunks).
    assert len(stage2_chunks) == 2
    assert "cross-skill semantic duplicate" in stage2_chunks[0]
    assert "pkg/f_14.py" not in stage2_chunks[0]
    assert "[skill=skill-a]" in stage2_chunks[1] and "[skill=skill-b]" in stage2_chunks[1]
    assert stage2_chunks[1].count("pkg/f_14.py") == 3
    assert stage2_chunks[1].count("pkg/f_15.py") == 2

    # Kept findings preserve skill_id attribution
    f14_kept = [f for f in res.findings if f.file_path == "pkg/f_14.py"]
    assert {f.details["skill_id"] for f in f14_kept} == {"skill-a", "skill-b"}
    assert any(f.rule_id == "skill-b/specialist-smell" for f in f14_kept)


def test_stage12_parallel_abort_cancels_queued_futures_and_raises(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")

    packs = []
    for idx in range(4):
        md = tmp_path / f"s{idx}.md"
        md.write_text(f"## Rule {idx}\n- Check {idx}.\n", encoding="utf-8")
        packs.append(
            ReviewSkillPack(
                id=f"s{idx}",
                path=md,
                loader="generic_skill",
                paths=("pkg/**",),
                mode="parallel",
                model=f"model-{idx}",
            )
        )

    profile = replace(
        _sample_profile(repo),
        review_skills=ReviewSkillsConfig(
            max_parallel_workers=1,
            batch_max_tokens=35000,
            packs=tuple(packs),
        ),
    )

    started_models: list[str] = []

    def failing_worker(
        *, prompt: str, schema: dict[str, Any], model: str, **kwargs: Any
    ) -> WorkerResult:
        started_models.append(model)
        if model == "model-0":
            raise WorkerError("simulated parallel skill failure")
        return WorkerResult(
            structured_output={"findings": []},
            usage={"total_tokens": 10},
            duration_seconds=0.1,
            model=model,
        )

    with pytest.raises(WorkerError, match="simulated parallel skill failure"):
        run_stage1_and_stage2(
            profile,
            current_snapshots={"pkg/a.py": ("sha_a", 1)},
            prev_snapshots={},
            worker_fn=failing_worker,
        )

    # With max_parallel_workers=1 and cancel_futures=True, queued packs s2/s3 never start
    assert len(started_models) < len(packs)
    assert started_models[0] == "model-0"


def test_stage12_deduplicates_identical_fingerprints_after_stage2(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text("def run():\n    return 42\n", encoding="utf-8")

    s1 = tmp_path / "s1.md"
    s1.write_text("## Magic Number\n- Avoid magic literals.\n", encoding="utf-8")
    s2 = tmp_path / "s2.md"
    s2.write_text("## Magic Number\n- Avoid hardcoded constants.\n", encoding="utf-8")

    profile = replace(
        _sample_profile(repo),
        review_skills=ReviewSkillsConfig(
            max_parallel_workers=2,
            batch_max_tokens=35000,
            packs=(
                ReviewSkillPack(id="s1", path=s1, loader="generic_skill", mode="parallel"),
                ReviewSkillPack(id="s2", path=s2, loader="generic_skill", mode="parallel"),
            ),
        ),
    )

    def fake_worker(
        *, prompt: str, schema: dict[str, Any], model: str, **kwargs: Any
    ) -> WorkerResult:
        if model == "gemini-4-hydrogen-low":
            is_s1 = "### Skill: s1" in prompt
            return WorkerResult(
                structured_output={
                    "findings": [
                        {
                            "skill_id": "s1" if is_s1 else "s2",
                            "smell_id": "magic-number",
                            "category": "data",
                            "severity": "minor" if is_s1 else "major",
                            "confidence": "high",
                            "file_path": "pkg/mod.py",
                            "symbol_name": "run",
                            "evidence_quote": "return 42",
                            "summary": "s1 summary" if is_s1 else "s2 summary",
                        }
                    ]
                },
                usage={"total_tokens": 100},
                duration_seconds=0.2,
                model=model,
            )
        return WorkerResult(
            structured_output={
                "verdicts": [
                    {
                        "index": 0,
                        "keep": True,
                        "severity": "minor",
                        "confidence": "high",
                        "refined_summary": "Minor duplicate",
                        "reject_reason": "",
                    },
                    {
                        "index": 1,
                        "keep": True,
                        "severity": "major",
                        "confidence": "high",
                        "refined_summary": "Major duplicate",
                        "reject_reason": "",
                    },
                ]
            },
            usage={"total_tokens": 50},
            duration_seconds=0.1,
            model=model,
        )

    res = run_stage1_and_stage2(
        profile,
        current_snapshots={"pkg/mod.py": ("sha1", 2)},
        prev_snapshots={},
        worker_fn=fake_worker,
    )
    assert len(res.findings) == 1
    assert res.stats["kept"] == 1
    assert res.findings[0].severity == "major"


def test_stage12_and_stage4_dispatch_via_profile_worker_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "calc.py").write_text(
        "def compute(x):\n    return x * 9999\n", encoding="utf-8"
    )

    # 1. Stage 1/2 resolves Claude backend from profile.worker when worker_fn is omitted
    claude_calls: list[dict[str, Any]] = []

    def _fake_claude_worker(**kwargs: Any) -> WorkerResult:
        claude_calls.append(kwargs)
        if kwargs["model"] == "claude-haiku-4-5":
            return WorkerResult(
                structured_output={
                    "findings": [
                        {
                            "smell_id": "magic-number",
                            "category": "data",
                            "severity": "minor",
                            "confidence": "high",
                            "file_path": "pkg/calc.py",
                            "symbol_name": "compute",
                            "evidence_quote": "return x * 9999",
                            "summary": "Magic multiplier 9999",
                        }
                    ]
                },
                usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                duration_seconds=0.4,
                model=kwargs["model"],
            )
        return WorkerResult(
            structured_output={
                "verdicts": [
                    {
                        "index": 0,
                        "keep": True,
                        "severity": "minor",
                        "confidence": "high",
                        "refined_summary": "Name the constant 9999.",
                        "reject_reason": "",
                    }
                ]
            },
            usage={"input_tokens": 60, "output_tokens": 15, "total_tokens": 75},
            duration_seconds=0.3,
            model=kwargs["model"],
        )

    monkeypatch.setattr("waltz_smell_audit.worker.run_claude_worker", _fake_claude_worker)

    claude_profile = replace(
        _sample_profile(repo),
        models={
            "stage1_scan": "claude-haiku-4-5",
            "stage2_verify": "claude-sonnet-4-6",
            "stage4_plan": "claude-opus-4-6",
        },
        worker=WorkerConfig(backend="claude", binary="/opt/bin/claude-custom", timeout_sec=95),
    )

    s12_empty = run_stage1_and_stage2(
        claude_profile,
        current_snapshots={"pkg/calc.py": ("sha1", 2)},
        prev_snapshots={"pkg/calc.py": {"stage12_sha256": "sha1"}},
    )
    assert s12_empty.stats["worker_backend"] == "claude"
    assert claude_calls == []

    s12 = run_stage1_and_stage2(
        claude_profile,
        current_snapshots={"pkg/calc.py": ("sha1", 2)},
        prev_snapshots={},
    )
    assert s12.stats["worker_backend"] == "claude"
    assert len(claude_calls) == 2
    assert all(c["claude_bin"] == "/opt/bin/claude-custom" for c in claude_calls)
    assert all(c["timeout_sec"] == 95 for c in claude_calls)
    assert len(s12.findings) == 1

    # 2. Stage 4 resolves Codex backend from profile.worker when worker_fn is omitted
    codex_calls: list[dict[str, Any]] = []

    def _fake_codex_worker(**kwargs: Any) -> WorkerResult:
        codex_calls.append(kwargs)
        return WorkerResult(
            structured_output={
                "title": "Extract constant multiplier",
                "executive_summary": "Replace inline literal 9999 with a named constant.",
                "safety_net_tests": [],
                "refactoring_proposals": [],
                "guardrail_designs": [],
                "risks_and_verification": ["Run pytest"],
            },
            usage={"input_tokens": 200, "output_tokens": 80, "total_tokens": 280},
            duration_seconds=1.1,
            model=kwargs["model"],
        )

    monkeypatch.setattr("waltz_smell_audit.worker.run_codex_worker", _fake_codex_worker)

    codex_profile = replace(
        _sample_profile(repo),
        models={"stage4_plan": "gpt-5.4"},
        worker=WorkerConfig(backend="codex", binary="/opt/bin/codex-custom", timeout_sec=300),
    )

    plan_res = generate_plan(
        profile=codex_profile,
        git_sha="abc1234",
        planned_findings=[
            {
                "id": "f_codex1",
                "status": "planned_refactor",
                "with_safety_net": False,
                "with_guardrail": False,
                "severity": "minor",
                "rule_id": "magic-number",
                "file_path": "pkg/calc.py",
                "symbol_name": "compute",
                "summary": "Magic multiplier 9999",
                "triage_reason": "clarify constant",
            }
        ],
        plans_dir=tmp_path / "plans",
    )
    assert len(codex_calls) == 1
    assert codex_calls[0]["codex_bin"] == "/opt/bin/codex-custom"
    assert codex_calls[0]["model"] == "gpt-5.4"
    assert codex_calls[0]["timeout_sec"] == 300
    assert plan_res.output_path.is_file()


def _iter_object_schemas(node: Any, path: str = "$") -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    if isinstance(node, dict):
        if node.get("type") == "object" or "properties" in node:
            found.append((path, node))
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                for prop_name, prop_schema in value.items():
                    found.extend(
                        _iter_object_schemas(prop_schema, f"{path}.properties.{prop_name}")
                    )
            else:
                found.extend(_iter_object_schemas(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            found.extend(_iter_object_schemas(item, f"{path}[{idx}]"))
    return found


@pytest.mark.parametrize(
    ("name", "schema"),
    [
        ("STAGE1_SCHEMA", STAGE1_SCHEMA),
        ("STAGE2_SCHEMA", STAGE2_SCHEMA),
        ("STAGE4_SCHEMA", STAGE4_SCHEMA),
    ],
)
def test_stage_schemas_satisfy_strict_object_rules(name: str, schema: dict[str, Any]) -> None:
    object_nodes = _iter_object_schemas(schema)
    assert object_nodes, f"{name} must contain at least one object schema"
    for path, node in object_nodes:
        props = node.get("properties", {})
        required = node.get("required", [])
        assert isinstance(props, dict), f"{name} {path}: properties must be a dict"
        assert isinstance(required, list), f"{name} {path}: required must be a list"
        assert set(required) == set(props.keys()), (
            f"{name} {path}: required {sorted(required)} != properties {sorted(props.keys())}"
        )
        assert node.get("additionalProperties") is False, (
            f"{name} {path}: additionalProperties must be False"
        )
