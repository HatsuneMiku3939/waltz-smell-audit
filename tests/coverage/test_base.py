"""Tests for coverage runner registry."""

from __future__ import annotations

from waltz_smell_audit.coverage.base import COVERAGE_RUNNERS


def test_coverage_runners_registry_registers_pytest_json() -> None:
    assert "pytest_json" in COVERAGE_RUNNERS
    assert COVERAGE_RUNNERS["pytest_json"].name == "pytest_json"
