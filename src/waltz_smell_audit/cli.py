"""AI-friendly CLI for waltz-smell-audit with standard exit codes (0/2/1)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from waltz_smell_audit.models import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_REFUSED,
    SEVERITY_RANK,
    RawFinding,
)
from waltz_smell_audit.profile import (
    ProfileError,
    load_profile,
    match_profile_for_repo,
)
from waltz_smell_audit.stage0 import _module_name, run_stage0
from waltz_smell_audit.stage4 import generate_plan
from waltz_smell_audit.stage12 import run_stage1_and_stage2, select_git_changed_files
from waltz_smell_audit.store import (
    AuditStore,
    GateRefusalError,
    StoreLockError,
    check_deterioration,
    load_ignored_baselines_readonly,
)


def _get_git_sha(repo_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        sha = proc.stdout.strip()
        if sha:
            return sha
    except (subprocess.SubprocessError, OSError):
        pass
    return "no-git"


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    if "error" in payload:
        print(f"[{payload.get('code', 'ERROR')}] {payload['error']}", file=sys.stderr)
        return
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _verify_git_ref(repo_path: Path, ref: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0
    except OSError:
        return False


def _cmd_scan(args: argparse.Namespace) -> int:
    if args.since and args.full:
        _emit(
            {"code": "INVALID_ARGS", "error": "--since and --full cannot be combined"},
            args.json,
        )
        return EXIT_REFUSED

    try:
        profile = load_profile(args.profile)
    except ProfileError as exc:
        _emit({"code": "PROFILE_NOT_FOUND", "error": str(exc)}, args.json)
        return EXIT_REFUSED

    if not profile.repo_path.is_dir():
        _emit(
            {"code": "REPO_NOT_FOUND", "error": f"Repository path not found: {profile.repo_path}"},
            args.json,
        )
        return EXIT_REFUSED

    if args.since and not _verify_git_ref(profile.repo_path, args.since):
        _emit(
            {"code": "INVALID_GIT_REF", "error": f"Unknown git ref for --since: {args.since}"},
            args.json,
        )
        return EXIT_REFUSED

    store = AuditStore(Path(args.db) if args.db else None)
    git_sha = _get_git_sha(profile.repo_path)
    mode = (
        "arch-only"
        if args.arch_only
        else ("full" if args.full else (f"since:{args.since}" if args.since else "incremental"))
    )

    try:
        with store.acquire_lock():
            prev_snapshots = store.get_file_snapshots(profile.name)
            prev_sha = store.get_latest_run_sha(profile.name)
            run_id = store.start_run(profile.name, str(profile.repo_path), git_sha, mode)
            try:
                s0 = run_stage0(profile, with_cov=bool(args.with_cov))
                file_locs = {fp: loc for fp, (_, loc) in s0.file_snapshots.items()}
                reconcile_s0 = store.reconcile_findings(
                    repo_name=profile.name,
                    run_id=run_id,
                    git_sha=git_sha,
                    stages_scanned=("arch", "security", "test"),
                    raw_findings=s0.findings,
                    file_locs=file_locs,
                    policy=profile.deterioration,
                    resolve_missing=True,
                )

                stage12_stats: dict[str, Any] = {"skipped": True}
                reconcile_s12: dict[str, int] = {}
                if not args.arch_only:
                    explicit_files = (
                        select_git_changed_files(profile.repo_path, args.since, s0.file_snapshots)
                        if args.since
                        else None
                    )
                    diff_base_ref: str | None = None
                    if args.since:
                        diff_base_ref = args.since
                    elif (
                        not args.full
                        and prev_sha
                        and prev_sha != "no-git"
                        and _verify_git_ref(profile.repo_path, prev_sha)
                    ):
                        diff_base_ref = prev_sha

                    s12 = run_stage1_and_stage2(
                        profile,
                        s0.file_snapshots,
                        prev_snapshots,
                        full=bool(args.full),
                        explicit_files=explicit_files,
                        diff_base_ref=diff_base_ref,
                    )
                    stage12_stats = s12.stats
                    reconcile_s12 = store.reconcile_findings(
                        repo_name=profile.name,
                        run_id=run_id,
                        git_sha=git_sha,
                        stages_scanned=("code_smell",),
                        raw_findings=s12.findings,
                        file_locs=file_locs,
                        policy=profile.deterioration,
                        resolve_missing=True,
                        scanned_files=None if args.full else set(s12.scanned_files),
                    )

                store.upsert_file_snapshots(profile.name, run_id, s0.file_snapshots)
                stage_stats = {
                    "stage0": s0.stats,
                    "reconcile_stage0": reconcile_s0,
                    "stage12": stage12_stats,
                    "reconcile_stage12": reconcile_s12,
                }
                store.finish_run(run_id, EXIT_OK, stage_stats)
            except Exception:
                store.finish_run(run_id, EXIT_ERROR, {"error": "scan_failed"})
                raise
    except StoreLockError as exc:
        _emit({"code": "LOCKED", "error": str(exc)}, args.json)
        return EXIT_REFUSED

    pending = store.get_pending(profile.name)
    _emit(
        {
            "status": "ok",
            "run_id": run_id,
            "repo_name": profile.name,
            "git_sha": git_sha,
            "mode": mode,
            "stage0": s0.stats,
            "reconcile_stage0": reconcile_s0,
            "stage12": stage12_stats,
            "reconcile_stage12": reconcile_s12,
            "pending_count": pending["pending_count"],
            "ignored_hidden_count": pending["ignored_hidden_count"],
            "resolved_in_latest_run_count": pending["resolved_in_latest_run_count"],
            "resolved_in_latest_run": pending["resolved_in_latest_run"],
        },
        args.json,
    )
    return EXIT_OK


def _cmd_pending(args: argparse.Namespace) -> int:
    try:
        profile = load_profile(args.profile)
    except ProfileError as exc:
        _emit({"code": "PROFILE_NOT_FOUND", "error": str(exc)}, args.json)
        return EXIT_REFUSED

    store = AuditStore(Path(args.db) if args.db else None)
    payload = store.get_pending(profile.name, include_ignored=bool(args.include_ignored))
    _emit(payload, args.json)
    return EXIT_OK


def _cmd_triage(args: argparse.Namespace) -> int:
    store = AuditStore(Path(args.db) if args.db else None)
    try:
        with store.acquire_lock():
            result = store.triage_finding(
                finding_id=args.id,
                expected_snapshot=args.snapshot,
                action=args.action,
                reason=args.reason,
                with_guardrail=bool(args.with_guardrail),
                with_safety_net=bool(args.with_safety_net),
                allow_stale=bool(args.allow_stale),
            )
    except StoreLockError as exc:
        _emit({"code": "LOCKED", "error": str(exc)}, args.json)
        return EXIT_REFUSED
    except GateRefusalError as exc:
        _emit({"code": exc.code, "error": str(exc), **exc.details}, args.json)
        return EXIT_REFUSED

    _emit({"status": "ok", **result}, args.json)
    return EXIT_OK


def _cmd_plan(args: argparse.Namespace) -> int:
    try:
        profile = load_profile(args.profile)
    except ProfileError as exc:
        _emit({"code": "PROFILE_NOT_FOUND", "error": str(exc)}, args.json)
        return EXIT_REFUSED

    store = AuditStore(Path(args.db) if args.db else None)
    ids = [x.strip() for x in args.ids.split(",") if x.strip()] if args.ids else None
    planned = store.get_planned_findings(profile.name, ids=ids)
    if not planned:
        _emit(
            {
                "code": "NO_PLANNED_FINDINGS",
                "error": "No findings triaged as guardrail or refactor to plan.",
            },
            args.json,
        )
        return EXIT_REFUSED

    git_sha = _get_git_sha(profile.repo_path)
    plans_dir = Path(args.plans_dir) if args.plans_dir else None
    try:
        with store.acquire_lock():
            plan_res = generate_plan(
                profile=profile,
                git_sha=git_sha,
                planned_findings=planned,
                plans_dir=plans_dir,
            )
            store.record_plan(
                plan_id=plan_res.plan_id,
                repo_name=profile.name,
                run_id=None,
                git_sha=git_sha,
                finding_ids=plan_res.finding_ids,
                output_path=plan_res.output_path,
            )
    except StoreLockError as exc:
        _emit({"code": "LOCKED", "error": str(exc)}, args.json)
        return EXIT_REFUSED

    _emit(
        {
            "status": "ok",
            "plan_id": plan_res.plan_id,
            "output_path": str(plan_res.output_path),
            "finding_ids": plan_res.finding_ids,
            "model": plan_res.model,
            "usage": plan_res.usage,
        },
        args.json,
    )
    return EXIT_OK


_BLOCKING_ARCH_RULES = frozenset(
    {
        "syntax-error",
        "layer-violation",
        "forbidden-external-import",
        "runtime-cycle",
        "frontend-cycle",
    }
)


def _filter_stage0_for_diff(
    repo_path: Path, findings: list[RawFinding], changed_files: list[str]
) -> list[RawFinding]:
    """Keep only Stage 0 findings touching `changed_files` (including cycles involving them)."""
    changed_set = set(changed_files)
    if not changed_set:
        return []
    changed_modules = {
        _module_name(repo_path, repo_path / fp) for fp in changed_set if fp.endswith(".py")
    }
    kept: list[RawFinding] = []
    for f in findings:
        if f.file_path in changed_set:
            kept.append(f)
            continue
        if f.rule_id == "runtime-cycle":
            mods = set(f.details.get("modules") or ())
            if mods & changed_modules:
                kept.append(f)
        elif f.rule_id == "frontend-cycle":
            files = set(f.details.get("files") or ())
            if files & changed_set:
                kept.append(f)
    return kept


def _serialize_review_finding(f: RawFinding, *, reopen_reason: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "stage": f.stage,
        "rule_id": f.rule_id,
        "category": f.category,
        "severity": f.severity,
        "confidence": f.confidence,
        "file_path": f.file_path,
        "symbol_name": f.symbol_name,
        "summary": f.summary,
    }
    if f.evidence_quote:
        payload["evidence_quote"] = f.evidence_quote
    if f.metric_value is not None:
        payload["metric_value"] = f.metric_value
    if reopen_reason:
        payload["reopen_reason"] = reopen_reason
    return payload


def _classify_review_findings(
    findings: list[RawFinding],
    *,
    reopen_reasons: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Split findings into blocking, advisory, and suppressed low-signal counts."""
    blocking: list[RawFinding] = []
    advisory: list[RawFinding] = []
    suppressed = 0
    reasons = reopen_reasons or {}

    for f in findings:
        is_blocking = (
            f.stage == "security"
            or (
                f.stage == "arch"
                and (f.rule_id in _BLOCKING_ARCH_RULES or f.severity == "critical")
            )
            or (f.stage == "code_smell" and f.severity == "critical")
        )
        if is_blocking:
            blocking.append(f)
        elif f.stage == "code_smell" and (f.severity == "style" or f.confidence == "low"):
            suppressed += 1
        else:
            advisory.append(f)

    def _sort_key(item: RawFinding) -> tuple[int, str, str, str]:
        return (
            SEVERITY_RANK.get(item.severity, 99),
            item.stage,
            item.file_path,
            item.rule_id,
        )

    return (
        [
            _serialize_review_finding(f, reopen_reason=reasons.get(f.fingerprint))
            for f in sorted(blocking, key=_sort_key)
        ],
        [
            _serialize_review_finding(f, reopen_reason=reasons.get(f.fingerprint))
            for f in sorted(advisory, key=_sort_key)
        ],
        suppressed,
    )


def _cmd_review(args: argparse.Namespace) -> int:
    """Stateless diff-scoped Stage 0 + Stage 1/2 review for PR workflows (no DB writes)."""
    target_repo = Path(args.repo).expanduser().resolve()
    if not target_repo.is_dir():
        _emit(
            {"code": "REPO_NOT_FOUND", "error": f"Repository path not found: {target_repo}"},
            args.json,
        )
        return EXIT_REFUSED

    profiles_dir = Path(args.profiles_dir).expanduser().resolve() if args.profiles_dir else None
    if args.profile:
        try:
            profile = load_profile(args.profile, profiles_dir=profiles_dir)
        except ProfileError as exc:
            _emit({"code": "PROFILE_NOT_FOUND", "error": str(exc)}, args.json)
            return EXIT_REFUSED
    else:
        profile = match_profile_for_repo(target_repo, profiles_dir=profiles_dir)
        if profile is None:
            _emit(
                {
                    "status": "skipped",
                    "reason": "no_matching_profile",
                    "repo_path": str(target_repo),
                },
                args.json,
            )
            return EXIT_OK

    if not _verify_git_ref(target_repo, args.base):
        _emit(
            {"code": "INVALID_GIT_REF", "error": f"Unknown git ref for --base: {args.base}"},
            args.json,
        )
        return EXIT_REFUSED

    effective_profile = replace(profile, repo_path=target_repo)
    git_sha = _get_git_sha(target_repo)

    s0 = run_stage0(effective_profile, with_cov=False)
    changed_files = select_git_changed_files(target_repo, args.base, s0.file_snapshots)
    stage0_diff_findings = _filter_stage0_for_diff(target_repo, s0.findings, changed_files)

    stage12_stats: dict[str, Any] = {"skipped": True}
    stage12_findings: list[RawFinding] = []
    if not args.arch_only and changed_files:
        s12 = run_stage1_and_stage2(
            effective_profile,
            s0.file_snapshots,
            prev_snapshots={},
            full=False,
            explicit_files=changed_files,
            diff_base_ref=args.base,
        )
        stage12_stats = s12.stats
        stage12_findings = s12.findings

    file_locs = {fp: loc for fp, (_, loc) in s0.file_snapshots.items()}
    db_path = Path(args.db) if args.db else None
    ignored_baselines = load_ignored_baselines_readonly(effective_profile.name, db_path=db_path)

    active_findings: list[RawFinding] = []
    reopen_reasons: dict[str, str] = {}
    ignored_hidden_count = 0
    for f in stage0_diff_findings + stage12_findings:
        baseline = ignored_baselines.get(f.fingerprint)
        if baseline is not None:
            reason = check_deterioration(
                f, file_locs.get(f.file_path), baseline, effective_profile.deterioration
            )
            if reason is None:
                ignored_hidden_count += 1
                continue
            reopen_reasons[f.fingerprint] = reason
        active_findings.append(f)

    blocking, advisory, suppressed = _classify_review_findings(
        active_findings, reopen_reasons=reopen_reasons
    )
    _emit(
        {
            "status": "ok",
            "profile": effective_profile.name,
            "repo_path": str(target_repo),
            "base_ref": args.base,
            "git_sha": git_sha,
            "changed_files": changed_files,
            "blocking_count": len(blocking),
            "advisory_count": len(advisory),
            "ignored_hidden_count": ignored_hidden_count,
            "suppressed_count": suppressed,
            "blocking_findings": blocking,
            "advisory_findings": advisory,
            "stage0": {
                **s0.stats,
                "diff_findings": len(stage0_diff_findings),
            },
            "stage12": stage12_stats,
        },
        args.json,
    )
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="waltz-smell-audit",
        description="Deterministic local architecture, security, test, and code smell audit driver.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Run audit scan and reconcile findings into SQLite")
    p_scan.add_argument("--profile", required=True, help="Profile name or path to YAML")
    p_scan.add_argument(
        "--arch-only", action="store_true", help="Run Stage 0 deterministic scan only"
    )
    p_scan.add_argument(
        "--full", action="store_true", help="Force full rescan ignoring file hash cache"
    )
    p_scan.add_argument(
        "--since", help="Scan only files changed since a git ref (e.g. HEAD~1 or commit SHA)"
    )
    p_scan.add_argument(
        "--with-cov", action="store_true", help="Also run dynamic pytest coverage check"
    )
    p_scan.add_argument("--db", help="Override SQLite DB path")
    p_scan.add_argument("--json", action="store_true", help="Emit JSON output")
    p_scan.set_defaults(func=_cmd_scan)

    p_pending = sub.add_parser("pending", help="List canonical pending findings for briefing")
    p_pending.add_argument("--profile", required=True, help="Profile name or path to YAML")
    p_pending.add_argument(
        "--include-ignored", action="store_true", help="Include ignored findings"
    )
    p_pending.add_argument("--db", help="Override SQLite DB path")
    p_pending.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pending.set_defaults(func=_cmd_pending)

    p_triage = sub.add_parser("triage", help="Record a user decision for a finding")
    p_triage.add_argument("--id", required=True, help="Finding ID (e.g. f_a1b2c3d4)")
    p_triage.add_argument("--snapshot", required=True, help="Expected git SHA from pending output")
    p_triage.add_argument(
        "--action", required=True, choices=("ignore", "guardrail", "refactor"), help="Triage action"
    )
    p_triage.add_argument(
        "--with-guardrail",
        action="store_true",
        help="Also attach a post-refactor guardrail requirement when action is refactor",
    )
    p_triage.add_argument(
        "--with-safety-net",
        action="store_true",
        help="Require pre-refactor characterization/behavior-locking safety-net tests when action is refactor",
    )
    p_triage.add_argument("--reason", required=True, help="One-line justification for audit trail")
    p_triage.add_argument(
        "--allow-stale", action="store_true", help="Bypass snapshot mismatch refusal"
    )
    p_triage.add_argument("--db", help="Override SQLite DB path")
    p_triage.add_argument("--json", action="store_true", help="Emit JSON output")
    p_triage.set_defaults(func=_cmd_triage)

    p_plan = sub.add_parser("plan", help="Generate refactoring and guardrail proposal markdown")
    p_plan.add_argument("--profile", required=True, help="Profile name or path to YAML")
    p_plan.add_argument("--ids", help="Optional comma-separated finding IDs to include")
    p_plan.add_argument("--plans-dir", help="Override output directory for generated plan markdown")
    p_plan.add_argument("--db", help="Override SQLite DB path")
    p_plan.add_argument("--json", action="store_true", help="Emit JSON output")
    p_plan.set_defaults(func=_cmd_plan)

    p_review = sub.add_parser(
        "review",
        help="Stateless diff-scoped Stage 0 + Stage 1/2 review for PR worktrees (no DB writes)",
    )
    p_review.add_argument("--repo", default=".", help="Path to git repo or worktree (default: .)")
    p_review.add_argument(
        "--base", required=True, help="Base git ref to diff against (e.g. master)"
    )
    p_review.add_argument(
        "--profile",
        help="Optional profile name or YAML path (auto-matched from --repo when omitted)",
    )
    p_review.add_argument("--profiles-dir", help="Override profiles directory for auto-matching")
    p_review.add_argument(
        "--db",
        help="Override SQLite DB path for read-only ignored finding filtering",
    )
    p_review.add_argument(
        "--arch-only",
        action="store_true",
        help="Run Stage 0 deterministic diff check only (0 LLM tokens)",
    )
    p_review.add_argument("--json", action="store_true", help="Emit JSON output")
    p_review.set_defaults(func=_cmd_review)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001
        _emit({"code": "RUNTIME_ERROR", "error": str(exc)}, getattr(args, "json", False))
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
