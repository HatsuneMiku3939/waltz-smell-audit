"""Stage 0 deterministic scanner: language IR architecture, security patterns, and test coverage."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from waltz_smell_audit.coverage import COVERAGE_RUNNERS
from waltz_smell_audit.evaluator import deduplicate_findings, evaluate_architecture
from waltz_smell_audit.glob_utils import matches_any_glob
from waltz_smell_audit.languages import ANALYZER_REGISTRY, LanguageAnalyzer, LanguageIR
from waltz_smell_audit.models import RawFinding
from waltz_smell_audit.profile import RepoProfile

_JS_SUFFIXES = frozenset({".mjs", ".js", ".jsx"})
_TS_SUFFIXES = frozenset({".ts", ".tsx"})


@dataclass
class Stage0Result:
    findings: list[RawFinding]
    file_snapshots: dict[str, tuple[str, int]]  # rel_path -> (sha256, loc)
    stats: dict[str, Any]


def _language_roots(profile: RepoProfile, lang: str) -> tuple[str, ...]:
    """Return deduplicated scan roots configured for a registered language analyzer."""
    if lang == "python":
        return profile.python_roots
    if lang == "go":
        return profile.go_roots
    if lang == "typescript":
        merged: list[str] = []
        seen: set[str] = set()
        for root in (*profile.javascript_roots, *profile.typescript_roots):
            if root not in seen:
                seen.add(root)
                merged.append(root)
        return tuple(merged)
    return ()


def _collect_files(
    repo_path: Path,
    roots: tuple[str, ...],
    analyzer: LanguageAnalyzer,
    excludes: tuple[str, ...],
) -> list[Path]:
    """Collect deduplicated production source files for an analyzer under configured roots."""
    found: list[Path] = []
    seen: set[Path] = set()
    for root_rel in roots:
        target = repo_path / root_rel
        if not target.exists():
            continue
        candidates = [target] if target.is_file() else sorted(target.rglob("*"))
        for p in candidates:
            if not p.is_file() or p.suffix not in analyzer.suffixes:
                continue
            resolved = p.resolve()
            if resolved in seen:
                continue
            rel = p.relative_to(repo_path).as_posix()
            if matches_any_glob(rel, excludes) or not analyzer.is_production_source(rel):
                continue
            seen.add(resolved)
            found.append(p)
    return found


def _scan_security_patterns(profile: RepoProfile, scanned_files: list[Path]) -> list[RawFinding]:
    """Run declarative regex security pattern checks across scanned files."""
    findings: list[RawFinding] = []
    repo_path = profile.repo_path

    for rule in profile.security_patterns:
        regex = re.compile(rule.pattern)
        for f in scanned_files:
            rel = f.relative_to(repo_path).as_posix()
            if not matches_any_glob(rel, rule.paths):
                continue
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            hits: list[tuple[int, str]] = []
            for idx, line in enumerate(lines, start=1):
                stripped = line.strip()
                if stripped.startswith(("#", "//")):
                    continue
                if regex.search(line):
                    hits.append((idx, stripped))
            if hits:
                first_ln, first_quote = hits[0]
                findings.append(
                    RawFinding(
                        stage="security",
                        rule_id=rule.id,
                        category="security-boundary",
                        severity=rule.severity,
                        confidence="high",
                        file_path=rel,
                        symbol_name=rule.id,
                        summary=f"{rule.description} ({len(hits)} hit(s), first at L{first_ln})",
                        evidence_quote=first_quote[:200],
                        metric_value=float(len(hits)),
                        is_count_metric=True,
                        details={"lines": [ln for ln, _ in hits[:20]]},
                    )
                )
    return findings


_JS_TS_TEST_RE = re.compile(r"\.(?:test|spec)\.[^.]+$")


def _package_test_pattern(language: str) -> str:
    """Return a language-appropriate glob label for package-level unit test checks."""
    if language == "go":
        return "*_test.go"
    if language == "python":
        return "test_*.py"
    if language in ("typescript", "javascript"):
        return "*.{test,spec}.*"
    return "*test*"


def _has_package_test_file(test_dir: Path, language: str) -> bool:
    """Return True when ``test_dir`` contains at least one unit test file for ``language``."""
    if not test_dir.is_dir():
        return False
    if language == "go":
        return any(p.is_file() and p.name.endswith("_test.go") for p in test_dir.iterdir())
    if language == "python":
        return any(
            p.is_file() and p.name.startswith("test_") and p.suffix == ".py"
            for p in test_dir.iterdir()
        )
    if language in ("typescript", "javascript"):
        if any(p.is_file() and _JS_TS_TEST_RE.search(p.name) for p in test_dir.iterdir()):
            return True
        tests_subdir = test_dir / "__tests__"
        if tests_subdir.is_dir():
            return any(
                p.is_file() and _JS_TS_TEST_RE.search(p.name) for p in tests_subdir.iterdir()
            )
        return False
    return any(p.is_file() and "test" in p.name.lower() for p in test_dir.iterdir())


def _scan_test_mirrors(profile: RepoProfile) -> list[RawFinding]:
    """Verify file-level or package-level unit tests using each rule's registered LanguageAnalyzer."""
    findings: list[RawFinding] = []
    repo_path = profile.repo_path

    for rule in profile.test_mirror_rules:
        analyzer = ANALYZER_REGISTRY.get(rule.language)
        if analyzer is None:
            continue
        src_root = repo_path / rule.source_root
        if not src_root.exists():
            continue

        dir_groups: dict[Path, list[str]] = defaultdict(list)
        for f in sorted(src_root.rglob("*")):
            if not f.is_file() or f.suffix not in analyzer.suffixes:
                continue
            if f.name in rule.ignore_files:
                continue
            rel_path = f.relative_to(repo_path)
            rel = rel_path.as_posix()
            if matches_any_glob(rel, profile.exclude_paths):
                continue
            if not analyzer.is_production_source(rel):
                continue

            if rule.granularity == "package":
                sub_dir = f.relative_to(src_root).parent
                dir_groups[sub_dir].append(rel)
                continue

            expected_rel = analyzer.resolve_mirror_test(profile, rule, rel_path)
            if expected_rel is None:
                continue
            if not (repo_path / expected_rel).is_file():
                expected_posix = expected_rel.as_posix()
                findings.append(
                    RawFinding(
                        stage="test",
                        rule_id="missing-mirror-test",
                        category="test-coverage",
                        severity="minor",
                        confidence="high",
                        file_path=rel,
                        symbol_name=expected_posix,
                        summary=f"Missing mirrored unit test: expected {expected_posix}",
                        metric_value=1.0,
                        is_count_metric=True,
                    )
                )

        if rule.granularity == "package":
            pattern_label = _package_test_pattern(rule.language)
            for sub_dir, dir_files in sorted(dir_groups.items()):
                test_dir_rel = Path(rule.test_root) / sub_dir
                if _has_package_test_file(repo_path / test_dir_rel, rule.language):
                    continue
                sorted_files = sorted(dir_files)
                test_dir_posix = test_dir_rel.as_posix()
                findings.append(
                    RawFinding(
                        stage="test",
                        rule_id="missing-package-test",
                        category="test-coverage",
                        severity="minor",
                        confidence="high",
                        file_path=sorted_files[0],
                        symbol_name=f"{test_dir_posix}/{pattern_label}",
                        summary=f"Missing package-level unit test in {test_dir_posix}",
                        metric_value=1.0,
                        is_count_metric=True,
                        details={"files": sorted_files},
                    )
                )
    return findings


def _scan_dynamic_coverage(profile: RepoProfile) -> list[RawFinding]:
    """Run the profile's configured CoverageRunner and emit low-line-coverage findings."""
    config = profile.effective_coverage_config()
    if config is None or not config.cmd:
        return []
    runner = COVERAGE_RUNNERS.get(config.runner)
    if runner is None:
        raise ValueError(f"Unknown coverage runner: {config.runner}")

    coverage_map = runner.run(profile, config)
    findings: list[RawFinding] = []
    for fp, pct in sorted(coverage_map.items()):
        if pct < config.min_module_line_coverage:
            # Store uncovered percentage as metric so deterioration = higher value
            uncovered = round(100.0 - pct, 1)
            findings.append(
                RawFinding(
                    stage="test",
                    rule_id="low-line-coverage",
                    category="test-coverage",
                    severity="minor",
                    confidence="high",
                    file_path=fp,
                    symbol_name=fp,
                    summary=(
                        f"Line coverage {pct:.1f}% is below threshold "
                        f"{config.min_module_line_coverage:.1f}%"
                    ),
                    metric_value=uncovered,
                    details={"percent_covered": pct, "uncovered_percent": uncovered},
                )
            )
    return findings


def _matches_server_only_pkg(pkg: str, patterns: tuple[str, ...]) -> bool:
    """Return True if an external package matches ``server-only`` or ``server_only_patterns``."""
    if pkg == "server-only":
        return True
    if not patterns:
        return False
    if matches_any_glob(pkg, patterns):
        return True
    return any(pkg.startswith(f"{pat}/") for pat in patterns if not any(ch in pat for ch in "*?["))


def _scan_nextjs_boundaries(profile: RepoProfile, ts_ir: LanguageIR) -> list[RawFinding]:
    """Detect transitive runtime imports from ``'use client'`` modules into server-only code."""
    client_files = sorted(
        rel for rel, file_ir in ts_ir.files.items() if "use client" in file_ir.directives
    )
    if not client_files:
        return []

    patterns = profile.nextjs.server_only_patterns if profile.nextjs is not None else ()
    findings: list[RawFinding] = []

    for client_rel in client_files:
        queue: deque[tuple[str, list[str]]] = deque([(client_rel, [client_rel])])
        visited: set[str] = {client_rel}
        seen_pkgs: set[str] = set()

        while queue:
            cur_rel, cur_chain = queue.popleft()
            cur_file = ts_ir.files.get(cur_rel)
            if cur_file is None:
                continue

            for imp in cur_file.imports:
                if imp.is_type_only:
                    continue
                if imp.external_pkg is not None:
                    pkg = imp.external_pkg
                    if pkg not in seen_pkgs and _matches_server_only_pkg(pkg, patterns):
                        seen_pkgs.add(pkg)
                        chain = [*cur_chain, pkg]
                        findings.append(
                            RawFinding(
                                stage="arch",
                                rule_id="client-imports-server",
                                category="layering",
                                severity="critical",
                                confidence="high",
                                file_path=client_rel,
                                symbol_name=pkg,
                                summary=(
                                    f"Client module '{client_rel}' reaches server-only package "
                                    f"'{pkg}' via {' -> '.join(chain)}"
                                ),
                                evidence_quote=imp.quote,
                                metric_value=1.0,
                                is_count_metric=True,
                                details={"chain": chain, "files": sorted(set(cur_chain))},
                            )
                        )
                    continue

                tgt_rel = imp.target_internal_unit
                if tgt_rel is None or tgt_rel not in ts_ir.files:
                    continue
                tgt_file = ts_ir.files[tgt_rel]
                # Next.js Server Actions ('use server') are explicitly callable from client modules.
                if "use server" in tgt_file.directives:
                    continue

                if patterns and matches_any_glob(tgt_rel, patterns):
                    if tgt_rel not in visited:
                        visited.add(tgt_rel)
                        chain = [*cur_chain, tgt_rel]
                        findings.append(
                            RawFinding(
                                stage="arch",
                                rule_id="client-imports-server",
                                category="layering",
                                severity="critical",
                                confidence="high",
                                file_path=client_rel,
                                symbol_name=tgt_rel,
                                summary=(
                                    f"Client module '{client_rel}' reaches server-only module "
                                    f"'{tgt_rel}' via {' -> '.join(chain)}"
                                ),
                                evidence_quote=imp.quote,
                                metric_value=1.0,
                                is_count_metric=True,
                                details={"chain": chain, "files": sorted(set(chain))},
                            )
                        )
                    continue

                if tgt_rel not in visited:
                    visited.add(tgt_rel)
                    queue.append((tgt_rel, [*cur_chain, tgt_rel]))

    return findings


def run_stage0(profile: RepoProfile, *, with_cov: bool = False) -> Stage0Result:
    """Execute all Stage 0 deterministic scanners against ``profile.repo_path``."""
    file_snapshots: dict[str, tuple[str, int]] = {}
    findings: list[RawFinding] = []
    all_scanned_files: list[Path] = []
    counts = {"python_files": 0, "go_files": 0, "js_files": 0, "ts_files": 0}
    backends: dict[str, str] = {}

    for lang_name, analyzer in ANALYZER_REGISTRY.items():
        roots = _language_roots(profile, lang_name)
        if not roots:
            continue
        files = _collect_files(profile.repo_path, roots, analyzer, profile.exclude_paths)
        all_scanned_files.extend(files)
        if lang_name == "python":
            counts["python_files"] = len(files)
        elif lang_name == "go":
            counts["go_files"] = len(files)
        elif lang_name == "typescript":
            counts["js_files"] = sum(1 for p in files if p.suffix in _JS_SUFFIXES)
            counts["ts_files"] = sum(1 for p in files if p.suffix in _TS_SUFFIXES)
        if not files:
            continue
        ir = analyzer.collect_and_parse(profile, files)
        backends[lang_name] = ir.backend_used
        file_snapshots.update(ir.file_snapshots)
        findings.extend(evaluate_architecture(profile, ir))
        if lang_name == "typescript" and any(
            "use client" in f.directives for f in ir.files.values()
        ):
            findings.extend(_scan_nextjs_boundaries(profile, ir))

    findings.extend(_scan_security_patterns(profile, all_scanned_files))
    findings.extend(_scan_test_mirrors(profile))
    if with_cov:
        findings.extend(_scan_dynamic_coverage(profile))

    deduped = deduplicate_findings(findings)
    stats: dict[str, Any] = {
        **counts,
        "backends": backends,
        "stage0_findings": len(deduped),
        "with_cov": with_cov,
    }
    return Stage0Result(findings=deduped, file_snapshots=file_snapshots, stats=stats)
