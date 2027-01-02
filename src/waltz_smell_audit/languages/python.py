"""Python AST language analyzer with src/-layout module resolution."""

from __future__ import annotations

import ast
import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Any

from waltz_smell_audit.languages.base import (
    FileIR,
    FunctionMetric,
    ImportRef,
    LanguageIR,
    SyntaxErrorRecord,
    bound_lines,
)
from waltz_smell_audit.profile import RepoProfile, TestMirrorRule

_MAX_OUTLINE_LINES = 80


def _is_under_src_root(repo_path: Path, file_path: Path, python_roots: tuple[str, ...]) -> bool:
    """Return True when ``file_path`` belongs to a ``src`` or ``src/...`` python root."""
    rel = file_path.relative_to(repo_path).as_posix()
    if not rel.startswith("src/"):
        return False
    for root_rel in python_roots:
        norm = Path(root_rel).as_posix().strip("/")
        if (norm == "src" or norm.startswith("src/")) and (
            rel == norm or rel.startswith(f"{norm}/")
        ):
            return True
    return False


def compute_python_module_name(
    repo_path: Path, file_path: Path, python_roots: tuple[str, ...] = ()
) -> str:
    """Compute canonical dotted Python module name, respecting ``src/``-layout roots."""
    base = (
        repo_path / "src" if _is_under_src_root(repo_path, file_path, python_roots) else repo_path
    )
    rel = file_path.relative_to(base).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else "__root__"


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _iter_runtime_import_nodes(tree: ast.AST) -> list[tuple[ast.AST, bool]]:
    """Yield ``(import_node, is_top_level)`` skipping ``if TYPE_CHECKING:`` branches."""
    results: list[tuple[ast.AST, bool]] = []
    top_body = set(getattr(tree, "body", []))

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking_if(node):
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


def _extract_functions(tree: ast.AST, lines: list[str]) -> tuple[FunctionMetric, ...]:
    metrics: list[FunctionMetric] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.end_lineno is not None
        ):
            fn_loc = node.end_lineno - node.lineno + 1
            metrics.append(
                FunctionMetric(
                    symbol_name=node.name,
                    loc=fn_loc,
                    lineno=node.lineno,
                    quote=lines[node.lineno - 1].strip(),
                )
            )
    return tuple(metrics)


def _extract_imports(
    mod: str,
    is_pkg: bool,
    tree: ast.AST,
    lines: list[str],
    known: set[str],
) -> tuple[ImportRef, ...]:
    refs: list[ImportRef] = []
    for imp_node, _is_top in _iter_runtime_import_nodes(tree):
        lineno = getattr(imp_node, "lineno", 0)
        quote = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
        if isinstance(imp_node, ast.Import):
            for alias in imp_node.names:
                tgt = _match_internal(alias.name, known)
                if tgt:
                    refs.append(
                        ImportRef(
                            target_internal_unit=tgt,
                            external_pkg=None,
                            lineno=lineno,
                            quote=quote,
                        )
                    )
                else:
                    refs.append(
                        ImportRef(
                            target_internal_unit=None,
                            external_pkg=alias.name,
                            lineno=lineno,
                            quote=quote,
                        )
                    )
        elif isinstance(imp_node, ast.ImportFrom):
            base = (
                _resolve_relative_import(mod, is_pkg, imp_node.level, imp_node.module)
                if imp_node.level
                else (imp_node.module or "")
            )
            tgt_base = _match_internal(base, known)
            for alias in imp_node.names:
                sub = f"{base}.{alias.name}" if base else alias.name
                resolved = _match_internal(sub, known) or tgt_base
                if resolved:
                    is_private = (
                        resolved != mod
                        and alias.name.startswith("_")
                        and not alias.name.startswith("__")
                    )
                    private_symbol = f"{resolved}.{alias.name}" if is_private else ""
                    refs.append(
                        ImportRef(
                            target_internal_unit=resolved,
                            external_pkg=None,
                            is_private=is_private,
                            private_symbol=private_symbol,
                            lineno=lineno,
                            quote=quote,
                        )
                    )
                elif base and imp_node.level == 0:
                    refs.append(
                        ImportRef(
                            target_internal_unit=None,
                            external_pkg=base,
                            lineno=lineno,
                            quote=quote,
                        )
                    )
    return tuple(refs)


def _extract_python_outline(tree: ast.AST, src_lines: list[str]) -> str:
    out: list[str] = []
    for node in getattr(tree, "body", []):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            out.append(src_lines[node.lineno - 1])
        elif isinstance(node, ast.ClassDef):
            out.append(f"L{node.lineno}: {src_lines[node.lineno - 1].strip()}")
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.append(f"  L{item.lineno}: {src_lines[item.lineno - 1].strip()}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(f"L{node.lineno}: {src_lines[node.lineno - 1].strip()}")
    return bound_lines(out, max_lines=_MAX_OUTLINE_LINES)


def _find_python_symbol_node(tree: ast.AST, symbol_name: str) -> ast.AST | None:
    if not symbol_name:
        return None
    parts = [p for p in symbol_name.split(".") if p]
    if len(parts) >= 2:
        cls_name, meth_name = parts[-2], parts[-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == cls_name:
                for item in node.body:
                    if (
                        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and item.name == meth_name
                    ):
                        return item
    leaf = parts[-1]
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == leaf
        ):
            return node
    return None


class PythonAnalyzer:
    """Deterministic Python analyzer backed by stdlib ``ast``."""

    name: str = "python"
    suffixes: tuple[str, ...] = (".py",)

    def is_production_source(self, rel_path: str) -> bool:
        """Return True; Python test filtering relies on profile exclude_paths and mirror rules."""
        return True

    def collect_and_parse(self, profile: RepoProfile, files: list[Path]) -> LanguageIR:
        """Parse Python files into a split file/unit LanguageIR."""
        repo_path = profile.repo_path
        file_snapshots: dict[str, tuple[str, int]] = {}
        syntax_errors: list[SyntaxErrorRecord] = []
        parsed: list[dict[str, Any]] = []
        unit_to_files_map: dict[str, list[str]] = defaultdict(list)

        for f in files:
            rel = f.relative_to(repo_path).as_posix()
            raw_bytes = f.read_bytes()
            src = raw_bytes.decode("utf-8", errors="replace")
            lines = src.splitlines()
            loc = len(lines)
            sha = hashlib.sha256(raw_bytes).hexdigest()
            file_snapshots[rel] = (sha, loc)
            try:
                tree = ast.parse(src, filename=rel)
            except SyntaxError as exc:
                syntax_errors.append(
                    SyntaxErrorRecord(
                        rel_path=rel,
                        message=f"Python syntax error prevents AST analysis: {exc.msg}",
                    )
                )
                continue
            mod = compute_python_module_name(repo_path, f, profile.python_roots)
            unit_to_files_map[mod].append(rel)
            parsed.append(
                {
                    "rel": rel,
                    "mod": mod,
                    "loc": loc,
                    "tree": tree,
                    "is_pkg": f.name == "__init__.py",
                    "lines": lines,
                }
            )

        known = set(unit_to_files_map.keys())
        files_ir: dict[str, FileIR] = {}
        for info in parsed:
            files_ir[info["rel"]] = FileIR(
                rel_path=info["rel"],
                unit_id=info["mod"],
                loc=info["loc"],
                is_frontend=False,
                functions=_extract_functions(info["tree"], info["lines"]),
                imports=_extract_imports(
                    info["mod"], info["is_pkg"], info["tree"], info["lines"], known
                ),
            )

        unit_to_files = {unit: sorted(paths) for unit, paths in unit_to_files_map.items()}
        return LanguageIR(
            language=self.name,
            files=files_ir,
            unit_to_files=unit_to_files,
            file_snapshots=file_snapshots,
            syntax_errors=syntax_errors,
            backend_used="ast",
        )

    def resolve_mirror_test(
        self, profile: RepoProfile, rule: TestMirrorRule, source_rel: Path
    ) -> Path | None:
        """Return expected repo-relative mirrored Python test path for ``source_rel``."""
        src_root = Path(rule.source_root)
        try:
            sub_rel = source_rel.relative_to(src_root)
        except ValueError:
            return None
        if rule.test_pattern:
            filename = rule.test_pattern.format(
                stem=source_rel.stem,
                name=source_rel.name,
                ext=source_rel.suffix,
            )
        else:
            filename = f"test_{source_rel.name}"
        return Path(rule.test_root) / sub_rel.parent / filename

    def list_test_names(self, test_path: Path) -> list[str]:
        """List ``def test_*`` / ``async def test_*`` function names in ``test_path``."""
        try:
            tree = ast.parse(test_path.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, OSError):
            return []
        test_names: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                test_names.append(node.name)
        return test_names

    def extract_symbol_snippet(
        self, file_path: Path, symbol_name: str, max_lines: int = 120
    ) -> str:
        """Extract bounded source lines for a Python symbol, falling back to module outline."""
        src = file_path.read_text(encoding="utf-8", errors="replace")
        src_lines = src.splitlines()
        try:
            tree = ast.parse(src, filename=str(file_path))
        except SyntaxError:
            return bound_lines(src_lines[:_MAX_OUTLINE_LINES], max_lines=_MAX_OUTLINE_LINES)
        node = _find_python_symbol_node(tree, symbol_name)
        if node is not None and getattr(node, "end_lineno", None) is not None:
            start = max(1, node.lineno)
            end = int(node.end_lineno)  # type: ignore[arg-type]
            numbered = [f"L{ln}: {src_lines[ln - 1]}" for ln in range(start, end + 1)]
            return bound_lines(numbered, max_lines=max_lines)
        return _extract_python_outline(tree, src_lines)
