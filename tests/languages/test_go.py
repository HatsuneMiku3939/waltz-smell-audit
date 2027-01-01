"""Tests for GoAnalyzer: tree-sitter-go AST, go.mod resolution, mirrors, and Stage 4 context."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from waltz_smell_audit.languages import ANALYZER_REGISTRY, get_analyzer_for_path
from waltz_smell_audit.languages.go import GoAnalyzer, parse_go_mod_module
from waltz_smell_audit.profile import (
    DeteriorationPolicy,
    LayerRule,
    RepoProfile,
    SecurityPatternRule,
    TestMirrorRule,
    load_profile,
)
from waltz_smell_audit.stage0 import run_stage0
from waltz_smell_audit.stage4 import _extract_source_snippet, _resolve_mirror_test_context


def _make_go_profile(repo: Path, **overrides) -> RepoProfile:
    base = RepoProfile(
        name="go-demo",
        repo_path=repo,
        languages=("go",),
        python_roots=(),
        javascript_roots=(),
        exclude_paths=("vendor/**",),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(
            LayerRule(name="handler", match=("internal/handler",), allow=("domain",)),
            LayerRule(name="domain", match=("internal/domain",), allow=()),
            LayerRule(name="alpha", match=("internal/alpha",), allow=("beta",)),
            LayerRule(name="beta", match=("internal/beta",), allow=("alpha",)),
        ),
        forbidden_external_imports={
            "domain": ("net/http", "github.com/acme/badpkg"),
        },
        forbid_runtime_cycles=True,
        max_file_loc=30,
        max_function_loc=10,
        max_frontend_component_loc=800,
        warn_cross_module_private_imports=False,
        security_patterns=(
            SecurityPatternRule(
                id="no-insecure-tls",
                description="Avoid InsecureSkipVerify: true",
                pattern=r"InsecureSkipVerify\s*:\s*true",
                paths=("internal/**/*.go",),
                severity="critical",
            ),
        ),
        test_mirror_rules=(
            TestMirrorRule(
                source_root="internal",
                test_root="internal",
                language="go",
                ignore_files=("doc.go",),
            ),
        ),
        go_roots=(".",),
    )
    return replace(base, **overrides)


def test_go_production_source_and_go_mod_parsing(tmp_path: Path) -> None:
    assert "go" in ANALYZER_REGISTRY
    analyzer = get_analyzer_for_path(Path("internal/app.go"))
    assert analyzer is not None and analyzer.name == "go"

    assert GoAnalyzer.is_production_source("internal/service/app.go") is True
    assert GoAnalyzer.is_production_source("internal/service/app_test.go") is False
    assert GoAnalyzer.is_production_source("api/v1/service.pb.go") is False
    assert GoAnalyzer.is_production_source("internal/mock_gen.go") is False

    mod_plain = tmp_path / "go_plain.mod"
    mod_plain.write_text("module github.com/acme/svc // primary module\n\ngo 1.23\n")
    assert parse_go_mod_module(mod_plain) == "github.com/acme/svc"

    mod_quoted = tmp_path / "go_quoted.mod"
    mod_quoted.write_text('// header\nmodule "github.com/acme/quoted" // comment\n')
    assert parse_go_mod_module(mod_quoted) == "github.com/acme/quoted"


def test_go_multi_package_stage0_end_to_end(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module github.com/acme/svc\n\ngo 1.23\n", encoding="utf-8")
    (tmp_path / "internal" / "domain").mkdir(parents=True)
    (tmp_path / "internal" / "handler").mkdir(parents=True)
    (tmp_path / "internal" / "alpha").mkdir(parents=True)
    (tmp_path / "internal" / "beta").mkdir(parents=True)

    # Root package file imported by handler to verify "." unit_id resolution
    (tmp_path / "root.go").write_text("package svc\n\nconst Version = 1\n", encoding="utf-8")

    # Domain file with layer violation, forbidden externals, security hit, and god file/functions
    long_body = "\n".join(f"\tx += {i}" for i in range(12))
    domain_src = (
        "package domain\n\n"
        "import (\n"
        '\t"net/http"\n'
        '\t"github.com/acme/badpkg/client"\n'
        '\t"github.com/acme/svc/internal/handler"\n'
        ")\n\n"
        "type Alpha struct{}\n"
        "type Beta struct{}\n"
        "type Map[K comparable, V any] struct{}\n\n"
        "func BigTop(x int) int {\n"
        f"{long_body}\n"
        "\t_ = http.StatusOK\n"
        "\t_ = client.New\n"
        "\t_ = handler.Handle\n"
        "\treturn x\n"
        "}\n\n"
        "func (a *Alpha) Run(x int) int {\n"
        f"{long_body}\n"
        "\treturn x\n"
        "}\n\n"
        "func (b *Beta) Run(x int) int {\n"
        f"{long_body}\n"
        "\treturn x\n"
        "}\n\n"
        "func (m *Map[K, V]) Get(k K) V {\n"
        "\tvar zero V\n"
        "\tx := 0\n"
        f"{long_body}\n"
        "\t_ = x\n"
        "\treturn zero\n"
        "}\n\n"
        "func insecureConfig() bool {\n"
        "\t// InsecureSkipVerify: true (comment ignored)\n"
        "\tcfg := struct{ InsecureSkipVerify bool }{InsecureSkipVerify: true}\n"
        "\treturn cfg.InsecureSkipVerify\n"
        "}\n"
    )
    (tmp_path / "internal" / "domain" / "model.go").write_text(domain_src, encoding="utf-8")
    # Existing co-located test should satisfy mirror rule and NOT trigger model_test_test.go
    (tmp_path / "internal" / "domain" / "model_test.go").write_text(
        'package domain\n\nimport "testing"\n\n'
        "func helper() {}\n"
        "func TestBigTop(t *testing.T) {}\n"
        "func BenchmarkRun(b *testing.B) {}\n"
        "func FuzzGet(f *testing.F) {}\n",
        encoding="utf-8",
    )
    # Generated files must be ignored by production IR and mirror checks
    (tmp_path / "internal" / "domain" / "types.pb.go").write_text(
        "package domain\n\n" + "\n".join(f"// line {i}" for i in range(50)) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "internal" / "domain" / "wire_gen.go").write_text(
        "package domain\n\n" + "\n".join(f"// line {i}" for i in range(50)) + "\n",
        encoding="utf-8",
    )
    # Ignored file for mirror rule
    (tmp_path / "internal" / "domain" / "doc.go").write_text("package domain\n", encoding="utf-8")

    # Handler imports root package "."
    (tmp_path / "internal" / "handler" / "http.go").write_text(
        'package handler\n\nimport "github.com/acme/svc"\n\nfunc Handle() int { return svc.Version }\n',
        encoding="utf-8",
    )

    # Multi-file package cycle: internal/alpha (a1.go, a2.go) <-> internal/beta (b1.go)
    (tmp_path / "internal" / "alpha" / "a1.go").write_text(
        "package alpha\n\nfunc Clean() int { return 1 }\n", encoding="utf-8"
    )
    (tmp_path / "internal" / "alpha" / "a2.go").write_text(
        'package alpha\n\nimport "github.com/acme/svc/internal/beta"\n\nfunc Call() int { return beta.Ping() }\n',
        encoding="utf-8",
    )
    (tmp_path / "internal" / "beta" / "b1.go").write_text(
        'package beta\n\nimport "github.com/acme/svc/internal/alpha"\n\nfunc Ping() int { return alpha.Clean() }\n',
        encoding="utf-8",
    )

    profile = _make_go_profile(tmp_path)
    res = run_stage0(profile)

    # Only production .go files counted (excludes model_test.go, types.pb.go, wire_gen.go)
    assert res.stats["go_files"] == 7
    assert "internal/domain/model_test.go" not in res.file_snapshots
    assert "internal/domain/types.pb.go" not in res.file_snapshots
    assert "internal/domain/wire_gen.go" not in res.file_snapshots

    # god-file-loc uses exact repo-relative file path as symbol_name for Go
    god_files = [f for f in res.findings if f.rule_id == "god-file-loc"]
    assert [(f.file_path, f.symbol_name) for f in god_files] == [
        ("internal/domain/model.go", "internal/domain/model.go")
    ]

    # god-function-loc captures top-level, distinct Receiver.Method, and generic *Map[K, V].Get
    god_fns = sorted(
        f.symbol_name
        for f in res.findings
        if f.rule_id == "god-function-loc" and f.file_path == "internal/domain/model.go"
    )
    assert god_fns == ["Alpha.Run", "Beta.Run", "BigTop", "Map.Get"]

    # Multi-file package runtime-cycle anchors on min file and lists all participating files
    cycles = [f for f in res.findings if f.rule_id == "runtime-cycle"]
    assert len(cycles) == 1
    assert cycles[0].file_path == "internal/alpha/a1.go"
    assert cycles[0].details["modules"] == ["internal/alpha", "internal/beta"]
    assert cycles[0].details["files"] == [
        "internal/alpha/a1.go",
        "internal/alpha/a2.go",
        "internal/beta/b1.go",
    ]

    # Package layer violation
    layer_v = [f for f in res.findings if f.rule_id == "layer-violation"]
    assert [(f.file_path, f.symbol_name) for f in layer_v] == [
        ("internal/domain/model.go", "internal/domain->internal/handler")
    ]

    # Forbidden external imports (stdlib subpath + third-party module prefix)
    forb = sorted(f.symbol_name for f in res.findings if f.rule_id == "forbidden-external-import")
    assert forb == ["github.com/acme/badpkg", "net/http"]

    # Security pattern check ran on Go files and skipped comment
    sec = [f for f in res.findings if f.rule_id == "no-insecure-tls"]
    assert len(sec) == 1
    assert sec[0].file_path == "internal/domain/model.go"
    assert sec[0].metric_value == 1.0

    # Mirror tests: model.go has model_test.go; doc.go is ignored; non-prod files never checked
    missing_mirrors = sorted(
        (f.file_path, f.symbol_name) for f in res.findings if f.rule_id == "missing-mirror-test"
    )
    assert missing_mirrors == [
        ("internal/alpha/a1.go", "internal/alpha/a1_test.go"),
        ("internal/alpha/a2.go", "internal/alpha/a2_test.go"),
        ("internal/beta/b1.go", "internal/beta/b1_test.go"),
        ("internal/handler/http.go", "internal/handler/http_test.go"),
    ]


def test_go_subdir_go_mod_resolution(tmp_path: Path) -> None:
    (tmp_path / "backend" / "internal" / "domain").mkdir(parents=True)
    (tmp_path / "backend" / "internal" / "store").mkdir(parents=True)
    (tmp_path / "backend" / "go.mod").write_text(
        "module github.com/acme/backend\n\ngo 1.23\n", encoding="utf-8"
    )
    (tmp_path / "backend" / "root.go").write_text("package backend\n", encoding="utf-8")
    (tmp_path / "backend" / "internal" / "store" / "db.go").write_text(
        'package store\n\nimport "github.com/acme/backend"\n\nvar _ = backend.Root\n',
        encoding="utf-8",
    )
    (tmp_path / "backend" / "internal" / "domain" / "order.go").write_text(
        'package domain\n\nimport "github.com/acme/backend/internal/store"\n\nvar _ = store.DB\n',
        encoding="utf-8",
    )

    profile = _make_go_profile(
        tmp_path,
        go_roots=("backend",),
        layers=(
            LayerRule(name="store", match=("backend/internal/store",), allow=("domain",)),
            LayerRule(name="domain", match=("backend/internal/domain",), allow=()),
        ),
        forbidden_external_imports={},
        security_patterns=(),
        test_mirror_rules=(),
    )
    analyzer = ANALYZER_REGISTRY["go"]
    files = sorted((tmp_path / "backend").rglob("*.go"))
    ir = analyzer.collect_and_parse(profile, files)

    assert ir.files["backend/root.go"].unit_id == "backend"
    store_imports = ir.files["backend/internal/store/db.go"].imports
    assert [imp.target_internal_unit for imp in store_imports] == ["backend"]

    res = run_stage0(profile)
    layer_v = [f for f in res.findings if f.rule_id == "layer-violation"]
    assert [(f.file_path, f.symbol_name) for f in layer_v] == [
        ("backend/internal/domain/order.go", "backend/internal/domain->backend/internal/store")
    ]


def test_go_syntax_error_detection(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module github.com/acme/broken\n", encoding="utf-8")
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal" / "bad.go").write_text(
        "package internal\n\nfunc Broken( {\n", encoding="utf-8"
    )

    profile = _make_go_profile(
        tmp_path,
        go_roots=("internal",),
        layers=(),
        forbidden_external_imports={},
        security_patterns=(),
        test_mirror_rules=(),
    )
    res = run_stage0(profile)
    syntax_findings = [f for f in res.findings if f.rule_id == "syntax-error"]
    assert len(syntax_findings) == 1
    assert syntax_findings[0].file_path == "internal/bad.go"
    assert "internal/bad.go" in res.file_snapshots


def test_go_mirror_patterns_list_test_names_and_stage4_context(tmp_path: Path) -> None:
    (tmp_path / "internal" / "svc").mkdir(parents=True)
    src_file = tmp_path / "internal" / "svc" / "cache.go"
    src_file.write_text(
        "package svc\n\n"
        'import "fmt"\n\n'
        "type Cache[K comparable, V any] struct {\n"
        "\titems map[K]V\n"
        "}\n\n"
        "type (\n"
        "\tEntry struct{ Key string }\n"
        "\tprivateHelper struct{}\n"
        ")\n\n"
        "func NewCache() string {\n"
        '\treturn fmt.Sprint("ok")\n'
        "}\n\n"
        "func (c *Cache[K, V]) Get(k K) V {\n"
        "\treturn c.items[k]\n"
        "}\n\n"
        "func hiddenFunc() {}\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "internal" / "svc" / "cache_test.go"
    test_file.write_text(
        'package svc\n\nimport "testing"\n\n'
        "func helper() {}\n"
        "func TestNewCache(t *testing.T) {}\n"
        "func BenchmarkGet(b *testing.B) {}\n"
        "func FuzzCache(f *testing.F) {}\n",
        encoding="utf-8",
    )

    analyzer = GoAnalyzer()
    profile = _make_go_profile(tmp_path, go_roots=("internal",))

    # Mirror resolution: default and custom placeholders ({ext} with and without leading dot)
    default_rule = TestMirrorRule(source_root="internal", test_root="internal", language="go")
    assert analyzer.resolve_mirror_test(
        profile, default_rule, Path("internal/svc/cache.go")
    ) == Path("internal/svc/cache_test.go")

    custom_rule_no_dot = TestMirrorRule(
        source_root="internal",
        test_root="tests",
        language="go",
        test_pattern="{stem}_unit{ext}",
    )
    assert analyzer.resolve_mirror_test(
        profile, custom_rule_no_dot, Path("internal/svc/cache.go")
    ) == Path("tests/svc/cache_unit.go")

    custom_rule_with_dot = TestMirrorRule(
        source_root="internal",
        test_root="tests",
        language="go",
        test_pattern="{stem}_spec.{ext}",
    )
    assert analyzer.resolve_mirror_test(
        profile, custom_rule_with_dot, Path("internal/svc/cache.go")
    ) == Path("tests/svc/cache_spec.go")

    # list_test_names extracts Test*, Benchmark*, Fuzz* only
    assert analyzer.list_test_names(test_file) == [
        "TestNewCache",
        "BenchmarkGet",
        "FuzzCache",
    ]

    # Stage 4 symbol snippet extraction: function, generic method, single/grouped type, outline
    fn_snippet = _extract_source_snippet(tmp_path, "internal/svc/cache.go", "NewCache")
    assert "func NewCache() string {" in fn_snippet
    assert 'fmt.Sprint("ok")' in fn_snippet

    method_snippet = _extract_source_snippet(tmp_path, "internal/svc/cache.go", "Cache.Get")
    assert "func (c *Cache[K, V]) Get(k K) V {" in method_snippet
    assert "return c.items[k]" in method_snippet

    type_snippet = _extract_source_snippet(tmp_path, "internal/svc/cache.go", "Cache")
    assert "type Cache[K comparable, V any] struct {" in type_snippet

    grouped_type_snippet = _extract_source_snippet(tmp_path, "internal/svc/cache.go", "Entry")
    assert "Entry struct{ Key string }" in grouped_type_snippet

    outline = _extract_source_snippet(tmp_path, "internal/svc/cache.go", "MissingSymbol")
    assert "package svc" in outline
    assert 'import "fmt"' in outline
    assert "type Cache[K comparable, V any] struct {" in outline
    assert "func NewCache() string {" in outline
    assert "func (c *Cache[K, V]) Get(k K) V {" in outline
    assert "hiddenFunc" not in outline
    assert "privateHelper" not in outline

    # Stage 4 mirror test context uses GoAnalyzer via ANALYZER_REGISTRY
    ctx = _resolve_mirror_test_context(profile, "internal/svc/cache.go")
    assert "existing mirrored test: internal/svc/cache_test.go" in ctx
    assert "3 tests: TestNewCache, BenchmarkGet, FuzzCache" in ctx


def test_example_go_service_profile_loads_cleanly() -> None:
    profile_path = Path(__file__).resolve().parents[2] / "profiles" / "go-service.example.yaml"
    profile = load_profile(str(profile_path))
    assert profile.name == "go-service"
    assert profile.go_roots == ("cmd", "internal")
    assert profile.forbidden_external_imports["domain"] == ("net/http", "os/exec", "database/sql")
    assert profile.test_mirror_rules[0].language == "go"
    cov = profile.effective_coverage_config()
    assert cov is not None and cov.runner == "go_coverprofile"
