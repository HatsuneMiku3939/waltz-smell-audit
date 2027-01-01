"""CoverageRunner Protocol and static registry for isolated dynamic coverage execution."""

from __future__ import annotations

from typing import Protocol

from waltz_smell_audit.profile import CoverageConfig, RepoProfile


class CoverageRunner(Protocol):
    """Protocol for language-specific isolated coverage runners."""

    name: str

    def run(self, profile: RepoProfile, config: CoverageConfig) -> dict[str, float]:
        """Run coverage outside the target repo and return ``repo_rel_posix -> pct_covered``."""
        ...


COVERAGE_RUNNERS: dict[str, CoverageRunner] = {}
