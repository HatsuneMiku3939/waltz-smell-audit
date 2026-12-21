"""Stage 0 deterministic scanner: AST architecture, security boundaries, and test coverage."""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from waltz_smell_audit.models import RawFinding
from waltz_smell_audit.profile import LayerRule, RepoProfile


@dataclass
class Stage0Result:
    findings: list[RawFinding]
    file_snapshots: dict[str, tuple[str, int]]  # rel_path -> (sha256, loc)
    stats: dict[str, Any]


def _is_excluded(rel_path: str, exclude_patterns: tuple[str, ...]) -> bool:
    for pat in exclude_patterns:
        if fnmatch.fnmatch(rel_path, pat):
            return True
        # Handle ** prefix/infix patterns simply
        if pat.startswith("**/") and fnmatch.fnmatch(rel_path, pat[3:]):
            return True
        if pat.endswith("/**") and (rel_path.startswith(pat[:-3] + "/") or rel_path == pat[:-3]):
            return True
    return False


def _collect_files(
    repo_path: Path, roots: tuple[str, ...], suffixes: tuple[str, ...], excludes: tuple[str, ...]
) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for root_rel in roots:
        target = repo_path / root_rel
        if not target.exists():
            continue
        candidates = [target] if target.is_file() else sorted(target.rglob("*"))
        for p in candidates:
            if not p.is_file() or p.suffix not in suffixes or p in seen:
                continue
            rel = p.relative_to(repo_path).as_posix()
            if _is_excluded(rel, excludes):
                continue
            seen.add(p)
            found.append(p)
    return found


def _module_name(repo_path: Path, file_path: Path) -> str:
    rel = file_path.relative_to(repo_path).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else "__root__"


def _layer_for_module(mod: str, layers: tuple[LayerRule, ...]) -> LayerRule | None:
    for rule in layers:
        for pat in rule.match:
            if fnmatch.fnmatch(mod, pat):
                return rule
    return None


def _layer_allows(src_rule: LayerRule, tgt_rule: LayerRule, tgt_mod: str) -> bool:
    if src_rule.name == tgt_rule.name:
        return True
    for entry in src_rule.allow:
        if entry == tgt_rule.name or entry == tgt_mod or tgt_mod.endswith(f".{entry}"):
            return True
    return False


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _iter_runtime_import_nodes(tree: ast.AST) -> list[tuple[ast.AST, bool]]:
    """Yield (import_node, is_top_level) skipping `if TYPE_CHECKING:` branches."""
    results: list[tuple[ast.AST, bool]] = []
    top_body = set(getattr(tree, "body", []))

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking_if(node):
            # Only traverse else branch for runtime imports
            for child in node.orelse:
                visit(child)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            results.append((node, node in top_body))
            return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return results


def _resolve_relative_import(cur_mod: str, is_pkg: bool, level: int, target: str | None) -> str:
    parts = cur_mod.split(".") if cur_mod != "__root__" else []
    if not is_pkg and parts:
        parts = parts[:-1]
    up = level - 1
    if up > 0:
        parts = parts[:-up] if up <= len(parts) else []
    if target:
        parts.extend(target.split("."))
    return ".".join(parts)


def _match_internal(name: str, known: set[str]) -> str | None:
    if not name:
        return None
    parts = name.split(".")
    for i in range(len(parts), 0, -1):
        cand = ".".join(parts[:i])
        if cand in known:
            return cand
    return None


def _find_sccs(nodes: list[str], edges: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(edges.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for v in sorted(nodes):
        if v not in indices:
            strongconnect(v)
    return sccs


def _scan_python(
    profile: RepoProfile,
    py_files: list[Path],
    file_snapshots: dict[str, tuple[str, int]],
) -> list[RawFinding]:
    findings: list[RawFinding] = []
    repo_path = profile.repo_path
    modules: dict[str, dict[str, Any]] = {}

    for f in py_files:
        rel = f.relative_to(repo_path).as_posix()
        raw_bytes = f.read_bytes()
        src = raw_bytes.decode("utf-8", errors="replace")
        loc = len(src.splitlines())
        sha = hashlib.sha256(raw_bytes).hexdigest()
        file_snapshots[rel] = (sha, loc)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="syntax-error",
                    category="structure",
                    severity="critical",
                    confidence="high",
                    file_path=rel,
                    symbol_name="",
                    summary=f"Python syntax error prevents AST analysis: {exc.msg}",
                )
            )
            continue
        mod = _module_name(repo_path, f)
        modules[mod] = {
            "rel": rel,
            "loc": loc,
            "tree": tree,
            "is_pkg": f.name == "__init__.py",
            "lines": src.splitlines(),
        }

    known = set(modules.keys())
    edges: dict[str, set[str]] = defaultdict(set)
    private_imports_by_mod: dict[str, list[str]] = defaultdict(list)
    stdlib = sys.stdlib_module_names

    for mod, info in modules.items():
        rel = info["rel"]
        loc = info["loc"]
        tree = info["tree"]
        src_layer = _layer_for_module(mod, profile.layers)

        # 1. File LOC threshold
        if loc > profile.max_file_loc:
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="god-file-loc",
                    category="structure",
                    severity="major",
                    confidence="high",
                    file_path=rel,
                    symbol_name=mod,
                    summary=f"Module exceeds max_file_loc ({loc} > {profile.max_file_loc} LOC)",
                    metric_value=float(loc),
                    details={"loc": loc, "threshold": profile.max_file_loc},
                )
            )

        # 2. Function/method LOC threshold
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.end_lineno is not None
            ):
                fn_loc = node.end_lineno - node.lineno + 1
                if fn_loc > profile.max_function_loc:
                    findings.append(
                        RawFinding(
                            stage="arch",
                            rule_id="god-function-loc",
                            category="structure",
                            severity="major" if fn_loc >= profile.max_function_loc * 2 else "minor",
                            confidence="high",
                            file_path=rel,
                            symbol_name=node.name,
                            summary=(
                                f"Function '{node.name}' is {fn_loc} LOC "
                                f"(threshold {profile.max_function_loc})"
                            ),
                            evidence_quote=info["lines"][node.lineno - 1].strip(),
                            metric_value=float(fn_loc),
                            details={"loc": fn_loc, "lineno": node.lineno},
                        )
                    )

        # 3. Runtime imports: layer rules, forbidden externals, private symbol coupling, cycles
        for imp_node, _is_top in _iter_runtime_import_nodes(tree):
            if isinstance(imp_node, ast.Import):
                for alias in imp_node.names:
                    tgt = _match_internal(alias.name, known)
                    if tgt and tgt != mod:
                        edges[mod].add(tgt)
                    elif not tgt:
                        top_pkg = alias.name.split(".")[0]
                        if src_layer and top_pkg in profile.forbidden_external_imports.get(
                            src_layer.name, ()
                        ):
                            findings.append(
                                RawFinding(
                                    stage="arch",
                                    rule_id="forbidden-external-import",
                                    category="layering",
                                    severity="critical",
                                    confidence="high",
                                    file_path=rel,
                                    symbol_name=top_pkg,
                                    summary=(
                                        f"Layer '{src_layer.name}' forbids importing external "
                                        f"package '{top_pkg}'"
                                    ),
                                    evidence_quote=info["lines"][imp_node.lineno - 1].strip(),
                                    metric_value=1.0,
                                    is_count_metric=True,
                                )
                            )
            elif isinstance(imp_node, ast.ImportFrom):
                base = (
                    _resolve_relative_import(mod, info["is_pkg"], imp_node.level, imp_node.module)
                    if imp_node.level
                    else (imp_node.module or "")
                )
                tgt_base = _match_internal(base, known)
                for alias in imp_node.names:
                    sub = f"{base}.{alias.name}" if base else alias.name
                    resolved = _match_internal(sub, known) or tgt_base
                    if resolved and resolved != mod:
                        edges[mod].add(resolved)
                        if (
                            profile.warn_cross_module_private_imports
                            and alias.name.startswith("_")
                            and not alias.name.startswith("__")
                        ):
                            private_imports_by_mod[mod].append(f"{resolved}.{alias.name}")
                    elif not resolved and base:
                        top_pkg = base.split(".")[0]
                        if (
                            top_pkg not in stdlib
                            and src_layer
                            and top_pkg
                            in profile.forbidden_external_imports.get(src_layer.name, ())
                        ):
                            findings.append(
                                RawFinding(
                                    stage="arch",
                                    rule_id="forbidden-external-import",
                                    category="layering",
                                    severity="critical",
                                    confidence="high",
                                    file_path=rel,
                                    symbol_name=top_pkg,
                                    summary=(
                                        f"Layer '{src_layer.name}' forbids importing external "
                                        f"package '{top_pkg}'"
                                    ),
                                    evidence_quote=info["lines"][imp_node.lineno - 1].strip(),
                                    metric_value=1.0,
                                    is_count_metric=True,
                                )
                            )

        # Layer boundary enforcement
        if src_layer:
            for tgt in sorted(edges.get(mod, ())):
                tgt_layer = _layer_for_module(tgt, profile.layers)
                if tgt_layer and not _layer_allows(src_layer, tgt_layer, tgt):
                    findings.append(
                        RawFinding(
                            stage="arch",
                            rule_id="layer-violation",
                            category="layering",
                            severity="critical",
                            confidence="high",
                            file_path=rel,
                            symbol_name=f"{mod}->{tgt}",
                            summary=(
                                f"Layer violation: '{src_layer.name}' ({mod}) imports "
                                f"'{tgt_layer.name}' ({tgt})"
                            ),
                            metric_value=1.0,
                            is_count_metric=True,
                        )
                    )

    # 4. Cross-module private imports (aggregated per importing module to avoid noise)
    if profile.warn_cross_module_private_imports:
        for mod, refs in sorted(private_imports_by_mod.items()):
            unique_refs = sorted(set(refs))
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="cross-module-private-imports",
                    category="coupling",
                    severity="minor",
                    confidence="high",
                    file_path=modules[mod]["rel"],
                    symbol_name=mod,
                    summary=(
                        f"Module '{mod}' imports {len(unique_refs)} private symbol(s) "
                        "from sibling/other modules"
                    ),
                    metric_value=float(len(unique_refs)),
                    is_count_metric=True,
                    details={"symbols": unique_refs[:20]},
                )
            )

    # 5. Runtime cyclic dependencies
    if profile.forbid_runtime_cycles:
        for scc in _find_sccs(list(modules.keys()), edges):
            anchor = scc[0]
            cycle_label = " <-> ".join(scc)
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="runtime-cycle",
                    category="coupling",
                    severity="critical",
                    confidence="high",
                    file_path=modules[anchor]["rel"],
                    symbol_name=cycle_label,
                    summary=f"Runtime cyclic dependency across {len(scc)} modules: {cycle_label}",
                    metric_value=float(len(scc)),
                    is_count_metric=True,
                    details={"modules": scc},
                )
            )

    return findings


def _scan_javascript(
    profile: RepoProfile,
    js_files: list[Path],
    file_snapshots: dict[str, tuple[str, int]],
) -> list[RawFinding]:
    findings: list[RawFinding] = []
    repo_path = profile.repo_path
    edges: dict[str, set[str]] = defaultdict(set)
    rel_map: dict[str, Path] = {}

    for f in js_files:
        rel = f.relative_to(repo_path).as_posix()
        raw_bytes = f.read_bytes()
        src = raw_bytes.decode("utf-8", errors="replace")
        loc = len(src.splitlines())
        sha = hashlib.sha256(raw_bytes).hexdigest()
        file_snapshots[rel] = (sha, loc)
        rel_map[rel] = f

        if loc > profile.max_frontend_component_loc:
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="god-frontend-component",
                    category="structure",
                    severity="major",
                    confidence="high",
                    file_path=rel,
                    symbol_name=f.stem,
                    summary=(
                        f"Frontend module exceeds max_frontend_component_loc "
                        f"({loc} > {profile.max_frontend_component_loc} LOC)"
                    ),
                    metric_value=float(loc),
                    details={"loc": loc, "threshold": profile.max_frontend_component_loc},
                )
            )

        for match in re.findall(r"""from\s+["'](\.[^"']+)["']""", src):
            resolved = (f.parent / match).resolve()
            if resolved.is_file():
                try:
                    tgt_rel = resolved.relative_to(repo_path).as_posix()
                    edges[rel].add(tgt_rel)
                except ValueError:
                    pass

    if profile.forbid_runtime_cycles and rel_map:
        for scc in _find_sccs(list(rel_map.keys()), edges):
            cycle_label = " <-> ".join(scc)
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="frontend-cycle",
                    category="coupling",
                    severity="critical",
                    confidence="high",
                    file_path=scc[0],
                    symbol_name=cycle_label,
                    summary=f"Frontend cyclic import across {len(scc)} files: {cycle_label}",
                    metric_value=float(len(scc)),
                    is_count_metric=True,
                    details={"files": scc},
                )
            )

    return findings


def _scan_security_patterns(profile: RepoProfile, scanned_files: list[Path]) -> list[RawFinding]:
    findings: list[RawFinding] = []
    repo_path = profile.repo_path

    for rule in profile.security_patterns:
        regex = re.compile(rule.pattern)
        for f in scanned_files:
            rel = f.relative_to(repo_path).as_posix()
            if not any(_matches_glob(rel, pat) for pat in rule.paths):
                continue
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            hits: list[tuple[int, str]] = []
            for idx, line in enumerate(lines, start=1):
                stripped = line.strip()
                if stripped.startswith(("#", "//")):
                    continue
                if regex.search(line):
                    hits.append((idx, stripped))
            if hits:
                first_ln, first_quote = hits[0]
                findings.append(
                    RawFinding(
                        stage="security",
                        rule_id=rule.id,
                        category="security-boundary",
                        severity=rule.severity,
                        confidence="high",
                        file_path=rel,
                        symbol_name=rule.id,
                        summary=f"{rule.description} ({len(hits)} hit(s), first at L{first_ln})",
                        evidence_quote=first_quote[:200],
                        metric_value=float(len(hits)),
                        is_count_metric=True,
                        details={"lines": [ln for ln, _ in hits[:20]]},
                    )
                )
    return findings


def _matches_glob(rel_path: str, pat: str) -> bool:
    if fnmatch.fnmatch(rel_path, pat):
        return True
    if "/**/" in pat:
        prefix, suffix = pat.split("/**/", 1)
        if rel_path.startswith(prefix + "/") and fnmatch.fnmatch(
            rel_path[len(prefix) + 1 :], suffix
        ):
            return True
    return False


def _scan_test_mirrors(profile: RepoProfile) -> list[RawFinding]:
    findings: list[RawFinding] = []
    repo_path = profile.repo_path

    for rule in profile.test_mirror_rules:
        src_root = repo_path / rule.source_root
        tst_root = repo_path / rule.test_root
        if not src_root.exists():
            continue
        for f in sorted(src_root.rglob("*.py")):
            if f.name in rule.ignore_files:
                continue
            rel = f.relative_to(repo_path).as_posix()
            if _is_excluded(rel, profile.exclude_paths):
                continue
            sub_rel = f.relative_to(src_root)
            expected_test = tst_root / sub_rel.parent / f"test_{f.name}"
            if not expected_test.is_file():
                findings.append(
                    RawFinding(
                        stage="test",
                        rule_id="missing-mirror-test",
                        category="test-coverage",
                        severity="minor",
                        confidence="high",
                        file_path=rel,
                        symbol_name=expected_test.relative_to(repo_path).as_posix(),
                        summary=(
                            f"Missing mirrored unit test: expected "
                            f"{expected_test.relative_to(repo_path).as_posix()}"
                        ),
                        metric_value=1.0,
                        is_count_metric=True,
                    )
                )
    return findings


def _scan_dynamic_coverage(profile: RepoProfile) -> list[RawFinding]:
    if not profile.pytest_cmd:
        return []
    findings: list[RawFinding] = []
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        cov_json = Path(tf.name)
    cmd = list(profile.pytest_cmd)
    # Replace --cov-report=json with explicit output file
    replaced = False
    for idx, arg in enumerate(cmd):
        if arg.startswith("--cov-report=json"):
            cmd[idx] = f"--cov-report=json:{cov_json}"
            replaced = True
    if not replaced:
        cmd.append(f"--cov-report=json:{cov_json}")

    try:
        subprocess.run(cmd, cwd=profile.repo_path, capture_output=True, text=True, check=False)
        if not cov_json.is_file() or cov_json.stat().st_size == 0:
            return []
        data = json.loads(cov_json.read_text(encoding="utf-8"))
        for fp, info in sorted((data.get("files") or {}).items()):
            pct = float((info.get("summary") or {}).get("percent_covered", 100.0))
            if pct < profile.min_module_line_coverage:
                # Store uncovered percentage as metric so deterioration = higher value
                uncovered = round(100.0 - pct, 1)
                findings.append(
                    RawFinding(
                        stage="test",
                        rule_id="low-line-coverage",
                        category="test-coverage",
                        severity="minor",
                        confidence="high",
                        file_path=fp,
                        symbol_name=fp,
                        summary=(
                            f"Line coverage {pct:.1f}% is below threshold "
                            f"{profile.min_module_line_coverage:.1f}%"
                        ),
                        metric_value=uncovered,
                        details={"percent_covered": pct, "uncovered_percent": uncovered},
                    )
                )
    finally:
        cov_json.unlink(missing_ok=True)

    return findings


def run_stage0(profile: RepoProfile, *, with_cov: bool = False) -> Stage0Result:
    """Execute all Stage 0 deterministic scanners against profile.repo_path."""
    py_files = _collect_files(
        profile.repo_path, profile.python_roots, (".py",), profile.exclude_paths
    )
    js_files = _collect_files(
        profile.repo_path,
        profile.javascript_roots,
        (".mjs", ".js", ".ts", ".tsx"),
        profile.exclude_paths,
    )

    file_snapshots: dict[str, tuple[str, int]] = {}
    findings: list[RawFinding] = []
    findings.extend(_scan_python(profile, py_files, file_snapshots))
    findings.extend(_scan_javascript(profile, js_files, file_snapshots))
    findings.extend(_scan_security_patterns(profile, py_files + js_files))
    findings.extend(_scan_test_mirrors(profile))
    if with_cov:
        findings.extend(_scan_dynamic_coverage(profile))

    stats = {
        "python_files": len(py_files),
        "js_files": len(js_files),
        "stage0_findings": len(findings),
        "with_cov": with_cov,
    }
    return Stage0Result(findings=findings, file_snapshots=file_snapshots, stats=stats)
