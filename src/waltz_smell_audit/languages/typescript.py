"""TypeScript/JavaScript AST language analyzer powered by in-process tree-sitter-typescript."""

from __future__ import annotations

import hashlib
from pathlib import Path

import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from waltz_smell_audit.languages.base import (
    FileIR,
    FunctionMetric,
    ImportRef,
    LanguageIR,
    SyntaxErrorRecord,
    bound_lines,
)
from waltz_smell_audit.languages.ts_official import (
    extract_typescript_ir_official,
    is_ts_official_available,
)
from waltz_smell_audit.languages.tsconfig import TsModuleResolver
from waltz_smell_audit.profile import RepoProfile, TestMirrorRule

_MAX_OUTLINE_LINES = 80
_TS_LANGUAGE = Language(tree_sitter_typescript.language_typescript())
_TSX_LANGUAGE = Language(tree_sitter_typescript.language_tsx())
_TSX_SUFFIXES = frozenset({".tsx", ".jsx"})
_DIRECTIVE_VALUES = frozenset({"use client", "use server"})
_TEST_CALL_NAMES = frozenset({"test", "it"})
_TEST_MODIFIER_NAMES = frozenset({"only", "skip", "todo", "concurrent"})
_FUNCTION_VALUE_TYPES = frozenset({"arrow_function", "function_expression", "generator_function"})


def _parser_for_suffix(suffix: str) -> Parser:
    return Parser(_TSX_LANGUAGE if suffix in _TSX_SUFFIXES else _TS_LANGUAGE)


def _node_text(src_bytes: bytes, node: Node | None) -> str:
    if node is None:
        return ""
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _unquote_js_string(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
        return text[1:-1]
    return text


def _is_known_export_type_star_error(node: Node, src_bytes: bytes) -> bool:
    """Detect tree-sitter-typescript 0.23 quirk on valid TS 5.0 ``export type * from '...'``."""
    return (
        node.type == "ERROR"
        and node.parent is not None
        and node.parent.type == "export_statement"
        and _node_text(src_bytes, node).strip() == "type"
    )


def _find_first_error_line(root: Node, src_bytes: bytes) -> int | None:
    """Return 1-based line number of the first real syntax error node, if any."""
    if not root.has_error:
        return None
    stack: list[Node] = [root]
    while stack:
        node = stack.pop()
        if _is_known_export_type_star_error(node, src_bytes):
            continue
        if node.type == "ERROR" or node.is_missing:
            return node.start_point.row + 1
        if node.has_error:
            stack.extend(reversed(node.children))
    return None


def _extract_directives(root: Node, src_bytes: bytes) -> tuple[str, ...]:
    """Extract top-level directive prologues (``'use client'``, ``'use server'``)."""
    directives: list[str] = []
    seen: set[str] = set()
    for child in root.children:
        if child.type in ("comment", "hash_bang_line"):
            continue
        if child.type != "expression_statement":
            break
        named = child.named_children
        if not named or named[0].type != "string":
            break
        val = _unquote_js_string(_node_text(src_bytes, named[0]))
        if val in _DIRECTIVE_VALUES and val not in seen:
            seen.add(val)
            directives.append(val)
    return tuple(directives)


def _is_import_type_only(import_node: Node) -> bool:
    """Return True if an ``import_statement`` is strictly type-only.

    Guards against ``all([]) == True`` so side-effect imports like ``import 'server-only'``
    (zero specifiers, no ``import_clause``) are never misclassified as type-only.
    """
    if any(child.type == "type" for child in import_node.children):
        return True
    clause = next((c for c in import_node.children if c.type == "import_clause"), None)
    if clause is None:
        return False
    if any(c.type in ("identifier", "namespace_import") for c in clause.children):
        return False
    named = next((c for c in clause.children if c.type == "named_imports"), None)
    if named is None:
        return False
    specifiers = [c for c in named.children if c.type == "import_specifier"]
    return bool(specifiers) and all(
        any(ch.type == "type" for ch in spec.children) for spec in specifiers
    )


def _is_export_type_only(export_node: Node, src_bytes: bytes) -> bool:
    """Return True if a re-exporting ``export_statement`` is strictly type-only."""
    if any(
        child.type == "type" or _is_known_export_type_star_error(child, src_bytes)
        for child in export_node.children
    ):
        return True
    if any(child.type in ("*", "namespace_export") for child in export_node.children):
        return False
    clause = next((c for c in export_node.children if c.type == "export_clause"), None)
    if clause is None:
        return False
    specifiers = [c for c in clause.children if c.type == "export_specifier"]
    return bool(specifiers) and all(
        any(ch.type == "type" for ch in spec.children) for spec in specifiers
    )


def _normalize_external_pkg(specifier: str) -> str | None:
    """Normalize an unresolved bare specifier; return None for unresolved relative paths."""
    if not specifier or specifier in (".", "..") or specifier.startswith(("./", "../", "/")):
        return None
    return specifier.removeprefix("node:")


def _extract_imports(
    root: Node,
    src_bytes: bytes,
    lines: list[str],
    file_path: Path,
    resolver: TsModuleResolver,
) -> tuple[ImportRef, ...]:
    """Extract normalized static imports and barrel re-exports."""
    refs: list[ImportRef] = []
    for child in root.children:
        if child.type == "import_statement":
            source_node = child.child_by_field_name("source")
            if source_node is None:
                continue
            is_type_only = _is_import_type_only(child)
        elif child.type == "export_statement":
            source_node = child.child_by_field_name("source")
            if source_node is None:
                continue
            is_type_only = _is_export_type_only(child, src_bytes)
        else:
            continue

        specifier = _unquote_js_string(_node_text(src_bytes, source_node))
        if not specifier:
            continue
        lineno = child.start_point.row + 1
        quote = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
        resolved_rel = resolver.resolve(file_path, specifier)
        if resolved_rel is not None:
            refs.append(
                ImportRef(
                    target_internal_unit=resolved_rel,
                    external_pkg=None,
                    is_type_only=is_type_only,
                    lineno=lineno,
                    quote=quote,
                )
            )
            continue

        external_pkg = _normalize_external_pkg(specifier)
        if external_pkg is not None:
            refs.append(
                ImportRef(
                    target_internal_unit=None,
                    external_pkg=external_pkg,
                    is_type_only=is_type_only,
                    lineno=lineno,
                    quote=quote,
                )
            )
    return tuple(refs)


def _unwrap_function_value(node: Node | None) -> Node | None:
    """Return the underlying arrow/function expression node, unwrapping parens/type assertions."""
    cur = node
    while cur is not None:
        if cur.type in _FUNCTION_VALUE_TYPES:
            return cur
        if cur.type in (
            "parenthesized_expression",
            "as_expression",
            "satisfies_expression",
            "type_assertion",
        ):
            cur = cur.named_children[0] if cur.named_children else None
        else:
            return None
    return None


def _make_metric(symbol_name: str, node: Node, lines: list[str]) -> FunctionMetric:
    lineno = node.start_point.row + 1
    end_lineno = node.end_point.row + 1
    quote = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
    return FunctionMetric(
        symbol_name=symbol_name,
        loc=end_lineno - lineno + 1,
        lineno=lineno,
        quote=quote,
    )


def _extract_functions_from_stmt(
    stmt: Node, src_bytes: bytes, lines: list[str]
) -> list[FunctionMetric]:
    """Extract function, arrow/const component, and class method metrics from a statement."""
    metrics: list[FunctionMetric] = []
    if stmt.type in ("function_declaration", "generator_function_declaration"):
        name = _node_text(src_bytes, stmt.child_by_field_name("name")) or "default"
        metrics.append(_make_metric(name, stmt, lines))
    elif stmt.type in ("lexical_declaration", "variable_declaration"):
        for child in stmt.children:
            if child.type != "variable_declarator":
                continue
            name_node = child.child_by_field_name("name")
            if name_node is None or name_node.type != "identifier":
                continue
            if _unwrap_function_value(child.child_by_field_name("value")) is None:
                continue
            name = _node_text(src_bytes, name_node)
            if name:
                metrics.append(_make_metric(name, child, lines))
    elif stmt.type in ("class_declaration", "abstract_class_declaration"):
        cls_name = _node_text(src_bytes, stmt.child_by_field_name("name"))
        body = stmt.child_by_field_name("body")
        if body is not None:
            for member in body.children:
                if member.type != "method_definition":
                    continue
                meth_name = _node_text(src_bytes, member.child_by_field_name("name"))
                if meth_name:
                    sym = f"{cls_name}.{meth_name}" if cls_name else meth_name
                    metrics.append(_make_metric(sym, member, lines))
    return metrics


def _extract_functions(
    root: Node, src_bytes: bytes, lines: list[str]
) -> tuple[FunctionMetric, ...]:
    """Extract top-level/exported functions, React arrow components, and class methods."""
    metrics: list[FunctionMetric] = []
    for child in root.children:
        if child.type == "export_statement":
            decl = child.child_by_field_name("declaration")
            if decl is not None:
                metrics.extend(_extract_functions_from_stmt(decl, src_bytes, lines))
                continue
            val = _unwrap_function_value(child.child_by_field_name("value"))
            if val is not None:
                metrics.append(_make_metric("default", child, lines))
        else:
            metrics.extend(_extract_functions_from_stmt(child, src_bytes, lines))
    return tuple(metrics)


def _match_statement_symbol(
    outer: Node, stmt: Node, src_bytes: bytes, symbol_name: str
) -> Node | None:
    """Match a top-level/exported TS declaration node against ``symbol_name``."""
    if stmt.type in (
        "function_declaration",
        "generator_function_declaration",
        "class_declaration",
        "abstract_class_declaration",
        "interface_declaration",
        "type_alias_declaration",
    ):
        name = _node_text(src_bytes, stmt.child_by_field_name("name"))
        if name == symbol_name:
            return outer
        if stmt.type in ("class_declaration", "abstract_class_declaration") and "." in symbol_name:
            cls_part, meth_part = symbol_name.split(".", 1)
            if name == cls_part:
                body = stmt.child_by_field_name("body")
                if body is not None:
                    for member in body.children:
                        if (
                            member.type == "method_definition"
                            and _node_text(src_bytes, member.child_by_field_name("name"))
                            == meth_part
                        ):
                            return member
    elif stmt.type in ("lexical_declaration", "variable_declaration"):
        declarators = [c for c in stmt.children if c.type == "variable_declarator"]
        for decl in declarators:
            name_node = decl.child_by_field_name("name")
            if (
                name_node is not None
                and name_node.type == "identifier"
                and _node_text(src_bytes, name_node) == symbol_name
            ):
                return outer if len(declarators) == 1 else decl
    return None


def _find_ts_symbol_node(root: Node, src_bytes: bytes, symbol_name: str) -> Node | None:
    """Locate a TS/TSX function, arrow component, class, method, or interface by symbol name."""
    if not symbol_name:
        return None
    for child in root.children:
        if child.type == "export_statement":
            decl = child.child_by_field_name("declaration")
            if decl is None:
                continue
            matched = _match_statement_symbol(child, decl, src_bytes, symbol_name)
        else:
            matched = _match_statement_symbol(child, child, src_bytes, symbol_name)
        if matched is not None:
            return matched

    if "." not in symbol_name:
        for child in root.children:
            stmt = (
                child.child_by_field_name("declaration")
                if child.type == "export_statement"
                else child
            )
            if stmt is None or stmt.type not in ("class_declaration", "abstract_class_declaration"):
                continue
            body = stmt.child_by_field_name("body")
            if body is None:
                continue
            for member in body.children:
                if (
                    member.type == "method_definition"
                    and _node_text(src_bytes, member.child_by_field_name("name")) == symbol_name
                ):
                    return member
    return None


def _extract_ts_outline(root: Node, src_lines: list[str]) -> str:
    """Build a bounded import/export and top-level declaration outline."""
    out: list[str] = []
    for child in root.children:
        if child.type in (
            "import_statement",
            "export_statement",
            "function_declaration",
            "class_declaration",
            "abstract_class_declaration",
            "interface_declaration",
            "type_alias_declaration",
        ):
            ln = child.start_point.row + 1
            if 0 < ln <= len(src_lines):
                out.append(f"L{ln}: {src_lines[ln - 1].strip()}")
    return bound_lines(out, max_lines=_MAX_OUTLINE_LINES)


def _is_test_call_fn(fn_node: Node | None, src_bytes: bytes) -> bool:
    if fn_node is None:
        return False
    if fn_node.type == "identifier":
        return _node_text(src_bytes, fn_node) in _TEST_CALL_NAMES
    if fn_node.type == "member_expression":
        obj = fn_node.child_by_field_name("object")
        prop = fn_node.child_by_field_name("property")
        return (
            obj is not None
            and obj.type == "identifier"
            and _node_text(src_bytes, obj) in _TEST_CALL_NAMES
            and _node_text(src_bytes, prop) in _TEST_MODIFIER_NAMES
        )
    return False


class TypeScriptAnalyzer:
    """Deterministic TypeScript/JavaScript analyzer backed by ``tree-sitter-typescript``."""

    name: str = "typescript"
    suffixes: tuple[str, ...] = (".mjs", ".js", ".jsx", ".ts", ".tsx")

    @staticmethod
    def is_production_source(rel_path: str) -> bool:
        """Return False for co-located tests (``*.test.*``, ``*.spec.*``, ``__tests__/**``) and ``*.d.ts``."""
        path = Path(rel_path)
        if "__tests__" in path.parts:
            return False
        if path.name.endswith(".d.ts"):
            return False
        return not path.stem.endswith((".test", ".spec"))

    def collect_and_parse(self, profile: RepoProfile, files: list[Path]) -> LanguageIR:
        """Parse TS/TSX/JS/JSX/MJS files using configured official or tree-sitter backend."""
        backend = profile.analyzer_backends.typescript
        timeout_sec = profile.analyzer_backends.timeout_sec
        if backend == "treesitter":
            return self._collect_and_parse_treesitter(profile, files)
        if backend == "official":
            return extract_typescript_ir_official(profile, files, timeout_sec=timeout_sec)
        if is_ts_official_available(profile):
            try:
                return extract_typescript_ir_official(profile, files, timeout_sec=timeout_sec)
            except RuntimeError:
                return self._collect_and_parse_treesitter(profile, files)
        return self._collect_and_parse_treesitter(profile, files)

    def _collect_and_parse_treesitter(self, profile: RepoProfile, files: list[Path]) -> LanguageIR:
        """Parse TS/TSX/JS/JSX/MJS files into a normalized LanguageIR with ``is_frontend=True``."""
        repo_path = profile.repo_path
        resolver = TsModuleResolver(repo_path)
        ts_parser = Parser(_TS_LANGUAGE)
        tsx_parser = Parser(_TSX_LANGUAGE)

        file_snapshots: dict[str, tuple[str, int]] = {}
        files_ir: dict[str, FileIR] = {}
        unit_to_files: dict[str, list[str]] = {}
        syntax_errors: list[SyntaxErrorRecord] = []

        for f in files:
            rel = f.relative_to(repo_path).as_posix()
            raw_bytes = f.read_bytes()
            src = raw_bytes.decode("utf-8", errors="replace")
            lines = src.splitlines()
            loc = len(lines)
            sha = hashlib.sha256(raw_bytes).hexdigest()
            file_snapshots[rel] = (sha, loc)

            parser = tsx_parser if f.suffix in _TSX_SUFFIXES else ts_parser
            root = parser.parse(raw_bytes).root_node
            err_line = _find_first_error_line(root, raw_bytes)
            if err_line is not None:
                syntax_errors.append(
                    SyntaxErrorRecord(
                        rel_path=rel,
                        message=f"TypeScript/JavaScript syntax error prevents AST analysis (near L{err_line})",
                    )
                )
                continue

            files_ir[rel] = FileIR(
                rel_path=rel,
                unit_id=rel,
                loc=loc,
                is_frontend=True,
                directives=_extract_directives(root, raw_bytes),
                functions=_extract_functions(root, raw_bytes, lines),
                imports=_extract_imports(root, raw_bytes, lines, f, resolver),
            )
            unit_to_files[rel] = [rel]

        return LanguageIR(
            language=self.name,
            files=files_ir,
            unit_to_files=unit_to_files,
            file_snapshots=file_snapshots,
            syntax_errors=syntax_errors,
            backend_used="treesitter",
        )

    def resolve_mirror_test(
        self, profile: RepoProfile, rule: TestMirrorRule, source_rel: Path
    ) -> Path | None:
        """Return expected repo-relative mirrored JS/TS test path for ``source_rel``."""
        src_root = Path(rule.source_root)
        try:
            sub_rel = source_rel.relative_to(src_root)
        except ValueError:
            return None
        base_dir = Path(rule.test_root) / sub_rel.parent if rule.test_root else source_rel.parent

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
            return base_dir / filename

        stem = source_rel.stem
        ext = source_rel.suffix
        candidates = (
            base_dir / f"{stem}.test{ext}",
            base_dir / f"{stem}.spec{ext}",
            base_dir / "__tests__" / f"{stem}.test{ext}",
            base_dir / "__tests__" / f"{stem}.spec{ext}",
        )
        for candidate in candidates:
            if (profile.repo_path / candidate).is_file():
                return candidate
        return candidates[0]

    def list_test_names(self, test_path: Path) -> list[str]:
        """Extract string literal test titles from ``test(...)`` and ``it(...)`` calls."""
        try:
            raw_bytes = test_path.read_bytes()
        except OSError:
            return []
        root = _parser_for_suffix(test_path.suffix).parse(raw_bytes).root_node
        names: list[str] = []
        stack: list[Node] = [root]
        while stack:
            node = stack.pop()
            if node.type == "call_expression" and _is_test_call_fn(
                node.child_by_field_name("function"), raw_bytes
            ):
                args = node.child_by_field_name("arguments")
                if args is not None and args.named_children:
                    first = args.named_children[0]
                    is_literal = first.type == "string" or (
                        first.type == "template_string"
                        and not any(c.type == "template_substitution" for c in first.children)
                    )
                    if is_literal:
                        title = _unquote_js_string(_node_text(raw_bytes, first))
                        if title:
                            names.append(title)
            stack.extend(reversed(node.children))
        return names

    def extract_symbol_snippet(
        self, file_path: Path, symbol_name: str, max_lines: int = 120
    ) -> str:
        """Extract bounded source lines for a TS/TSX symbol, falling back to import/export outline."""
        raw_bytes = file_path.read_bytes()
        src_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        root = _parser_for_suffix(file_path.suffix).parse(raw_bytes).root_node
        node = _find_ts_symbol_node(root, raw_bytes, symbol_name)
        if node is not None:
            start = max(1, node.start_point.row + 1)
            end = min(len(src_lines), node.end_point.row + 1)
            numbered = [f"L{ln}: {src_lines[ln - 1]}" for ln in range(start, end + 1)]
            return bound_lines(numbered, max_lines=max_lines)
        return _extract_ts_outline(root, src_lines)
