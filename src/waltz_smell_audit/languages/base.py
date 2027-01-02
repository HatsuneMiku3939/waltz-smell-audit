"""Normalized language IR types, LanguageAnalyzer Protocol, and analyzer registry."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from waltz_smell_audit.profile import RepoProfile, TestMirrorRule


@dataclass(frozen=True)
class FunctionMetric:
    """Line-count and location metric for a parsed function, method, or component."""

    symbol_name: str
    loc: int
    lineno: int
    quote: str


@dataclass(frozen=True)
class ImportRef:
    """A normalized import or re-export edge emitted by a language analyzer."""

    target_internal_unit: str | None
    external_pkg: str | None
    is_type_only: bool = False
    is_private: bool = False
    private_symbol: str = ""
    lineno: int = 0
    quote: str = ""


@dataclass(frozen=True)
class FileIR:
    """Normalized structural metadata for a single production source file."""

    rel_path: str
    unit_id: str
    loc: int
    is_frontend: bool = False
    directives: tuple[str, ...] = ()
    functions: tuple[FunctionMetric, ...] = ()
    imports: tuple[ImportRef, ...] = ()


@dataclass(frozen=True)
class SyntaxErrorRecord:
    """A parse failure recorded by a language analyzer."""

    rel_path: str
    message: str


@dataclass
class LanguageIR:
    """Split file/unit intermediate representation consumed by ArchitectureEvaluator."""

    language: str
    files: dict[str, FileIR]
    unit_to_files: dict[str, list[str]]
    file_snapshots: dict[str, tuple[str, int]]
    syntax_errors: list[SyntaxErrorRecord]
    backend_used: str = "treesitter"


class LanguageAnalyzer(Protocol):
    """Protocol implemented by deterministic language adapters."""

    name: str
    suffixes: tuple[str, ...]

    def is_production_source(self, rel_path: str) -> bool: ...

    def collect_and_parse(self, profile: RepoProfile, files: list[Path]) -> LanguageIR: ...

    def resolve_mirror_test(
        self, profile: RepoProfile, rule: TestMirrorRule, source_rel: Path
    ) -> Path | None: ...

    def list_test_names(self, test_path: Path) -> list[str]: ...

    def extract_symbol_snippet(
        self, file_path: Path, symbol_name: str, max_lines: int = 120
    ) -> str: ...


ANALYZER_REGISTRY: dict[str, LanguageAnalyzer] = {}


def bound_lines(lines: list[str], *, max_lines: int = 120) -> str:
    """Truncate a list of lines keeping a 75%/25% head/tail window."""
    if len(lines) <= max_lines:
        return "\n".join(lines)
    head = int(max_lines * 0.75)
    tail = max_lines - head
    omitted = len(lines) - head - tail
    return "\n".join(lines[:head] + [f"... ({omitted} lines omitted) ..."] + lines[-tail:])


def get_analyzer_for_path(file_path: Path) -> LanguageAnalyzer | None:
    """Return the registered LanguageAnalyzer matching ``file_path.suffix``, if any."""
    suffix = file_path.suffix
    for analyzer in ANALYZER_REGISTRY.values():
        if suffix in analyzer.suffixes:
            return analyzer
    return None
