"""Tests for Stage 0 deterministic scanner."""

from __future__ import annotations

from pathlib import Path

from waltz_smell_audit.profile import (
    DeteriorationPolicy,
    LayerRule,
    RepoProfile,
    SecurityPatternRule,
    TestMirrorRule,
)
from waltz_smell_audit.stage0 import run_stage0


def _build_profile(repo: Path) -> RepoProfile:
    return RepoProfile(
        name="sample",
        repo_path=repo,
        languages=("python", "javascript"),
        python_roots=("app",),
        javascript_roots=("ui",),
        exclude_paths=("tests/**",),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(
            LayerRule(name="adapter", match=("app.adapter", "app.adapter.*"), allow=("core",)),
            LayerRule(name="core", match=("app.core", "app.core.*"), allow=()),
        ),
        forbidden_external_imports={"core": ("fastapi",)},
        forbid_runtime_cycles=True,
        max_file_loc=30,
        max_function_loc=15,
        max_frontend_component_loc=20,
        warn_cross_module_private_imports=True,
        security_patterns=(
            SecurityPatternRule(
                id="no-shell-true",
                description="No shell=True",
                pattern=r"shell\s*=\s*True",
                paths=("app/**/*.py",),
                severity="critical",
            ),
        ),
        test_mirror_rules=(
            TestMirrorRule(source_root="app", test_root="tests/app", ignore_files=("__init__.py",)),
        ),
    )


def test_stage0_detects_arch_security_and_test_smells(tmp_path: Path) -> None:
    (tmp_path / "app" / "core").mkdir(parents=True)
    (tmp_path / "app" / "adapter").mkdir(parents=True)
    (tmp_path / "tests" / "app" / "core").mkdir(parents=True)
    (tmp_path / "ui").mkdir(parents=True)

    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "core" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "adapter" / "__init__.py").write_text("", encoding="utf-8")

    # Core violates layer (imports adapter) + forbidden external (fastapi) + cycle with b.py
    (tmp_path / "app" / "core" / "a.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "import fastapi\n"
        "from app.adapter import svc\n"
        "from app.core.b import _secret_helper\n"
        "if TYPE_CHECKING:\n"
        "    from app.core import tc_only\n",
        encoding="utf-8",
    )
    (tmp_path / "app" / "core" / "b.py").write_text(
        "def _secret_helper():\n    from app.core import a\n    return a\n",
        encoding="utf-8",
    )
    # TYPE_CHECKING-only companion should NOT form a runtime cycle
    (tmp_path / "app" / "core" / "tc_only.py").write_text(
        "from app.core import a\n",
        encoding="utf-8",
    )
    # Adapter triggers security pattern shell=True
    (tmp_path / "app" / "adapter" / "svc.py").write_text(
        "import subprocess\ndef run():\n    subprocess.run('echo hi', shell=True)\n",
        encoding="utf-8",
    )
    # Only a.py has a mirrored test; b.py, tc_only.py, svc.py do not
    (tmp_path / "tests" / "app" / "core" / "test_a.py").write_text("", encoding="utf-8")

    # Oversized frontend component (>20 LOC)
    (tmp_path / "ui" / "BigView.mjs").write_text(
        "\n".join(f"const x{i} = {i};" for i in range(25)), encoding="utf-8"
    )

    res = run_stage0(_build_profile(tmp_path))
    by_rule = {f.rule_id: f for f in res.findings}

    assert "layer-violation" in by_rule
    assert "forbidden-external-import" in by_rule
    assert "runtime-cycle" in by_rule
    # tc_only must NOT be in the runtime cycle
    assert "tc_only" not in by_rule["runtime-cycle"].symbol_name
    assert "cross-module-private-imports" in by_rule
    assert "no-shell-true" in by_rule
    assert "god-frontend-component" in by_rule
    assert "missing-mirror-test" in by_rule
