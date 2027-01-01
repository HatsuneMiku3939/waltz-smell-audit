"""Tests for unified glob matching utilities."""

from __future__ import annotations

from waltz_smell_audit.glob_utils import matches_any_glob, matches_glob
from waltz_smell_audit.smells_ref import select_conditional_categories


def test_double_star_infix_matches_zero_or_more_subdirs() -> None:
    assert matches_glob("app/page.tsx", "app/**/*.tsx") is True
    assert matches_glob("app/dashboard/page.tsx", "app/**/*.tsx") is True
    assert matches_glob("app/a/b/c/page.tsx", "app/**/*.tsx") is True
    assert matches_glob("app/page.ts", "app/**/*.tsx") is False
    assert matches_glob("other/page.tsx", "app/**/*.tsx") is False
    assert matches_glob("myapp/page.tsx", "app/**/*.tsx") is False

    # Multiple /**/ segments
    assert matches_glob("a/b/c.py", "a/**/b/**/c.py") is True
    assert matches_glob("a/x/b/y/z/c.py", "a/**/b/**/c.py") is True
    assert matches_glob("a/x/d/c.py", "a/**/b/**/c.py") is False


def test_leading_double_star_and_trailing_double_star() -> None:
    assert matches_glob("mod.py", "**/*.py") is True
    assert matches_glob("a/b/mod.py", "**/*.py") is True
    assert matches_glob("mod.py", "**/*") is True
    assert matches_glob("a/b/c.ts", "**/*") is True

    # Leading + trailing **
    assert matches_glob("__pycache__", "**/__pycache__/**") is True
    assert matches_glob("__pycache__/x.pyc", "**/__pycache__/**") is True
    assert matches_glob("pkg/__pycache__/x.pyc", "**/__pycache__/**") is True
    assert matches_glob("pkg/sub/__pycache__/a/b.pyc", "**/__pycache__/**") is True
    assert matches_glob("pkg/my__pycache__/x.pyc", "**/__pycache__/**") is False

    # Trailing /** matches both dir and dir/...
    assert matches_glob("tests", "tests/**") is True
    assert matches_glob("tests/test_a.py", "tests/**") is True
    assert matches_glob("tests/sub/test_b.py", "tests/**") is True
    assert matches_glob("tests_extra/test_a.py", "tests/**") is False


def test_standard_fnmatch_wildcards_and_dotted_modules() -> None:
    assert matches_glob("app.core.a", "app.core.*") is True
    assert matches_glob("app.core.sub.b", "app.core.*") is True
    assert matches_glob("app.core", "app.core.*") is False
    assert matches_glob("pkg/file1.py", "pkg/file?.py") is True
    assert matches_glob("pkg/file10.py", "pkg/file?.py") is False
    assert matches_glob("pkg/v2.py", "pkg/v[0-9].py") is True
    assert matches_glob("pkg/va.py", "pkg/v[0-9].py") is False
    assert matches_glob("pkg/va.py", "pkg/v[!0-9].py") is True
    assert matches_glob("pkg/v[1.py", "pkg/v[1.py") is True


def test_matches_any_glob_and_smells_ref_integration() -> None:
    assert matches_any_glob("app/page.tsx", ["lib/**", "app/**/*.tsx"]) is True
    assert matches_any_glob("other/page.tsx", ["lib/**", "app/**/*.tsx"]) is False

    cats = select_conditional_categories(
        ["app/page.tsx"],
        {"conditional_categories": {"frontend": ["app/**/*.tsx"], "sql": ["db/**"]}},
    )
    assert cats == ["frontend"]
