"""SQLite SSOT store, file lock, finding reconciliation, and deterioration reopen logic."""

from __future__ import annotations

import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from waltz_smell_audit.models import (
    ALLOWED_STATUS_TRANSITIONS,
    SEVERITY_RANK,
    VALID_TRIAGE_ACTIONS,
    RawFinding,
    compute_finding_id,
)
from waltz_smell_audit.profile import DeteriorationPolicy

DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "waltz-smell-audit"
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "audit.db"


class StoreLockError(RuntimeError):
    """Raised when the driver lock is already held by another process."""


class GateRefusalError(RuntimeError):
    """Raised when a gate precondition fails (maps to exit code 2)."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def check_deterioration(
    finding: RawFinding,
    current_file_loc: int | None,
    baseline: dict[str, Any] | sqlite3.Row | None,
    policy: DeteriorationPolicy,
) -> str | None:
    """Return a human-readable reopen reason if an ignored finding deteriorated, else None."""
    if baseline is None:
        return None

    base_metric = baseline["baseline_metric"]
    if finding.metric_value is not None and base_metric is not None:
        if finding.is_count_metric and policy.reopen_on_any_count_increase:
            if finding.metric_value > base_metric:
                return f"count increased from {int(base_metric)} to {int(finding.metric_value)}"
        elif base_metric > 0:
            threshold = base_metric * (1.0 + policy.metric_growth_ratio)
            if finding.metric_value >= threshold:
                pct = ((finding.metric_value - base_metric) / base_metric) * 100.0
                return f"metric grew {pct:.1f}% ({base_metric:.1f} -> {finding.metric_value:.1f})"

    base_loc = baseline["baseline_file_loc"]
    if current_file_loc is not None and base_loc is not None and base_loc > 0:
        loc_threshold = base_loc * (1.0 + policy.file_loc_growth_ratio)
        if current_file_loc >= loc_threshold:
            pct = ((current_file_loc - base_loc) / base_loc) * 100.0
            return f"file LOC grew {pct:.1f}% ({base_loc} -> {current_file_loc})"

    return None


def load_ignored_baselines_readonly(
    repo_name: str, db_path: Path | None = None
) -> dict[str, dict[str, Any]]:
    """Read ignored finding baselines from audit.db strictly read-only (never creates/mutates DB)."""
    path = (db_path or DEFAULT_DB_PATH).expanduser().resolve()
    if not path.is_file():
        return {}

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT f.fingerprint, td.baseline_metric, td.baseline_file_loc, td.reason
            FROM findings f
            LEFT JOIN triage_decisions td ON td.id = (
                SELECT id FROM triage_decisions
                WHERE finding_id = f.id AND action = 'ignore'
                ORDER BY id DESC LIMIT 1
            )
            WHERE f.repo_name = ? AND f.status = 'ignored'
            """,
            (repo_name,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    finally:
        if conn is not None:
            conn.close()

    return {
        str(r["fingerprint"]): {
            "baseline_metric": r["baseline_metric"],
            "baseline_file_loc": r["baseline_file_loc"],
            "reason": r["reason"],
        }
        for r in rows
    }


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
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

CREATE TABLE IF NOT EXISTS file_snapshots (
    repo_name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    stage12_sha256 TEXT,
    loc INTEGER NOT NULL,
    last_scanned_run_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_name, file_path)
);

CREATE TABLE IF NOT EXISTS findings (
    id TEXT PRIMARY KEY,
    repo_name TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    stage TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    confidence TEXT NOT NULL,
    file_path TEXT NOT NULL,
    symbol_name TEXT NOT NULL DEFAULT '',
    evidence_quote TEXT NOT NULL DEFAULT '',
    evidence_verified INTEGER NOT NULL DEFAULT 1,
    metric_value REAL,
    is_count_metric INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    reopen_reason TEXT,
    resolved_run_id INTEGER,
    first_seen_run_id INTEGER NOT NULL,
    last_seen_run_id INTEGER NOT NULL,
    last_git_sha TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (repo_name, fingerprint)
);

CREATE TABLE IF NOT EXISTS triage_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id TEXT NOT NULL REFERENCES findings(id),
    action TEXT NOT NULL,
    with_guardrail INTEGER NOT NULL DEFAULT 0,
    with_safety_net INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL,
    baseline_metric REAL,
    baseline_file_loc INTEGER,
    git_sha TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY,
    repo_name TEXT NOT NULL,
    run_id INTEGER,
    git_sha TEXT NOT NULL,
    finding_ids_json TEXT NOT NULL,
    output_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class AuditStore:
    """SQLite-backed SSOT for audit runs, findings, triage decisions, and baselines."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = (db_path or DEFAULT_DB_PATH).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.db_path.with_suffix(".lock")
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(findings)").fetchall()}
            if "resolved_run_id" not in cols:
                conn.execute("ALTER TABLE findings ADD COLUMN resolved_run_id INTEGER")
            td_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(triage_decisions)").fetchall()
            }
            if "with_safety_net" not in td_cols:
                conn.execute(
                    "ALTER TABLE triage_decisions ADD COLUMN with_safety_net INTEGER NOT NULL DEFAULT 0"
                )
            fs_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(file_snapshots)").fetchall()
            }
            if "stage12_sha256" not in fs_cols:
                conn.execute("ALTER TABLE file_snapshots ADD COLUMN stage12_sha256 TEXT")
                conn.execute(
                    """
                    UPDATE file_snapshots
                    SET stage12_sha256 = content_sha256
                    WHERE last_scanned_run_id IN (
                        SELECT id FROM runs WHERE mode != 'arch-only'
                    )
                    """
                )

    @contextmanager
    def acquire_lock(self) -> Iterator[None]:
        """Acquire a non-blocking exclusive process lock for write operations."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("w", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StoreLockError(f"Another audit process holds lock: {self.lock_path}") from exc
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def start_run(self, repo_name: str, repo_path: str, git_sha: str, mode: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO runs (repo_name, repo_path, git_sha, mode, started_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (repo_name, repo_path, git_sha, mode, utc_now_iso()),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, exit_code: int, stage_stats: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, exit_code = ?, stage_stats_json = ?
                WHERE id = ?
                """,
                (utc_now_iso(), exit_code, json.dumps(stage_stats, sort_keys=True), run_id),
            )

    def get_latest_run_sha(self, repo_name: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT git_sha FROM runs
                WHERE repo_name = ? AND exit_code = 0
                ORDER BY id DESC LIMIT 1
                """,
                (repo_name,),
            ).fetchone()
        return str(row["git_sha"]) if row else None

    def get_file_snapshots(self, repo_name: str) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT file_path, content_sha256, stage12_sha256, loc, last_scanned_run_id
                FROM file_snapshots
                WHERE repo_name = ?
                """,
                (repo_name,),
            ).fetchall()
        return {str(r["file_path"]): dict(r) for r in rows}

    def upsert_file_snapshots(
        self,
        repo_name: str,
        run_id: int,
        snapshots: dict[str, tuple[str, int]],
        *,
        stage12_scanned_files: set[str] | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO file_snapshots (
                    repo_name, file_path, content_sha256, stage12_sha256,
                    loc, last_scanned_run_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_name, file_path) DO UPDATE SET
                    content_sha256 = excluded.content_sha256,
                    stage12_sha256 = COALESCE(
                        excluded.stage12_sha256, file_snapshots.stage12_sha256
                    ),
                    loc = excluded.loc,
                    last_scanned_run_id = excluded.last_scanned_run_id,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        repo_name,
                        fp,
                        sha,
                        sha
                        if (stage12_scanned_files is not None and fp in stage12_scanned_files)
                        else None,
                        loc,
                        run_id,
                        now,
                    )
                    for fp, (sha, loc) in snapshots.items()
                ],
            )

    def _latest_ignore_baseline(
        self, conn: sqlite3.Connection, finding_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT baseline_metric, baseline_file_loc, reason
            FROM triage_decisions
            WHERE finding_id = ? AND action = 'ignore'
            ORDER BY id DESC LIMIT 1
            """,
            (finding_id,),
        ).fetchone()

    def _check_deterioration(
        self,
        finding: RawFinding,
        current_file_loc: int | None,
        baseline: sqlite3.Row | None,
        policy: DeteriorationPolicy,
    ) -> str | None:
        return check_deterioration(finding, current_file_loc, baseline, policy)

    def reconcile_findings(
        self,
        *,
        repo_name: str,
        run_id: int,
        git_sha: str,
        stages_scanned: tuple[str, ...],
        raw_findings: list[RawFinding],
        file_locs: dict[str, int],
        policy: DeteriorationPolicy,
        resolve_missing: bool = True,
        scanned_files: set[str] | None = None,
    ) -> dict[str, int]:
        """Upsert new findings, reopen deteriorated ignored findings, and resolve fixed ones."""
        now = utc_now_iso()
        stats = {"new": 0, "updated": 0, "reopened": 0, "kept_ignored": 0, "resolved": 0}
        seen_fingerprints: set[str] = set()

        with self._connect() as conn:
            for item in raw_findings:
                fp = item.fingerprint
                seen_fingerprints.add(fp)
                fid = compute_finding_id(repo_name, fp)
                existing = conn.execute(
                    "SELECT * FROM findings WHERE repo_name = ? AND fingerprint = ?",
                    (repo_name, fp),
                ).fetchone()

                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO findings (
                            id, repo_name, fingerprint, stage, rule_id, category,
                            severity, confidence, file_path, symbol_name,
                            evidence_quote, evidence_verified, metric_value, is_count_metric,
                            summary, details_json, status, reopen_reason,
                            first_seen_run_id, last_seen_run_id, last_git_sha, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', NULL, ?, ?, ?, ?)
                        """,
                        (
                            fid,
                            repo_name,
                            fp,
                            item.stage,
                            item.rule_id,
                            item.category,
                            item.severity,
                            item.confidence,
                            item.file_path,
                            item.symbol_name,
                            item.evidence_quote,
                            1 if item.evidence_verified else 0,
                            item.metric_value,
                            1 if item.is_count_metric else 0,
                            item.summary,
                            json.dumps(item.details, sort_keys=True),
                            run_id,
                            run_id,
                            git_sha,
                            now,
                        ),
                    )
                    stats["new"] += 1
                    continue

                cur_status = str(existing["status"])
                new_status = cur_status
                reopen_reason = existing["reopen_reason"]

                if cur_status == "ignored":
                    baseline = self._latest_ignore_baseline(conn, str(existing["id"]))
                    reason = self._check_deterioration(
                        item, file_locs.get(item.file_path), baseline, policy
                    )
                    if reason is not None:
                        new_status = "reopened"
                        reopen_reason = reason
                        stats["reopened"] += 1
                    else:
                        stats["kept_ignored"] += 1
                elif cur_status == "resolved":
                    new_status = "reopened"
                    reopen_reason = "reappeared after resolution"
                    stats["reopened"] += 1
                else:
                    stats["updated"] += 1

                conn.execute(
                    """
                    UPDATE findings
                    SET severity = ?, confidence = ?, evidence_quote = ?,
                        evidence_verified = ?, metric_value = ?, is_count_metric = ?,
                        summary = ?, details_json = ?, status = ?, reopen_reason = ?,
                        resolved_run_id = NULL,
                        last_seen_run_id = ?, last_git_sha = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        item.severity,
                        item.confidence,
                        item.evidence_quote,
                        1 if item.evidence_verified else 0,
                        item.metric_value,
                        1 if item.is_count_metric else 0,
                        item.summary,
                        json.dumps(item.details, sort_keys=True),
                        new_status,
                        reopen_reason,
                        run_id,
                        git_sha,
                        now,
                        existing["id"],
                    ),
                )

            if resolve_missing and stages_scanned:
                placeholders = ",".join("?" for _ in stages_scanned)
                rows = conn.execute(
                    f"""
                    SELECT id, fingerprint, file_path FROM findings
                    WHERE repo_name = ?
                      AND stage IN ({placeholders})
                      AND status IN ('open', 'reopened', 'planned_guardrail', 'planned_refactor')
                    """,
                    (repo_name, *stages_scanned),
                ).fetchall()
                for row in rows:
                    if str(row["fingerprint"]) in seen_fingerprints:
                        continue
                    row_fp = str(row["file_path"])
                    file_deleted = row_fp not in file_locs
                    if (
                        scanned_files is not None
                        and row_fp not in scanned_files
                        and not file_deleted
                    ):
                        continue
                    conn.execute(
                        """
                        UPDATE findings
                        SET status = 'resolved', reopen_reason = NULL,
                            resolved_run_id = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (run_id, now, row["id"]),
                    )
                    stats["resolved"] += 1

        return stats

    def get_pending(self, repo_name: str, *, include_ignored: bool = False) -> dict[str, Any]:
        """Return canonical pending findings payload for coordinator briefing."""
        statuses = ("open", "reopened", "ignored") if include_ignored else ("open", "reopened")
        placeholders = ",".join("?" for _ in statuses)

        with self._connect() as conn:
            latest_run = conn.execute(
                "SELECT id, git_sha, mode, finished_at FROM runs WHERE repo_name = ? ORDER BY id DESC LIMIT 1",
                (repo_name,),
            ).fetchone()
            ignored_count = conn.execute(
                "SELECT COUNT(*) FROM findings WHERE repo_name = ? AND status = 'ignored'",
                (repo_name,),
            ).fetchone()[0]
            planned_count = conn.execute(
                "SELECT COUNT(*) FROM findings WHERE repo_name = ? AND status IN ('planned_guardrail', 'planned_refactor')",
                (repo_name,),
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM findings
                WHERE repo_name = ? AND status IN ({placeholders})
                """,
                (repo_name, *statuses),
            ).fetchall()
            resolved_rows = (
                conn.execute(
                    """
                    SELECT * FROM findings
                    WHERE repo_name = ? AND status = 'resolved' AND resolved_run_id = ?
                    """,
                    (repo_name, latest_run["id"]),
                ).fetchall()
                if latest_run
                else []
            )

        items = []
        for r in rows:
            items.append(
                {
                    "id": str(r["id"]),
                    "stage": str(r["stage"]),
                    "rule_id": str(r["rule_id"]),
                    "category": str(r["category"]),
                    "severity": str(r["severity"]),
                    "confidence": str(r["confidence"]),
                    "status": str(r["status"]),
                    "reopen_reason": r["reopen_reason"],
                    "file_path": str(r["file_path"]),
                    "symbol_name": str(r["symbol_name"]),
                    "metric_value": r["metric_value"],
                    "evidence_verified": bool(r["evidence_verified"]),
                    "summary": str(r["summary"]),
                    "snapshot_hash": str(r["last_git_sha"]),
                    "allowed_actions": ["ignore", "guardrail", "refactor"],
                }
            )

        items.sort(
            key=lambda x: (
                0 if x["status"] == "reopened" else 1,
                SEVERITY_RANK.get(x["severity"], 9),
                x["stage"],
                x["file_path"],
                x["id"],
            )
        )

        resolved_latest = [
            {
                "id": str(r["id"]),
                "stage": str(r["stage"]),
                "rule_id": str(r["rule_id"]),
                "severity": str(r["severity"]),
                "status": "resolved",
                "file_path": str(r["file_path"]),
                "symbol_name": str(r["symbol_name"]),
                "summary": str(r["summary"]),
            }
            for r in resolved_rows
        ]
        resolved_latest.sort(
            key=lambda x: (SEVERITY_RANK.get(x["severity"], 9), x["file_path"], x["id"])
        )

        return {
            "schema_version": 1,
            "repo_name": repo_name,
            "latest_run": dict(latest_run) if latest_run else None,
            "pending_count": len(items),
            "ignored_hidden_count": int(ignored_count) if not include_ignored else 0,
            "planned_count": int(planned_count),
            "resolved_in_latest_run_count": len(resolved_latest),
            "resolved_in_latest_run": resolved_latest,
            "findings": items,
        }

    def triage_finding(
        self,
        *,
        finding_id: str,
        expected_snapshot: str,
        action: str,
        reason: str,
        with_guardrail: bool = False,
        with_safety_net: bool = False,
        allow_stale: bool = False,
    ) -> dict[str, Any]:
        """Record a user triage decision with snapshot and state transition enforcement."""
        if action not in VALID_TRIAGE_ACTIONS:
            raise GateRefusalError("INVALID_ACTION", f"Unsupported action: {action}")
        if with_safety_net and action != "refactor":
            raise GateRefusalError(
                "INVALID_ARGS", "--with-safety-net is only valid with --action refactor"
            )

        target_status = {
            "ignore": "ignored",
            "guardrail": "planned_guardrail",
            "refactor": "planned_refactor",
        }[action]

        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)).fetchone()
            if row is None:
                raise GateRefusalError("NOT_FOUND", f"Finding not found: {finding_id}")

            live_sha = str(row["last_git_sha"])
            if not allow_stale and expected_snapshot != live_sha:
                raise GateRefusalError(
                    "STALE_SNAPSHOT",
                    f"Snapshot mismatch for {finding_id}: expected {expected_snapshot}, live {live_sha}",
                    {"expected_snapshot": expected_snapshot, "live_snapshot": live_sha},
                )

            cur_status = str(row["status"])
            if cur_status == target_status:
                return {
                    "id": finding_id,
                    "status": cur_status,
                    "idempotent": True,
                    "action": action,
                }

            allowed = ALLOWED_STATUS_TRANSITIONS.get(cur_status, ())
            if target_status not in allowed:
                raise GateRefusalError(
                    "INVALID_TRANSITION",
                    f"Cannot transition {finding_id} from '{cur_status}' to '{target_status}'",
                    {"current_status": cur_status, "target_status": target_status},
                )

            snap = conn.execute(
                "SELECT loc FROM file_snapshots WHERE repo_name = ? AND file_path = ?",
                (row["repo_name"], row["file_path"]),
            ).fetchone()
            baseline_file_loc = int(snap["loc"]) if snap else None
            baseline_metric = row["metric_value"]

            conn.execute(
                """
                INSERT INTO triage_decisions (
                    finding_id, action, with_guardrail, with_safety_net, reason,
                    baseline_metric, baseline_file_loc, git_sha, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    finding_id,
                    action,
                    1 if (action == "guardrail" or with_guardrail) else 0,
                    1 if with_safety_net else 0,
                    reason,
                    baseline_metric,
                    baseline_file_loc,
                    live_sha,
                    now,
                ),
            )
            conn.execute(
                "UPDATE findings SET status = ?, reopen_reason = NULL, updated_at = ? WHERE id = ?",
                (target_status, now, finding_id),
            )

        return {
            "id": finding_id,
            "status": target_status,
            "idempotent": False,
            "action": action,
            "with_guardrail": bool(action == "guardrail" or with_guardrail),
            "with_safety_net": bool(with_safety_net),
            "baseline_metric": baseline_metric,
            "baseline_file_loc": baseline_file_loc,
        }

    def get_planned_findings(
        self, repo_name: str, *, ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Return findings triaged as planned_guardrail or planned_refactor with latest decision."""
        with self._connect() as conn:
            if ids:
                placeholders = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"""
                    SELECT * FROM findings
                    WHERE repo_name = ? AND id IN ({placeholders})
                    """,
                    (repo_name, *ids),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM findings
                    WHERE repo_name = ? AND status IN ('planned_guardrail', 'planned_refactor')
                    """,
                    (repo_name,),
                ).fetchall()

            results: list[dict[str, Any]] = []
            for r in rows:
                dec = conn.execute(
                    """
                    SELECT action, with_guardrail, with_safety_net, reason
                    FROM triage_decisions
                    WHERE finding_id = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (r["id"],),
                ).fetchone()
                results.append(
                    {
                        "id": str(r["id"]),
                        "stage": str(r["stage"]),
                        "rule_id": str(r["rule_id"]),
                        "category": str(r["category"]),
                        "severity": str(r["severity"]),
                        "confidence": str(r["confidence"]),
                        "status": str(r["status"]),
                        "file_path": str(r["file_path"]),
                        "symbol_name": str(r["symbol_name"]),
                        "summary": str(r["summary"]),
                        "snapshot_hash": str(r["last_git_sha"]),
                        "with_guardrail": bool(dec["with_guardrail"])
                        if dec
                        else (str(r["status"]) == "planned_guardrail"),
                        "with_safety_net": bool(dec["with_safety_net"]) if dec else False,
                        "triage_reason": str(dec["reason"]) if dec else "",
                    }
                )
        results.sort(key=lambda x: (SEVERITY_RANK.get(x["severity"], 9), x["file_path"], x["id"]))
        return results

    def record_plan(
        self,
        *,
        plan_id: str,
        repo_name: str,
        run_id: int | None,
        git_sha: str,
        finding_ids: list[str],
        output_path: Path,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO plans (id, repo_name, run_id, git_sha, finding_ids_json, output_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan_id,
                    repo_name,
                    run_id,
                    git_sha,
                    json.dumps(finding_ids),
                    str(output_path),
                    utc_now_iso(),
                ),
            )
