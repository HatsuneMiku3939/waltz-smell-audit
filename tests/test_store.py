"""Tests for SQLite store: idempotency, state transitions, snapshot gating, and deterioration reopen."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from waltz_smell_audit.models import RawFinding
from waltz_smell_audit.profile import DeteriorationPolicy
from waltz_smell_audit.store import AuditStore, GateRefusalError


def _make_finding(
    *,
    rule_id: str = "god-file-loc",
    metric_value: float | None = 1000.0,
    is_count_metric: bool = False,
    file_path: str = "pkg/big.py",
) -> RawFinding:
    return RawFinding(
        stage="arch",
        rule_id=rule_id,
        category="structure",
        severity="major",
        confidence="high",
        file_path=file_path,
        symbol_name="pkg.big",
        summary=f"Big file ({metric_value} LOC)",
        metric_value=metric_value,
        is_count_metric=is_count_metric,
    )


def test_ignore_suppresses_until_metric_deteriorates(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "audit.db")
    policy = DeteriorationPolicy(metric_growth_ratio=0.20, file_loc_growth_ratio=0.20)

    r1 = store.start_run("demo", "/tmp/demo", "sha1", "arch-only")
    store.upsert_file_snapshots("demo", r1, {"pkg/big.py": ("h1", 1000)})
    stats1 = store.reconcile_findings(
        repo_name="demo",
        run_id=r1,
        git_sha="sha1",
        stages_scanned=("arch",),
        raw_findings=[_make_finding(metric_value=1000.0)],
        file_locs={"pkg/big.py": 1000},
        policy=policy,
    )
    assert stats1["new"] == 1

    pending1 = store.get_pending("demo")
    assert pending1["pending_count"] == 1
    fid = pending1["findings"][0]["id"]

    # Ignore it
    res = store.triage_finding(
        finding_id=fid,
        expected_snapshot="sha1",
        action="ignore",
        reason="acceptable for now",
    )
    assert res["status"] == "ignored"
    assert store.get_pending("demo")["pending_count"] == 0
    assert store.get_pending("demo")["ignored_hidden_count"] == 1

    # Re-scan with +10% growth (< 20% threshold) -> stays ignored
    r2 = store.start_run("demo", "/tmp/demo", "sha2", "arch-only")
    store.upsert_file_snapshots("demo", r2, {"pkg/big.py": ("h2", 1100)})
    stats2 = store.reconcile_findings(
        repo_name="demo",
        run_id=r2,
        git_sha="sha2",
        stages_scanned=("arch",),
        raw_findings=[_make_finding(metric_value=1100.0)],
        file_locs={"pkg/big.py": 1100},
        policy=policy,
    )
    assert stats2["kept_ignored"] == 1
    assert store.get_pending("demo")["pending_count"] == 0

    # Re-scan with +25% growth (>= 20% threshold) -> reopened!
    r3 = store.start_run("demo", "/tmp/demo", "sha3", "arch-only")
    store.upsert_file_snapshots("demo", r3, {"pkg/big.py": ("h3", 1250)})
    stats3 = store.reconcile_findings(
        repo_name="demo",
        run_id=r3,
        git_sha="sha3",
        stages_scanned=("arch",),
        raw_findings=[_make_finding(metric_value=1250.0)],
        file_locs={"pkg/big.py": 1250},
        policy=policy,
    )
    assert stats3["reopened"] == 1
    pending3 = store.get_pending("demo")
    assert pending3["pending_count"] == 1
    assert pending3["findings"][0]["status"] == "reopened"
    assert "metric grew" in pending3["findings"][0]["reopen_reason"]


def test_count_metric_reopens_on_any_increase(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "audit.db")
    policy = DeteriorationPolicy(reopen_on_any_count_increase=True)

    r1 = store.start_run("demo", "/tmp/demo", "sha1", "arch-only")
    store.upsert_file_snapshots("demo", r1, {"pkg/big.py": ("h1", 200)})
    store.reconcile_findings(
        repo_name="demo",
        run_id=r1,
        git_sha="sha1",
        stages_scanned=("arch",),
        raw_findings=[
            _make_finding(
                rule_id="cross-module-private-imports", metric_value=5.0, is_count_metric=True
            )
        ],
        file_locs={"pkg/big.py": 200},
        policy=policy,
    )
    fid = store.get_pending("demo")["findings"][0]["id"]
    store.triage_finding(finding_id=fid, expected_snapshot="sha1", action="ignore", reason="legacy")

    r2 = store.start_run("demo", "/tmp/demo", "sha2", "arch-only")
    stats2 = store.reconcile_findings(
        repo_name="demo",
        run_id=r2,
        git_sha="sha2",
        stages_scanned=("arch",),
        raw_findings=[
            _make_finding(
                rule_id="cross-module-private-imports", metric_value=6.0, is_count_metric=True
            )
        ],
        file_locs={"pkg/big.py": 200},
        policy=policy,
    )
    assert stats2["reopened"] == 1


def test_stale_snapshot_refusal_and_idempotent_triage(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "audit.db")
    r1 = store.start_run("demo", "/tmp/demo", "sha_live", "arch-only")
    store.reconcile_findings(
        repo_name="demo",
        run_id=r1,
        git_sha="sha_live",
        stages_scanned=("arch",),
        raw_findings=[_make_finding()],
        file_locs={"pkg/big.py": 1000},
        policy=DeteriorationPolicy(),
    )
    fid = store.get_pending("demo")["findings"][0]["id"]

    with pytest.raises(GateRefusalError) as exc_info:
        store.triage_finding(
            finding_id=fid,
            expected_snapshot="sha_old",
            action="refactor",
            reason="split it",
        )
    assert exc_info.value.code == "STALE_SNAPSHOT"

    res1 = store.triage_finding(
        finding_id=fid,
        expected_snapshot="sha_live",
        action="refactor",
        with_guardrail=True,
        with_safety_net=True,
        reason="split it",
    )
    assert res1["idempotent"] is False
    assert res1["with_guardrail"] is True
    assert res1["with_safety_net"] is True
    planned = store.get_planned_findings("demo")
    assert planned[0]["with_safety_net"] is True

    with pytest.raises(GateRefusalError) as bad_flag:
        store.triage_finding(
            finding_id=fid,
            expected_snapshot="sha_live",
            action="ignore",
            with_safety_net=True,
            reason="invalid combo",
        )
    assert bad_flag.value.code == "INVALID_ARGS"

    res2 = store.triage_finding(
        finding_id=fid,
        expected_snapshot="sha_live",
        action="refactor",
        reason="split it",
    )
    assert res2["idempotent"] is True


def test_scoped_incremental_resolution_and_deleted_files(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "audit.db")
    policy = DeteriorationPolicy()

    f_a = RawFinding(
        stage="code_smell",
        rule_id="magic-numbers",
        category="data",
        severity="minor",
        confidence="high",
        file_path="pkg/a.py",
        symbol_name="fn_a",
        summary="Magic number in a.py",
    )
    f_b = RawFinding(
        stage="code_smell",
        rule_id="magic-numbers",
        category="data",
        severity="minor",
        confidence="high",
        file_path="pkg/b.py",
        symbol_name="fn_b",
        summary="Magic number in b.py",
    )
    f_c = RawFinding(
        stage="code_smell",
        rule_id="magic-numbers",
        category="data",
        severity="minor",
        confidence="high",
        file_path="pkg/deleted.py",
        symbol_name="fn_c",
        summary="Magic number in deleted.py",
    )

    r1 = store.start_run("demo", "/tmp/demo", "sha1", "incremental")
    store.reconcile_findings(
        repo_name="demo",
        run_id=r1,
        git_sha="sha1",
        stages_scanned=("code_smell",),
        raw_findings=[f_a, f_b, f_c],
        file_locs={"pkg/a.py": 50, "pkg/b.py": 50, "pkg/deleted.py": 30},
        policy=policy,
        resolve_missing=True,
        scanned_files={"pkg/a.py", "pkg/b.py", "pkg/deleted.py"},
    )
    assert store.get_pending("demo")["pending_count"] == 3

    # Incremental run: only pkg/a.py was edited & re-scanned (now clean);
    # pkg/b.py was untouched; pkg/deleted.py was removed from the repo.
    r2 = store.start_run("demo", "/tmp/demo", "sha2", "incremental")
    stats2 = store.reconcile_findings(
        repo_name="demo",
        run_id=r2,
        git_sha="sha2",
        stages_scanned=("code_smell",),
        raw_findings=[],
        file_locs={"pkg/a.py": 45, "pkg/b.py": 50},
        policy=policy,
        resolve_missing=True,
        scanned_files={"pkg/a.py"},
    )
    assert stats2["resolved"] == 2
    pending2 = store.get_pending("demo")
    remaining = pending2["findings"]
    assert len(remaining) == 1
    assert remaining[0]["file_path"] == "pkg/b.py"
    assert pending2["resolved_in_latest_run_count"] == 2
    resolved_files = {item["file_path"] for item in pending2["resolved_in_latest_run"]}
    assert resolved_files == {"pkg/a.py", "pkg/deleted.py"}

    # Next run with no new resolutions clears resolved_in_latest_run
    r3 = store.start_run("demo", "/tmp/demo", "sha3", "incremental")
    store.reconcile_findings(
        repo_name="demo",
        run_id=r3,
        git_sha="sha3",
        stages_scanned=("code_smell",),
        raw_findings=[],
        file_locs={"pkg/a.py": 45, "pkg/b.py": 50},
        policy=policy,
        resolve_missing=True,
        scanned_files=set(),
    )
    assert store.get_pending("demo")["resolved_in_latest_run_count"] == 0


def test_schema_migration_adds_and_backfills_stage12_sha256(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo_name TEXT NOT NULL,
                repo_path TEXT NOT NULL,
                git_sha TEXT NOT NULL,
                mode TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                exit_code INTEGER,
                stage_stats_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE file_snapshots (
                repo_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                loc INTEGER NOT NULL,
                last_scanned_run_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (repo_name, file_path)
            );
            """
        )
        conn.execute(
            "INSERT INTO runs (id, repo_name, repo_path, git_sha, mode, started_at) "
            "VALUES (1, 'demo', '/tmp/demo', 'sha1', 'arch-only', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO runs (id, repo_name, repo_path, git_sha, mode, started_at) "
            "VALUES (2, 'demo', '/tmp/demo', 'sha2', 'incremental', '2026-01-02T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO file_snapshots "
            "(repo_name, file_path, content_sha256, loc, last_scanned_run_id, updated_at) "
            "VALUES ('demo', 'pkg/arch_only.py', 'sha_arch', 10, 1, '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO file_snapshots "
            "(repo_name, file_path, content_sha256, loc, last_scanned_run_id, updated_at) "
            "VALUES ('demo', 'pkg/scanned.py', 'sha_inc', 20, 2, '2026-01-02T00:00:00+00:00')"
        )

    store = AuditStore(db_path)
    snaps = store.get_file_snapshots("demo")
    assert snaps["pkg/arch_only.py"]["content_sha256"] == "sha_arch"
    assert snaps["pkg/arch_only.py"]["stage12_sha256"] is None
    assert snaps["pkg/scanned.py"]["content_sha256"] == "sha_inc"
    assert snaps["pkg/scanned.py"]["stage12_sha256"] == "sha_inc"

    # Subsequent arch-only upsert updates content_sha256 & loc while preserving stage12_sha256
    r3 = store.start_run("demo", "/tmp/demo", "sha3", "arch-only")
    store.upsert_file_snapshots(
        "demo",
        r3,
        {"pkg/scanned.py": ("sha_new", 25), "pkg/arch_only.py": ("sha_arch", 10)},
        stage12_scanned_files=set(),
    )
    snaps_after = store.get_file_snapshots("demo")
    assert snaps_after["pkg/scanned.py"]["content_sha256"] == "sha_new"
    assert snaps_after["pkg/scanned.py"]["loc"] == 25
    assert snaps_after["pkg/scanned.py"]["stage12_sha256"] == "sha_inc"
    assert snaps_after["pkg/arch_only.py"]["stage12_sha256"] is None

    # Re-opening store is idempotent
    store_reopened = AuditStore(db_path)
    assert (
        store_reopened.get_file_snapshots("demo")["pkg/scanned.py"]["stage12_sha256"] == "sha_inc"
    )
