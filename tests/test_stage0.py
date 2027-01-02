"""Tests for Stage 0 deterministic scanner."""

from __future__ import annotations

from pathlib import Path

from waltz_smell_audit.profile import (
    DeteriorationPolicy,
    LayerRule,
    NextJsBoundaryConfig,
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


def test_stage0_nextjs_transitive_client_server_boundaries_and_exemptions(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir(parents=True)
    (tmp_path / "lib" / "db").mkdir(parents=True)
    (tmp_path / "server").mkdir(parents=True)

    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"paths": {"@/*": ["./*"]}}}',
        encoding="utf-8",
    )

    # Transitive leak: app/page.tsx ('use client') -> lib/helper.ts -> lib/db/client.ts
    # Also imports server/actions.ts ('use server'), which MUST be exempt even though server/** is server-only
    # Also has type-only import from lib/db/types.ts, which MUST NOT trigger a violation
    (tmp_path / "app" / "page.tsx").write_text(
        "'use client';\n"
        "import { fetchUser } from '@/lib/helper';\n"
        "import { submitForm } from '@/server/actions';\n"
        "import type { DbRow } from '@/lib/db/types';\n"
        "export const Page = () => {\n"
        "  const row: DbRow | null = null;\n"
        "  return <div>{fetchUser()}{submitForm()}{String(row)}</div>;\n"
        "};\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "helper.ts").write_text(
        "export { queryUser as fetchUser } from './db/client';\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "db" / "client.ts").write_text(
        "export const queryUser = () => 'u1';\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "db" / "types.ts").write_text(
        "export interface DbRow { id: string; }\n",
        encoding="utf-8",
    )
    # Server Action under server/** importing both lib/db/client.ts and 'server-only' -> exempt from client traversal
    (tmp_path / "server" / "actions.ts").write_text(
        "'use server';\n"
        "import 'server-only';\n"
        "import { queryUser } from '@/lib/db/client';\n"
        "export async function submitForm() { return queryUser(); }\n",
        encoding="utf-8",
    )

    profile = RepoProfile(
        name="nextjs-boundary-demo",
        repo_path=tmp_path,
        languages=("typescript",),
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
        warn_cross_module_private_imports=False,
        security_patterns=(),
        test_mirror_rules=(),
        typescript_roots=("app", "lib", "server"),
        nextjs=NextJsBoundaryConfig(
            server_only_patterns=("lib/db/**", "server/**", "next/headers")
        ),
    )

    res = run_stage0(profile)
    boundary = [f for f in res.findings if f.rule_id == "client-imports-server"]
    assert len(boundary) == 1
    hit = boundary[0]
    assert hit.severity == "critical"
    assert hit.file_path == "app/page.tsx"
    assert hit.symbol_name == "lib/db/client.ts"
    assert hit.details["chain"] == ["app/page.tsx", "lib/helper.ts", "lib/db/client.ts"]
    assert hit.details["files"] == ["app/page.tsx", "lib/db/client.ts", "lib/helper.ts"]


def test_stage0_nextjs_server_only_package_enforced_without_patterns(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir(parents=True)
    (tmp_path / "lib").mkdir(parents=True)

    (tmp_path / "app" / "client.tsx").write_text(
        '"use client";\n'
        "import { secret } from '../lib/secret';\n"
        "export const Client = () => <span>{secret}</span>;\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "secret.ts").write_text(
        "import 'server-only';\nexport const secret = 'top-secret';\n",
        encoding="utf-8",
    )

    profile = RepoProfile(
        name="nextjs-server-only-pkg",
        repo_path=tmp_path,
        languages=("typescript",),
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
        warn_cross_module_private_imports=False,
        security_patterns=(),
        test_mirror_rules=(),
        typescript_roots=("app", "lib"),
        nextjs=None,
    )

    res = run_stage0(profile)
    boundary = [f for f in res.findings if f.rule_id == "client-imports-server"]
    assert len(boundary) == 1
    assert boundary[0].file_path == "app/client.tsx"
    assert boundary[0].symbol_name == "server-only"
    assert boundary[0].details["chain"] == ["app/client.tsx", "lib/secret.ts", "server-only"]
    assert boundary[0].details["files"] == ["app/client.tsx", "lib/secret.ts"]


def test_stage0_go_package_granularity_test_mirrors(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    (tmp_path / "internal" / "tested").mkdir(parents=True)
    (tmp_path / "internal" / "untested").mkdir(parents=True)

    # Package with multiple source files and one *_test.go -> passes
    (tmp_path / "internal" / "tested" / "a.go").write_text(
        "package tested\nfunc A() int { return 1 }\n", encoding="utf-8"
    )
    (tmp_path / "internal" / "tested" / "b.go").write_text(
        "package tested\nfunc B() int { return 2 }\n", encoding="utf-8"
    )
    (tmp_path / "internal" / "tested" / "suite_test.go").write_text(
        'package tested\nimport "testing"\nfunc TestSuite(t *testing.T) {}\n',
        encoding="utf-8",
    )

    # Package with multiple source files and no *_test.go -> single finding anchored to min(files)
    (tmp_path / "internal" / "untested" / "zeta.go").write_text(
        "package untested\nfunc Z() int { return 1 }\n", encoding="utf-8"
    )
    (tmp_path / "internal" / "untested" / "alpha.go").write_text(
        "package untested\nfunc A() int { return 2 }\n", encoding="utf-8"
    )
    (tmp_path / "internal" / "untested" / "doc.go").write_text(
        "// Package untested docs.\npackage untested\n", encoding="utf-8"
    )

    profile = RepoProfile(
        name="go-pkg-tests",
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
        warn_cross_module_private_imports=False,
        security_patterns=(),
        test_mirror_rules=(
            TestMirrorRule(
                source_root="internal",
                test_root="internal",
                ignore_files=("doc.go",),
                language="go",
                granularity="package",
            ),
        ),
        go_roots=("internal",),
    )

    res = run_stage0(profile)
    pkg_findings = [f for f in res.findings if f.rule_id == "missing-package-test"]
    assert len(pkg_findings) == 1
    hit = pkg_findings[0]
    assert hit.stage == "test"
    assert hit.category == "test-coverage"
    assert hit.severity == "minor"
    assert hit.confidence == "high"
    assert hit.file_path == "internal/untested/alpha.go"
    assert hit.symbol_name == "internal/untested/*_test.go"
    assert hit.summary == "Missing package-level unit test in internal/untested"
    assert hit.metric_value == 1.0
    assert hit.is_count_metric is True
    assert hit.details["files"] == [
        "internal/untested/alpha.go",
        "internal/untested/zeta.go",
    ]
    assert not any(f.rule_id == "missing-mirror-test" for f in res.findings)
