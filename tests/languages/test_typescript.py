"""Tests for TypeScriptAnalyzer: tree-sitter TS/TSX AST, type-only imports, mirrors, snippets."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from waltz_smell_audit.languages.typescript import TypeScriptAnalyzer
from waltz_smell_audit.profile import (
    DeteriorationPolicy,
    LayerRule,
    RepoProfile,
    TestMirrorRule,
    load_profile,
)
from waltz_smell_audit.stage0 import run_stage0
from waltz_smell_audit.stage4 import _extract_source_snippet, _resolve_mirror_test_context


def _make_ts_profile(repo: Path, **overrides) -> RepoProfile:
    base = RepoProfile(
        name="ts-demo",
        repo_path=repo,
        languages=("javascript", "typescript", "sql"),
        python_roots=(),
        javascript_roots=("ui",),
        exclude_paths=(),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(),
        forbidden_external_imports={},
        forbid_runtime_cycles=True,
        max_file_loc=800,
        max_function_loc=120,
        max_frontend_component_loc=10,
        warn_cross_module_private_imports=True,
        security_patterns=(),
        test_mirror_rules=(),
        typescript_roots=("ui", "ui/sub"),
    )
    return replace(base, **overrides)


def test_merged_js_and_ts_roots_deduplication_and_frontend_findings(tmp_path: Path) -> None:
    (tmp_path / "ui" / "sub").mkdir(parents=True)
    # Oversized .mjs view (> 10 LOC)
    (tmp_path / "ui" / "BigView.mjs").write_text(
        "\n".join(f"export const v{i} = {i};" for i in range(15)),
        encoding="utf-8",
    )
    # Cycle between two TS/JSX files inside overlapping root ui/sub
    (tmp_path / "ui" / "sub" / "a.tsx").write_text(
        "import { b } from './b.jsx';\nexport const a = b;\n",
        encoding="utf-8",
    )
    (tmp_path / "ui" / "sub" / "b.jsx").write_text(
        "import { a } from './a.tsx';\nexport const b = a;\n",
        encoding="utf-8",
    )

    profile = _make_ts_profile(tmp_path)
    res = run_stage0(profile)

    # Overlapping roots ("ui" in both js/ts + "ui/sub") must not double-count files
    assert res.stats["js_files"] == 2  # BigView.mjs + b.jsx
    assert res.stats["ts_files"] == 1  # a.tsx
    assert res.stats["go_files"] == 0
    assert res.stats["python_files"] == 0

    by_rule = {f.rule_id: f for f in res.findings}
    assert "god-frontend-component" in by_rule
    assert by_rule["god-frontend-component"].symbol_name == "BigView"
    assert by_rule["god-frontend-component"].file_path == "ui/BigView.mjs"

    assert "frontend-cycle" in by_rule
    assert by_rule["frontend-cycle"].details["files"] == ["ui/sub/a.tsx", "ui/sub/b.jsx"]


def test_production_source_excludes_colocated_tests_and_ambient_declarations() -> None:
    assert TypeScriptAnalyzer.is_production_source("app/page.tsx") is True
    assert TypeScriptAnalyzer.is_production_source("lib/test_utils.ts") is True
    assert TypeScriptAnalyzer.is_production_source("app/page.test.tsx") is False
    assert TypeScriptAnalyzer.is_production_source("lib/util.spec.ts") is False
    assert TypeScriptAnalyzer.is_production_source("components/__tests__/Button.tsx") is False
    assert TypeScriptAnalyzer.is_production_source("__tests__/smoke.mjs") is False
    assert TypeScriptAnalyzer.is_production_source("types/global.d.ts") is False


def test_type_only_imports_barrel_reexports_and_server_only_guard(tmp_path: Path) -> None:
    (tmp_path / "src" / "barrel").mkdir(parents=True)
    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}',
        encoding="utf-8",
    )

    # Type-only cycle: a.ts -> b.ts (runtime), b.ts -> a.ts (import type + inline all-type) -> NO cycle
    (tmp_path / "src" / "a.ts").write_text(
        "import { bVal } from './b';\nexport interface AType { id: string; }\nexport const aVal = bVal;\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "b.ts").write_text(
        "import type { AType } from './a';\n"
        "import { type AType as A2 } from './a';\n"
        "export type * from './a';\n"
        "export const bVal: AType | A2 = { id: '1' };\n",
        encoding="utf-8",
    )

    # Runtime barrel cycle: c.ts -> barrel/index.ts (export * from './d') -> c.ts
    (tmp_path / "src" / "c.ts").write_text(
        "import { dVal } from '@/barrel';\nexport const cVal = dVal;\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "barrel" / "index.ts").write_text(
        "export * from './d';\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "barrel" / "d.ts").write_text(
        "import { type AType, cVal } from '../c';\n"
        "export const dVal = cVal;\n"
        "export type Unused = AType;\n",
        encoding="utf-8",
    )

    # Side-effect import 'server-only' and node:fs normalization
    (tmp_path / "src" / "server_mod.ts").write_text(
        "import 'server-only';\n"
        "import fs from 'node:fs';\n"
        "import { headers } from 'next/headers';\n"
        "import { PrismaClient } from '@prisma/client';\n"
        "export const x = [fs, headers, PrismaClient];\n",
        encoding="utf-8",
    )

    # Co-located test and .d.ts must be excluded from production IR
    (tmp_path / "src" / "a.test.ts").write_text("import './a';\n", encoding="utf-8")
    (tmp_path / "src" / "env.d.ts").write_text("declare const ENV: string;\n", encoding="utf-8")

    profile = _make_ts_profile(
        tmp_path,
        javascript_roots=(),
        typescript_roots=("src",),
        max_frontend_component_loc=100,
        layers=(LayerRule(name="src", match=("src/**",), allow=()),),
        forbidden_external_imports={"src": ("fs", "next/headers", "@prisma/client")},
    )
    analyzer = TypeScriptAnalyzer()
    ir = analyzer.collect_and_parse(
        profile,
        [
            tmp_path / "src" / "a.ts",
            tmp_path / "src" / "b.ts",
            tmp_path / "src" / "c.ts",
            tmp_path / "src" / "barrel" / "index.ts",
            tmp_path / "src" / "barrel" / "d.ts",
            tmp_path / "src" / "server_mod.ts",
        ],
    )

    # Verify import 'server-only' is NEVER marked is_type_only=True
    srv_imports = {imp.external_pkg: imp for imp in ir.files["src/server_mod.ts"].imports}
    assert "server-only" in srv_imports
    assert srv_imports["server-only"].is_type_only is False
    assert "fs" in srv_imports
    assert "next/headers" in srv_imports
    assert "@prisma/client" in srv_imports

    # Verify b.ts imports from a.ts are all marked is_type_only=True (and export type * had no syntax error)
    assert ir.syntax_errors == []
    assert all(imp.is_type_only for imp in ir.files["src/b.ts"].imports)

    # Verify mixed inline import { type AType, cVal } is runtime (is_type_only=False)
    d_imports = ir.files["src/barrel/d.ts"].imports
    assert len(d_imports) == 1
    assert d_imports[0].target_internal_unit == "src/c.ts"
    assert d_imports[0].is_type_only is False

    res = run_stage0(profile)
    # Co-located test & .d.ts excluded from snapshots
    assert "src/a.test.ts" not in res.file_snapshots
    assert "src/env.d.ts" not in res.file_snapshots

    # Only the runtime barrel cycle exists; a.ts <-> b.ts type-only cycle is excluded
    cycles = [f for f in res.findings if f.rule_id == "frontend-cycle"]
    assert len(cycles) == 1
    assert cycles[0].details["files"] == ["src/barrel/d.ts", "src/barrel/index.ts", "src/c.ts"]

    # Forbidden externals caught with node: stripped and scoped/subpath preserved
    forb = sorted(f.symbol_name for f in res.findings if f.rule_id == "forbidden-external-import")
    assert forb == ["@prisma/client", "fs", "next/headers"]


def test_typescript_functions_arrow_components_and_syntax_errors(tmp_path: Path) -> None:
    (tmp_path / "components").mkdir()
    body = "\n".join(f"  const v{i} = {i};" for i in range(12))
    (tmp_path / "components" / "Dashboard.tsx").write_text(
        "'use client';\n\n"
        "export const BigArrowCard = () => {\n"
        f"{body}\n"
        "  return <div>{v0}</div>;\n"
        "};\n\n"
        "export function BigNamedFn() {\n"
        f"{body}\n"
        "  return <span>{v0}</span>;\n"
        "}\n\n"
        "class WidgetController {\n"
        "  renderBody() {\n"
        f"{body}\n"
        "    return v0;\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "components" / "Broken.ts").write_text(
        "export function broken( {\n", encoding="utf-8"
    )

    profile = _make_ts_profile(
        tmp_path,
        javascript_roots=(),
        typescript_roots=("components",),
        max_function_loc=10,
        max_frontend_component_loc=200,
    )
    res = run_stage0(profile)

    god_fns = sorted(f.symbol_name for f in res.findings if f.rule_id == "god-function-loc")
    assert god_fns == ["BigArrowCard", "BigNamedFn", "WidgetController.renderBody"]

    syntax_errs = [f for f in res.findings if f.rule_id == "syntax-error"]
    assert len(syntax_errs) == 1
    assert syntax_errs[0].file_path == "components/Broken.ts"


def test_typescript_snippet_multi_candidate_mirror_and_test_names(tmp_path: Path) -> None:
    analyzer = TypeScriptAnalyzer()
    (tmp_path / "ui" / "sub" / "__tests__").mkdir(parents=True)
    profile = _make_ts_profile(
        tmp_path,
        test_mirror_rules=(
            TestMirrorRule(source_root="ui", test_root="ui", language="typescript"),
        ),
    )

    rule = TestMirrorRule(source_root="ui", test_root="ui", language="typescript")
    # Default fallback when no candidate exists -> {stem}.test{ext}
    assert analyzer.resolve_mirror_test(profile, rule, Path("ui/sub/Page.tsx")) == Path(
        "ui/sub/Page.test.tsx"
    )

    # Existing __tests__/{stem}.spec{ext} candidate is detected automatically
    spec_in_tests = tmp_path / "ui" / "sub" / "__tests__" / "Card.spec.tsx"
    spec_in_tests.write_text(
        "describe('Card', () => {\n"
        "  test('renders header', () => {});\n"
        '  it("handles click", () => {});\n'
        "  it.skip(`supports keyboard`, () => {});\n"
        "});\n",
        encoding="utf-8",
    )
    assert analyzer.resolve_mirror_test(profile, rule, Path("ui/sub/Card.tsx")) == Path(
        "ui/sub/__tests__/Card.spec.tsx"
    )
    assert analyzer.list_test_names(spec_in_tests) == [
        "renders header",
        "handles click",
        "supports keyboard",
    ]

    # Existing {stem}.spec{ext} candidate is preferred over missing {stem}.test{ext}
    (tmp_path / "ui" / "sub" / "Widget.spec.ts").write_text(
        "test('works', () => {});\n", encoding="utf-8"
    )
    assert analyzer.resolve_mirror_test(profile, rule, Path("ui/sub/Widget.ts")) == Path(
        "ui/sub/Widget.spec.ts"
    )

    # Custom test_pattern with .{ext} strips leading dot cleanly
    custom_rule = TestMirrorRule(
        source_root="ui",
        test_root="tests",
        language="typescript",
        test_pattern="{stem}.unit.{ext}",
    )
    assert analyzer.resolve_mirror_test(profile, custom_rule, Path("ui/sub/Page.tsx")) == Path(
        "tests/sub/Page.unit.tsx"
    )

    # Stage 4 snippets: arrow component, function, class, class method, interface, and outline
    src_file = tmp_path / "ui" / "sub" / "Card.tsx"
    src_file.write_text(
        "import React from 'react';\n"
        "export interface CardProps {\n"
        "  title: string;\n"
        "}\n"
        "export const Card = ({ title }: CardProps) => {\n"
        "  return <div>{title}</div>;\n"
        "};\n"
        "export function helperFn() {\n"
        "  return 42;\n"
        "}\n"
        "export class CardStore {\n"
        "  load() {\n"
        "    return true;\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    arrow_snippet = _extract_source_snippet(tmp_path, "ui/sub/Card.tsx", "Card")
    assert "export const Card" in arrow_snippet
    assert "<div>{title}</div>" in arrow_snippet

    iface_snippet = _extract_source_snippet(tmp_path, "ui/sub/Card.tsx", "CardProps")
    assert "export interface CardProps" in iface_snippet

    fn_snippet = _extract_source_snippet(tmp_path, "ui/sub/Card.tsx", "helperFn")
    assert "export function helperFn" in fn_snippet

    method_snippet = _extract_source_snippet(tmp_path, "ui/sub/Card.tsx", "CardStore.load")
    assert "load()" in method_snippet
    assert "return true;" in method_snippet

    outline = _extract_source_snippet(tmp_path, "ui/sub/Card.tsx", "NonExistent")
    assert "import React" in outline
    assert "export const Card" in outline

    ctx = _resolve_mirror_test_context(profile, "ui/sub/Card.tsx")
    assert "existing mirrored test: ui/sub/__tests__/Card.spec.tsx" in ctx
    assert "3 tests: renders header, handles click, supports keyboard" in ctx


def test_example_nextjs_profile_loads_cleanly() -> None:
    profile_path = Path(__file__).resolve().parents[2] / "profiles" / "nextjs-app.example.yaml"
    profile = load_profile(str(profile_path))
    assert profile.name == "nextjs-app"
    assert profile.typescript_roots == ("app", "components", "lib", "server")
    assert profile.nextjs is not None
    assert "lib/db/**" in profile.nextjs.server_only_patterns
    assert "server/**" in profile.nextjs.server_only_patterns
    cov = profile.effective_coverage_config()
    assert cov is not None and cov.runner == "js_coverage_summary"
