# Official-Tool Hybrid Backends for TypeScript and Go in waltz-smell-audit

This ExecPlan is a living document. The sections `Progress`, `Surprises & Discoveries`, `Decision Log`, and `Outcomes & Retrospective` must be kept up to date as work proceeds.

This plan is maintained in accordance with the workspace `PLANS.md` rules (self-contained, prose-first, verifiable milestones, explicit file paths and interfaces, and living tracking sections).

## Purpose / Big Picture

After completing this plan, `waltz-smell-audit` automatically leverages each language's official compiler tooling when available inside Stage 0 while preserving fast, zero-dependency `tree-sitter` analysis as a seamless fallback. On TypeScript and Next.js repositories with `typescript` installed (supporting both classic TypeScript <= 6.x JS compiler APIs and TypeScript 7.x `typescript-go` native RPC APIs), a single-invocation Node helper parses every file with zero grammar-version false `syntax-error`s and resolves `tsconfig.json`, `package.json` `exports`, and monorepo workspace imports with 100% compiler accuracy. On Go repositories with a `go` toolchain installed, a strictly offline, read-only `go list -mod=readonly -e -deps -json=...` pass overlays compiler-exact package dependency graphs (including `go.work`, local `replace` directives, `CgoFiles`, and build-tag-excluded `IgnoredGoFiles`) onto `tree-sitter-go`'s fast per-file function metrics. Repositories without Node/TypeScript or Go installed, or profiles that explicitly set `treesitter` for untrusted-repository isolation, continue working identically via `tree-sitter`.

A user can verify the outcome end-to-end by running `waltz-smell-audit scan --profile <ts-profile> --arch-only --json` against a TypeScript 7.x or <= 6.x repository (observing `stage0.backends.typescript == "official"` and zero false `syntax-error`s on valid code), running `waltz-smell-audit scan --profile <go-profile> --arch-only --json` against a multi-package Go repository (observing `stage0.backends.go == "official"` with zero `go.mod`/`go.sum` mutations), and running unit tests proving `auto` fallback, `treesitter` isolation, and `official` strict-failure semantics.

## Progress

- [x] (2027-01-01 18:10Z) Updated `docs/DESIGN.md` with Section 7.5 (Official-Tool Hybrid Backends) and authored this ExecPlan, then refined both after live-verified advisor review against TypeScript 7.0.2 and Go 1.26.5 toolchains.
- [x] (2027-01-01 18:24Z) Milestone 1: `AnalyzerBackendConfig` in `profile.py`, `Stage0Result.stats["backends"]`, and TypeScript official Compiler API hybrid backend (`ts_official.py` + bundled `ts_ir_extract.mjs` supporting both TS <= 6.x and TS 7.x `typescript/unstable/sync`).
- [x] (2027-01-01 18:35Z) Milestone 2: Go `go list -mod=readonly -e -deps -json=...` offline read-only hybrid graph backend (`go_official.py`), `OPERATOR.md` update, and live verification on real TypeScript and Go repositories.

## Surprises & Discoveries

- Observation: Real-world scanning of a 182-file TypeScript 7.0.2 repository (passing `tsc --noEmit`) surfaced 1 false-positive `syntax-error` from `tree-sitter-typescript 0.23.2`.
  Evidence: Stage 0 `--arch-only` scan emitted an `arch/syntax-error` finding on valid TS 7.0 code even though `tsc --noEmit` succeeded with zero errors.

- Observation: TypeScript 7.0 (`typescript-go`) does NOT expose `ts.createSourceFile` or `ts.resolveModuleName` on `require("typescript")` — its root entry exports only `{ version, versionMajorMinor }`. Instead, TS 7.x provides `typescript/unstable/sync` (`new sync.API({ cwd })`, `updateSnapshot`, `getSourceFile`, `getSyntacticDiagnostics`, `getSymbolAtLocation`), which spawns `@typescript/typescript-<platform>-<arch>` (`tsgo --api`) from target `node_modules`.
  Evidence: Advisor live probe against `typescript@7.0.2`: parsed 182 files and resolved 966 imports in ~238 ms with 0 syntactic diagnostics and zero repository writes.

- Observation: Ambient `declare module "..."` `.d.ts` files inside `repoRoot` (for example `src/types/*.d.ts` declaring third-party subpaths) resolve external bare specifiers to an in-repo declaration file; such resolutions must be classified as `external_pkg` rather than dropped or treated as internal units.
  Evidence: Advisor live probe on a TS 7.0 module importing a third-party subpath typed by an in-repo `declare module` `.d.ts` file.

- Observation: On Go 1.26.5, `GOPROXY=off` does NOT disable Go 1.21+ automatic toolchain downloads (`GOTOOLCHAIN=local` is also required); `go list -e -json ./...` at a `go.work` root without a root `go.mod` returns 0 packages unless pattern `work` is used; and local `replace` targets are omitted unless `-deps` is passed.
  Evidence: Advisor live verification on Go 1.26.5 against a 92-file multi-package Go repository (`go list -mod=readonly -e -deps -json=...` completed in ~92 ms).

## Decision Log

- Decision: Keep `LanguageIR` as the sole boundary between language backends and `evaluate_architecture` / `_scan_nextjs_boundaries` / `store.py` / `cli.py`, controlled by a per-language `analyzer_backends` profile setting (`auto` default, `treesitter`, `official`).
  Rationale: Zero changes to downstream Stage 0 evaluation, Stage 1/2, Stage 4, or SQLite state; `auto` gives best-in-class accuracy on developer machines while `treesitter` remains available for offline fixtures and untrusted-repository isolation.
  Date/Author: 2027-01-01 / User & coordinator.

- Decision: In `ts_ir_extract.mjs`, branch on the installed TypeScript API shape (`typeof ts.createSourceFile === "function"` for TS <= 6.x vs `typescript/unstable/sync` + `typescript/unstable/ast` for TS 7.x), resolving via a synthetic `createRequire(path.join(searchDir, "__waltz_resolver__.cjs"))` across `repoRoot` and `scan_roots`.
  Rationale: Supports both classic JS TypeScript (5.x/6.x) and native `typescript-go` (7.x), handles hoisted monorepo `node_modules` without requiring a root `package.json`, and amortizes startup to one Node process per scan (~0.25–0.5s).
  Date/Author: 2027-01-01 / Advisor review & coordinator.

- Decision: For Go, run `go list -mod=readonly -e -deps -json=Dir,ImportPath,Imports,GoFiles,CgoFiles,IgnoredGoFiles,Standard,Module,Error` with `GOPROXY=off`, `GOSUMDB=off`, and `GOTOOLCHAIN=local`, overlaying compiler-exact package edges onto `tree-sitter-go` per-file function metrics and skipping imports from build-tag-excluded `IgnoredGoFiles` (while keeping `CgoFiles` active).
  Rationale: Guarantees zero network access (including toolchain auto-downloads) and zero `go.mod`/`go.sum` mutation while gaining compiler-exact handling of `go.work`, local `replace` directives, `CgoFiles`, and build tags in ~90 ms.
  Date/Author: 2027-01-01 / Advisor review & coordinator.

## Outcomes & Retrospective

Both milestones (M1 and M2) were implemented, independently verified (`ruff`, `pytest -rs`, self-dogfooding `waltz-smell-audit review`, and live verification against real TypeScript 7.0.2 and Go 1.26.5 repositories), and approved via independent code review with zero SQLite DDL migrations and zero target-repository pollution.

- **M1 (PR #7):** Added `AnalyzerBackendConfig` (`auto` | `treesitter` | `official`, `timeout_sec`), `stage0.backends`, bundled single-invocation `ts_ir_extract.mjs` (supporting both classic TS <= 6.x and TS 7.x `typescript/unstable/sync`), and `ts_official.py` with `auto` fallback to `tree-sitter-typescript`. Eliminated the false `syntax-error` on a 182-file TS 7.0.2 repository.
- **M2 (PR #8):** Added offline, read-only `go_official.py` (`go list -mod=readonly -e -deps -json=...` with `GOPROXY=off`, `GOSUMDB=off`, `GOTOOLCHAIN=local`), handling `go.work` (`work` pattern + `Module.Main` guard), local `replace` aliases via `-deps`, `CgoFiles` preservation, and `IgnoredGoFiles` import suppression, plus updated `OPERATOR.md`.

Key lesson: Live-probing real toolchains during advisor review caught both TypeScript 7.0's `typescript/unstable/sync` API break and Go 1.21+'s `GOTOOLCHAIN=local` requirement before a single line of implementation code was written, and independent PR review caught the subtle `Module.Main` check for locally replaced non-workspace modules under `go.work`.

## Context and Orientation

`waltz-smell-audit` is a Python 3.11+ CLI driver managed with `uv` (`pyproject.toml`, `uv.lock`) whose source lives under `src/waltz_smell_audit/` and tests under `tests/`. In this workspace, repositories are stored as bare repositories under `repos/<name>.git` with linked worktrees under `worktrees/<name>/<branch>`. CLI exit codes follow three constants in `src/waltz_smell_audit/models.py`: `EXIT_OK = 0` for success, `EXIT_REFUSED = 2` for gate/profile refusals (`ProfileError`), and `EXIT_ERROR = 1` for runtime errors (including an unavailable or failing `official` analyzer backend).

Stage 0 is the deterministic static-analysis stage (zero LLM calls), while Stage 4 is the refactoring/guardrail proposal planner. Each language analyzer in `src/waltz_smell_audit/languages/` implements `LanguageAnalyzer` (`languages/base.py`) and emits a normalized `LanguageIR` containing two coordinated views: `files: dict[str, FileIR]` keyed by repo-relative POSIX file path (`rel_path`, carrying `unit_id`, `loc`, `is_frontend`, `directives`, `functions: tuple[FunctionMetric, ...]`, and `imports: tuple[ImportRef, ...]`) and `unit_to_files: dict[str, list[str]]` mapping each logical dependency-graph unit (`unit_id`: repo-relative package directory for Go, repo-relative POSIX file path for TypeScript/JavaScript, or dotted module name for Python) to its member `rel_path`s, plus `file_snapshots` (`(sha256, loc)`) and `syntax_errors`. Downstream modules (`evaluator.py`, `stage0._scan_nextjs_boundaries`, `store.py`, and `cli.py`) consume only `LanguageIR` and never care which parser backend produced it.

Currently, `src/waltz_smell_audit/languages/typescript.py` (`TypeScriptAnalyzer`) parses `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs` exclusively via `tree-sitter-typescript` and resolves imports via `languages/tsconfig.py` (which intentionally excludes `package.json` `exports` and workspace symlinks); `src/waltz_smell_audit/languages/go.py` (`GoAnalyzer`) parses `.go` files via `tree-sitter-go` and resolves internal vs external imports solely from `go.mod` `module` directives; `src/waltz_smell_audit/profile.py` defines `RepoProfile` with trailing defaulted fields (`go_roots`, `typescript_roots`, `nextjs`, `coverage`, `review_skills`); and `src/waltz_smell_audit/stage0.py` orchestrates analyzers and populates `Stage0Result.stats`.

## Plan of Work

The work is divided into two sequential, independently verifiable milestones, each delivered as its own PR with full CI (`ruff check`, `ruff format --check`, `pytest -rs`) and independent `reviewer` sign-off.

### Milestone 1 — `AnalyzerBackendConfig` & TypeScript Official Compiler API Hybrid Backend

Goal: Add `AnalyzerBackendConfig` (`auto | treesitter | official`, `timeout_sec: int = 30`) to `profile.py`, report active backends in `Stage0Result.stats["backends"]`, and implement the single-invocation Node + TypeScript Compiler API backend (`ts_official.py` + bundled `ts_ir_extract.mjs` supporting both TS <= 6.x and TS 7.x `typescript/unstable/sync`) with seamless `auto` fallback to `tree-sitter-typescript`.

Begin in `src/waltz_smell_audit/profile.py` by defining `VALID_ANALYZER_BACKENDS = ("auto", "treesitter", "official")` and the frozen dataclass `AnalyzerBackendConfig(typescript: str = "auto", go: str = "auto", timeout_sec: int = 30)`, then append `analyzer_backends: AnalyzerBackendConfig = field(default_factory=AnalyzerBackendConfig)` as a trailing defaulted field on `RepoProfile` after `review_skills` so all existing direct `RepoProfile(...)` callers continue working without `TypeError`. Parse optional `analyzer_backends:` inside `load_profile()`, validating that `typescript` and `go` are in `VALID_ANALYZER_BACKENDS` and `timeout_sec` is an integer `>= 1` (raising `ProfileError` otherwise). In `src/waltz_smell_audit/languages/base.py`, append `backend_used: str = "treesitter"` to `LanguageIR`.

Next, create the bundled Node ESM helper `src/waltz_smell_audit/languages/scripts/ts_ir_extract.mjs` (resolved via `Path(__file__).resolve().parent / "scripts" / "ts_ir_extract.mjs"` so it works in both editable and wheel installs). The script reads one JSON object `{"repoRoot": "<abs>", "searchDirs": ["<abs>", ...], "files": ["rel/a.ts", ...]}` from stdin. To resolve `typescript` even in monorepos or sub-app layouts without a root `package.json`, it iterates over `searchDirs` (starting with `repoRoot` and then each configured TS/JS scan root) calling `createRequire(path.join(dir, "__waltz_resolver__.cjs"))` until `"typescript"` resolves, exiting with a non-zero status if not found. It then branches cleanly on the installed TypeScript major API shape:

For classic TypeScript <= 6.x (`typeof ts.createSourceFile === "function"`), locate and cache the nearest `tsconfig.json` via `ts.findConfigFile` + `ts.readConfigFile` + `ts.parseJsonConfigFileContent` (falling back to ESM/Bundler compiler options when no `tsconfig.json` exists) and create one shared `ts.createModuleResolutionCache(repoRoot, s => s, compilerOptions)` per config. Parse each file with `ts.createSourceFile(absPath, text, ts.ScriptTarget.Latest, true, scriptKind)` (choosing `TSX`/`JSX`/`TS`/`JS` by suffix), check `sourceFile.parseDiagnostics` for syntactic errors, and resolve each import/export specifier via `ts.resolveModuleName(specifier, absPath, compilerOptions, ts.sys, cache)`.

For TypeScript 7.x (`typescript-go`, where `require("typescript")` exports only `{ version, versionMajorMinor }`), load `typescript/unstable/sync` and `typescript/unstable/ast` from the same resolver, instantiate `new sync.API({ cwd: repoRoot })` inside a `try / finally { api.close(); }` block, call `const snap = api.updateSnapshot({ openFiles: absFiles })`, and for each file fetch `proj = snap.getDefaultProjectForFile(absPath)`, `sf = proj.program.getSourceFile(absPath)`, and `proj.program.getSyntacticDiagnostics(absPath)`. Batch-resolve static import/export module specifier nodes per file via `proj.checker.getSymbolAtLocation(specifierNodes)` to obtain each target declaration's source file path and `isDeclarationFile` flag.

In both branches, enforce exact parity with `TypeScriptAnalyzer`: if a file has any syntactic diagnostic, emit a `syntax_error` record (`message` + 1-based line) and omit partial `FileIR` for that file (matching `TypeScriptAnalyzer`'s `continue` behavior). Otherwise, extract top-level directive prologues (`'use client'`, `'use server'`) before the first non-directive statement; extract function and React component metrics (`FunctionDeclaration` including generators, `MethodDeclaration` formatted as `${ClassName}.${methodName}`, top-level/exported variable declarations initialized to `ArrowFunction` or `FunctionExpression` after unwrapping `ParenthesizedExpression`/`AsExpression`/`SatisfiesExpression`/`TypeAssertionExpression`, and anonymous `export default` functions/arrows named `"default"`), computing `lineno` and `end_lineno` from `node.getStart(sf)` (never `node.pos`, which includes leading trivia) to `node.getEnd()`; and extract static `ImportDeclaration` and `ExportDeclaration` (with `moduleSpecifier`). Mark `is_type_only=true` for `import type`, `export type`, inline all-type named imports (`elements.length > 0 && elements.every(e => e.isTypeOnly)` with no default/namespace binding — checking `importClause.isTypeOnly === true` rather than truthy `phaseModifier` so TS 5.9+/7.0 `import defer` stays `false`, and never marking side-effect `import 'server-only'` as type-only), and inline all-type named re-exports (`export { type T1, type T2 } from './t'`), while keeping `export * as ns from './x'` and runtime barrel re-exports as `is_type_only=false`. When a resolved target path lies inside `repoRoot` and outside `node_modules` and is NOT a declaration file (`.d.ts`, `.d.mts`, `.d.cts`, `isDeclarationFile === true`, or ambient `SyntaxKind.ModuleDeclaration`), emit `target_internal_unit` as the repo-relative POSIX path; otherwise emit `external_pkg` (stripping a leading `node:` prefix while preserving scoped `@pkg/sub` and subpath `next/headers` specifiers). Write one JSON object `{"files": {...}, "syntax_errors": [...]}` to stdout with zero writes to `repoRoot`.

Create `src/waltz_smell_audit/languages/ts_official.py` implementing `find_node_binary()`, `is_ts_official_available(profile) -> bool` (checking `node` exists and a `node_modules/typescript/package.json` exists at `repo_path`, any configured TS/JS scan root, or an ancestor workspace root), and `extract_typescript_ir_official(profile, files, timeout_sec=30) -> LanguageIR`. Invoke `[node_bin, str(script_path)]` with stdin JSON, `cwd=profile.repo_path`, minimal whitelisted env (`PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR`, `NODE_ENV=production`), and `timeout=timeout_sec`. Compute `file_snapshots` (`sha256`, `loc`) in Python so incremental Stage 1/2 hashes and LOC baselines remain byte-identical across backends, and return `LanguageIR(..., backend_used="official")`.

Update `src/waltz_smell_audit/languages/typescript.py` (`TypeScriptAnalyzer.collect_and_parse`) to dispatch on `profile.analyzer_backends.typescript`: `"treesitter"` runs the existing `tree-sitter-typescript` path with zero subprocesses; `"official"` calls `extract_typescript_ir_official(...)` and raises `RuntimeError` (mapping to CLI `EXIT_ERROR = 1`) on any unavailability or failure; `"auto"` attempts `extract_typescript_ir_official(...)` when `is_ts_official_available(profile)` is `True` and falls back cleanly to `tree-sitter-typescript` on unavailability or error. Update `src/waltz_smell_audit/stage0.py` so `Stage0Result.stats["backends"]` records `{lang: ir.backend_used}` for every language that parsed at least one file.

Result and proof: Unit tests in `tests/languages/test_ts_official.py` and `tests/test_profile.py` verify `AnalyzerBackendConfig` validation, `treesitter` zero-subprocess mode, `official` strict failure when `typescript` is missing, `auto` fallback to `tree-sitter`, and full official-compiler extraction (including `import 'server-only'`, inline `import { type A }`, inline `export { type T } from './t'`, `'use client'`/`'use server'`, ambient `.d.ts` `declare module` falling through to `external_pkg`, and `package.json` `exports` resolution). Live verification on a TypeScript 7.x repository confirms `stage0.backends.typescript == "official"`, zero false `syntax-error`s, and empty `git status --porcelain`.

### Milestone 2 — Go `go list -mod=readonly -e -deps -json` Hybrid Graph Backend & Operator Docs

Goal: Add an offline, strictly read-only `go list` hybrid graph backend (`go_official.py`) that overlays compiler-exact package dependency edges and active-file lists onto `tree-sitter-go` file metrics, update `OPERATOR.md`, and archive this ExecPlan to `docs/exec-plans/completed/`.

Create `src/waltz_smell_audit/languages/go_official.py` implementing `GoOfficialGraph`, `find_go_binary()` (`shutil.which("go")` with fallback to `/usr/local/go/bin/go`), and `collect_go_package_graph_official(profile, mod_dirs, timeout_sec=30) -> GoOfficialGraph`. Build a minimal read-only environment preserving `PATH`, `HOME`, `USER`, `LANG`, `LC_ALL`, `TMPDIR`, and optional `GOPATH`/`GOMODCACHE`/`GOCACHE` while forcing `GOPROXY=off`, `GOSUMDB=off`, and `GOTOOLCHAIN=local` (preventing Go 1.21+ automatic toolchain downloads). Pass `-mod=readonly` directly on the CLI rather than overwriting `GOFLAGS`: invoke `[go_bin, "list", "-mod=readonly", "-e", "-deps", "-json=Dir,ImportPath,Imports,GoFiles,CgoFiles,IgnoredGoFiles,Standard,Module,Error", pattern]` with `timeout=timeout_sec`. When `(profile.repo_path / "go.work").is_file()` exists, run with `cwd=profile.repo_path` and `pattern="work"`; for each discovered `mod_dir` not covered by `go.work`, run with `cwd=mod_dir`, `pattern="./..."`, and `GOWORK=off`. Parse the concatenated JSON stream via `json.JSONDecoder().raw_decode`. For every decoded package object whose `Dir` lies inside `profile.repo_path`, compute `unit_id` (repo-relative POSIX directory, `"."` for repo root), map `import_path_to_unit[pkg["ImportPath"]] = unit_id` (covering `go.work` workspaces and local `replace` aliases via `-deps`), record `active_files_by_unit[unit_id]` as the union of `GoFiles` and `CgoFiles`, and record `ignored_files_by_unit[unit_id]` from `IgnoredGoFiles`. Also record `standard_packages` where `bool(pkg.get("Standard"))` is `True`. Treat a non-zero exit code OR decoding zero valid in-repo packages as a backend failure (raising `RuntimeError` in `official` mode or triggering fallback in `auto` mode).

Update `src/waltz_smell_audit/languages/go.py` (`GoAnalyzer.collect_and_parse`): always run `tree-sitter-go` for per-file `FunctionMetric` LOC, syntax errors, and `file_snapshots`. Dispatch on `profile.analyzer_backends.go`: `"treesitter"` keeps the existing `go.mod`-only classification (`backend_used="treesitter"`); `"auto"` and `"official"` call `collect_go_package_graph_official(...)`. When the official graph succeeds, resolve each file's parsed `ImportRef` against `graph.import_path_to_unit` first (falling back to existing `go.mod` module matching) while preserving exact per-file `lineno` and `quote` from `tree-sitter-go`. For any file listed in `graph.ignored_files_by_unit.get(unit_id)` (build-tag-excluded files, never `CgoFiles`), clear its `imports` in `FileIR` so build-tag-excluded files never inject false cycles, layer violations, or forbidden-import findings while still keeping their `file_snapshots` intact. Set `backend_used="official"`. On failure or missing `go`, raise `RuntimeError` in `official` mode or fall back cleanly to `backend_used="treesitter"` in `auto` mode.

Update `OPERATOR.md` to document `analyzer_backends` (`auto` default, `treesitter` for offline/untrusted repos, `official` for strict compiler-backed mode) and `stage0.backends` in JSON output.

Result and proof: Unit tests in `tests/languages/test_go_official.py` verify streaming `go list -mod=readonly -e -deps -json=...` parsing, `GOPROXY=off`/`GOSUMDB=off`/`GOTOOLCHAIN=local` env flags, `go.work` without root `go.mod`, local `replace` alias resolution via `-deps`, `CgoFiles` preservation, `IgnoredGoFiles` import suppression, `auto` fallback, `treesitter` zero-subprocess mode, and `official` strict failure. Live scan on a multi-package Go repository confirms `stage0.backends.go == "official"` and empty `git status --porcelain`.

## Concrete Steps

All commands run from the dedicated task worktree root (`<worktree-root>`). On a fresh task worktree without `.venv`, bootstrap the environment first using `uv sync --group dev`:

    uv sync --group dev
    .venv/bin/ruff check src tests
    .venv/bin/ruff format --check src tests
    .venv/bin/pytest -rs
    .venv/bin/waltz-smell-audit review --repo . --base master --arch-only --json

Live verification after M1 against a local TypeScript profile (using a scratch DB so live `audit.db` is untouched):

    .venv/bin/waltz-smell-audit scan --profile <ts-profile> --arch-only --db /tmp/ts-m1-check.db --json
    # Expect: "stage0": { ..., "backends": {"typescript": "official"} }, 0 false syntax-error findings

Live verification after M2 against a local Go profile (using a scratch DB):

    .venv/bin/waltz-smell-audit scan --profile <go-profile> --arch-only --db /tmp/go-m2-check.db --json
    # Expect: "stage0": { ..., "backends": {"go": "official"} }

## Validation and Acceptance

Acceptance requires four observable guarantees across both milestones. First, all existing 81+ tests must pass unchanged with zero regressions to direct `RepoProfile(...)` callers or v0.1/v0.2 `hermes-waltz` fingerprints. Second, Milestone 1 must prove `official`, `auto`, and `treesitter` modes in `tests/languages/test_ts_official.py` and demonstrate live on a TypeScript repository with `typescript` installed that `stage0.backends.typescript == "official"`, valid code produces zero false `syntax-error`s, and `git status --porcelain` stays empty. Third, Milestone 2 must prove `official`, `auto`, `treesitter`, `go.work`, local `replace`, `CgoFiles`, `IgnoredGoFiles`, and offline env flags (`GOPROXY=off`, `GOSUMDB=off`, `GOTOOLCHAIN=local`, CLI `-mod=readonly`) in `tests/languages/test_go_official.py` and demonstrate live on a multi-package Go repository that `stage0.backends.go == "official"` and `git status --porcelain` stays empty. Fourth, CI parity checks (`.venv/bin/ruff check src tests`, `.venv/bin/ruff format --check src tests`, and `.venv/bin/pytest -rs`) must exit `0` on Python 3.11 and 3.12.

## Idempotence and Recovery

All changes are additive and backward-compatible (`analyzer_backends` defaults to `auto`, `LanguageIR.backend_used` defaults to `"treesitter"`). Both official backends are strictly read-only on target repositories. If an official backend encounters an unexpected edge case in any repository, setting `analyzer_backends.<lang>: treesitter` in the repository profile immediately reverts to pure in-process `tree-sitter` analysis with zero code changes.

## Artifacts and Notes

Baseline before v0.3 (`master` at `37f8b12`):

    .venv/bin/pytest -rs   # 81 passed in 0.80s
    # Local TS 7.0.2 test repo (tree-sitter): 182 ts_files, 1 false syntax-error
    # Local Go 1.26.5 test repo (tree-sitter): 92 go_files, 0 syntax-errors

Milestone 1 verification (`feat/v03-m1-ts-official`):

    .venv/bin/ruff check src tests            # All checks passed!
    .venv/bin/ruff format --check src tests   # 45 files already formatted
    .venv/bin/pytest -rs                      # 98 passed in 0.86s (0 skipped)
    # self-dogfood review --repo . --base master --arch-only: blocking_count=0, advisory_count=0
    # Local TS 7.0.2 test repo (182 files): backends.typescript="official", 0 syntax-errors, clean git status

Milestone 2 verification (`feat/v03-m2-go-official`):

    .venv/bin/ruff check src tests            # All checks passed!
    .venv/bin/ruff format --check src tests   # 47 files already formatted
    .venv/bin/pytest -rs                      # 108 passed in 1.04s (0 skipped)
    # self-dogfood review --repo . --base master --arch-only: blocking_count=0, advisory_count=0
    # Local Go 1.26.5 test repo (92 files): backends.go="official", clean git status

Update this section with concise transcripts as each milestone completes.

## Interfaces and Dependencies

No new Python third-party dependencies are required (`PyYAML`, `tree-sitter`, `tree-sitter-go`, `tree-sitter-typescript` remain unchanged). Optional runtime tools used only when present: `node` + target `typescript` (classic <= 6.x or 7.x `typescript/unstable/sync`) in M1, and `go` in M2.

In `src/waltz_smell_audit/profile.py`, add:

    VALID_ANALYZER_BACKENDS = ("auto", "treesitter", "official")

    @dataclass(frozen=True)
    class AnalyzerBackendConfig:
        typescript: str = "auto"
        go: str = "auto"
        timeout_sec: int = 30

    # Appended to RepoProfile after review_skills:
    # analyzer_backends: AnalyzerBackendConfig = field(default_factory=AnalyzerBackendConfig)

In `src/waltz_smell_audit/languages/base.py`, extend `LanguageIR` with a trailing defaulted field:

    backend_used: str = "treesitter"

In `src/waltz_smell_audit/languages/ts_official.py`, define:

    def find_node_binary() -> str | None: ...
    def is_ts_official_available(profile: RepoProfile) -> bool: ...
    def extract_typescript_ir_official(
        profile: RepoProfile, files: list[Path], timeout_sec: int = 30
    ) -> LanguageIR: ...

In `src/waltz_smell_audit/languages/go_official.py`, define:

    @dataclass(frozen=True)
    class GoOfficialGraph:
        import_path_to_unit: dict[str, str]
        active_files_by_unit: dict[str, frozenset[str]]
        ignored_files_by_unit: dict[str, frozenset[str]]
        standard_packages: frozenset[str]

    def find_go_binary() -> str | None: ...
    def collect_go_package_graph_official(
        profile: RepoProfile, mod_dirs: list[Path], timeout_sec: int = 30
    ) -> GoOfficialGraph: ...

---

Revision note (2027-01-01): Incorporated live-verified advisor review findings — added TS 7.x (`typescript/unstable/sync` + `tsgo --api`) alongside classic TS <= 6.x support, handled ambient `.d.ts` `declare module` resolution as `external_pkg`, added `GOTOOLCHAIN=local` + `-mod=readonly` + `-deps` + `go.work` `work` pattern + `CgoFiles`/`IgnoredGoFiles` handling for Go, added hoisted `node_modules` `createRequire` search, tightened AST parity rules (`export { type T }`, `import defer`, `getStart(sf)`), and smoothed `Plan of Work` into prose-first paragraphs.
