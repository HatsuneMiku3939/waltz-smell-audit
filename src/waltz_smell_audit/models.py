"""Core domain types, exit codes, and fingerprint helpers."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

# Standard driver exit codes
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2

VALID_SEVERITIES = ("critical", "major", "minor", "style")
VALID_CONFIDENCES = ("high", "medium", "low")
VALID_STAGES = ("arch", "security", "test", "code_smell")
VALID_STATUSES = (
    "open",
    "reopened",
    "ignored",
    "planned_guardrail",
    "planned_refactor",
    "resolved",
    "rejected",
)
VALID_TRIAGE_ACTIONS = ("ignore", "guardrail", "refactor")

ALLOWED_STATUS_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "open": ("ignored", "planned_guardrail", "planned_refactor", "resolved", "rejected"),
    "reopened": ("ignored", "planned_guardrail", "planned_refactor", "resolved", "rejected"),
    "ignored": ("reopened", "planned_guardrail", "planned_refactor", "resolved"),
    "planned_guardrail": ("ignored", "planned_refactor", "resolved", "open"),
    "planned_refactor": ("ignored", "planned_guardrail", "resolved", "open"),
    "resolved": ("reopened",),
    "rejected": (),
}

SEVERITY_RANK: dict[str, int] = {
    "critical": 0,
    "major": 1,
    "minor": 2,
    "style": 3,
}

CONFIDENCE_RANK: dict[str, int] = {
    "high": 0,
    "medium": 1,
    "low": 2,
}


def compute_fingerprint(stage: str, rule_id: str, file_path: str, symbol_name: str = "") -> str:
    """Compute a stable, line-number-independent fingerprint for deduplication."""
    raw = f"{stage}:{rule_id}:{file_path}:{symbol_name}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_finding_id(repo_name: str, fingerprint: str) -> str:
    """Compute a short stable finding ID."""
    digest = hashlib.sha256(f"{repo_name}:{fingerprint}".encode()).hexdigest()[:8]
    return f"f_{digest}"


@dataclass(frozen=True)
class RawFinding:
    """A candidate smell emitted by Stage 0 or Stage 1/2 before DB reconciliation."""

    stage: str
    rule_id: str
    category: str
    severity: str
    confidence: str
    file_path: str
    symbol_name: str
    summary: str
    evidence_quote: str = ""
    evidence_verified: bool = True
    metric_value: float | None = None
    is_count_metric: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        return compute_fingerprint(self.stage, self.rule_id, self.file_path, self.symbol_name)
