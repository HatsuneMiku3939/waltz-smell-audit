"""Tests for Go official ``go list`` hybrid package graph backend."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from waltz_smell_audit.languages import go_official
from waltz_smell_audit.languages.go import GoAnalyzer
from waltz_smell_audit.profile import (
    AnalyzerBackendConfig,
    DeteriorationPolicy,
    LayerRule,
    RepoProfile,
)
from waltz_smell_audit.stage0 import run_stage0


def _make_profile(repo: Path, **overrides: Any) -> RepoProfile:
    base = RepoProfile(
        name="go-official-demo",
        repo_path=repo,
        languages=("go",),
        python_roots=(),
        javascript_roots=(),
        exclude_paths=("vendor/**",),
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
        go_roots=(".",),
    )
    return replace(base, **overrides)


def test_find_go_binary_prefers_which_and_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(go_official.shutil, "which", lambda _name: "/custom/bin/go")
    assert go_official.find_go_binary() == "/custom/bin/go"

    fake_fallback = tmp_path / "go"
    fake_fallback.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_fallback.chmod(0o755)
    monkeypatch.setattr(go_official.shutil, "which", lambda _name: None)
    monkeypatch.setattr(go_official, "_FALLBACK_GO_BINARY", fake_fallback)
    assert go_official.find_go_binary() == str(fake_fallback)

    monkeypatch.setattr(go_official, "_FALLBACK_GO_BINARY", tmp_path / "missing-go")
    assert go_official.find_go_binary() is None


def test_streaming_json_decoder_and_offline_readonly_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "go.mod").write_text("module example.com/app\n\ngo 1.23\n", encoding="utf-8")
    (tmp_path / "internal" / "svc").mkdir(parents=True)
    (tmp_path / "internal" / "svc" / "svc.go").write_text("package svc\n", encoding="utf-8")

    monkeypatch.setenv("WALTZ_SECRET_TOKEN", "should-not-leak")
    monkeypatch.setenv("GOFLAGS", "-mod=mod")
    monkeypatch.setenv("GOCACHE", str(tmp_path / "gocache"))
    monkeypatch.setattr(go_official, "find_go_binary", lambda: "/usr/local/go/bin/go")

    recorded: list[dict[str, Any]] = []
    stream_objs = [
        {
            "Dir": "/usr/local/go/src/fmt",
            "ImportPath": "fmt",
            "Standard": True,
            "GoFiles": ["print.go"],
        },
        {
            "Dir": str(tmp_path.resolve()),
            "ImportPath": "example.com/app",
            "GoFiles": ["root.go"],
            "Module": {"Path": "example.com/app", "Dir": str(tmp_path.resolve())},
        },
        {
            "Dir": str((tmp_path / "internal" / "svc").resolve()),
            "ImportPath": "example.com/app/internal/svc",
            "GoFiles": ["svc.go"],
            "CgoFiles": ["bridge_cgo.go"],
            "IgnoredGoFiles": ["ignored_linux.go"],
            "Imports": ["fmt"],
            "Module": {"Path": "example.com/app", "Dir": str(tmp_path.resolve())},
        },
    ]
    concatenated = "\n".join(json.dumps(obj, indent=2) for obj in stream_objs)

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append({"cmd": cmd, "kwargs": kwargs})
        return subprocess.CompletedProcess(cmd, 0, stdout=concatenated, stderr="")

    monkeypatch.setattr(go_official.subprocess, "run", _fake_run)

    profile = _make_profile(tmp_path)
    graph = go_official.collect_go_package_graph_official(profile, [tmp_path], timeout_sec=17)

    assert len(recorded) == 1
    cmd = recorded[0]["cmd"]
    kwargs = recorded[0]["kwargs"]
    assert cmd[:5] == [
        "/usr/local/go/bin/go",
        "list",
        "-mod=readonly",
        "-e",
        "-deps",
    ]
    assert cmd[5] == (
        "-json=Dir,ImportPath,Imports,GoFiles,CgoFiles,IgnoredGoFiles,Standard,Module,Error"
    )
    assert cmd[6] == "./..."
    assert kwargs["timeout"] == 17
    assert kwargs["cwd"] == tmp_path.resolve()

    env = kwargs["env"]
    assert env["GOPROXY"] == "off"
    assert env["GOSUMDB"] == "off"
    assert env["GOTOOLCHAIN"] == "local"
    assert env["GOWORK"] == "off"
    assert env["GOCACHE"] == str(tmp_path / "gocache")
    assert "WALTZ_SECRET_TOKEN" not in env
    assert "GOFLAGS" not in env

    assert graph.import_path_to_unit == {
        "example.com/app": ".",
        "example.com/app/internal/svc": "internal/svc",
    }
    assert graph.active_files_by_unit == {
        ".": frozenset({"root.go"}),
        "internal/svc": frozenset({"svc.go", "bridge_cgo.go"}),
    }
    assert graph.ignored_files_by_unit == {
        "internal/svc": frozenset({"ignored_linux.go"}),
    }
    assert graph.standard_packages == frozenset({"fmt"})


def test_treesitter_mode_makes_zero_subprocess_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "go.mod").write_text("module example.com/tsonly\n\ngo 1.23\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    go_file = tmp_path / "pkg" / "a.go"
    go_file.write_text('package pkg\n\nimport "fmt"\n\nfunc A() { fmt.Println("hi") }\n')

    def _forbid_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("treesitter mode must not spawn subprocesses")

    monkeypatch.setattr(go_official.subprocess, "run", _forbid_run)

    profile = _make_profile(
        tmp_path,
        analyzer_backends=AnalyzerBackendConfig(go="treesitter"),
    )
    ir = GoAnalyzer().collect_and_parse(profile, [go_file])
    assert ir.backend_used == "treesitter"
    assert ir.files["pkg/a.go"].imports[0].external_pkg == "fmt"

    res = run_stage0(profile)
    assert res.stats["backends"] == {"go": "treesitter"}


@pytest.mark.parametrize(
    "failure_mode",
    ["missing_go", "nonzero_exit", "timeout", "zero_packages"],
)
def test_official_mode_raises_and_auto_mode_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure_mode: str
) -> None:
    (tmp_path / "go.mod").write_text("module example.com/failtest\n\ngo 1.23\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    go_file = tmp_path / "pkg" / "a.go"
    go_file.write_text('package pkg\n\nimport "net/http"\n\nvar _ = http.StatusOK\n')

    if failure_mode == "missing_go":
        monkeypatch.setattr(go_official, "find_go_binary", lambda: None)
    else:
        monkeypatch.setattr(go_official, "find_go_binary", lambda: "/usr/local/go/bin/go")

        def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if failure_mode == "nonzero_exit":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="go.mod invalid")
            if failure_mode == "timeout":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"Dir": "/outside/repo", "ImportPath": "fmt", "Standard": True}),
                stderr="",
            )

        monkeypatch.setattr(go_official.subprocess, "run", _fake_run)

    official_profile = _make_profile(
        tmp_path,
        analyzer_backends=AnalyzerBackendConfig(go="official", timeout_sec=5),
    )
    with pytest.raises(RuntimeError):
        GoAnalyzer().collect_and_parse(official_profile, [go_file])

    auto_profile = _make_profile(
        tmp_path,
        analyzer_backends=AnalyzerBackendConfig(go="auto", timeout_sec=5),
    )
    ir = GoAnalyzer().collect_and_parse(auto_profile, [go_file])
    assert ir.backend_used == "treesitter"
    assert ir.files["pkg/a.go"].imports[0].external_pkg == "net/http"


def test_cgo_files_remain_active_and_go_work_skips_covered_modules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "go.work").write_text("go 1.23\n\nuse ./modA\n", encoding="utf-8")
    (tmp_path / "modA").mkdir()
    (tmp_path / "modC").mkdir()
    (tmp_path / "modA" / "go.mod").write_text("module example.com/modA\n\ngo 1.23\n")
    (tmp_path / "modC" / "go.mod").write_text("module example.com/modC\n\ngo 1.23\n")

    cgo_file = tmp_path / "modA" / "bridge.go"
    cgo_file.write_text(
        'package modA\n\nimport "C"\nimport "example.com/modC"\n\nvar _ = modC.Val\n',
        encoding="utf-8",
    )
    ignored_file = tmp_path / "modA" / "ignored.go"
    ignored_file.write_text(
        '//go:build ignore\n\npackage modA\n\nimport "net/http"\n\nvar _ = http.StatusOK\n',
        encoding="utf-8",
    )
    modc_file = tmp_path / "modC" / "c.go"
    modc_file.write_text("package modC\n\nconst Val = 1\n", encoding="utf-8")

    calls: list[tuple[Path, str, str | None]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        pattern = cmd[-1]
        calls.append((cwd, pattern, kwargs["env"].get("GOWORK")))
        if pattern == "work":
            out = json.dumps(
                {
                    "Dir": str((tmp_path / "modA").resolve()),
                    "ImportPath": "example.com/modA",
                    "CgoFiles": ["bridge.go"],
                    "IgnoredGoFiles": ["ignored.go"],
                    "Module": {
                        "Path": "example.com/modA",
                        "Dir": str((tmp_path / "modA").resolve()),
                        "Main": True,
                    },
                }
            )
        else:
            out = json.dumps(
                {
                    "Dir": str((tmp_path / "modC").resolve()),
                    "ImportPath": "example.com/modC",
                    "GoFiles": ["c.go"],
                    "Module": {
                        "Path": "example.com/modC",
                        "Dir": str((tmp_path / "modC").resolve()),
                    },
                }
            )
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(go_official, "find_go_binary", lambda: "/usr/local/go/bin/go")
    monkeypatch.setattr(go_official.subprocess, "run", _fake_run)

    profile = _make_profile(
        tmp_path,
        layers=(
            LayerRule(name="modA", match=("modA",), allow=()),
            LayerRule(name="modC", match=("modC",), allow=()),
        ),
        forbidden_external_imports={"modA": ("net/http",)},
        analyzer_backends=AnalyzerBackendConfig(go="official"),
    )
    res = run_stage0(profile)

    assert calls == [
        (tmp_path.resolve(), "work", None),
        ((tmp_path / "modC").resolve(), "./...", "off"),
    ]
    assert res.stats["backends"] == {"go": "official"}
    assert "modA/ignored.go" in res.file_snapshots
    assert "modA/bridge.go" in res.file_snapshots

    # IgnoredGoFiles must NOT emit forbidden-external-import for net/http
    assert [f for f in res.findings if f.rule_id == "forbidden-external-import"] == []

    # CgoFiles MUST remain active and emit the modA -> modC layer violation
    layer_v = [f for f in res.findings if f.rule_id == "layer-violation"]
    assert [(f.file_path, f.symbol_name) for f in layer_v] == [("modA/bridge.go", "modA->modC")]


def test_go_work_does_not_skip_locally_replaced_non_workspace_module(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "go.work").write_text("go 1.23\n\nuse ./modA\n", encoding="utf-8")
    (tmp_path / "modA").mkdir()
    (tmp_path / "modB" / "used").mkdir(parents=True)
    (tmp_path / "modB" / "unused").mkdir(parents=True)
    (tmp_path / "modA" / "go.mod").write_text(
        "module example.com/modA\n\ngo 1.23\n\n"
        "require example.com/modB v0.0.0\n\n"
        "replace example.com/modB => ../modB\n",
        encoding="utf-8",
    )
    (tmp_path / "modB" / "go.mod").write_text("module example.com/modB\n\ngo 1.23\n")
    (tmp_path / "modA" / "a.go").write_text(
        'package modA\n\nimport "example.com/modB/used"\n\nvar _ = used.Val\n',
        encoding="utf-8",
    )
    (tmp_path / "modB" / "used" / "used.go").write_text("package used\n\nconst Val = 1\n")
    (tmp_path / "modB" / "unused" / "unused.go").write_text("package unused\n\nconst Other = 2\n")

    calls: list[tuple[Path, str, str | None]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        pattern = cmd[-1]
        calls.append((cwd, pattern, kwargs["env"].get("GOWORK")))
        if pattern == "work":
            out = "\n".join(
                [
                    json.dumps(
                        {
                            "Dir": str((tmp_path / "modA").resolve()),
                            "ImportPath": "example.com/modA",
                            "GoFiles": ["a.go"],
                            "Module": {
                                "Path": "example.com/modA",
                                "Dir": str((tmp_path / "modA").resolve()),
                                "Main": True,
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "Dir": str((tmp_path / "modB" / "used").resolve()),
                            "ImportPath": "example.com/modB/used",
                            "GoFiles": ["used.go"],
                            "Module": {
                                "Path": "example.com/modB",
                                "Dir": str((tmp_path / "modB").resolve()),
                                "Main": False,
                            },
                        }
                    ),
                ]
            )
        else:
            out = "\n".join(
                [
                    json.dumps(
                        {
                            "Dir": str((tmp_path / "modB" / "used").resolve()),
                            "ImportPath": "example.com/modB/used",
                            "GoFiles": ["used.go"],
                            "Module": {
                                "Path": "example.com/modB",
                                "Dir": str((tmp_path / "modB").resolve()),
                                "Main": True,
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "Dir": str((tmp_path / "modB" / "unused").resolve()),
                            "ImportPath": "example.com/modB/unused",
                            "GoFiles": ["unused.go"],
                            "Module": {
                                "Path": "example.com/modB",
                                "Dir": str((tmp_path / "modB").resolve()),
                                "Main": True,
                            },
                        }
                    ),
                ]
            )
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(go_official, "find_go_binary", lambda: "/usr/local/go/bin/go")
    monkeypatch.setattr(go_official.subprocess, "run", _fake_run)

    profile = _make_profile(tmp_path, analyzer_backends=AnalyzerBackendConfig(go="official"))
    graph = go_official.collect_go_package_graph_official(
        profile, [tmp_path / "modA", tmp_path / "modB"]
    )

    assert calls == [
        (tmp_path.resolve(), "work", None),
        ((tmp_path / "modB").resolve(), "./...", "off"),
    ]
    assert graph.import_path_to_unit == {
        "example.com/modA": "modA",
        "example.com/modB/used": "modB/used",
        "example.com/modB/unused": "modB/unused",
    }


@pytest.mark.skipif(go_official.find_go_binary() is None, reason="go binary not installed")
def test_real_go_list_workspace_replace_and_ignored_files(tmp_path: Path) -> None:
    (tmp_path / "modA").mkdir()
    (tmp_path / "modB").mkdir()

    go_work_content = "go 1.23\n\nuse (\n\t./modA\n\t./modB\n)\n"
    mod_a_go_mod = (
        "module example.com/modA\n\n"
        "go 1.23\n\n"
        "require example.com/aliasB v0.0.0\n\n"
        "replace example.com/aliasB => ../modB\n"
    )
    mod_b_go_mod = "module example.com/modB\n\ngo 1.23\n"

    (tmp_path / "go.work").write_text(go_work_content, encoding="utf-8")
    (tmp_path / "modA" / "go.mod").write_text(mod_a_go_mod, encoding="utf-8")
    (tmp_path / "modB" / "go.mod").write_text(mod_b_go_mod, encoding="utf-8")

    # Active file importing local replace alias example.com/aliasB -> resolves to internal modB
    (tmp_path / "modA" / "a.go").write_text(
        'package modA\n\nimport (\n\t"fmt"\n\taliasb "example.com/aliasB"\n)\n\n'
        "func Use() string {\n\treturn fmt.Sprint(aliasb.Value)\n}\n",
        encoding="utf-8",
    )
    # Build-tag-excluded file with forbidden import & layer violation that must be suppressed
    (tmp_path / "modA" / "ignored_tool.go").write_text(
        "//go:build ignore\n\n"
        "package modA\n\n"
        "import (\n"
        '\t"net/http"\n'
        '\t"example.com/modB"\n'
        ")\n\n"
        "var _ = http.StatusOK\n"
        "var _ = modB.Value\n",
        encoding="utf-8",
    )
    (tmp_path / "modB" / "b.go").write_text(
        "package modB\n\nconst Value = 42\n",
        encoding="utf-8",
    )

    profile = _make_profile(
        tmp_path,
        layers=(
            LayerRule(name="modA", match=("modA",), allow=()),
            LayerRule(name="modB", match=("modB",), allow=()),
        ),
        forbidden_external_imports={"modA": ("net/http",)},
        analyzer_backends=AnalyzerBackendConfig(go="auto"),
    )

    analyzer = GoAnalyzer()
    files = sorted(tmp_path.rglob("*.go"))
    ir = analyzer.collect_and_parse(profile, files)
    assert ir.backend_used == "official"

    # Active file preserves exact tree-sitter lineno and quote, resolving replace alias to modB
    a_imports = ir.files["modA/a.go"].imports
    assert len(a_imports) == 2
    assert a_imports[0].external_pkg == "fmt"
    assert a_imports[0].lineno == 4
    assert a_imports[1].target_internal_unit == "modB"
    assert a_imports[1].external_pkg is None
    assert a_imports[1].lineno == 5
    assert 'aliasb "example.com/aliasB"' in a_imports[1].quote

    # Build-tag-excluded file keeps snapshot, has imports suppressed
    assert "modA/ignored_tool.go" in ir.file_snapshots
    assert ir.files["modA/ignored_tool.go"].imports == ()

    # End-to-end Stage 0 verification
    res = run_stage0(profile)
    assert res.stats["backends"] == {"go": "official"}
    assert "modA/ignored_tool.go" in res.file_snapshots

    # Layer violation comes ONLY from active modA/a.go -> modB (via replace alias), not ignored file
    layer_v = [f for f in res.findings if f.rule_id == "layer-violation"]
    assert [(f.file_path, f.symbol_name) for f in layer_v] == [("modA/a.go", "modA->modB")]

    # No false forbidden-external-import from build-tag-excluded modA/ignored_tool.go
    assert [f for f in res.findings if f.rule_id == "forbidden-external-import"] == []

    # Strictly read-only: go.work and go.mod unchanged, no go.sum created
    assert (tmp_path / "go.work").read_text(encoding="utf-8") == go_work_content
    assert (tmp_path / "modA" / "go.mod").read_text(encoding="utf-8") == mod_a_go_mod
    assert (tmp_path / "modB" / "go.mod").read_text(encoding="utf-8") == mod_b_go_mod
    assert not (tmp_path / "modA" / "go.sum").exists()
    assert not (tmp_path / "modB" / "go.sum").exists()
