"""Tests for PythonAnalyzer: src/-layout resolution, stdlib ImportFrom bans, snippets, mirrors."""

from __future__ import annotations

from pathlib import Path

from waltz_smell_audit.languages import ANALYZER_REGISTRY
from waltz_smell_audit.languages.python import PythonAnalyzer, compute_python_module_name
from waltz_smell_audit.profile import DeteriorationPolicy, LayerRule, RepoProfile, TestMirrorRule
from waltz_smell_audit.stage0 import run_stage0


def _make_src_profile(repo: Path) -> RepoProfile:
    return RepoProfile(
        name="src-demo",
        repo_path=repo,
        languages=("python",),
        python_roots=("src/mypkg",),
        javascript_roots=(),
        exclude_paths=("tests/**",),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(
            LayerRule(name="adapter", match=("mypkg.adapter", "mypkg.adapter.*"), allow=("core",)),
            LayerRule(name="core", match=("mypkg.core", "mypkg.core.*"), allow=()),
        ),
        forbidden_external_imports={"core": ("subprocess", "urllib")},
        forbid_runtime_cycles=True,
        max_file_loc=800,
        max_function_loc=120,
        max_frontend_component_loc=800,
        warn_cross_module_private_imports=True,
        security_patterns=(),
        test_mirror_rules=(
            TestMirrorRule(
                source_root="src/mypkg", test_root="tests/mypkg", ignore_files=("__init__.py",)
            ),
        ),
    )


def test_src_layout_module_resolution_and_layer_enforcement(tmp_path: Path) -> None:
    (tmp_path / "src" / "mypkg" / "core").mkdir(parents=True)
    (tmp_path / "src" / "mypkg" / "adapter").mkdir(parents=True)
    (tmp_path / "src" / "mypkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "mypkg" / "core" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "mypkg" / "adapter" / "__init__.py").write_text("", encoding="utf-8")

    # Core illegally imports adapter using canonical package name (without 'src.')
    a_py = tmp_path / "src" / "mypkg" / "core" / "a.py"
    a_py.write_text(
        "from mypkg.adapter import svc\n"
        "from . import helper\n"
        "from subprocess import run\n"
        "from urllib.request import urlopen\n"
        "from .nonexistent_rel import something\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "mypkg" / "core" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "src" / "mypkg" / "adapter" / "svc.py").write_text("Y = 2\n", encoding="utf-8")

    assert compute_python_module_name(tmp_path, a_py, ("src/mypkg",)) == "mypkg.core.a"
    assert compute_python_module_name(tmp_path, a_py, ("src",)) == "mypkg.core.a"
    # Non-src root keeps path relative to repo_path
    flat_py = tmp_path / "waltz" / "kernel" / "engine.py"
    assert compute_python_module_name(tmp_path, flat_py, ("waltz",)) == "waltz.kernel.engine"

    profile = _make_src_profile(tmp_path)
    analyzer = ANALYZER_REGISTRY["python"]
    ir = analyzer.collect_and_parse(profile, sorted((tmp_path / "src").rglob("*.py")))
    assert ir.backend_used == "ast"
    a_ir = ir.files["src/mypkg/core/a.py"]
    assert a_ir.unit_id == "mypkg.core.a"
    ext_pkgs = [imp.external_pkg for imp in a_ir.imports if imp.external_pkg is not None]
    assert "subprocess" in ext_pkgs
    assert "urllib.request" in ext_pkgs
    # Unresolved relative import must NOT be emitted as an external package
    assert all("nonexistent_rel" not in pkg for pkg in ext_pkgs)

    res = run_stage0(profile)
    assert res.stats["backends"]["python"] == "ast"
    layer_violations = [f for f in res.findings if f.rule_id == "layer-violation"]
    assert len(layer_violations) == 1
    assert layer_violations[0].symbol_name == "mypkg.core.a->mypkg.adapter.svc"

    forb = [f for f in res.findings if f.rule_id == "forbidden-external-import"]
    assert sorted(f.symbol_name for f in forb) == ["subprocess", "urllib"]


def test_python_mirror_test_list_and_snippet_extraction(tmp_path: Path) -> None:
    analyzer = PythonAnalyzer()
    profile = _make_src_profile(tmp_path)

    rule = TestMirrorRule(source_root="src/mypkg", test_root="tests/mypkg")
    expected = analyzer.resolve_mirror_test(profile, rule, Path("src/mypkg/core/a.py"))
    assert expected == Path("tests/mypkg/core/test_a.py")

    custom_rule = TestMirrorRule(
        source_root="src/mypkg", test_root="tests/mypkg", test_pattern="{stem}_spec.py"
    )
    assert analyzer.resolve_mirror_test(profile, custom_rule, Path("src/mypkg/core/a.py")) == Path(
        "tests/mypkg/core/a_spec.py"
    )

    test_file = tmp_path / "test_sample.py"
    test_file.write_text(
        "def helper():\n    pass\n\ndef test_sync():\n    pass\n\n"
        "async def test_async():\n    pass\n",
        encoding="utf-8",
    )
    assert analyzer.list_test_names(test_file) == ["test_sync", "test_async"]

    src_file = tmp_path / "mod.py"
    src_file.write_text(
        "import os\n\nclass Worker:\n    def run(self):\n        return os.name\n",
        encoding="utf-8",
    )
    snippet = analyzer.extract_symbol_snippet(src_file, "Worker.run")
    assert "def run(self):" in snippet
    assert "return os.name" in snippet

    outline = analyzer.extract_symbol_snippet(src_file, "missing_symbol")
    assert "import os" in outline
    assert "class Worker:" in outline
