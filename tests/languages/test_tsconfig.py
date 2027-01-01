"""Tests for JSONC tsconfig.json loader and TypeScript module specifier resolver."""

from __future__ import annotations

import json
from pathlib import Path

from waltz_smell_audit.languages.tsconfig import TsModuleResolver, load_tsconfig, strip_jsonc


def test_strip_jsonc_preserves_urls_and_strips_comments_and_trailing_commas() -> None:
    raw = """
    {
      // Leading line comment
      "url": "https://example.com/a//b/*not-a-comment*/,}",
      "escaped": "quote \\" // still string \\\\ ",
      /* Multi-line
         block comment */
      "compilerOptions": {
        "paths": {
          "@/*": ["./src/*", /* inline comment */],
        }, // trailing comma above
      },
    }
    """
    parsed = json.loads(strip_jsonc(raw))
    assert parsed["url"] == "https://example.com/a//b/*not-a-comment*/,}"
    assert parsed["escaped"] == 'quote " // still string \\ '
    assert parsed["compilerOptions"]["paths"] == {"@/*": ["./src/*"]}


def test_tsconfig_baseurl_less_paths_and_extends_chains(tmp_path: Path) -> None:
    (tmp_path / "src" / "lib").mkdir(parents=True)
    (tmp_path / "shared").mkdir(parents=True)
    (tmp_path / "apps" / "web" / "app").mkdir(parents=True)

    (tmp_path / "src" / "lib" / "util.ts").write_text("export const u = 1;\n", encoding="utf-8")
    (tmp_path / "shared" / "theme.tsx").write_text("export const T = 1;\n", encoding="utf-8")
    (tmp_path / "apps" / "web" / "app" / "page.tsx").write_text(
        "export default function Page() { return null; }\n", encoding="utf-8"
    )

    # Base config defines paths WITHOUT baseUrl (must resolve relative to root dir)
    (tmp_path / "tsconfig.base.json").write_text(
        """
        {
          // Extends unresolvable package preset -> gracefully skipped
          "extends": "@tsconfig/next/tsconfig.json",
          "compilerOptions": {
            "paths": {
              "@/*": ["./src/*"],
              "@shared/*": ["./shared/*"],
            }
          }
        }
        """,
        encoding="utf-8",
    )

    # Child config in apps/web extends ../.. via TS 5.0 array extends
    (tmp_path / "tsconfig.override.json").write_text(
        """
        {
          "compilerOptions": {
            "paths": {
              "@/*": ["./src/*"],
              "@shared/*": ["./shared/*"],
              "@override/*": ["./shared/*"],
            }
          }
        }
        """,
        encoding="utf-8",
    )
    (tmp_path / "apps" / "web" / "tsconfig.json").write_text(
        """
        {
          "extends": [
            "next/tsconfig",
            "../../tsconfig.base.json",
            "../../tsconfig.override"
          ],
          "compilerOptions": {}
        }
        """,
        encoding="utf-8",
    )

    resolver = TsModuleResolver(tmp_path)
    page_file = tmp_path / "apps" / "web" / "app" / "page.tsx"

    assert (
        resolver.find_nearest_tsconfig(page_file)
        == (tmp_path / "apps" / "web" / "tsconfig.json").resolve()
    )
    assert resolver.resolve(page_file, "@/lib/util") == "src/lib/util.ts"
    assert resolver.resolve(page_file, "@shared/theme") == "shared/theme.tsx"
    assert resolver.resolve(page_file, "@override/theme") == "shared/theme.tsx"
    # Bare package specifier returns None (cleanly becomes external_pkg)
    assert resolver.resolve(page_file, "next/headers") is None
    assert resolver.resolve(page_file, "@prisma/client") is None


def test_tsconfig_extends_cycle_guard(tmp_path: Path) -> None:
    (tmp_path / "tsconfig.a.json").write_text('{"extends": "./tsconfig.b.json"}', encoding="utf-8")
    (tmp_path / "tsconfig.b.json").write_text('{"extends": "./tsconfig.a.json"}', encoding="utf-8")

    cfg = load_tsconfig(tmp_path / "tsconfig.a.json")
    assert cfg.paths == {}
    assert cfg.base_url_dir is None


def test_ts_resolver_extensionless_index_and_esm_js_to_ts_mapping(tmp_path: Path) -> None:
    (tmp_path / "lib" / "dir").mkdir(parents=True)
    (tmp_path / "app").mkdir(parents=True)

    (tmp_path / "lib" / "alpha.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (tmp_path / "lib" / "widget.tsx").write_text("export const W = () => null;\n", encoding="utf-8")
    (tmp_path / "lib" / "dir" / "index.tsx").write_text("export const idx = 1;\n", encoding="utf-8")
    (tmp_path / "lib" / "legacy.mjs").write_text("export const m = 1;\n", encoding="utf-8")
    src = tmp_path / "app" / "entry.ts"
    src.write_text("", encoding="utf-8")

    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["*"]}}}',
        encoding="utf-8",
    )

    resolver = TsModuleResolver(tmp_path)
    # Extensionless probing
    assert resolver.resolve(src, "../lib/alpha") == "lib/alpha.ts"
    assert resolver.resolve(src, "../lib/widget") == "lib/widget.tsx"
    assert resolver.resolve(src, "../lib/legacy") == "lib/legacy.mjs"
    # Directory index probing
    assert resolver.resolve(src, "../lib/dir") == "lib/dir/index.tsx"
    assert resolver.resolve(src, "@/lib/dir") == "lib/dir/index.tsx"
    # TypeScript ESM .js -> .ts / .tsx mapping
    assert resolver.resolve(src, "../lib/alpha.js") == "lib/alpha.ts"
    assert resolver.resolve(src, "../lib/widget.js") == "lib/widget.tsx"
    assert resolver.resolve(src, "@/lib/alpha.js") == "lib/alpha.ts"
    # Direct baseUrl resolution
    assert resolver.resolve(src, "lib/alpha") == "lib/alpha.ts"
