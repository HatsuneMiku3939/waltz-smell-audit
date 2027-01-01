"""Unit tests for pluggable review skill loaders (`code_smells_v1` and `generic_skill`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from waltz_smell_audit.profile import ReviewSkillPack
from waltz_smell_audit.smells_ref import (
    MAX_GENERIC_SKILL_FILE_BYTES,
    SKILL_LOADERS,
    slugify_heading,
)


def test_code_smells_v1_loader_extracts_index_and_conditional_categories(tmp_path: Path) -> None:
    skill_dir = tmp_path / "code-smells-skill"
    refs_dir = skill_dir / "references"
    refs_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "# Code Smells\n\n"
        "## Quick Smell Index\n"
        "- Magic Numbers\n"
        "- God Function\n\n"
        "## Output Format\n"
        "Ignored trailing section.\n",
        encoding="utf-8",
    )
    (refs_dir / "smells-sql.md").write_text(
        "## N+1 Query\n**What:** Loop executing SQL queries.\n```sql\nSELECT 1;\n```\n",
        encoding="utf-8",
    )
    (refs_dir / "smells-concurrency.md").write_text(
        "## Unbounded Lock\n**Why:** Deadlock risk.\n",
        encoding="utf-8",
    )

    pack = ReviewSkillPack(
        id="code-smells",
        path=skill_dir,
        loader="code_smells_v1",
        paths=("**/*",),
        mode="merged",
        conditional_categories={
            "sql": ("pkg/store/**",),
            "concurrency": ("pkg/worker.py",),
        },
    )

    ref = SKILL_LOADERS["code_smells_v1"].load_for_batch(pack, ["pkg/store/db.py"])
    assert ref.skill_id == "code-smells"
    assert ref.paths == ("**/*",)
    assert ref.allowed_slugs == ()
    assert "## Quick Smell Index" in ref.content
    assert "Magic Numbers" in ref.content
    assert "Ignored trailing section" not in ref.content
    assert "### Category: sql" in ref.content
    assert "## N+1 Query" in ref.content
    assert "Unbounded Lock" not in ref.content


def test_generic_skill_directory_and_deterministic_slugs(tmp_path: Path) -> None:
    skill_dir = tmp_path / "nextjs-best-practices"
    refs_dir = skill_dir / "references"
    refs_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "# Next.js Best Practices\n\n"
        "## Avoid Waterfall Fetches\n"
        "- Run independent async requests with Promise.all.\n"
        "```ts\n"
        "## Fake Heading Inside Fence\n"
        "await Promise.all([a(), b()]);\n"
        "```\n\n"
        "### Server Actions: Validate Auth!\n"
        "Always check session before mutating data.\n",
        encoding="utf-8",
    )
    (refs_dir / "01-caching.md").write_text(
        "## Explicit Cache Revalidation\n- Call revalidateTag after write mutations.\n",
        encoding="utf-8",
    )
    (refs_dir / "02-bundle.md").write_text(
        "## Dynamic Import Heavy Charts\n- Lazy-load large client-only chart bundles.\n",
        encoding="utf-8",
    )

    pack = ReviewSkillPack(
        id="nextjs-bp",
        path=skill_dir,
        loader="generic_skill",
        paths=("app/**", "components/**"),
        mode="parallel",
        max_chars=6000,
    )

    ref1 = SKILL_LOADERS["generic_skill"].load_for_batch(pack, ["app/page.tsx"])
    ref2 = SKILL_LOADERS["generic_skill"].load_for_batch(pack, ["app/page.tsx"])
    assert ref1 == ref2
    assert ref1.allowed_slugs == (
        "nextjs-bp/avoid-waterfall-fetches",
        "nextjs-bp/server-actions-validate-auth",
        "nextjs-bp/explicit-cache-revalidation",
        "nextjs-bp/dynamic-import-heavy-charts",
    )
    assert "nextjs-bp/fake-heading-inside-fence" not in ref1.allowed_slugs
    for slug in ref1.allowed_slugs:
        assert slug in ref1.content
    assert slugify_heading("  Server Actions: Validate Auth!  ") == "server-actions-validate-auth"


def test_generic_skill_single_markdown_file_and_max_chars_truncation(tmp_path: Path) -> None:
    guide = tmp_path / "go-review.md"
    sections = [
        f"## Rule Section {i}\n- Keep check {i} focused and avoid unnecessary allocations.\n"
        for i in range(40)
    ]
    guide.write_text("\n".join(sections), encoding="utf-8")

    pack = ReviewSkillPack(
        id="go-guide",
        path=guide,
        loader="generic_skill",
        max_chars=600,
    )
    ref = SKILL_LOADERS["generic_skill"].load_for_batch(pack, ["internal/app.go"])
    assert len(ref.content) <= 600
    assert ref.content.endswith("...(truncated)")
    assert "go-guide/rule-section-0" in ref.allowed_slugs
    assert "go-guide/rule-section-39" not in ref.allowed_slugs
    for slug in ref.allowed_slugs:
        assert slug in ref.content


def test_generic_skill_enforces_256kb_per_file_read_cap(tmp_path: Path) -> None:
    guide = tmp_path / "huge.md"
    prefix = "## Early Rule\n- Always validate inputs.\n\n"
    filler = "x" * (MAX_GENERIC_SKILL_FILE_BYTES + 1024)
    suffix = "\n## Beyond Cap Rule\n- Should never be read.\n"
    guide.write_text(prefix + filler + suffix, encoding="utf-8")

    pack = ReviewSkillPack(
        id="huge-skill",
        path=guide,
        loader="generic_skill",
        max_chars=6000,
    )
    ref = SKILL_LOADERS["generic_skill"].load_for_batch(pack, ["pkg/a.py"])
    assert "huge-skill/early-rule" in ref.allowed_slugs
    assert "huge-skill/beyond-cap-rule" not in ref.allowed_slugs


def test_generic_skill_refuses_symlinks_and_path_escapes(tmp_path: Path) -> None:
    outside = tmp_path / "secret.md"
    outside.write_text("## Secret Heading\n- Do not read.\n", encoding="utf-8")

    # 1. Symlinked SKILL.md inside skill directory
    skill_dir_1 = tmp_path / "skill1"
    skill_dir_1.mkdir()
    (skill_dir_1 / "SKILL.md").symlink_to(outside)
    pack_1 = ReviewSkillPack(id="s1", path=skill_dir_1, loader="generic_skill")
    with pytest.raises(ValueError, match="symlink"):
        SKILL_LOADERS["generic_skill"].load_for_batch(pack_1, ["a.py"])

    # 2. Symlinked file inside references/
    skill_dir_2 = tmp_path / "skill2"
    (skill_dir_2 / "references").mkdir(parents=True)
    (skill_dir_2 / "SKILL.md").write_text("## Safe Rule\n- Ok.\n", encoding="utf-8")
    (skill_dir_2 / "references" / "escape.md").symlink_to(outside)
    pack_2 = ReviewSkillPack(id="s2", path=skill_dir_2, loader="generic_skill")
    with pytest.raises(ValueError, match="symlink"):
        SKILL_LOADERS["generic_skill"].load_for_batch(pack_2, ["a.py"])

    # 3. Symlinked references/ directory pointing outside
    outside_refs = tmp_path / "outside_refs"
    outside_refs.mkdir()
    (outside_refs / "leak.md").write_text("## Leak\n", encoding="utf-8")
    skill_dir_3 = tmp_path / "skill3"
    skill_dir_3.mkdir()
    (skill_dir_3 / "SKILL.md").write_text("## Safe Rule\n- Ok.\n", encoding="utf-8")
    (skill_dir_3 / "references").symlink_to(outside_refs)
    pack_3 = ReviewSkillPack(id="s3", path=skill_dir_3, loader="generic_skill")
    with pytest.raises(ValueError, match="symlink"):
        SKILL_LOADERS["generic_skill"].load_for_batch(pack_3, ["a.py"])

    # 4. Symlinked single .md file
    symlink_file = tmp_path / "link.md"
    symlink_file.symlink_to(outside)
    pack_4 = ReviewSkillPack(id="s4", path=symlink_file, loader="generic_skill")
    with pytest.raises(ValueError, match="symlink"):
        SKILL_LOADERS["generic_skill"].load_for_batch(pack_4, ["a.py"])
