"""Lean JSONC tsconfig.json loader and TypeScript/Next.js module specifier resolver."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

_PROBE_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs")
_ESM_REMAP: dict[str, tuple[str, ...]] = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx", ".ts"),
}


@dataclass(frozen=True)
class TsConfig:
    """Resolved ``compilerOptions.baseUrl`` and ``compilerOptions.paths`` metadata."""

    config_path: Path
    base_url_dir: Path | None = None
    paths_dir: Path | None = None
    paths: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def paths_base_dir(self) -> Path | None:
        """Directory against which ``paths`` targets are resolved."""
        return self.base_url_dir or self.paths_dir


def _strip_jsonc_comments(text: str) -> str:
    """Strip ``//`` and ``/* */`` comments while preserving double-quoted string literals."""
    out: list[str] = []
    n = len(text)
    i = 0
    in_string = False
    escaped = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i = min(n, i + 2)
        else:
            out.append(ch)
            i += 1

    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    """Remove trailing commas before ``}`` or ``]`` outside double-quoted strings."""
    out: list[str] = []
    n = len(text)
    i = 0
    in_string = False
    escaped = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
            out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1

    return "".join(out)


def strip_jsonc(text: str) -> str:
    """Convert JSONC text (comments + trailing commas) into strict JSON text."""
    return _strip_trailing_commas(_strip_jsonc_comments(text))


def _resolve_local_extends(config_dir: Path, ref: str) -> Path | None:
    """Resolve a local ``extends`` target; return None for unresolvable package presets."""
    if not ref.startswith((".", "/")):
        return None
    base = (config_dir / ref).resolve()
    candidates = [base, Path(f"{base}.json"), base / "tsconfig.json"]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _load_tsconfig_recursive(
    config_path: Path,
    cache: dict[Path, TsConfig],
    visiting: set[Path],
) -> TsConfig:
    resolved = config_path.resolve()
    if resolved in cache:
        return cache[resolved]
    if resolved in visiting:
        return TsConfig(config_path=resolved)

    visiting.add(resolved)
    try:
        raw_text = resolved.read_text(encoding="utf-8", errors="replace")
        data = json.loads(strip_jsonc(raw_text))
    except (OSError, json.JSONDecodeError):
        visiting.discard(resolved)
        empty = TsConfig(config_path=resolved)
        cache[resolved] = empty
        return empty

    if not isinstance(data, dict):
        visiting.discard(resolved)
        empty = TsConfig(config_path=resolved)
        cache[resolved] = empty
        return empty

    config_dir = resolved.parent
    base_url_dir: Path | None = None
    paths_dir: Path | None = None
    paths: dict[str, tuple[str, ...]] = {}

    extends_raw = data.get("extends")
    extends_list: list[str] = []
    if isinstance(extends_raw, str):
        extends_list = [extends_raw]
    elif isinstance(extends_raw, list):
        extends_list = [item for item in extends_raw if isinstance(item, str)]

    for ext_ref in extends_list:
        parent_path = _resolve_local_extends(config_dir, ext_ref)
        if parent_path is None:
            continue
        parent_cfg = _load_tsconfig_recursive(parent_path, cache, visiting)
        if parent_cfg.base_url_dir is not None:
            base_url_dir = parent_cfg.base_url_dir
        if parent_cfg.paths_dir is not None:
            paths_dir = parent_cfg.paths_dir
            paths = dict(parent_cfg.paths)

    compiler_opts = data.get("compilerOptions")
    if isinstance(compiler_opts, dict):
        raw_base_url = compiler_opts.get("baseUrl")
        if isinstance(raw_base_url, str) and raw_base_url.strip():
            base_url_dir = (config_dir / raw_base_url).resolve()
        raw_paths = compiler_opts.get("paths")
        if isinstance(raw_paths, dict):
            paths_dir = config_dir
            paths = {
                str(pat): tuple(str(t) for t in targets if isinstance(t, str))
                for pat, targets in raw_paths.items()
                if isinstance(targets, list)
            }

    visiting.discard(resolved)
    result = TsConfig(
        config_path=resolved,
        base_url_dir=base_url_dir,
        paths_dir=paths_dir,
        paths=paths,
    )
    cache[resolved] = result
    return result


def load_tsconfig(config_path: Path) -> TsConfig:
    """Load a JSONC ``tsconfig.json`` and its local ``extends`` chain."""
    return _load_tsconfig_recursive(config_path, {}, set())


def _match_path_aliases(
    specifier: str, paths: dict[str, tuple[str, ...]]
) -> list[tuple[tuple[str, ...], str]]:
    """Return ordered ``(targets, wildcard_match)`` candidates for ``specifier``."""
    exact: list[tuple[tuple[str, ...], str]] = []
    wildcards: list[tuple[int, tuple[str, ...], str]] = []

    for pattern, targets in paths.items():
        if "*" not in pattern:
            if specifier == pattern:
                exact.append((targets, ""))
            continue
        prefix, suffix = pattern.split("*", 1)
        if (
            specifier.startswith(prefix)
            and specifier.endswith(suffix)
            and len(specifier) >= len(prefix) + len(suffix)
        ):
            end = len(specifier) - len(suffix) if suffix else len(specifier)
            wildcards.append((len(prefix), targets, specifier[len(prefix) : end]))

    wildcards.sort(key=lambda item: -item[0])
    return exact + [(targets, matched) for _, targets, matched in wildcards]


class TsModuleResolver:
    """Resolve relative and ``tsconfig.json``-aliased TS/JS import specifiers within a repo."""

    def __init__(self, repo_path: Path) -> None:
        self.repo_root = repo_path.resolve()
        self._tsconfig_cache: dict[Path, TsConfig] = {}
        self._nearest_cache: dict[Path, Path | None] = {}

    def find_nearest_tsconfig(self, source_file: Path) -> Path | None:
        """Walk upward from ``source_file`` to ``repo_root`` to locate nearest ``tsconfig.json``."""
        cur = source_file.resolve().parent
        visited: list[Path] = []
        found: Path | None = None

        while cur == self.repo_root or cur.is_relative_to(self.repo_root):
            if cur in self._nearest_cache:
                found = self._nearest_cache[cur]
                break
            visited.append(cur)
            candidate = cur / "tsconfig.json"
            if candidate.is_file():
                found = candidate.resolve()
                break
            if cur == self.repo_root:
                break
            cur = cur.parent

        for d in visited:
            self._nearest_cache[d] = found
        return found

    def _to_repo_rel(self, candidate: Path) -> str | None:
        if not candidate.is_file():
            return None
        resolved = candidate.resolve()
        try:
            return resolved.relative_to(self.repo_root).as_posix()
        except ValueError:
            return None

    def _probe_file(self, base: Path) -> str | None:
        """Probe exact file, TS ESM ``.js``->``.ts/.tsx``, extensionless, and ``/index.*``."""
        direct = self._to_repo_rel(base)
        if direct is not None:
            return direct

        for remapped_ext in _ESM_REMAP.get(base.suffix, ()):
            remapped = self._to_repo_rel(base.with_suffix(remapped_ext))
            if remapped is not None:
                return remapped

        for ext in _PROBE_EXTENSIONS:
            probed = self._to_repo_rel(Path(f"{base}{ext}"))
            if probed is not None:
                return probed

        for ext in _PROBE_EXTENSIONS:
            index_probed = self._to_repo_rel(base / f"index{ext}")
            if index_probed is not None:
                return index_probed

        return None

    def resolve(self, source_file: Path, specifier: str) -> str | None:
        """Resolve ``specifier`` imported by ``source_file`` to a repo-relative POSIX path."""
        spec = specifier.strip()
        if not spec:
            return None

        if spec in (".", "..") or spec.startswith(("./", "../")):
            return self._probe_file(source_file.resolve().parent / spec)

        tsconfig_path = self.find_nearest_tsconfig(source_file)
        if tsconfig_path is None:
            return None

        cfg = _load_tsconfig_recursive(tsconfig_path, self._tsconfig_cache, set())
        paths_base = cfg.paths_base_dir
        if cfg.paths and paths_base is not None:
            for targets, matched in _match_path_aliases(spec, cfg.paths):
                for target in targets:
                    substituted = target.replace("*", matched, 1) if "*" in target else target
                    resolved = self._probe_file(paths_base / substituted)
                    if resolved is not None:
                        return resolved

        if cfg.base_url_dir is not None:
            return self._probe_file(cfg.base_url_dir / spec)

        return None
