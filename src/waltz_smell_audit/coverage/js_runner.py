"""Isolated Vitest/Jest JSON summary dynamic coverage runner."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from waltz_smell_audit.glob_utils import matches_any_glob
from waltz_smell_audit.languages.typescript import TypeScriptAnalyzer
from waltz_smell_audit.profile import CoverageConfig, RepoProfile

_REPORT_DIR_PLACEHOLDER = "{report_dir}"


def _build_js_coverage_cmd(cmd: Sequence[str], report_dir: Path) -> list[str]:
    """Substitute ``{report_dir}`` or append isolated Jest/Vitest json-summary flags."""
    report_str = str(report_dir)
    if any(_REPORT_DIR_PLACEHOLDER in arg for arg in cmd):
        return [arg.replace(_REPORT_DIR_PLACEHOLDER, report_str) for arg in cmd]

    lower_args = [arg.lower() for arg in cmd]
    is_jest = any("jest" in arg for arg in lower_args) and not any(
        "vitest" in arg for arg in lower_args
    )
    if is_jest:
        return [
            *cmd,
            f"--coverageDirectory={report_str}",
            "--coverageReporters=json-summary",
        ]
    return [
        *cmd,
        f"--coverage.reportsDirectory={report_str}",
        "--coverage.reporter=json-summary",
    ]


def parse_coverage_summary(
    data: Any,
    repo_root: Path,
    exclude_paths: tuple[str, ...] = (),
) -> dict[str, float]:
    """Parse Istanbul/Vitest ``coverage-summary.json`` into ``repo_rel_posix -> pct_covered``."""
    if not isinstance(data, dict):
        return {}

    coverage_map: dict[str, float] = {}
    for raw_key, entry in data.items():
        if raw_key == "total" or not isinstance(entry, dict):
            continue
        lines_info = entry.get("lines")
        if not isinstance(lines_info, dict):
            continue
        pct = lines_info.get("pct")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)):
            continue

        path_obj = Path(str(raw_key))
        resolved = (
            path_obj.resolve() if path_obj.is_absolute() else (repo_root / path_obj).resolve()
        )
        try:
            rel = resolved.relative_to(repo_root).as_posix()
        except ValueError:
            continue

        if matches_any_glob(rel, exclude_paths) or not TypeScriptAnalyzer.is_production_source(rel):
            continue
        coverage_map[rel] = round(float(pct), 2)

    return dict(sorted(coverage_map.items()))


class JsCoverageSummaryRunner:
    """Execute Vitest/Jest writing ``coverage-summary.json`` into an isolated temp directory."""

    name: str = "js_coverage_summary"

    def run(self, profile: RepoProfile, config: CoverageConfig) -> dict[str, float]:
        """Run JS/TS coverage outside the target repo and return normalized file coverage map."""
        if not config.cmd:
            return {}

        repo_root = profile.repo_path.resolve()
        with tempfile.TemporaryDirectory() as tmp_dir:
            report_dir = Path(tmp_dir)
            cmd = _build_js_coverage_cmd(config.cmd, report_dir)
            env = {**os.environ, "CI": "1"}
            subprocess.run(
                cmd,
                cwd=profile.repo_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=config.timeout_sec,
                check=False,
            )
            summary_path = report_dir / "coverage-summary.json"
            if not summary_path.is_file() or summary_path.stat().st_size == 0:
                return {}
            try:
                data = json.loads(summary_path.read_text(encoding="utf-8", errors="replace"))
            except json.JSONDecodeError:
                return {}

        return parse_coverage_summary(data, repo_root, profile.exclude_paths)
