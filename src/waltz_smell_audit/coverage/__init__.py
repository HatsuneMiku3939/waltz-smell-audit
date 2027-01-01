"""Coverage runner registry and public exports."""

from __future__ import annotations

from waltz_smell_audit.coverage.base import COVERAGE_RUNNERS, CoverageRunner
from waltz_smell_audit.coverage.pytest_runner import PytestJsonCoverageRunner

COVERAGE_RUNNERS["pytest_json"] = PytestJsonCoverageRunner()

__all__ = [
    "COVERAGE_RUNNERS",
    "CoverageRunner",
    "PytestJsonCoverageRunner",
]
