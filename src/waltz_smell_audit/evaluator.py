"""Language-neutral architecture evaluator and deterministic finding deduplication."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from waltz_smell_audit.glob_utils import matches_glob
from waltz_smell_audit.languages.base import FileIR, LanguageIR
from waltz_smell_audit.models import CONFIDENCE_RANK, SEVERITY_RANK, RawFinding
from waltz_smell_audit.profile import LayerRule, RepoProfile


def _layer_for_unit(
    unit_id: str, rel_paths: Sequence[str], layers: tuple[LayerRule, ...]
) -> LayerRule | None:
    """Return the first LayerRule matching ``unit_id`` or any of ``rel_paths``."""
    for rule in layers:
        for pat in rule.match:
            if matches_glob(unit_id, pat) or any(matches_glob(rp, pat) for rp in rel_paths):
                return rule
    return None


def _layer_allows(src_rule: LayerRule, tgt_rule: LayerRule, tgt_unit: str) -> bool:
    """Return True if ``src_rule`` is permitted to import ``tgt_rule`` / ``tgt_unit``."""
    if src_rule.name == tgt_rule.name:
        return True
    for entry in src_rule.allow:
        if (
            entry == tgt_rule.name
            or entry == tgt_unit
            or tgt_unit.endswith((f".{entry}", f"/{entry}"))
        ):
            return True
    return False


def _match_forbidden_external(pkg: str, banned_list: tuple[str, ...]) -> str | None:
    """Return the matched banned rule entry using exact or boundary-aware prefix matching."""
    for banned in banned_list:
        if pkg == banned or pkg.startswith((f"{banned}/", f"{banned}.")):
            return banned
    return None


def _find_sccs(nodes: list[str], edges: dict[str, set[str]]) -> list[list[str]]:
    """Compute strongly connected components with >1 node using Tarjan's algorithm."""
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(edges.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for v in sorted(nodes):
        if v not in indices:
            strongconnect(v)
    return sccs


def _evaluate_file_metrics(
    profile: RepoProfile, ir: LanguageIR, file_ir: FileIR
) -> list[RawFinding]:
    """Evaluate file-level and function-level LOC thresholds for a single file."""
    findings: list[RawFinding] = []
    if file_ir.is_frontend:
        if file_ir.loc > profile.max_frontend_component_loc:
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="god-frontend-component",
                    category="structure",
                    severity="major",
                    confidence="high",
                    file_path=file_ir.rel_path,
                    symbol_name=Path(file_ir.rel_path).stem,
                    summary=(
                        f"Frontend module exceeds max_frontend_component_loc "
                        f"({file_ir.loc} > {profile.max_frontend_component_loc} LOC)"
                    ),
                    metric_value=float(file_ir.loc),
                    details={
                        "loc": file_ir.loc,
                        "threshold": profile.max_frontend_component_loc,
                    },
                )
            )
    elif file_ir.loc > profile.max_file_loc:
        sym_name = file_ir.unit_id if ir.language == "python" else file_ir.rel_path
        findings.append(
            RawFinding(
                stage="arch",
                rule_id="god-file-loc",
                category="structure",
                severity="major",
                confidence="high",
                file_path=file_ir.rel_path,
                symbol_name=sym_name,
                summary=f"Module exceeds max_file_loc ({file_ir.loc} > {profile.max_file_loc} LOC)",
                metric_value=float(file_ir.loc),
                details={"loc": file_ir.loc, "threshold": profile.max_file_loc},
            )
        )

    for fn in file_ir.functions:
        if fn.loc > profile.max_function_loc:
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="god-function-loc",
                    category="structure",
                    severity="major" if fn.loc >= profile.max_function_loc * 2 else "minor",
                    confidence="high",
                    file_path=file_ir.rel_path,
                    symbol_name=fn.symbol_name,
                    summary=(
                        f"Function '{fn.symbol_name}' is {fn.loc} LOC "
                        f"(threshold {profile.max_function_loc})"
                    ),
                    evidence_quote=fn.quote,
                    metric_value=float(fn.loc),
                    details={"loc": fn.loc, "lineno": fn.lineno},
                )
            )
    return findings


def _evaluate_file_imports(
    profile: RepoProfile,
    ir: LanguageIR,
    file_ir: FileIR,
    edges: dict[str, set[str]],
    private_by_file: dict[str, list[str]],
) -> list[RawFinding]:
    """Evaluate runtime imports for layer boundaries, forbidden externals, and graph edges."""
    findings: list[RawFinding] = []
    src_layer = _layer_for_unit(file_ir.unit_id, (file_ir.rel_path,), profile.layers)
    banned_externals = (
        profile.forbidden_external_imports.get(src_layer.name, ()) if src_layer else ()
    )
    file_targets: set[str] = set()

    for imp in file_ir.imports:
        if imp.is_type_only:
            continue
        if imp.target_internal_unit is not None:
            tgt = imp.target_internal_unit
            if tgt in ir.unit_to_files and tgt != file_ir.unit_id:
                edges[file_ir.unit_id].add(tgt)
                file_targets.add(tgt)
                if profile.warn_cross_module_private_imports and imp.is_private:
                    private_by_file[file_ir.rel_path].append(imp.private_symbol or f"{tgt}._")
        elif imp.external_pkg and src_layer is not None and banned_externals:
            banned = _match_forbidden_external(imp.external_pkg, banned_externals)
            if banned is not None:
                findings.append(
                    RawFinding(
                        stage="arch",
                        rule_id="forbidden-external-import",
                        category="layering",
                        severity="critical",
                        confidence="high",
                        file_path=file_ir.rel_path,
                        symbol_name=banned,
                        summary=(
                            f"Layer '{src_layer.name}' forbids importing external "
                            f"package '{banned}'"
                        ),
                        evidence_quote=imp.quote,
                        metric_value=1.0,
                        is_count_metric=True,
                    )
                )

    if src_layer is not None:
        for tgt in sorted(file_targets):
            tgt_layer = _layer_for_unit(tgt, ir.unit_to_files.get(tgt, ()), profile.layers)
            if tgt_layer is not None and not _layer_allows(src_layer, tgt_layer, tgt):
                findings.append(
                    RawFinding(
                        stage="arch",
                        rule_id="layer-violation",
                        category="layering",
                        severity="critical",
                        confidence="high",
                        file_path=file_ir.rel_path,
                        symbol_name=f"{file_ir.unit_id}->{tgt}",
                        summary=(
                            f"Layer violation: '{src_layer.name}' ({file_ir.unit_id}) imports "
                            f"'{tgt_layer.name}' ({tgt})"
                        ),
                        metric_value=1.0,
                        is_count_metric=True,
                    )
                )

    return findings


def _evaluate_cycles(
    profile: RepoProfile, ir: LanguageIR, edges: dict[str, set[str]]
) -> list[RawFinding]:
    """Detect runtime or frontend cyclic dependencies across logical graph units."""
    if not profile.forbid_runtime_cycles or not ir.unit_to_files:
        return []

    findings: list[RawFinding] = []
    for scc in _find_sccs(list(ir.unit_to_files.keys()), edges):
        all_scc_files = sorted({fp for unit in scc for fp in ir.unit_to_files.get(unit, ())})
        anchor_file = min(ir.unit_to_files[scc[0]])
        cycle_label = " <-> ".join(scc)
        is_frontend_cycle = ir.language == "typescript" and all(
            ir.files[fp].is_frontend for fp in all_scc_files if fp in ir.files
        )
        if is_frontend_cycle:
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="frontend-cycle",
                    category="coupling",
                    severity="critical",
                    confidence="high",
                    file_path=anchor_file,
                    symbol_name=cycle_label,
                    summary=f"Frontend cyclic import across {len(scc)} files: {cycle_label}",
                    metric_value=float(len(scc)),
                    is_count_metric=True,
                    details={"files": all_scc_files},
                )
            )
        else:
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="runtime-cycle",
                    category="coupling",
                    severity="critical",
                    confidence="high",
                    file_path=anchor_file,
                    symbol_name=cycle_label,
                    summary=f"Runtime cyclic dependency across {len(scc)} modules: {cycle_label}",
                    metric_value=float(len(scc)),
                    is_count_metric=True,
                    details={"modules": scc, "files": all_scc_files},
                )
            )
    return findings


def evaluate_architecture(profile: RepoProfile, ir: LanguageIR) -> list[RawFinding]:
    """Evaluate all deterministic architecture rules against a normalized LanguageIR."""
    findings: list[RawFinding] = [
        RawFinding(
            stage="arch",
            rule_id="syntax-error",
            category="structure",
            severity="critical",
            confidence="high",
            file_path=err.rel_path,
            symbol_name="",
            summary=err.message,
        )
        for err in ir.syntax_errors
    ]

    edges: dict[str, set[str]] = defaultdict(set)
    private_by_file: dict[str, list[str]] = defaultdict(list)

    for rel_path in sorted(ir.files):
        file_ir = ir.files[rel_path]
        findings.extend(_evaluate_file_metrics(profile, ir, file_ir))
        findings.extend(_evaluate_file_imports(profile, ir, file_ir, edges, private_by_file))

    if profile.warn_cross_module_private_imports:
        for rel_path, refs in sorted(private_by_file.items()):
            unique_refs = sorted(set(refs))
            unit_id = ir.files[rel_path].unit_id
            findings.append(
                RawFinding(
                    stage="arch",
                    rule_id="cross-module-private-imports",
                    category="coupling",
                    severity="minor",
                    confidence="high",
                    file_path=rel_path,
                    symbol_name=unit_id,
                    summary=(
                        f"Module '{unit_id}' imports {len(unique_refs)} private symbol(s) "
                        "from sibling/other modules"
                    ),
                    metric_value=float(len(unique_refs)),
                    is_count_metric=True,
                    details={"symbols": unique_refs[:20]},
                )
            )

    findings.extend(_evaluate_cycles(profile, ir, edges))
    return findings


def _dedupe_rank_key(finding: RawFinding) -> tuple[int, int, float, str]:
    return (
        SEVERITY_RANK.get(finding.severity, 99),
        CONFIDENCE_RANK.get(finding.confidence, 99),
        -(finding.metric_value or 0.0),
        finding.summary,
    )


def deduplicate_findings(findings: list[RawFinding]) -> list[RawFinding]:
    """Deterministically deduplicate findings sharing a fingerprint, keeping the top-ranked one."""
    grouped: dict[str, list[RawFinding]] = {}
    order: list[str] = []
    for finding in findings:
        fp = finding.fingerprint
        if fp not in grouped:
            grouped[fp] = []
            order.append(fp)
        grouped[fp].append(finding)
    return [min(grouped[fp], key=_dedupe_rank_key) for fp in order]
