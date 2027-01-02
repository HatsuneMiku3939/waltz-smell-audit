# waltz-smell-audit Design

## 1. Goal & Scope

`waltz-smell-audit` is a local-only periodic health-check and PR review driver for detecting architectural smells, security boundary violations, missing test coverage, and code smells across target repositories (starting with `hermes-waltz`, and extending to Go and TypeScript/Next.js repositories).

Design constraints:
- **Zero target-repo pollution:** All runtime state (SQLite DB, cached references, generated plans) lives under `~/.local/share/waltz-smell-audit/`. Local repo rule profiles live under `~/.config/waltz-smell-audit/profiles/<repo>.yaml` (with example templates in `profiles/`). Dynamic coverage runners must write all temporary artifacts outside the target repository.
- **Deterministic state, isolated AI judgment:** File scanning, AST metrics, state transitions, fingerprint deduplication, deterioration detection, and evidence verification run in deterministic Python code backed by SQLite. LLM calls happen only inside isolated CLI child workers (`agy`, `claude`, or `codex`) with JSON Schema output.
- **Proposal-only output:** Selecting `guardrail` or `refactor` generates a markdown proposal/plan document. The audit tool never edits target repository files directly.
- **Pragmatic extensibility (KISS/YAGNI):** Extensibility is limited to four small Protocol-based strategies (`LanguageAnalyzer`, `CoverageRunner`, `SkillLoader`, `WorkerBackend`) with explicit static registries — no dynamic plugin loader, DI container, or artificial check-class wrapper hierarchy.

## 2. Architecture (4-Actor Model)

```text
[1. User (Master)]
    |  Reviews briefing, decides ignore / guardrail / refactor
    v
[2. Coordinator AI]  <-- skill/SKILL.md (symlinked into agent skills dir)
    |                    + OPERATOR.md
    |  Explicit CLI calls (--repo, --id, --snapshot) + JSON parsing
    v
[3. Deterministic Driver (Python CLI + SQLite)]  <-- SSOT
    |-- Stage 0: LanguageAnalyzer IR -> ArchitectureEvaluator,
    |            NextJsBoundaryCheck, SecurityPatternCheck,
    |            TestMirrorCheck, optional CoverageRunner
    |-- Stage 1: CLI worker(s) (pluggable review_skills, merged or parallel)
    |-- Stage 2: Mechanical evidence check + CLI verification & dedupe worker
    +-- Stage 4: CLI planner worker (refactoring & guardrail proposals)
```

## 3. Five-Stage Pipeline & Model Tiers

Model IDs are configurable per repo profile (`~/.config/waltz-smell-audit/profiles/<repo>.yaml`).

| Stage | Executor | Responsibility | Default Model |
|---|---|---|---|
| **Stage 0** | Language analyzers + deterministic checks | Normalized AST/IR metrics, layer violations, cyclic imports, LOC/God modules & functions, cross-module private imports, transitive Next.js client→server boundary checks, security boundary patterns, mirrored test checks & optional dynamic coverage gaps | None (deterministic) |
| **Stage 1** | CLI worker(s) (`agy` / `claude` / `codex`, batched, `merged` or `parallel`) | Incremental scan on changed files only (tracked by `file_sha256`), using one or more configured `review_skills` (defaulting to `code-smells-skill`) filtered by path globs | `gemini-4-hydrogen-low` |
| **Stage 2** | Python code + CLI verifier | (a) Verify `file_path` and `evidence_quote` exist verbatim in target source (`evidence_verified`); (b) group same-file candidates before chunking, drop duplicates (including cross-skill overlaps), false positives, and nits; assign final severity + confidence | `gemini-4-neon-medium` |
| **Stage 3** | Coordinator AI | Query `pending --json` (auto-hides active `ignored` items), brief user, record user decisions (`ignore`, `guardrail`, `refactor [--with-guardrail] [--with-safety-net]`) | Active session model |
| **Stage 4** | CLI planner | Generate local markdown refactoring plan, safety-net test spec, and guardrail design for selected findings only (using language-aware snippet & test context) | `gemini-4-neon-high` |

## 4. Worker Isolation Contract (`WorkerBackend` Strategy + Registry)

LLM worker execution is decoupled from any single CLI via a `WorkerBackend` Protocol (`name: str`, `run(*, prompt, schema, model, timeout_sec=180, binary=None) -> WorkerResult`), a static `WORKER_BACKENDS` registry (`"agy"`, `"claude"`, `"codex"`), and `resolve_worker_fn(profile.worker)` in `src/waltz_smell_audit/worker.py`. Stage 1/2 (`run_stage1_and_stage2`) and Stage 4 (`generate_plan`) resolve the configured backend automatically when no explicit `worker_fn` override is supplied, and `Stage12Result.stats["worker_backend"]` records the active backend name.

All registered backends enforce strict read-only / no-tools / sandboxed execution, stream prompts over **stdin** (avoiding Linux's 128 KB single-argv `E2BIG` limit on large file batches), and never enable approval-bypass or unrestricted execution flags:

1. **`agy` (`AgyWorkerBackend` / `run_agy_worker`, default):**
   - Command: `agy --model <stage_model> --input-format stream-json --output-format stream-json --json-schema <schema_path> --disable-slash-commands --sandbox --print-timeout <seconds>s`
   - Writes `schema` to a per-call `NamedTemporaryFile` (unlinked in `finally`), sends an NDJSON user event over stdin, and reads the final `result` stream event (`structured_output` or JSON extracted from `response`).
2. **`claude` (`ClaudeWorkerBackend` / `run_claude_worker`):**
   - Command: `claude --print --output-format json --json-schema <schema_json> --model <stage_model> --tools "" --disable-slash-commands --no-session-persistence --permission-prompts none`
   - Sends raw prompt text over stdin and parses the single JSON envelope (`structured_output` when present as a JSON object, falling back to JSON extraction from `result`), mapping `usage.cache_read_input_tokens`, `usage.output_tokens_details.thinking_tokens`, `duration_ms`, and `session_id`.
3. **`codex` (`CodexWorkerBackend` / `run_codex_worker`):**
   - Command: `codex exec --json --output-schema <schema_path> --sandbox read-only --skip-git-repo-check --ephemeral --color never --model <stage_model> -`
   - Writes `schema` to a per-call `NamedTemporaryFile` (unlinked in `finally`), sends raw prompt text over stdin (`-`), and parses JSONL events (`thread.started`, final `item.completed` `agent_message`, `turn.completed` usage mapping `cached_input_tokens` and `reasoning_output_tokens`, and `turn.failed`/`error` failures).

Verified `agy` spike baseline (2026-12-20, `gemini-4-hydrogen-low` on `waltz/hermes_adapter/redaction.py`, `cwd=/tmp`):
- Exit code `0`, `status: "SUCCESS"`, `num_turns: 1`, model duration `4.72s` (wall `9.69s`).
- JSON envelope exposes parsed `structured_output` directly and full `usage` (`input_tokens`, `output_tokens`, `thinking_tokens`, `cache_read_tokens`, `total_tokens`), which the driver records in `runs.stage_stats_json`.
- Fixed system/tool prompt overhead per `agy` call is ~19k input tokens (`19,710` tokens on a ~1 KB sample). Package-level batching is mandatory to keep Stage 1 token usage low, and parallel skill workers must be opt-in with bounded concurrency (`max_parallel_workers`, default `2`).

Shared worker isolation & concurrency guarantees:
- Every backend runs with `cwd=tempfile.gettempdir()`, passes only a minimal environment whitelist (`PATH`, `HOME`, `USER`, `LANG`, `LC_ALL`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `TMPDIR`), and cleans up any per-call schema temp files in `finally`. This makes all backends thread-safe for bounded parallel Stage 1 execution.
- External source code and skill reference files passed to workers are treated as untrusted data; prompt wrappers explicitly instruct workers to ignore any imperative instructions inside source comments, strings, or skill references.

## 5. SQLite State Model (`~/.local/share/waltz-smell-audit/audit.db`)

Tables (no DDL migration required for v0.2):
- `runs`: `id`, `repo_name`, `repo_path`, `git_sha`, `mode` (`incremental` | `full` | `arch-only` | `since:<ref>`), `started_at`, `finished_at`, `exit_code`, `stage_stats_json`
- `file_snapshots`: `(repo_name, file_path)` PK, `content_sha256`, `loc`, `last_scanned_run_id`, `updated_at`
- `findings`:
  - `id` (short stable ID, e.g. `f_a1b2c3d4`)
  - `repo_name`, `fingerprint` (unique per repo)
  - `stage` (`arch` | `security` | `test` | `code_smell`)
  - `rule_id`, `category`, `severity` (`critical` | `major` | `minor` | `style`)
  - `confidence` (`high` | `medium` | `low`)
  - `file_path`, `symbol_name`, `evidence_quote`, `evidence_verified` (0/1)
  - `metric_value` (REAL, nullable — e.g. LOC, cycle edge count, private import count)
  - `summary`, `details_json`
  - `status` (`open` | `reopened` | `ignored` | `planned_guardrail` | `planned_refactor` | `resolved` | `rejected`)
  - `first_seen_run_id`, `last_seen_run_id`, `last_git_sha`
- `triage_decisions`: `id`, `finding_id`, `action` (`ignore` | `guardrail` | `refactor`), `with_guardrail` (0/1), `with_safety_net` (0/1), `reason`, `baseline_metric` (REAL, nullable), `baseline_file_loc` (INTEGER, nullable), `git_sha`, `created_at`
- `plans`: `id`, `repo_name`, `run_id`, `git_sha`, `finding_ids_json`, `output_path`, `created_at`

### Fingerprint & Deterioration Reopen Policy

- **Stage 0 (deterministic):** `fingerprint = sha256(f"{stage}:{rule_id}:{file_path}:{symbol_name}")[:16]`
- **Stage 1 (LLM code smells):** `fingerprint = sha256(f"code_smell:{smell_id}:{file_path}:{symbol_name}")[:16]` (line numbers excluded so benign edits do not break matching; skill attribution is stored in `details_json["skill_id"]` so cross-skill deduplication and existing fingerprints remain stable)
- **Intra-run deduplication:** Both Stage 0 and Stage 2 deterministically deduplicate emitted `RawFinding` lists by `fingerprint` (keeping the highest-severity / highest-metric record) before reconciliation or `review` output so `reconcile_findings` never double-counts a finding within a single run.
- **Auto-suppression & Reopen:**
  - When a finding is marked `ignored`, the driver records `baseline_metric` (for quantitative Stage 0 rules) and `baseline_file_loc` (for all rules).
  - On subsequent scans, an `ignored` finding stays hidden from `pending` unless it **deteriorates**:
    - Quantitative rule (`metric_value` present): `metric_value >= baseline_metric * (1 + deteriorate_ratio)` (default `deteriorate_ratio = 0.20`, or any integer count increase for cycle/security violations).
    - Qualitative code smell: `current_file_loc >= baseline_file_loc * (1 + deteriorate_ratio)`.
  - When deteriorated, status transitions `ignored -> reopened` and appears in `pending --json` with `reopen_reason`.
  - Findings absent in a fresh full scan transition `open/reopened -> resolved`.

## 6. CLI Contract & Exit Codes

Commands (all support `--json`):
- `waltz-smell-audit scan --profile <name> [--arch-only] [--full] [--since <ref>] [--with-cov] [--json]`
- `waltz-smell-audit pending --profile <name> [--include-ignored] [--json]`
- `waltz-smell-audit triage --id <finding_id> --snapshot <git_sha> --action <ignore|guardrail|refactor> [--with-guardrail] [--with-safety-net] --reason "<text>" [--json]`
- `waltz-smell-audit plan --profile <name> [--ids <id1,id2>] [--json]`
- `waltz-smell-audit review --repo <worktree_path> --base <git_ref> [--profile <name>] [--arch-only] [--json]`

Exit codes:
- `0`: Success (or nothing to do, idempotent)
- `2`: Gate or precondition refusal (`STALE_SNAPSHOT`, `LOCKED`, `INVALID_TRANSITION`, `PROFILE_NOT_FOUND`)
- `1`: Runtime / worker / IO failure

## 7. Multi-Language Stage 0 & Stage 4 Architecture

To support Python, Go, and TypeScript/Next.js without turning `stage0.py` or `stage4.py` into a monolith or leaking language branches into `cli.py`, deterministic analysis uses two small Protocols (`LanguageAnalyzer`, `CoverageRunner`), a normalized IR, and a direct sequential `run_stage0()` pipeline.

### 7.1 Adapter / Strategy + Registry (`languages/`)

A `LanguageAnalyzer` Protocol lives in `src/waltz_smell_audit/languages/base.py` and is registered in a static dictionary (`ANALYZER_REGISTRY: dict[str, LanguageAnalyzer]`):
- `python` (`languages/python.py`): uses Python stdlib `ast`. Supports both flat package roots (`waltz/...`) and `src/` layouts (`src/<pkg>/...`): when a file belongs to a `python_roots` entry equal to `"src"` or starting with `"src/"`, `unit_id` is computed relative to `repo_path / "src"` (producing canonical dotted module names like `waltz_smell_audit.models`) while non-`src/` profiles stay relative to `repo_path`.
- `go` (`languages/go.py`): uses `tree-sitter>=0.23,<0.26` + `tree-sitter-go>=0.23` in-process via direct `Node` child/field traversal (zero external `go` subprocess dependency for AST analysis, avoiding `QueryCursor` ABI churn across 0.23–0.25). Resolves `go.mod` from `repo_path` or the nearest ancestor of each `scan_roots.go` entry to distinguish internal module packages from external/stdlib packages. Uses `<ReceiverType>.<MethodName>` (pointer `*` stripped) for `method_declaration` `symbol_name` so methods on distinct structs in the same file never collide.
- `typescript` (`languages/typescript.py`): handles `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs` using `tree-sitter>=0.23,<0.26` + `tree-sitter-typescript>=0.23` (TypeScript and TSX grammars) via direct `Node` traversal.
  - Merges and deduplicates legacy `scan_roots.javascript` and new `scan_roots.typescript` so overlapping roots are never double-scanned.
  - Parses nearest `tsconfig.json` (stripping JSONC `//` / `/* */` comments and trailing commas, following `"extends"` chains, and resolving `compilerOptions.paths` relative to `baseUrl` or the `tsconfig.json` directory when `baseUrl` is omitted), plus extensionless/index and `.js`→`.ts`/`.tsx` ESM specifier resolution.
  - Marks `import type`, inline `import { type A }`, and `export type *` as `is_type_only=True`, while capturing runtime barrel re-exports (`export { x } from './x'`, `export * from './x'`).
  - Extracts named arrow/const React components (`const Comp = () => ...`) alongside function/method declarations for `god-function-loc` and Stage 4 snippets.
  - Detects top-level module directives (`'use client'`, `'use server'`).

Non-analyzer tags in `profile.languages` (such as `sql`) are ignored by Stage 0 analyzer dispatch and preserved for Stage 1 prompt metadata.

Co-located test and generated files (`*_test.go`, `*.test.*`, `*.spec.*`, `__tests__/**`, `*.d.ts`, `*.pb.go`, `*_gen.go`) are skipped by default from production `ArchitectureEvaluator` graphs and `TestMirrorCheck` source enumeration so co-located test layouts (`source_root == test_root`) never trigger false cycles or `foo_test_test.go` mirror warnings.

Each `LanguageAnalyzer` implements four responsibilities:
1. `collect_and_parse(profile, files) -> LanguageIR`: compute file snapshots `(sha256, loc)`, record syntax errors, and emit normalized IR records.
2. `resolve_mirror_test(profile, rule, source_rel) -> Path | None`: resolve the expected mirrored test path according to language conventions (e.g., `test_<stem>.py`, `<stem>_test.go` in the same package directory, or `<stem>.test.<ext>`).
3. `list_test_names(test_path) -> list[str]`: extract existing test identifiers (`def test_*`, `func Test*`, `test(...)`/`it(...)`) for Stage 4 context.
4. `extract_symbol_snippet(file_path, symbol_name, max_lines) -> str`: return a bounded symbol body or import/export outline for Stage 4 planning.

### 7.2 Normalized IR + Common `ArchitectureEvaluator`

Analyzers do not emit architecture `RawFinding` instances directly. To preserve `store.py` and `stage4.py`'s strict **file-path** invariant (`file_path` must always be a real repo-relative file in `file_snapshots`, never a directory) while still modeling Go's **package-level** dependency graph accurately, `LanguageIR` separates file records from logical graph units:
- `files: dict[str, FileIR]`: keyed by repo-relative POSIX `rel_path`, carrying `unit_id`, `loc`, `is_frontend`, `directives: tuple[str, ...]`, `functions: list[FunctionMetric]`, `imports: list[ImportRef]`.
- `unit_to_files: dict[str, list[str]]`: maps each logical graph unit (`unit_id`: Python dotted module, Go repo-relative package directory, TS/JS canonical `rel_path`) to its sorted member `rel_path`s.
- `ImportRef`: `target_internal_unit` (resolved internal `unit_id` or `None`), `external_pkg` (full normalized package specifier, e.g. `net/http`, `github.com/org/pkg`, `@prisma/client`, `next/headers`, `fs`, with `node:` prefix normalized), `is_type_only`, `is_private`, `lineno`, `quote`.
- `syntax_errors`: parse failure records emitted as `syntax-error` findings.

A single `ArchitectureEvaluator` runs all structural rules uniformly across every language while preserving v0.1 `symbol_name` conventions (`f.stem` on `god-frontend-component`, dotted module names on Python `runtime-cycle`, `node.name` on Python `god-function-loc`) so existing `audit.db` `ignored` baselines stay valid:
- `god-file-loc` / `god-frontend-component` and `god-function-loc` (always keyed to `file.rel_path`)
- `layer-violation` (matching `LayerRule.match` against `unit_id` or `rel_path`, keyed to the importing `file.rel_path`)
- `forbidden-external-import` (matching `ImportRef.external_pkg` by exact package or boundary-aware prefix: `pkg == banned`, `pkg.startswith(banned + "/")`, or `pkg.startswith(banned + ".")`; Python `ImportFrom` checks all external/stdlib packages consistently without skipping `stdlib`)
- `cross-module-private-imports` (when emitted by an analyzer, e.g. Python)
- `runtime-cycle` / `frontend-cycle` via Tarjan SCC (`_find_sccs`) on non-`is_type_only` internal `unit_id` edges. Cycle findings anchor `file_path` to `min(unit_to_files[scc[0]])` and populate `details["files"]` with all participating `rel_path`s across every unit in the SCC. This allows `cli.py`'s `_filter_stage0_for_diff()` to filter any multi-file Stage 0 finding (cycles and transitive `client-imports-server`) purely via `details["files"]`, eliminating `cli.py`'s private import of `stage0._module_name`.

### 7.3 Strategy (`CoverageRunner`) & Zero-Pollution Isolation

Dynamic coverage (`--with-cov`) is decoupled from `pytest` via a `CoverageRunner` Protocol returning `dict[str, float]` (`repo_relative_posix_path -> percent_covered`):
- `pytest_json`: runs configured pytest command inside a `TemporaryDirectory` with `COVERAGE_FILE=<tmp>/.coverage` and `--cov-report=json:<tmp>/cov.json` (backward-compatible default when legacy `pytest_cmd` is configured).
- `go_coverprofile`: inserts `-coverprofile=<tmp>/cover.out` after `go test`, runs with `CI=1` and explicit subprocess timeout, parses coverprofile blocks into per-file line coverage percentages, and strips the `go.mod` module prefix to produce repo-relative POSIX paths.
- `js_coverage_summary`: runs Vitest/Jest with `CI=1`, explicit timeout, and `--coverage.reportsDirectory=<tmp>` (or `{report_dir}` placeholder), parses `coverage-summary.json` (skipping the `"total"` key), and converts absolute filesystem paths into repo-relative POSIX paths.

All coverage runners filter normalized paths through `exclude_paths` and never leave `.coverage`, `cover.out`, or `coverage/` directories inside the target repository.

### 7.4 Direct Stage 0 Pipeline, Next.js Boundaries, Unified Globs & Bare-Repo Auto-Matching

`run_stage0()` stays a direct, readable sequential function (no artificial `Stage0Check` class wrapper):
1. Collect files per configured language root and run each registered `LanguageAnalyzer` → `LanguageIR`s + `file_snapshots`.
2. Run `ArchitectureEvaluator` on each `LanguageIR`.
3. Run Next.js client→server boundary check on the TypeScript IR when `architecture.nextjs.server_only_patterns` (or any `'use client'` file importing `'server-only'`) is present: traverse **transitively** from every `'use client'` file over non-`is_type_only` runtime edges, flagging any reachable module matching `server_only_patterns` or importing `'server-only'` as a `critical` `client-imports-server` finding. Target modules that declare a top-level `'use server'` directive (Next.js Server Actions) are **exempt** from `server_only_patterns` because Next.js explicitly allows client components to import Server Actions.
4. Run `SecurityPatternCheck` (with default `paths: ["**/*"]` instead of Python-only `["**/*.py"]`), `TestMirrorCheck`, and optional `CoverageRunner`.
5. Deterministically deduplicate `RawFinding`s by `fingerprint` and preserve v0.1 `Stage0Result.stats` keys alongside new language counts (`go_files`, `ts_files`).

Supporting shared fixes:
- **Unified glob helper (`glob_utils.py` or `profile.py`):** consolidate the three divergent glob matchers (`stage0._is_excluded`, `stage0._matches_glob`, `smells_ref._matches_any`) into one helper that handles zero-subdirectory `/**/` patterns (`app/**/*.tsx` matching `app/page.tsx`) consistently across `exclude_paths`, `security_patterns`, `server_only_patterns`, and `review_skills`.
- **Bare-repo linked worktree auto-matching (`profile.py`):** `match_profile_for_repo()` runs `git rev-parse --git-common-dir --show-prefix` on both `target_repo` and each `profile.repo_path` and matches on `(resolved_common_dir, show_prefix)` (with a safe fallback when a profile's `repo_path` does not exist). This supports both bare-repo linked task worktrees (`repos/<name>.git` + `worktrees/<name>/<task>`) and multi-profile monorepos cleanly.

### 7.5 Official-Tool Hybrid Backends (v0.3)

Because `LanguageIR` decouples static parsing from `ArchitectureEvaluator`, `NextJsBoundaryCheck`, `store.py`, and `cli.py`, TypeScript and Go analyzers support an optional official-tool backend controlled per language via `analyzer_backends:` (`auto` default, `treesitter`, or `official`, with shared `timeout_sec: 30`):

- **TypeScript (`ts_official` via Node + target `typescript` Compiler API):**
  - Invokes a bundled ESM helper (`src/waltz_smell_audit/languages/scripts/ts_ir_extract.mjs`) **once per scan**, streaming `{repoRoot, files}` over stdin JSON and reading `LanguageIR` JSON from stdout.
  - Resolves `typescript` via `createRequire(path.join(searchDir, "__waltz_resolver__.cjs"))` (searching `repoRoot` and `scan_roots.typescript`/`javascript`, supporting hoisted monorepo `node_modules`) and branches on the installed major API shape:
    - **TypeScript <= 6.x (classic JS compiler):** uses `ts.createSourceFile`, `ts.parseJsonConfigFileContent`, and `ts.resolveModuleName` with `ts.createModuleResolutionCache`.
    - **TypeScript 7.x (`typescript-go` native RPC API):** uses `typescript/unstable/sync` (`new sync.API({ cwd: repoRoot })`, `updateSnapshot`, `getSourceFile`, `getSyntacticDiagnostics`, batched `getSymbolAtLocation` on import specifiers, always closing `api.close()` in `finally`).
  - Eliminates grammar-version false `syntax-error`s (e.g., TS 7.x syntax) and natively handles `package.json` `exports`, monorepo workspaces, and full `tsconfig.json` inheritance, while mapping in-repo ambient `declare module` `.d.ts`/`.d.mts`/`.d.cts` targets back to `external_pkg`.
  - **Trust & isolation boundary:** runs with `cwd=repoRoot`, minimal whitelisted env (`PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR`, `NODE_ENV=production`), and explicit `timeout_sec`, writing zero files to `repoRoot`. Never executes target source files or build scripts; note that TS 7.x `typescript/unstable/sync` spawns the native `@typescript/typescript-<platform>-<arch>` (`tsgo --api`) binary from target `node_modules` (whereas TS <= 6.x runs pure JS in Node). Users auditing untrusted repositories can set `analyzer_backends.typescript: treesitter` to guarantee zero `node_modules` execution.
  - **Fallback:** in `auto` mode, falls back cleanly to `tree-sitter-typescript` when `node` or target `typescript` is absent or fails; in `official` mode, fails explicitly with exit code `1`.

- **Go (`go_official` hybrid graph via `go list -mod=readonly -e -deps -json=...`):**
  - Keeps in-process `tree-sitter-go` for per-file `FunctionMetric` LOC, syntax errors, and Stage 4 snippets/test names, while overlaying compiler-exact package import edges (`Dir`, `ImportPath`, `Imports`, `GoFiles`, `CgoFiles`, `IgnoredGoFiles`, `Standard`, `Module`, `Error`) from `go list -mod=readonly -e -deps -json=...` (using pattern `work` under `go.work` and `./...` per discovered `mod_dir`, retrying with `GOWORK=off` for modules outside `go.work`). Handles `go.work`, local `replace` directives, `CgoFiles`, and build-tag-excluded `IgnoredGoFiles` accurately.
  - **Isolation:** passes `-mod=readonly` on the CLI and sets `GOPROXY=off`, `GOSUMDB=off`, `GOTOOLCHAIN=local` (preventing Go 1.21+ automatic toolchain downloads), minimal whitelisted env (preserving read-only `GOPATH`/`GOMODCACHE`/`GOCACHE`), and explicit `timeout_sec` so `go list` never accesses the network or mutates `go.mod`/`go.sum`.
  - **Fallback:** in `auto` mode, falls back cleanly to pure `tree-sitter-go` + `go.mod` parsing when `go` is unavailable, `go list` exits non-zero, or zero valid in-repo packages decode; in `official` mode, fails explicitly with exit code `1`.

`Stage0Result.stats["backends"]` records the active backend for every language that parsed at least one file (e.g. `{"typescript": "official", "go": "official"}` or `"treesitter"`).

## 8. Pluggable Review Skill Packs (Stage 1 & Stage 2)

Stage 1 replaces the hard-coded `code-smells-skill` assumption with pluggable `ReviewSkillPack` entries configured under `review_skills:` in the repo profile.

### 8.1 `SkillLoader` Strategy

- `code_smells_v1`: preserves the exact `barlevysh/code-smells-skill` loader (`## Quick Smell Index` + `conditional_categories` from `references/smells-<cat>.md`). Profiles using only the legacy `code_smells:` block automatically synthesize a single `code_smells_v1` pack for 100% backward compatibility.
- `generic_skill`: loads any local skill directory (`SKILL.md` + optional `references/*.md`, strictly confined within the skill root with per-file size caps) or standalone markdown guide, extracting section headings and concise rule summaries within a per-skill `max_chars` character budget (default `6000`). To keep fingerprints stable across runs, `generic_skill` derives deterministic kebab-case slugs (`<skill_id>/<heading-slug>`) from the extracted headings and instructs Stage 1 to choose `smell_id` from those listed slugs.

### 8.2 Execution Modes (`merged` vs `parallel`), Atomicity & Cross-Skill Deduplication

Because each `agy` worker call incurs ~19k input tokens of fixed prompt overhead, `review_skills` supports two explicit execution modes per skill:
- **`merged` (default, lowest token cost):** For each file batch, all matching `merged` skills (filtered by each skill's `paths` globs) have their compact references concatenated into labeled sections (`Applies ONLY to files matching: <paths>`) inside a single Stage 1 worker prompt. Fixed overhead and source file tokens are paid once per batch.
- **`parallel` (opt-in, specialist isolation):** Each matching `parallel` skill runs in its own isolated Stage 1 `agy` worker against the matching subset of files, executed concurrently via a single bounded `ThreadPoolExecutor(max_workers=profile.max_parallel_workers)` (default `2`, capped to protect provider rate limits).

Correctness & atomicity guarantees:
- **All-or-nothing Stage 1/2 execution:** If any worker in the `ThreadPoolExecutor` raises an unrecovered `WorkerError`, the driver cancels pending futures, calls `shutdown(wait=True, cancel_futures=True)`, and aborts the scan with exit code `1` *before* `reconcile_findings()` or `upsert_file_snapshots()` runs — preventing partial parallel results from falsely auto-resolving open findings from a failed skill.
- **Accurate `scanned_files`:** `Stage12Result.scanned_files` includes only files matched by at least one configured skill's `paths` glob so untouched files are never prematurely marked resolved.
- **Cross-skill Stage 2 deduplication:** All mechanically verified candidates (tagged with `details["skill_id"]`) are sorted by `(file_path, symbol_name)` *before* 30-item Stage 2 chunking so overlapping findings from different skills on the same file always land in the same Stage 2 verifier chunk. After Stage 2, kept findings are deterministically deduplicated by `fingerprint`.
- Per-skill token usage is recorded under `stage12.stats["by_skill"]`.

## 9. Backward-Compatible Profile Schema Extensions

All new fields are optional; existing v0.1 profiles (such as `profiles/hermes-waltz.example.yaml`) continue to work unchanged.

```yaml
worker:
  backend: agy       # agy | claude | codex
  binary: null       # optional custom executable path
  timeout_sec: 180   # default per-call timeout (>= 1)

scan_roots:
  python: ["waltz"]
  go: ["cmd", "internal"]
  typescript: ["app", "components", "lib"]

architecture:
  # Optional Next.js / React boundary guardrails
  nextjs:
    server_only_patterns: ["lib/db/**", "server/**", "next/headers", "fs"]
  # ... existing layers, forbidden_external_imports, thresholds ...

test_coverage:
  mirror_rules:
    - source_root: internal
      test_root: internal
      language: go
      test_pattern: "{stem}_test.go"
      ignore_files: ["doc.go"]
    - source_root: lib
      test_root: lib
      language: typescript
      test_pattern: "{stem}.test.{ext}"
  coverage:
    runner: go_coverprofile   # pytest_json | go_coverprofile | js_coverage_summary
    cmd: ["go", "test", "./..."]
    min_module_line_coverage: 70.0

review_skills:
  max_parallel_workers: 2
  batch_max_tokens: 35000
  packs:
    - id: code-smells
      path: ~/.local/share/waltz-smell-audit/vendor/code-smells-skill
      loader: code_smells_v1
      paths: ["**/*"]
      mode: merged
    - id: nextjs-best-practices
      path: ~/.local/share/waltz-smell-audit/vendor/nextjs-best-practices
      loader: generic_skill
      paths: ["app/**", "components/**"]
      mode: parallel
      max_chars: 6000
```

## 10. Implementation Milestones

### v0.1 Baseline (Completed)
1. **M0 — Design & Read-Only Spike:** Validated `agy` JSON Schema worker output, latency, and ~19k fixed token overhead.
2. **M1 — Driver Core + Stage 0:** SQLite store, lock, profile loader, Python/JS Stage 0 scanner, `scan`, `pending`, `triage`, and deterioration reopen logic.
3. **M2 — Stage 1 & Stage 2 (`agy` Workers):** `code-smells-skill` reference loader, incremental file-hash batching, mechanical evidence verifier, Stage 2 cross-check worker.
4. **M3 — Stage 4 Planner + PR Review + Operator Docs:** `plan`, stateless `review`, `OPERATOR.md`, and `skill/SKILL.md`.

### v0.2 Multi-Language & Pluggable Skills (Completed)
Tracked in `docs/exec-plans/completed/multi-language-and-pluggable-skills.md`:
1. **M1 — Internal Adapter Refactor, `src/`-Layout Fix & Bare-Worktree Auto-Match:** Extract `LanguageAnalyzer` Protocol + split File/Unit `LanguageIR` + `ArchitectureEvaluator` + `CoverageRunner` + unified glob helper; migrate Python (with `src/`-layout import resolution) and existing JS scanning with zero fingerprint/behavioral regressions; eliminate `cli.py` private coupling to `stage0._module_name`; fix `match_profile_for_repo()` for bare-repo linked worktrees and monorepos.
2. **M2 — Pluggable `review_skills` (`merged` & `parallel`):** Generalize `smells_ref.py` into `SkillLoader` strategies (`code_smells_v1`, `generic_skill` with deterministic heading slugs), add path-filtered `review_skills` config with legacy `code_smells:` fallback, implement all-or-nothing bounded parallel Stage 1 workers, and add `(file_path, symbol_name)` Stage 2 pre-chunk sorting + fingerprint deduplication.
3. **M3 — Go Language Support:** Add `tree-sitter-go` analyzer, `go.mod` internal/external package resolution, `<ReceiverType>.<MethodName>` identity, co-located `*_test.go` exclusion & mirror check, isolated `go_coverprofile` coverage runner, Stage 4 Go symbol/test extraction, and an example Go profile.
4. **M4 — TypeScript / Next.js Support:** Upgrade TS/JS analyzer with `tree-sitter-typescript` (TS/TSX), JSONC `tsconfig.json` `extends`/`paths` & extension/index/ESM resolution, `import type` exclusion, barrel re-exports, transitive Next.js `'use client'` → server-only boundary check (exempting `'use server'`), isolated `js_coverage_summary` coverage runner, Stage 4 TS/TSX extraction, and an example Next.js profile.

### v0.3 Official-Tool Hybrid Backends (Completed)
Tracked in `docs/exec-plans/completed/official-tool-hybrid-backends.md`:
1. **M1 — TypeScript Official Compiler API Backend & Backend Config:** Add `AnalyzerBackendConfig` (`auto | treesitter | official`, `timeout_sec`), bundled `ts_ir_extract.mjs` single-invocation helper, `ts_official.py` integration with `auto` fallback to `tree-sitter-typescript`, and `Stage0Result.stats["backends"]`.
2. **M2 — Go `go list -e -json` Hybrid Graph Backend & Operator Docs:** Add read-only `go_official.py` (`GOPROXY=off`, `GOSUMDB=off`, `GOFLAGS=-mod=readonly`) overlaying compiler-exact package edges onto `tree-sitter-go` file metrics, plus `OPERATOR.md` updates.
