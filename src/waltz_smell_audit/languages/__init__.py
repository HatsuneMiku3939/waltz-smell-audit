"""Language analyzer registry and public IR exports."""

from __future__ import annotations

from waltz_smell_audit.languages.base import (
    ANALYZER_REGISTRY,
    FileIR,
    FunctionMetric,
    ImportRef,
    LanguageAnalyzer,
    LanguageIR,
    SyntaxErrorRecord,
    bound_lines,
    get_analyzer_for_path,
)
from waltz_smell_audit.languages.go import GoAnalyzer
from waltz_smell_audit.languages.python import PythonAnalyzer
from waltz_smell_audit.languages.typescript import TypeScriptAnalyzer

ANALYZER_REGISTRY["python"] = PythonAnalyzer()
ANALYZER_REGISTRY["go"] = GoAnalyzer()
ANALYZER_REGISTRY["typescript"] = TypeScriptAnalyzer()

__all__ = [
    "ANALYZER_REGISTRY",
    "FileIR",
    "FunctionMetric",
    "GoAnalyzer",
    "ImportRef",
    "LanguageAnalyzer",
    "LanguageIR",
    "PythonAnalyzer",
    "SyntaxErrorRecord",
    "TypeScriptAnalyzer",
    "bound_lines",
    "get_analyzer_for_path",
]
