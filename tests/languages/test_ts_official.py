"""Tests for TypeScript official Compiler API hybrid backend (classic <= 6.x and TS 7.x)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from waltz_smell_audit.languages import ts_official
from waltz_smell_audit.languages.typescript import TypeScriptAnalyzer
from waltz_smell_audit.profile import AnalyzerBackendConfig, DeteriorationPolicy, RepoProfile
from waltz_smell_audit.stage0 import run_stage0


def _make_profile(repo: Path, **overrides) -> RepoProfile:
    base = RepoProfile(
        name="ts-official-demo",
        repo_path=repo,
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
        typescript_roots=("src",),
    )
    return replace(base, **overrides)


def _install_classic_ts_stub(node_modules_root: Path) -> None:
    """Install a minimal classic TypeScript (<= 6.x) compiler stub under ``node_modules``."""
    ts_dir = node_modules_root / "node_modules" / "typescript"
    ts_dir.mkdir(parents=True, exist_ok=True)
    (ts_dir / "package.json").write_text(
        json.dumps({"name": "typescript", "version": "5.9.3", "main": "index.js"}),
        encoding="utf-8",
    )
    (ts_dir / "index.js").write_text(
        r"""
const fs = require("node:fs");
const path = require("node:path");

const SK = {
  SourceFile: 1,
  ExpressionStatement: 2,
  StringLiteral: 3,
  FunctionDeclaration: 4,
  VariableStatement: 5,
  Identifier: 6,
  ArrowFunction: 7,
  FunctionExpression: 8,
  ParenthesizedExpression: 9,
  AsExpression: 10,
  SatisfiesExpression: 11,
  TypeAssertionExpression: 12,
  ClassDeclaration: 13,
  MethodDeclaration: 14,
  ExportAssignment: 15,
  ImportDeclaration: 16,
  ExportDeclaration: 17,
  NamedImports: 18,
  NamespaceImport: 19,
  NamedExports: 20,
  NamespaceExport: 21,
  TypeKeyword: 22,
  DeferKeyword: 23,
  ModuleDeclaration: 24,
};

function makeNode(kind, start, end, extra) {
  return Object.assign(
    {
      kind,
      pos: Math.max(0, start - 10),
      end,
      getStart() {
        return start;
      },
      getEnd() {
        return end;
      },
    },
    extra || {},
  );
}

function createSourceFile(fileName, text) {
  if (process.env.WALTZ_LEAK_TEST) {
    throw new Error("Unexpected leaked environment variable");
  }
  if (process.env.NODE_ENV !== "production") {
    throw new Error("NODE_ENV must be production");
  }
  const base = path.basename(fileName);
  if (base === "broken.ts") {
    const errStart = text.indexOf("function");
    return {
      kind: SK.SourceFile,
      fileName,
      text,
      statements: [],
      parseDiagnostics: [{ start: errStart, messageText: "Unexpected token" }],
    };
  }
  if (base === "app.tsx") {
    const statements = [];
    const pushDir = (val) => {
      const idx = text.indexOf(`'${val}'`);
      if (idx >= 0) {
        statements.push(
          makeNode(SK.ExpressionStatement, idx, idx + val.length + 3, {
            expression: makeNode(SK.StringLiteral, idx, idx + val.length + 2, { text: val }),
          }),
        );
      }
    };
    pushDir("use client");

    const addImport = (marker, spec, clause) => {
      const idx = text.indexOf(marker);
      statements.push(
        makeNode(SK.ImportDeclaration, idx, idx + marker.length, {
          importClause: clause,
          moduleSpecifier: makeNode(SK.StringLiteral, idx, idx + marker.length, { text: spec }),
        }),
      );
    };
    addImport("import 'server-only';", "server-only", undefined);
    addImport("import { type A, type B } from './types';", "./types", {
      isTypeOnly: false,
      namedBindings: {
        kind: SK.NamedImports,
        elements: [{ isTypeOnly: true }, { isTypeOnly: true }],
      },
    });
    addImport("import defer * as lazyMod from './lazy';", "./lazy", {
      isTypeOnly: false,
      phaseModifier: SK.DeferKeyword,
      namedBindings: { kind: SK.NamespaceImport },
    });
    addImport("import fs from 'node:fs';", "node:fs", {
      isTypeOnly: false,
      name: { kind: SK.Identifier, text: "fs" },
    });
    addImport("import { sub } from 'ambient-pkg/sub';", "ambient-pkg/sub", {
      isTypeOnly: false,
      namedBindings: { kind: SK.NamedImports, elements: [{ isTypeOnly: false }] },
    });
    addImport("import { hdr } from 'next/headers';", "next/headers", {
      isTypeOnly: false,
      namedBindings: { kind: SK.NamedImports, elements: [{ isTypeOnly: false }] },
    });
    addImport("import { db } from '@acme/db';", "@acme/db", {
      isTypeOnly: false,
      namedBindings: { kind: SK.NamedImports, elements: [{ isTypeOnly: false }] },
    });

    const expTypeIdx = text.indexOf("export { type A } from './types';");
    statements.push(
      makeNode(SK.ExportDeclaration, expTypeIdx, expTypeIdx + 33, {
        isTypeOnly: false,
        exportClause: { kind: SK.NamedExports, elements: [{ isTypeOnly: true }] },
        moduleSpecifier: makeNode(SK.StringLiteral, expTypeIdx, expTypeIdx + 33, { text: "./types" }),
      }),
    );

    const expNsIdx = text.indexOf("export * as ns from './helper';");
    statements.push(
      makeNode(SK.ExportDeclaration, expNsIdx, expNsIdx + 31, {
        isTypeOnly: false,
        exportClause: { kind: SK.NamespaceExport },
        moduleSpecifier: makeNode(SK.StringLiteral, expNsIdx, expNsIdx + 31, { text: "./helper" }),
      }),
    );

    const arrowStart = text.indexOf("Card = ((");
    const arrowEnd = text.indexOf("}) as unknown);") + 15;
    statements.push(
      makeNode(SK.VariableStatement, arrowStart, arrowEnd, {
        declarationList: {
          declarations: [
            makeNode(SK.Identifier, arrowStart, arrowEnd, {
              name: { kind: SK.Identifier, text: "Card" },
              initializer: {
                kind: SK.ParenthesizedExpression,
                expression: {
                  kind: SK.AsExpression,
                  expression: {
                    kind: SK.ParenthesizedExpression,
                    expression: { kind: SK.ArrowFunction },
                  },
                },
              },
            }),
          ],
        },
      }),
    );

    const methStart = text.indexOf("render()");
    const methEnd = text.indexOf("return 1;\n  }") + 13;
    statements.push(
      makeNode(SK.ClassDeclaration, methStart, methEnd, {
        name: { kind: SK.Identifier, text: "Panel" },
        members: [
          makeNode(SK.MethodDeclaration, methStart, methEnd, {
            name: { kind: SK.Identifier, text: "render" },
            body: {},
          }),
        ],
      }),
    );

    const defStart = text.indexOf("export default () =>");
    const defEnd = text.indexOf("return null;\n};") + 15;
    statements.push(
      makeNode(SK.ExportAssignment, defStart, defEnd, {
        isExportEquals: false,
        expression: { kind: SK.ArrowFunction },
      }),
    );

    return { kind: SK.SourceFile, fileName, text, statements, parseDiagnostics: [] };
  }
  return { kind: SK.SourceFile, fileName, text, statements: [], parseDiagnostics: [] };
}

function resolveModuleName(specifier, containingFile) {
  const dir = path.dirname(containingFile);
  if (specifier === "./types") {
    return { resolvedModule: { resolvedFileName: path.join(dir, "types.ts") } };
  }
  if (specifier === "./helper") {
    return { resolvedModule: { resolvedFileName: path.join(dir, "helper.ts") } };
  }
  if (specifier === "./lazy") {
    return { resolvedModule: { resolvedFileName: path.join(dir, "lazy.ts") } };
  }
  if (specifier === "ambient-pkg/sub") {
    return { resolvedModule: { resolvedFileName: path.join(dir, "ambient.d.ts") } };
  }
  if (specifier === "@acme/db") {
    return {
      resolvedModule: {
        resolvedFileName: path.join(dir, "..", "node_modules", "@acme", "db", "index.js"),
      },
    };
  }
  return { resolvedModule: undefined };
}

module.exports = {
  SyntaxKind: SK,
  ScriptTarget: { Latest: 99, ESNext: 99 },
  ScriptKind: { JS: 1, JSX: 2, TS: 3, TSX: 4 },
  ModuleKind: { ESNext: 99 },
  ModuleResolutionKind: { Bundler: 100 },
  JsxEmit: { Preserve: 1 },
  sys: {
    fileExists: (p) => fs.existsSync(p),
    readFile: (p) => fs.readFileSync(p, "utf8"),
  },
  findConfigFile: () => undefined,
  createModuleResolutionCache: () => ({}),
  createSourceFile,
  resolveModuleName,
  flattenDiagnosticMessageText: (msg) => String(msg),
};
""",
        encoding="utf-8",
    )


def _install_ts7_stub(node_modules_root: Path, close_marker: Path) -> None:
    """Install a minimal TypeScript 7.x (`typescript/unstable/sync`) stub under ``node_modules``."""
    ts_dir = node_modules_root / "node_modules" / "typescript"
    unstable = ts_dir / "unstable"
    unstable.mkdir(parents=True, exist_ok=True)
    (ts_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "typescript",
                "version": "7.0.2",
                "main": "index.js",
                "exports": {
                    ".": "./index.js",
                    "./unstable/sync": "./unstable/sync.js",
                    "./unstable/ast": "./unstable/ast.js",
                },
            }
        ),
        encoding="utf-8",
    )
    # TS 7.x root entry exposes only { version, versionMajorMinor } (NO createSourceFile)
    (ts_dir / "index.js").write_text(
        'module.exports = { version: "7.0.2", versionMajorMinor: "7.0" };\n',
        encoding="utf-8",
    )
    (unstable / "ast.js").write_text(
        """
module.exports = {
  SyntaxKind: {
    SourceFile: 101,
    ExpressionStatement: 102,
    StringLiteral: 103,
    FunctionDeclaration: 104,
    VariableStatement: 105,
    Identifier: 106,
    ArrowFunction: 107,
    FunctionExpression: 108,
    ParenthesizedExpression: 109,
    AsExpression: 110,
    SatisfiesExpression: 111,
    TypeAssertionExpression: 112,
    ClassDeclaration: 113,
    MethodDeclaration: 114,
    ExportAssignment: 115,
    ImportDeclaration: 116,
    ExportDeclaration: 117,
    NamedImports: 118,
    NamespaceImport: 119,
    NamedExports: 120,
    NamespaceExport: 121,
    TypeKeyword: 122,
    DeferKeyword: 123,
    ModuleDeclaration: 124,
  },
};
""",
        encoding="utf-8",
    )
    (unstable / "sync.js").write_text(
        f"""
const fs = require("node:fs");
const path = require("node:path");
const {{ SyntaxKind: SK }} = require("./ast.js");

const CLOSE_MARKER = {json.dumps(str(close_marker))};

function makeNode(kind, start, end, extra) {{
  return Object.assign(
    {{
      kind,
      pos: Math.max(0, start - 5),
      end,
      getStart() {{ return start; }},
      getEnd() {{ return end; }},
    }},
    extra || {{}},
  );
}}

class API {{
  constructor(opts) {{
    this.cwd = opts.cwd;
  }}

  updateSnapshot({{ openFiles }}) {{
    const files = new Map();
    for (const absPath of openFiles) {{
      const text = fs.readFileSync(absPath, "utf8");
      const base = path.basename(absPath);
      if (base === "bad.ts") {{
        files.set(absPath, {{
          sf: {{ kind: SK.SourceFile, fileName: absPath, text, statements: [] }},
          diags: [{{ pos: 0, text: "TS7 syntax failure" }}],
          symMap: new Map(),
        }});
        continue;
      }}
      if (base === "entry.tsx") {{
        const dirIdx = text.indexOf("'use server'");
        const impServerIdx = text.indexOf("import 'server-only';");
        const impTypeIdx = text.indexOf("import type {{ T }} from './types';");
        const impDeferIdx = text.indexOf("import defer * as d from './helper';");
        const impAmbIdx = text.indexOf("import {{ x }} from 'third-party/sub';");
        const expTypeIdx = text.indexOf("export {{ type T }} from './types';");
        const fnIdx = text.indexOf("export function run()");
        const fnEnd = text.indexOf("return 1;\\n}}") + 11;

        const specServer = makeNode(SK.StringLiteral, impServerIdx, impServerIdx + 21, {{ text: "server-only" }});
        const specType = makeNode(SK.StringLiteral, impTypeIdx, impTypeIdx + 33, {{ text: "./types" }});
        const specDefer = makeNode(SK.StringLiteral, impDeferIdx, impDeferIdx + 36, {{ text: "./helper" }});
        const specAmb = makeNode(SK.StringLiteral, impAmbIdx, impAmbIdx + 36, {{ text: "third-party/sub" }});
        const specExpType = makeNode(SK.StringLiteral, expTypeIdx, expTypeIdx + 34, {{ text: "./types" }});

        const statements = [
          makeNode(SK.ExpressionStatement, dirIdx, dirIdx + 13, {{
            expression: makeNode(SK.StringLiteral, dirIdx, dirIdx + 12, {{ text: "use server" }}),
          }}),
          makeNode(SK.ImportDeclaration, impServerIdx, impServerIdx + 21, {{
            importClause: undefined,
            moduleSpecifier: specServer,
          }}),
          makeNode(SK.ImportDeclaration, impTypeIdx, impTypeIdx + 33, {{
            importClause: {{ phaseModifier: SK.TypeKeyword, isTypeOnly: false }},
            moduleSpecifier: specType,
          }}),
          makeNode(SK.ImportDeclaration, impDeferIdx, impDeferIdx + 36, {{
            importClause: {{ phaseModifier: SK.DeferKeyword, isTypeOnly: false, namedBindings: {{ kind: SK.NamespaceImport }} }},
            moduleSpecifier: specDefer,
          }}),
          makeNode(SK.ImportDeclaration, impAmbIdx, impAmbIdx + 36, {{
            importClause: {{ isTypeOnly: false, namedBindings: {{ kind: SK.NamedImports, elements: [{{ isTypeOnly: false }}] }} }},
            moduleSpecifier: specAmb,
          }}),
          makeNode(SK.ExportDeclaration, expTypeIdx, expTypeIdx + 34, {{
            isTypeOnly: false,
            exportClause: {{ kind: SK.NamedExports, elements: [{{ isTypeOnly: true }}] }},
            moduleSpecifier: specExpType,
          }}),
          makeNode(SK.FunctionDeclaration, fnIdx, fnEnd, {{
            name: {{ kind: SK.Identifier, text: "run" }},
            body: {{}},
          }}),
        ];

        const srcDir = path.dirname(absPath);
        const symMap = new Map([
          [specServer, undefined],
          [specType, {{ declarations: [{{ kind: SK.SourceFile, fileName: path.join(srcDir, "types.ts"), isDeclarationFile: false }}] }}],
          [specDefer, {{ declarations: [{{ kind: SK.SourceFile, fileName: path.join(srcDir, "helper.ts"), isDeclarationFile: false }}] }}],
          // Ambient declare module inside an in-repo .d.ts file MUST map to external_pkg
          [specAmb, {{ declarations: [{{ kind: SK.ModuleDeclaration, parent: {{ kind: SK.SourceFile, fileName: path.join(srcDir, "types", "ambient.d.ts"), isDeclarationFile: true }} }}] }}],
          [specExpType, {{ declarations: [{{ kind: SK.SourceFile, fileName: path.join(srcDir, "types.ts"), isDeclarationFile: false }}] }}],
        ]);
        files.set(absPath, {{
          sf: {{ kind: SK.SourceFile, fileName: absPath, text, statements }},
          diags: [],
          symMap,
        }});
        continue;
      }}
      files.set(absPath, {{
        sf: {{ kind: SK.SourceFile, fileName: absPath, text, statements: [] }},
        diags: [],
        symMap: new Map(),
      }});
    }}

    return {{
      getDefaultProjectForFile(absPath) {{
        const entry = files.get(absPath);
        return {{
          program: {{
            getSourceFile: () => entry.sf,
            getSyntacticDiagnostics: () => entry.diags,
          }},
          checker: {{
            getSymbolAtLocation(nodes) {{
              if (!Array.isArray(nodes)) {{
                throw new Error("Expected batched array call to getSymbolAtLocation");
              }}
              return nodes.map((n) => entry.symMap.get(n));
            }},
          }},
        }};
      }},
    }};
  }}

  close() {{
    fs.writeFileSync(CLOSE_MARKER, "closed", "utf8");
  }}
}}

module.exports = {{ API }};
""",
        encoding="utf-8",
    )


def test_treesitter_mode_runs_zero_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    target = tmp_path / "src" / "a.ts"
    target.write_text("export const x = 1;\n", encoding="utf-8")

    def _forbid_subprocess(*args, **kwargs):
        raise AssertionError("subprocess.run must not be called in treesitter mode")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    profile = _make_profile(
        tmp_path,
        analyzer_backends=AnalyzerBackendConfig(typescript="treesitter"),
    )
    ir = TypeScriptAnalyzer().collect_and_parse(profile, [target])
    assert ir.backend_used == "treesitter"
    assert "src/a.ts" in ir.files

    res = run_stage0(profile)
    assert res.stats["backends"] == {"typescript": "treesitter"}


def test_official_mode_raises_when_node_or_typescript_missing_or_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    target = tmp_path / "src" / "a.ts"
    target.write_text("export const a = 1;\n", encoding="utf-8")
    profile = _make_profile(
        tmp_path,
        analyzer_backends=AnalyzerBackendConfig(typescript="official"),
    )

    # 1. Missing typescript in node_modules
    with pytest.raises(RuntimeError, match="TypeScript official backend failed"):
        TypeScriptAnalyzer().collect_and_parse(profile, [target])

    # 2. Subprocess timeout raises RuntimeError
    def _timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["node"], timeout=30)

    monkeypatch.setattr(subprocess, "run", _timeout)
    with pytest.raises(RuntimeError, match="timed out"):
        TypeScriptAnalyzer().collect_and_parse(profile, [target])

    # 3. Malformed JSON stdout raises RuntimeError
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="not-json", stderr=""),
    )
    with pytest.raises(RuntimeError, match="invalid JSON"):
        TypeScriptAnalyzer().collect_and_parse(profile, [target])

    # 4. Missing node binary
    monkeypatch.setattr(ts_official, "find_node_binary", lambda: None)
    with pytest.raises(RuntimeError, match="requires 'node'"):
        TypeScriptAnalyzer().collect_and_parse(profile, [target])


def test_auto_mode_falls_back_to_treesitter_when_missing_or_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    target = tmp_path / "src" / "a.ts"
    target.write_text("export const a = () => 1;\n", encoding="utf-8")
    profile = _make_profile(
        tmp_path,
        analyzer_backends=AnalyzerBackendConfig(typescript="auto"),
    )

    # 1. Missing typescript -> falls back cleanly to treesitter
    ir_missing = TypeScriptAnalyzer().collect_and_parse(profile, [target])
    assert ir_missing.backend_used == "treesitter"
    assert "src/a.ts" in ir_missing.files

    # 2. Official reports available, but raises RuntimeError -> falls back cleanly to treesitter
    monkeypatch.setattr(
        "waltz_smell_audit.languages.typescript.is_ts_official_available", lambda _p: True
    )

    def _boom(_p, _f, timeout_sec=30):
        raise RuntimeError("simulated official crash")

    monkeypatch.setattr(
        "waltz_smell_audit.languages.typescript.extract_typescript_ir_official", _boom
    )
    ir_fallback = TypeScriptAnalyzer().collect_and_parse(profile, [target])
    assert ir_fallback.backend_used == "treesitter"
    assert "src/a.ts" in ir_fallback.files


def test_classic_ts_official_hoisted_monorepo_and_ast_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hoisted monorepo layout: node_modules at parent workspace, sub-app repo has NO package.json
    workspace = tmp_path / "workspace"
    sub_repo = workspace / "apps" / "web"
    (sub_repo / "src").mkdir(parents=True)
    _install_classic_ts_stub(workspace)

    (sub_repo / "src" / "types.ts").write_text("export interface A { id: string; }\n", "utf-8")
    (sub_repo / "src" / "helper.ts").write_text("export const h = 1;\n", "utf-8")
    (sub_repo / "src" / "lazy.ts").write_text("export const z = 2;\n", "utf-8")
    (sub_repo / "src" / "ambient.d.ts").write_text(
        "declare module 'ambient-pkg/sub' { export const sub: number; }\n",
        encoding="utf-8",
    )
    (sub_repo / "src" / "broken.ts").write_text("export function (\n", encoding="utf-8")
    (sub_repo / "src" / "app.tsx").write_text(
        "'use client';\n"
        "import 'server-only';\n"
        "import { type A, type B } from './types';\n"
        "import defer * as lazyMod from './lazy';\n"
        "import fs from 'node:fs';\n"
        "import { sub } from 'ambient-pkg/sub';\n"
        "import { hdr } from 'next/headers';\n"
        "import { db } from '@acme/db';\n"
        "export { type A } from './types';\n"
        "export * as ns from './helper';\n"
        "// Leading comment must not inflate Card LOC\n"
        "export const Card = ((() => {\n"
        "  return <div>{String(fs)}{String(sub)}{String(hdr)}{String(db)}{String(lazyMod)}</div>;\n"
        "}) as unknown);\n"
        "class Panel {\n"
        "  render() {\n"
        "    return 1;\n"
        "  }\n"
        "}\n"
        "export default () => {\n"
        "  return null;\n"
        "};\n",
        encoding="utf-8",
    )

    # Confirm minimal env strips arbitrary parent secrets
    monkeypatch.setenv("WALTZ_LEAK_TEST", "secret")

    profile = _make_profile(
        sub_repo,
        analyzer_backends=AnalyzerBackendConfig(typescript="auto", timeout_sec=15),
    )
    assert ts_official.is_ts_official_available(profile) is True

    res = run_stage0(profile)
    assert res.stats["backends"] == {"typescript": "official"}

    analyzer = TypeScriptAnalyzer()
    src_files = sorted(
        p for p in (sub_repo / "src").iterdir() if analyzer.is_production_source(f"src/{p.name}")
    )
    ir = analyzer.collect_and_parse(profile, src_files)
    assert ir.backend_used == "official"

    # Syntax error file is reported and omitted from FileIR
    assert len(ir.syntax_errors) == 1
    assert ir.syntax_errors[0].rel_path == "src/broken.ts"
    assert "L1" in ir.syntax_errors[0].message
    assert "src/broken.ts" not in ir.files

    app_ir = ir.files["src/app.tsx"]
    assert app_ir.directives == ("use client",)

    fns = {fn.symbol_name: fn for fn in app_ir.functions}
    assert set(fns) == {"Card", "Panel.render", "default"}
    assert fns["Card"].lineno == 12
    assert fns["Card"].loc == 3
    assert fns["Panel.render"].loc == 3

    # Verify imports parity
    by_ext = {imp.external_pkg: imp for imp in app_ir.imports if imp.external_pkg is not None}
    assert by_ext["server-only"].is_type_only is False
    assert by_ext["fs"].is_type_only is False
    assert by_ext["ambient-pkg/sub"].is_type_only is False
    assert by_ext["next/headers"].is_type_only is False
    assert by_ext["@acme/db"].is_type_only is False

    internals = [imp for imp in app_ir.imports if imp.target_internal_unit is not None]
    assert any(i.target_internal_unit == "src/lazy.ts" and not i.is_type_only for i in internals)
    assert any(i.target_internal_unit == "src/helper.ts" and not i.is_type_only for i in internals)
    types_imports = [i for i in internals if i.target_internal_unit == "src/types.ts"]
    assert len(types_imports) == 2
    assert all(i.is_type_only for i in types_imports)

    # Byte-identical file_snapshots compared against treesitter
    ts_ir = analyzer.collect_and_parse(
        replace(profile, analyzer_backends=AnalyzerBackendConfig(typescript="treesitter")),
        src_files,
    )
    assert ir.file_snapshots == ts_ir.file_snapshots


def test_ts7_official_unstable_sync_api_and_ambient_module_declaration(tmp_path: Path) -> None:
    repo = tmp_path / "ts7_repo"
    (repo / "src" / "types").mkdir(parents=True)
    close_marker = tmp_path / "ts7_api_closed.txt"
    _install_ts7_stub(repo, close_marker)

    (repo / "src" / "types.ts").write_text("export interface T { id: string; }\n", "utf-8")
    (repo / "src" / "helper.ts").write_text("export const h = 1;\n", "utf-8")
    (repo / "src" / "types" / "ambient.d.ts").write_text(
        "declare module 'third-party/sub' { export const x: number; }\n",
        encoding="utf-8",
    )
    (repo / "src" / "bad.ts").write_text("export const =\n", encoding="utf-8")
    (repo / "src" / "entry.tsx").write_text(
        "'use server';\n"
        "import 'server-only';\n"
        "import type { T } from './types';\n"
        "import defer * as d from './helper';\n"
        "import { x } from 'third-party/sub';\n"
        "export { type T } from './types';\n"
        "export function run() {\n"
        "  return 1;\n"
        "}\n",
        encoding="utf-8",
    )

    profile = _make_profile(
        repo,
        analyzer_backends=AnalyzerBackendConfig(typescript="official", timeout_sec=15),
    )
    res = run_stage0(profile)
    assert res.stats["backends"] == {"typescript": "official"}
    assert close_marker.read_text(encoding="utf-8") == "closed"

    analyzer = TypeScriptAnalyzer()
    ir = analyzer.collect_and_parse(
        profile,
        [repo / "src" / "entry.tsx", repo / "src" / "bad.ts", repo / "src" / "helper.ts"],
    )
    assert ir.backend_used == "official"
    assert len(ir.syntax_errors) == 1
    assert ir.syntax_errors[0].rel_path == "src/bad.ts"
    assert "TS7 syntax failure" in ir.syntax_errors[0].message
    assert "src/bad.ts" not in ir.files

    entry_ir = ir.files["src/entry.tsx"]
    assert entry_ir.directives == ("use server",)
    assert len(entry_ir.functions) == 1
    assert entry_ir.functions[0].symbol_name == "run"
    assert entry_ir.functions[0].loc == 3

    externals = {i.external_pkg: i for i in entry_ir.imports if i.external_pkg is not None}
    assert set(externals) == {"server-only", "third-party/sub"}
    assert externals["server-only"].is_type_only is False
    assert externals["third-party/sub"].is_type_only is False

    internals = [i for i in entry_ir.imports if i.target_internal_unit is not None]
    assert any(i.target_internal_unit == "src/helper.ts" and not i.is_type_only for i in internals)
    types_refs = [i for i in internals if i.target_internal_unit == "src/types.ts"]
    assert len(types_refs) == 2
    assert all(i.is_type_only for i in types_refs)
