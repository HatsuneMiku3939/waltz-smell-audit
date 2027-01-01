"""Isolated pytest-cov JSON coverage runner."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from waltz_smell_audit.glob_utils import matches_any_glob
from waltz_smell_audit.profile import CoverageConfig, RepoProfile


class PytestJsonCoverageRunner:
    """Execute pytest coverage writing all artifacts into a temporary directory."""

    name: str = "pytest_json"

    def run(self, profile: RepoProfile, config: CoverageConfig) -> dict[str, float]:
        """Run pytest with isolated COVERAGE_FILE and return normalized file coverage map."""
        if not config.cmd:
            return {}

        repo_root = profile.repo_path.resolve()
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            cov_json = tmp_path / "cov.json"
            cov_file = tmp_path / ".coverage"

            cmd = list(config.cmd)
            replaced = False
            for idx, arg in enumerate(cmd):
                if arg.startswith("--cov-report=json"):
                    cmd[idx] = f"--cov-report=json:{cov_json}"
                    replaced = True
            if not replaced:
                cmd.append(f"--cov-report=json:{cov_json}")

            env = {**os.environ, "COVERAGE_FILE": str(cov_file), "CI": "1"}
            subprocess.run(
                cmd,
                cwd=profile.repo_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=config.timeout_sec,
                check=False,
            )
            if not cov_json.is_file() or cov_json.stat().st_size == 0:
                return {}

            data = json.loads(cov_json.read_text(encoding="utf-8"))

        coverage_map: dict[str, float] = {}
        for raw_fp, info in sorted((data.get("files") or {}).items()):
            path_obj = Path(str(raw_fp))
            resolved = (
                path_obj.resolve() if path_obj.is_absolute() else (repo_root / path_obj).resolve()
            )
            try:
                rel = resolved.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if matches_any_glob(rel, profile.exclude_paths):
                continue
            pct = float((info.get("summary") or {}).get("percent_covered", 100.0))
            coverage_map[rel] = pct

        return coverage_map
