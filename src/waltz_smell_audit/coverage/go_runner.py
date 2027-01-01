"""Isolated Go coverprofile dynamic coverage runner."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from waltz_smell_audit.glob_utils import matches_any_glob
from waltz_smell_audit.languages.go import GoAnalyzer, GoModuleInfo, discover_go_modules
from waltz_smell_audit.profile import CoverageConfig, RepoProfile


def _build_coverprofile_cmd(cmd: Sequence[str], cover_out: Path) -> list[str]:
    """Replace any existing ``-coverprofile`` flag or insert one right after ``go test``."""
    args = list(cmd)
    out_flag = f"-coverprofile={cover_out}"
    rewritten: list[str] = []
    replaced = False
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg.startswith(("-coverprofile=", "--coverprofile=")):
            rewritten.append(out_flag)
            replaced = True
            idx += 1
        elif arg in ("-coverprofile", "--coverprofile"):
            rewritten.append(out_flag)
            replaced = True
            idx += 2 if idx + 1 < len(args) else 1
        else:
            rewritten.append(arg)
            idx += 1

    if replaced:
        return rewritten

    for pos in range(len(rewritten) - 1):
        if Path(rewritten[pos]).name == "go" and rewritten[pos + 1] == "test":
            return [*rewritten[: pos + 2], out_flag, *rewritten[pos + 2 :]]

    return [*rewritten, out_flag]


def _normalize_cover_file(
    raw_file: str, repo_root: Path, modules: Sequence[GoModuleInfo]
) -> str | None:
    """Strip ``go.mod`` module prefix or resolve filesystem path to repo-relative POSIX path."""
    for mod in modules:
        prefix = f"{mod.module_path}/"
        if raw_file.startswith(prefix):
            sub = raw_file[len(prefix) :].lstrip("/")
            if not sub:
                return None
            return sub if mod.go_mod_dir == "." else f"{mod.go_mod_dir}/{sub}"

    path_obj = Path(raw_file)
    if path_obj.is_absolute():
        try:
            return path_obj.resolve().relative_to(repo_root).as_posix()
        except ValueError:
            return None

    candidate = (repo_root / path_obj).resolve()
    if candidate.is_file():
        try:
            return candidate.relative_to(repo_root).as_posix()
        except ValueError:
            return None
    return None


def parse_coverprofile(
    content: str,
    repo_root: Path,
    modules: Sequence[GoModuleInfo],
    exclude_paths: tuple[str, ...] = (),
) -> dict[str, float]:
    """Parse Go coverprofile text into ``repo_rel_posix -> percent_covered``."""
    merged_blocks: dict[tuple[str, str], tuple[int, int]] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("mode:"):
            continue
        parts = line.split()
        if len(parts) != 3 or ":" not in parts[0]:
            continue
        raw_file, block_range = parts[0].rsplit(":", 1)
        try:
            num_stmts = int(parts[1])
            count = int(parts[2])
        except ValueError:
            continue

        rel = _normalize_cover_file(raw_file, repo_root, modules)
        if rel is None:
            continue
        if matches_any_glob(rel, exclude_paths) or not GoAnalyzer.is_production_source(rel):
            continue

        key = (rel, block_range)
        if key in merged_blocks:
            prev_stmts, prev_count = merged_blocks[key]
            merged_blocks[key] = (max(prev_stmts, num_stmts), prev_count + count)
        else:
            merged_blocks[key] = (num_stmts, count)

    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [covered_stmts, total_stmts]
    for (rel, _block_range), (num_stmts, count) in merged_blocks.items():
        if num_stmts < 0:
            continue
        totals[rel][1] += num_stmts
        if count > 0:
            totals[rel][0] += num_stmts

    coverage_map: dict[str, float] = {}
    for rel in sorted(totals):
        covered_stmts, total_stmts = totals[rel]
        if total_stmts == 0:
            continue
        coverage_map[rel] = round((covered_stmts / total_stmts) * 100.0, 2)
    return coverage_map


class GoCoverprofileRunner:
    """Execute ``go test`` writing ``cover.out`` into an isolated temporary directory."""

    name: str = "go_coverprofile"

    def run(self, profile: RepoProfile, config: CoverageConfig) -> dict[str, float]:
        """Run Go coverage outside the target repo and return normalized file coverage map."""
        if not config.cmd:
            return {}

        repo_root = profile.repo_path.resolve()
        modules = discover_go_modules(repo_root, profile.go_roots)

        with tempfile.TemporaryDirectory() as tmp_dir:
            cover_out = Path(tmp_dir) / "cover.out"
            cmd = _build_coverprofile_cmd(config.cmd, cover_out)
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
            if not cover_out.is_file() or cover_out.stat().st_size == 0:
                return {}
            content = cover_out.read_text(encoding="utf-8", errors="replace")

        return parse_coverprofile(content, repo_root, modules, profile.exclude_paths)
