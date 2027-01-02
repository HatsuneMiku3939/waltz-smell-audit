"""Go AST language analyzer powered by in-process tree-sitter-go."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_go
from tree_sitter import Language, Node, Parser

from waltz_smell_audit.languages.base import (
    FileIR,
    FunctionMetric,
    ImportRef,
    LanguageIR,
    SyntaxErrorRecord,
    bound_lines,
)
from waltz_smell_audit.languages.go_official import (
    GoOfficialGraph,
    collect_go_package_graph_official,
)
from waltz_smell_audit.profile import RepoProfile, TestMirrorRule

_MAX_OUTLINE_LINES = 80
_GO_LANGUAGE = Language(tree_sitter_go.language())
_NON_PRODUCTION_SUFFIXES = ("_test.go", ".pb.go", "_gen.go")
_TEST_FUNC_PREFIXES = ("Test", "Benchmark", "Fuzz")


@dataclass(frozen=True)
class GoModuleInfo:
    """Parsed go.mod module path and its repo-relative POSIX directory."""

    module_path: str
    go_mod_dir: str


def parse_go_mod_module(go_mod_path: Path) -> str | None:
    """Parse the ``module <path>`` directive from a ``go.mod`` file."""
    try:
        text = go_mod_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        code = line.split("//", 1)[0].strip()
        if not code:
            continue
        parts = code.split(None, 1)
        if len(parts) == 2 and parts[0] == "module":
            mod = parts[1].strip()
            if len(mod) >= 2 and mod[0] == mod[-1] and mod[0] in ('"', "`"):
                mod = mod[1:-1]
            return mod or None
    return None


def discover_go_modules(repo_path: Path, go_roots: Sequence[str] = ()) -> list[GoModuleInfo]:
    """Discover ``go.mod`` files at ``repo_path`` and ancestors of each ``go_roots`` entry."""
    repo_root = repo_path.resolve()
    candidate_dirs: list[Path] = []
    seen_dirs: set[Path] = set()

    def _add_ancestors(start: Path) -> None:
        cur = start.resolve()
        if cur.is_file():
            cur = cur.parent
        while cur == repo_root or cur.is_relative_to(repo_root):
            if cur not in seen_dirs:
                seen_dirs.add(cur)
                candidate_dirs.append(cur)
            if cur == repo_root:
                break
            cur = cur.parent

    for root_rel in go_roots:
        _add_ancestors(repo_root / root_rel)
    _add_ancestors(repo_root)

    modules: list[GoModuleInfo] = []
    for directory in candidate_dirs:
        go_mod = directory / "go.mod"
        if not go_mod.is_file():
            continue
        mod_path = parse_go_mod_module(go_mod)
        if mod_path is None:
            continue
        rel_dir = directory.relative_to(repo_root).as_posix()
        modules.append(GoModuleInfo(module_path=mod_path, go_mod_dir=rel_dir))

    modules.sort(key=lambda item: (-len(item.module_path), item.go_mod_dir))
    return modules


def _find_module_for_file(
    repo_root: Path,
    file_path: Path,
    dir_cache: dict[Path, GoModuleInfo | None],
    fallback: GoModuleInfo | None,
) -> GoModuleInfo | None:
    """Locate the nearest ancestor ``go.mod`` for ``file_path`` up to ``repo_root``."""
    cur = file_path.resolve().parent
    while cur == repo_root or cur.is_relative_to(repo_root):
        if cur not in dir_cache:
            go_mod = cur / "go.mod"
            mod_path = parse_go_mod_module(go_mod) if go_mod.is_file() else None
            dir_cache[cur] = (
                GoModuleInfo(
                    module_path=mod_path,
                    go_mod_dir=cur.relative_to(repo_root).as_posix(),
                )
                if mod_path is not None
                else None
            )
        if dir_cache[cur] is not None:
            return dir_cache[cur]
        if cur == repo_root:
            break
        cur = cur.parent
    return fallback


def _node_text(src_bytes: bytes, node: Node | None) -> str:
    if node is None:
        return ""
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _unquote_go_string(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "`"):
        return text[1:-1]
    return text


def _find_first_error_line(root: Node) -> int | None:
    """Return the 1-based line number of the first syntax error node, if any."""
    stack: list[Node] = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            return node.start_point.row + 1
        if node.has_error:
            stack.extend(reversed(node.children))
    return None


def _extract_receiver_type(method_node: Node, src_bytes: bytes) -> str:
    """Extract base receiver type name, unwrapping pointer and generic receiver syntax."""
    receiver = method_node.child_by_field_name("receiver")
    if receiver is None:
        return ""
    param_decl = next((c for c in receiver.children if c.type == "parameter_declaration"), None)
    if param_decl is None:
        return ""
    type_node = param_decl.child_by_field_name("type")
    while type_node is not None:
        if type_node.type in ("pointer_type", "parenthesized_type"):
            type_node = type_node.named_children[0] if type_node.named_children else None
        elif type_node.type == "generic_type":
            type_node = type_node.child_by_field_name("type") or (
                type_node.named_children[0] if type_node.named_children else None
            )
        elif type_node.type == "type_identifier":
            return _node_text(src_bytes, type_node)
        else:
            return _node_text(src_bytes, type_node)
    return ""


def _extract_functions(
    root: Node, src_bytes: bytes, lines: list[str]
) -> tuple[FunctionMetric, ...]:
    """Extract top-level Go functions and methods with ``Receiver.Method`` symbol identity."""
    metrics: list[FunctionMetric] = []
    for child in root.children:
        if child.type == "function_declaration":
            symbol_name = _node_text(src_bytes, child.child_by_field_name("name"))
        elif child.type == "method_declaration":
            method_name = _node_text(src_bytes, child.child_by_field_name("name"))
            receiver_type = _extract_receiver_type(child, src_bytes)
            symbol_name = f"{receiver_type}.{method_name}" if receiver_type else method_name
        else:
            continue
        if not symbol_name:
            continue
        lineno = child.start_point.row + 1
        end_lineno = child.end_point.row + 1
        quote = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
        metrics.append(
            FunctionMetric(
                symbol_name=symbol_name,
                loc=end_lineno - lineno + 1,
                lineno=lineno,
                quote=quote,
            )
        )
    return tuple(metrics)


def _iter_import_specs(import_decl: Node) -> list[Node]:
    """Yield all ``import_spec`` nodes inside an ``import_declaration``."""
    specs: list[Node] = []
    for child in import_decl.children:
        if child.type == "import_spec":
            specs.append(child)
        elif child.type == "import_spec_list":
            specs.extend(grand for grand in child.children if grand.type == "import_spec")
    return specs


def _resolve_import_target(
    imp_path: str,
    mod_info: GoModuleInfo | None,
    official_graph: GoOfficialGraph | None = None,
) -> tuple[str | None, str | None]:
    """Resolve a Go import path into ``(target_internal_unit, external_pkg)``."""
    if official_graph is not None and imp_path in official_graph.import_path_to_unit:
        return official_graph.import_path_to_unit[imp_path], None
    if mod_info is not None:
        mod = mod_info.module_path
        base_dir = mod_info.go_mod_dir
        if imp_path == mod:
            return base_dir, None
        prefix = f"{mod}/"
        if imp_path.startswith(prefix):
            sub = imp_path[len(prefix) :].strip("/")
            if base_dir == ".":
                return (sub or "."), None
            return (f"{base_dir}/{sub}" if sub else base_dir), None
    return None, imp_path


def _extract_imports(
    root: Node,
    src_bytes: bytes,
    lines: list[str],
    mod_info: GoModuleInfo | None,
    official_graph: GoOfficialGraph | None = None,
) -> tuple[ImportRef, ...]:
    """Extract normalized Go import references from top-level import declarations."""
    refs: list[ImportRef] = []
    for child in root.children:
        if child.type != "import_declaration":
            continue
        for spec in _iter_import_specs(child):
            path_node = spec.child_by_field_name("path")
            imp_path = _unquote_go_string(_node_text(src_bytes, path_node))
            if not imp_path:
                continue
            lineno = spec.start_point.row + 1
            quote = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
            target_unit, external_pkg = _resolve_import_target(imp_path, mod_info, official_graph)
            refs.append(
                ImportRef(
                    target_internal_unit=target_unit,
                    external_pkg=external_pkg,
                    lineno=lineno,
                    quote=quote,
                )
            )
    return tuple(refs)


def _collect_mod_dirs(
    repo_root: Path,
    discovered: Sequence[GoModuleInfo],
    files: Sequence[Path],
    dir_cache: dict[Path, GoModuleInfo | None],
) -> list[Path]:
    """Collect deduplicated ``go.mod`` directories from scan roots and scanned Go files."""
    mod_dirs: list[Path] = []
    seen: set[Path] = set()

    def _add(go_mod_dir: str) -> None:
        candidate = (repo_root / go_mod_dir).resolve()
        if candidate not in seen:
            seen.add(candidate)
            mod_dirs.append(candidate)

    for mod in discovered:
        _add(mod.go_mod_dir)
    for file_path in files:
        mod_info = _find_module_for_file(repo_root, file_path, dir_cache, None)
        if mod_info is not None:
            _add(mod_info.go_mod_dir)
    return mod_dirs


def _find_go_symbol_node(root: Node, src_bytes: bytes, symbol_name: str) -> Node | None:
    """Locate a matching top-level Go function, ``Receiver.Method``, or type declaration."""
    if not symbol_name:
        return None
    if "." in symbol_name:
        for child in root.children:
            if child.type != "method_declaration":
                continue
            method_name = _node_text(src_bytes, child.child_by_field_name("name"))
            receiver_type = _extract_receiver_type(child, src_bytes)
            if f"{receiver_type}.{method_name}" == symbol_name:
                return child
        return None

    for child in root.children:
        if child.type == "function_declaration":
            if _node_text(src_bytes, child.child_by_field_name("name")) == symbol_name:
                return child
        elif child.type == "type_declaration":
            specs = [c for c in child.children if c.type in ("type_spec", "type_alias")]
            for spec in specs:
                if _node_text(src_bytes, spec.child_by_field_name("name")) == symbol_name:
                    return child if len(specs) == 1 else spec
    return None


def _is_exported(name: str) -> bool:
    return bool(name) and name[0].isupper()


def _extract_go_outline(root: Node, src_bytes: bytes, src_lines: list[str]) -> str:
    """Build a bounded Go outline containing package, imports, and exported declarations."""
    out: list[str] = []
    for child in root.children:
        if child.type == "package_clause":
            ln = child.start_point.row + 1
            if 0 < ln <= len(src_lines):
                out.append(f"L{ln}: {src_lines[ln - 1].strip()}")
        elif child.type == "import_declaration":
            start = child.start_point.row + 1
            end = min(len(src_lines), child.end_point.row + 1)
            for ln in range(start, end + 1):
                out.append(f"L{ln}: {src_lines[ln - 1]}")
        elif child.type == "type_declaration":
            specs = [c for c in child.children if c.type in ("type_spec", "type_alias")]
            for spec in specs:
                name = _node_text(src_bytes, spec.child_by_field_name("name"))
                if _is_exported(name):
                    ln = (child if len(specs) == 1 else spec).start_point.row + 1
                    if 0 < ln <= len(src_lines):
                        out.append(f"L{ln}: {src_lines[ln - 1].strip()}")
        elif child.type in ("function_declaration", "method_declaration"):
            name = _node_text(src_bytes, child.child_by_field_name("name"))
            if _is_exported(name):
                ln = child.start_point.row + 1
                if 0 < ln <= len(src_lines):
                    out.append(f"L{ln}: {src_lines[ln - 1].strip()}")
    return bound_lines(out, max_lines=_MAX_OUTLINE_LINES)


class GoAnalyzer:
    """Deterministic Go analyzer backed by in-process ``tree-sitter-go``."""

    name: str = "go"
    suffixes: tuple[str, ...] = (".go",)

    @staticmethod
    def is_production_source(rel_path: str) -> bool:
        """Return False for co-located Go tests and generated Go files."""
        return not Path(rel_path).name.endswith(_NON_PRODUCTION_SUFFIXES)

    def _resolve_official_graph(
        self, profile: RepoProfile, mod_dirs: list[Path]
    ) -> tuple[GoOfficialGraph | None, str]:
        """Resolve optional ``go list`` graph according to ``profile.analyzer_backends.go``."""
        mode = profile.analyzer_backends.go
        timeout_sec = profile.analyzer_backends.timeout_sec
        if mode == "treesitter":
            return None, "treesitter"
        if mode == "official":
            graph = collect_go_package_graph_official(profile, mod_dirs, timeout_sec=timeout_sec)
            return graph, "official"
        if mode == "auto":
            try:
                graph = collect_go_package_graph_official(
                    profile, mod_dirs, timeout_sec=timeout_sec
                )
            except RuntimeError:
                return None, "treesitter"
            return graph, "official"
        return None, "treesitter"

    def collect_and_parse(self, profile: RepoProfile, files: list[Path]) -> LanguageIR:
        """Parse Go files into a split file/package LanguageIR."""
        repo_path = profile.repo_path
        repo_root = repo_path.resolve()
        discovered = discover_go_modules(repo_root, profile.go_roots)
        fallback_mod = discovered[0] if discovered else None
        dir_cache: dict[Path, GoModuleInfo | None] = {}
        mod_dirs = _collect_mod_dirs(repo_root, discovered, files, dir_cache)
        official_graph, backend_used = self._resolve_official_graph(profile, mod_dirs)

        parser = Parser(_GO_LANGUAGE)
        file_snapshots: dict[str, tuple[str, int]] = {}
        files_ir: dict[str, FileIR] = {}
        unit_to_files_map: dict[str, list[str]] = defaultdict(list)
        syntax_errors: list[SyntaxErrorRecord] = []

        for f in files:
            rel = f.relative_to(repo_path).as_posix()
            raw_bytes = f.read_bytes()
            src = raw_bytes.decode("utf-8", errors="replace")
            lines = src.splitlines()
            loc = len(lines)
            sha = hashlib.sha256(raw_bytes).hexdigest()
            file_snapshots[rel] = (sha, loc)

            tree = parser.parse(raw_bytes)
            root = tree.root_node
            if root.has_error:
                err_line = _find_first_error_line(root)
                suffix = f" (near L{err_line})" if err_line is not None else ""
                syntax_errors.append(
                    SyntaxErrorRecord(
                        rel_path=rel,
                        message=f"Go syntax error prevents AST analysis{suffix}",
                    )
                )
                continue

            unit_id = Path(rel).parent.as_posix()
            mod_info = _find_module_for_file(repo_root, f, dir_cache, fallback_mod)
            is_ignored = official_graph is not None and (
                f.name in official_graph.ignored_files_by_unit.get(unit_id, frozenset())
                and f.name not in official_graph.active_files_by_unit.get(unit_id, frozenset())
            )
            imports: tuple[ImportRef, ...] = (
                ()
                if is_ignored
                else _extract_imports(root, raw_bytes, lines, mod_info, official_graph)
            )
            files_ir[rel] = FileIR(
                rel_path=rel,
                unit_id=unit_id,
                loc=loc,
                is_frontend=False,
                functions=_extract_functions(root, raw_bytes, lines),
                imports=imports,
            )
            unit_to_files_map[unit_id].append(rel)

        unit_to_files = {unit: sorted(paths) for unit, paths in unit_to_files_map.items()}
        return LanguageIR(
            language=self.name,
            files=files_ir,
            unit_to_files=unit_to_files,
            file_snapshots=file_snapshots,
            syntax_errors=syntax_errors,
            backend_used=backend_used,
        )

    def resolve_mirror_test(
        self, profile: RepoProfile, rule: TestMirrorRule, source_rel: Path
    ) -> Path | None:
        """Return expected repo-relative mirrored Go test path for ``source_rel``."""
        src_root = Path(rule.source_root)
        try:
            sub_rel = source_rel.relative_to(src_root)
        except ValueError:
            return None
        if rule.test_pattern:
            ext_val = (
                source_rel.suffix.lstrip(".")
                if ".{ext}" in rule.test_pattern
                else source_rel.suffix
            )
            filename = rule.test_pattern.format(
                stem=source_rel.stem,
                name=source_rel.name,
                ext=ext_val,
            )
        else:
            filename = f"{source_rel.stem}_test.go"
        base_dir = Path(rule.test_root) / sub_rel.parent if rule.test_root else source_rel.parent
        return base_dir / filename

    def list_test_names(self, test_path: Path) -> list[str]:
        """List top-level ``Test*``, ``Benchmark*``, and ``Fuzz*`` function names."""
        try:
            raw_bytes = test_path.read_bytes()
        except OSError:
            return []
        tree = Parser(_GO_LANGUAGE).parse(raw_bytes)
        names: list[str] = []
        for child in tree.root_node.children:
            if child.type != "function_declaration":
                continue
            name = _node_text(raw_bytes, child.child_by_field_name("name"))
            if name.startswith(_TEST_FUNC_PREFIXES):
                names.append(name)
        return names

    def extract_symbol_snippet(
        self, file_path: Path, symbol_name: str, max_lines: int = 120
    ) -> str:
        """Extract bounded source lines for a Go symbol, falling back to package outline."""
        raw_bytes = file_path.read_bytes()
        src_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        tree = Parser(_GO_LANGUAGE).parse(raw_bytes)
        root = tree.root_node
        node = _find_go_symbol_node(root, raw_bytes, symbol_name)
        if node is not None:
            start = max(1, node.start_point.row + 1)
            end = min(len(src_lines), node.end_point.row + 1)
            numbered = [f"L{ln}: {src_lines[ln - 1]}" for ln in range(start, end + 1)]
            return bound_lines(numbered, max_lines=max_lines)
        return _extract_go_outline(root, raw_bytes, src_lines)
