"""Coverage runner registry and public exports."""

from __future__ import annotations

from waltz_smell_audit.coverage.base import COVERAGE_RUNNERS, CoverageRunner
from waltz_smell_audit.coverage.go_runner import GoCoverprofileRunner
from waltz_smell_audit.coverage.js_runner import JsCoverageSummaryRunner
from waltz_smell_audit.coverage.pytest_runner import PytestJsonCoverageRunner

COVERAGE_RUNNERS["pytest_json"] = PytestJsonCoverageRunner()
COVERAGE_RUNNERS["go_coverprofile"] = GoCoverprofileRunner()
COVERAGE_RUNNERS["js_coverage_summary"] = JsCoverageSummaryRunner()

__all__ = [
    "COVERAGE_RUNNERS",
    "CoverageRunner",
    "GoCoverprofileRunner",
    "JsCoverageSummaryRunner",
    "PytestJsonCoverageRunner",
]
