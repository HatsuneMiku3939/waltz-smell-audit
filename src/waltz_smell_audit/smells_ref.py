"""Loader for compact code-smells-skill index and stack-matched category references."""

from __future__ import annotations

import fnmatch
from pathlib import Path
from typing import Any

from waltz_smell_audit.store import DEFAULT_DATA_DIR

DEFAULT_SMELLS_SKILL_DIR = DEFAULT_DATA_DIR / "vendor" / "code-smells-skill"


def _matches_any(rel_path: str, patterns: list[str]) -> bool:
    for pat in patterns:
        if fnmatch.fnmatch(rel_path, pat):
            return True
        if pat.endswith("/**") and (rel_path.startswith(pat[:-3] + "/") or rel_path == pat[:-3]):
            return True
    return False


def extract_compact_index(skill_dir: Path | None = None) -> str:
    """Extract the compact Quick Smell Index section from barlevysh/code-smells-skill/SKILL.md."""
    base = skill_dir or DEFAULT_SMELLS_SKILL_DIR
    skill_md = base / "SKILL.md"
    if not skill_md.is_file():
        return (
            "Check for standard code smells: naming, structural complexity, OOP coupling, "
            "error handling, data/magic constants, security, concurrency, and SQL issues."
        )
    text = skill_md.read_text(encoding="utf-8", errors="replace")
    marker = "## Quick Smell Index"
    idx = text.find(marker)
    if idx == -1:
        return text[:4000]
    rest = text[idx:]
    # Stop before "## Output Format" or next major section after the index
    for stop in ("\n## Output Format", "\n## Severity", "\n## How to Use"):
        sidx = rest.find(stop)
        if sidx != -1:
            rest = rest[:sidx]
            break
    return rest.strip()


def select_conditional_categories(
    batch_files: list[str], code_smells_cfg: dict[str, Any]
) -> list[str]:
    """Choose only the relevant smell categories for a batch of files."""
    selected: list[str] = []
    conditional = code_smells_cfg.get("conditional_categories") or {}
    for category, patterns in conditional.items():
        pat_list = [str(p) for p in (patterns or [])]
        if any(_matches_any(fp, pat_list) for fp in batch_files):
            selected.append(str(category))
    return sorted(set(selected))


def load_category_headings(
    categories: list[str], skill_dir: Path | None = None, max_chars: int = 6000
) -> str:
    """Load concise smell headings + 1-line descriptions from matching reference files.

    Avoids dumping 29 KB of long multi-language examples into every batch call.
    """
    base = skill_dir or DEFAULT_SMELLS_SKILL_DIR
    refs_dir = base / "references"
    if not refs_dir.is_dir() or not categories:
        return ""

    chunks: list[str] = []
    total = 0
    for cat in categories:
        ref_file = refs_dir / f"smells-{cat}.md"
        if not ref_file.is_file():
            continue
        lines = ref_file.read_text(encoding="utf-8", errors="replace").splitlines()
        kept = [f"### Category: {cat}"]
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(("## ", "### ", "**What", "**Why", "- **")):
                kept.append(stripped)
        block = "\n".join(kept)
        if total + len(block) > max_chars:
            remaining = max_chars - total
            if remaining > 200:
                chunks.append(block[:remaining] + "\n...(truncated)")
            break
        chunks.append(block)
        total += len(block)

    return "\n\n".join(chunks)
