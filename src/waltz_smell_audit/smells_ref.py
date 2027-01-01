"""Pluggable review skill loaders (`code_smells_v1` and `generic_skill`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from waltz_smell_audit.glob_utils import matches_any_glob
from waltz_smell_audit.profile import DEFAULT_SMELLS_SKILL_DIR, ReviewSkillPack

MAX_GENERIC_SKILL_FILE_BYTES = 262_144  # 256 KB per-file read cap
_TRUNCATION_SUFFIX = "\n...(truncated)"
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*#*\s*$")
_MAX_SUMMARY_LINE_CHARS = 240


@dataclass(frozen=True)
class LoadedSkillRef:
    """Compact skill reference text and optional deterministic slug whitelist for a batch."""

    skill_id: str
    paths: tuple[str, ...]
    content: str
    allowed_slugs: tuple[str, ...] = ()


class SkillLoader(Protocol):
    """Strategy interface for loading compact review skill guidance for a Stage 1 batch."""

    name: str

    def load_for_batch(self, pack: ReviewSkillPack, batch_files: list[str]) -> LoadedSkillRef: ...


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
        if any(matches_any_glob(fp, pat_list) for fp in batch_files):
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
                chunks.append(block[:remaining] + _TRUNCATION_SUFFIX)
            break
        chunks.append(block)
        total += len(block)

    return "\n\n".join(chunks)


def slugify_heading(heading: str) -> str:
    """Convert a markdown heading into a deterministic lowercase kebab-case slug."""
    slug = _SLUG_RE.sub("-", heading.strip().lower()).strip("-")
    return slug or "rule"


def _validate_confined_file(candidate: Path, root: Path) -> Path:
    """Verify ``candidate`` is not a symlink and resolves strictly inside ``root``."""
    if candidate.is_symlink():
        raise ValueError(f"Refusing symlink inside review skill directory: {candidate}")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Skill file escapes skill root {root}: {candidate}") from exc
    if not resolved.is_file():
        raise ValueError(f"Skill path is not a regular file: {candidate}")
    return resolved


def _collect_generic_skill_files(pack_path: Path) -> list[Path]:
    """Collect and validate markdown files from a single .md file or a confined skill directory."""
    if pack_path.is_symlink():
        raise ValueError(f"Refusing symlink skill path: {pack_path}")
    if not pack_path.exists():
        raise ValueError(f"Review skill path does not exist: {pack_path}")

    if pack_path.is_file():
        if pack_path.suffix.lower() != ".md":
            raise ValueError(f"Generic skill file must be a .md file: {pack_path}")
        return [pack_path.resolve()]

    if not pack_path.is_dir():
        raise ValueError(f"Review skill path must be a directory or .md file: {pack_path}")

    root = pack_path.resolve()
    files: list[Path] = []

    skill_md = pack_path / "SKILL.md"
    if skill_md.exists() or skill_md.is_symlink():
        files.append(_validate_confined_file(skill_md, root))

    refs_dir = pack_path / "references"
    if refs_dir.is_symlink():
        raise ValueError(f"Refusing symlink references directory in skill: {refs_dir}")
    if refs_dir.exists():
        resolved_refs = refs_dir.resolve()
        try:
            resolved_refs.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"References directory escapes skill root {root}: {refs_dir}") from exc
        if resolved_refs.is_dir():
            for entry in sorted(refs_dir.iterdir(), key=lambda p: p.name):
                if entry.name.lower().endswith(".md"):
                    files.append(_validate_confined_file(entry, root))

    if not files:
        raise ValueError(f"No SKILL.md or references/*.md found in skill directory: {pack_path}")
    return files


def _read_capped_markdown(file_path: Path) -> str:
    """Read at most ``MAX_GENERIC_SKILL_FILE_BYTES`` bytes from a UTF-8 markdown file."""
    with file_path.open("rb") as fh:
        raw = fh.read(MAX_GENERIC_SKILL_FILE_BYTES)
    return raw.decode("utf-8", errors="replace")


def _extract_markdown_items(text: str, pack_id: str) -> list[tuple[str, str | None]]:
    """Extract ``##``/``###`` headings (with deterministic slugs) and concise rule lines.

    Skips fenced code blocks so examples do not drown out rules or produce false headings.
    Returns ``(rendered_line, slug_or_none)`` pairs.
    """
    items: list[tuple[str, str | None]] = []
    in_fence = False
    prose_in_section = 0

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue

        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            hashes, title = heading_match.groups()
            slug = f"{pack_id}/{slugify_heading(title)}"
            items.append((f"{hashes} {title} [`{slug}`]", slug))
            prose_in_section = 0
            continue

        if stripped.startswith("# "):
            items.append((stripped[:_MAX_SUMMARY_LINE_CHARS], None))
            prose_in_section = 0
            continue

        if stripped.startswith(("- ", "* ", "**")):
            items.append((stripped[:_MAX_SUMMARY_LINE_CHARS], None))
            continue

        if not stripped.startswith(("|", "---", "===")) and prose_in_section < 2:
            items.append((stripped[:_MAX_SUMMARY_LINE_CHARS], None))
            prose_in_section += 1

    return items


class CodeSmellsV1Loader:
    """Loader for the legacy ``barlevysh/code-smells-skill`` directory layout."""

    name = "code_smells_v1"

    def load_for_batch(self, pack: ReviewSkillPack, batch_files: list[str]) -> LoadedSkillRef:
        compact_index = extract_compact_index(skill_dir=pack.path)
        cond_cats = select_conditional_categories(
            batch_files,
            {"conditional_categories": pack.conditional_categories},
        )
        cat_notes = load_category_headings(cond_cats, skill_dir=pack.path, max_chars=pack.max_chars)
        content = compact_index
        if cat_notes:
            content = f"{compact_index}\n\n## Relevant Category Notes\n{cat_notes}"
        return LoadedSkillRef(
            skill_id=pack.id,
            paths=pack.paths,
            content=content,
            allowed_slugs=(),
        )


class GenericSkillLoader:
    """Loader for any local markdown skill guide or ``SKILL.md`` + ``references/*.md`` directory."""

    name = "generic_skill"

    def load_for_batch(self, pack: ReviewSkillPack, batch_files: list[str]) -> LoadedSkillRef:
        del (
            batch_files
        )  # Path filtering is applied before loading; guidance applies to matched files
        files = _collect_generic_skill_files(pack.path)
        max_chars = pack.max_chars
        budget_before_trunc = max(0, max_chars - len(_TRUNCATION_SUFFIX))

        out_lines: list[str] = []
        slugs: list[str] = []
        seen_slugs: set[str] = set()
        used_chars = 0
        truncated = False

        for file_path in files:
            text = _read_capped_markdown(file_path)
            for line, slug in _extract_markdown_items(text, pack.id):
                sep_len = 1 if out_lines else 0
                if used_chars + sep_len + len(line) > budget_before_trunc:
                    truncated = True
                    break
                out_lines.append(line)
                used_chars += sep_len + len(line)
                if slug is not None and slug not in seen_slugs:
                    seen_slugs.add(slug)
                    slugs.append(slug)
            if truncated:
                break

        content = "\n".join(out_lines)
        if truncated:
            content = (content + _TRUNCATION_SUFFIX)[:max_chars]

        return LoadedSkillRef(
            skill_id=pack.id,
            paths=pack.paths,
            content=content,
            allowed_slugs=tuple(slugs),
        )


SKILL_LOADERS: dict[str, SkillLoader] = {
    "code_smells_v1": CodeSmellsV1Loader(),
    "generic_skill": GenericSkillLoader(),
}
