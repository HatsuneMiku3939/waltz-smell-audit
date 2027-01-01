"""TypeScript/JavaScript regex-based language analyzer (Milestone 1)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from waltz_smell_audit.languages.base import FileIR, ImportRef, LanguageIR, bound_lines
from waltz_smell_audit.profile import RepoProfile, TestMirrorRule

_MAX_OUTLINE_LINES = 80
_RELATIVE_IMPORT_RE = re.compile(r"""from\s+["'](\.[^"']+)["']""")
_TEST_CALL_RE = re.compile(r"""\b(?:test|it)\s*\(\s*["'`]([^"'`]+)["'`]""")


class TypeScriptAnalyzer:
    """Milestone 1 JS/TS analyzer preserving v0.1 frontend regex scanning."""

    name: str = "typescript"
    suffixes: tuple[str, ...] = (".mjs", ".js", ".jsx", ".ts", ".tsx")

    def is_production_source(self, rel_path: str) -> bool:
        """Return True in Milestone 1 (preserving v0.1 JS/TS file inclusion)."""
        return True

    def collect_and_parse(self, profile: RepoProfile, files: list[Path]) -> LanguageIR:
        """Parse JS/TS files into a LanguageIR with ``is_frontend=True``."""
        repo_path = profile.repo_path
        repo_root = repo_path.resolve()
        file_snapshots: dict[str, tuple[str, int]] = {}
        files_ir: dict[str, FileIR] = {}
        unit_to_files: dict[str, list[str]] = {}

        for f in files:
            rel = f.relative_to(repo_path).as_posix()
            raw_bytes = f.read_bytes()
            src = raw_bytes.decode("utf-8", errors="replace")
            loc = len(src.splitlines())
            sha = hashlib.sha256(raw_bytes).hexdigest()
            file_snapshots[rel] = (sha, loc)

            imports: list[ImportRef] = []
            for match in _RELATIVE_IMPORT_RE.findall(src):
                resolved = (f.parent / match).resolve()
                if resolved.is_file():
                    try:
                        tgt_rel = resolved.relative_to(repo_root).as_posix()
                        imports.append(ImportRef(target_internal_unit=tgt_rel, external_pkg=None))
                    except ValueError:
                        pass

            files_ir[rel] = FileIR(
                rel_path=rel,
                unit_id=rel,
                loc=loc,
                is_frontend=True,
                imports=tuple(imports),
            )
            unit_to_files[rel] = [rel]

        return LanguageIR(
            language=self.name,
            files=files_ir,
            unit_to_files=unit_to_files,
            file_snapshots=file_snapshots,
            syntax_errors=[],
        )

    def resolve_mirror_test(
        self, profile: RepoProfile, rule: TestMirrorRule, source_rel: Path
    ) -> Path | None:
        """Return expected repo-relative mirrored JS/TS test path for ``source_rel``."""
        src_root = Path(rule.source_root)
        try:
            sub_rel = source_rel.relative_to(src_root)
        except ValueError:
            return None
        if rule.test_pattern:
            filename = rule.test_pattern.format(
                stem=source_rel.stem,
                name=source_rel.name,
                ext=source_rel.suffix,
            )
        else:
            filename = f"{source_rel.stem}.test{source_rel.suffix}"
        return Path(rule.test_root) / sub_rel.parent / filename

    def list_test_names(self, test_path: Path) -> list[str]:
        """Extract test names from ``test(...)`` and ``it(...)`` calls."""
        try:
            src = test_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        return _TEST_CALL_RE.findall(src)

    def extract_symbol_snippet(
        self, file_path: Path, symbol_name: str, max_lines: int = 120
    ) -> str:
        """Extract a lightweight JS/TS symbol snippet or import/export outline."""
        src = file_path.read_text(encoding="utf-8", errors="replace")
        src_lines = src.splitlines()
        leaf = symbol_name.split(".")[-1] if symbol_name else ""
        if leaf:
            pat = re.compile(rf"\b(?:function\s+{re.escape(leaf)}|const\s+{re.escape(leaf)}\s*=)")
            for idx, line in enumerate(src_lines):
                if pat.search(line):
                    end = min(len(src_lines), idx + max_lines)
                    numbered = [f"L{ln}: {src_lines[ln - 1]}" for ln in range(idx + 1, end + 1)]
                    return bound_lines(numbered, max_lines=max_lines)
        outline = [
            f"L{idx}: {line.strip()}"
            for idx, line in enumerate(src_lines, start=1)
            if line.strip().startswith(("import ", "export "))
        ]
        return bound_lines(outline, max_lines=_MAX_OUTLINE_LINES)
