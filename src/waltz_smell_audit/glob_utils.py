"""Unified glob matching helpers supporting recursive ``**`` segments."""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import lru_cache


def _translate_char_class(pattern: str, start: int) -> tuple[str, int] | None:
    """Translate a bracket expression starting at ``start`` (after ``[``)."""
    n = len(pattern)
    j = start
    if j < n and pattern[j] in ("!", "^"):
        j += 1
    if j < n and pattern[j] == "]":
        j += 1
    while j < n and pattern[j] != "]":
        j += 1
    if j >= n:
        return None
    stuff = pattern[start:j].replace("\\", "\\\\")
    if stuff.startswith("!"):
        stuff = "^" + stuff[1:]
    elif stuff.startswith("^"):
        stuff = "\\" + stuff
    return f"[{stuff}]", j + 1


@lru_cache(maxsize=512)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX-style glob pattern with ``**`` support into a regex."""
    norm = pattern.replace("\\", "/")
    if norm == "**":
        return re.compile(r"\A.*\Z", re.DOTALL)

    n = len(norm)
    i = 0
    parts: list[str] = []

    while i < n:
        if i == 0 and norm.startswith("**/"):
            parts.append("(?:[^/]+/)*")
            i += 3
        elif norm.startswith("/**/", i):
            parts.append("/(?:[^/]+/)*")
            i += 4
        elif norm.startswith("/**", i) and i + 3 == n:
            parts.append("(?:/.*)?")
            i += 3
        elif norm.startswith("**/", i):
            parts.append("(?:[^/]+/)*")
            i += 3
        elif norm.startswith("**", i):
            parts.append(".*")
            i += 2
        elif norm[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            parts.append("[^/]")
            i += 1
        elif norm[i] == "[":
            translated = _translate_char_class(norm, i + 1)
            if translated is None:
                parts.append(re.escape("["))
                i += 1
            else:
                cls_regex, next_i = translated
                parts.append(cls_regex)
                i = next_i
        else:
            parts.append(re.escape(norm[i]))
            i += 1

    return re.compile(f"\\A{''.join(parts)}\\Z", re.DOTALL)


def matches_glob(rel_path: str, pattern: str) -> bool:
    """Return True if ``rel_path`` matches POSIX/fnmatch-style ``pattern``.

    Supports:
    - ``/**/`` matching zero or more intermediate directories
      (e.g. ``app/**/*.tsx`` matches both ``app/page.tsx`` and ``app/a/b/page.tsx``).
    - Leading ``**/`` matching zero or more directory prefixes.
    - Trailing ``/**`` matching both ``dir/...`` and ``dir`` itself.
    - Standard wildcards ``*``, ``?``, and ``[seq]`` / ``[!seq]``.
    """
    norm_path = rel_path.replace("\\", "/")
    return _compile_glob(pattern).match(norm_path) is not None


def matches_any_glob(rel_path: str, patterns: Sequence[str]) -> bool:
    """Return True if ``rel_path`` matches any pattern in ``patterns``."""
    return any(matches_glob(rel_path, pat) for pat in patterns)
