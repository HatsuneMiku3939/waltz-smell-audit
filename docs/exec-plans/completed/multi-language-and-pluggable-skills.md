# Multi-Language (Go, TypeScript/Next.js) and Pluggable Review Skills Extension for waltz-smell-audit

This ExecPlan is a living document. The sections `Progress`, `Surprises & Discoveries`, `Decision Log`, and `Outcomes & Retrospective` must be kept up to date as work proceeds.

This plan is maintained in accordance with the workspace `PLANS.md` rules (self-contained, prose-first, verifiable milestones, explicit file paths and interfaces, and living tracking sections).

## Purpose / Big Picture

After completing this plan, `waltz-smell-audit` can audit Go repositories and TypeScript/Next.js repositories with the same deterministic architecture, security boundary, mirrored-test, and dynamic coverage guarantees it already provides for Python, while allowing each repository profile to swap or combine multiple Stage 1 LLM review skill packs in either low-cost `merged` mode or specialist `parallel` mode. Existing Python profiles such as `hermes-waltz` and existing SQLite `audit.db` ignore baselines continue working with zero schema migrations or fingerprint drift, and `waltz-smell-audit review --base master` automatically matches profiles inside bare-repository linked worktrees without requiring `--profile`.

A user can verify the outcome end-to-end by running `waltz-smell-audit scan --profile <profile> --arch-only --json` and `waltz-smell-audit review --repo <worktree> --base master --json` against Python (`src/` and flat layouts), Go, and TypeScript/Next.js fixture repositories, observing deterministic layer, cycle, Next.js client-to-server, mirror-test, and dynamic coverage findings, merged and parallel multi-skill Stage 1 execution with Stage 2 deduplication, and zero untracked coverage artifacts left inside any target repository.

## Progress

- [x] (2027-01-01 16:00Z) Updated `docs/DESIGN.md` with v0.2 multi-language Stage 0/4 architecture and pluggable `review_skills` design, then refined it after independent advisor review.
- [x] (2027-01-01 16:15Z) Authored and advisor-reviewed self-contained ExecPlan at `docs/exec-plans/active/multi-language-and-pluggable-skills.md`.
- [x] (2027-01-01 16:33Z) Milestone 1: Internal adapter refactor (`LanguageAnalyzer`, split File/Unit `LanguageIR`, `evaluate_architecture`, `CoverageRunner`, unified glob helper), Python `src/`-layout module resolution fix, `cli.py` decoupling from `stage0._module_name`, and bare-repo linked worktree auto-matching.
- [x] (2027-01-01 16:43Z) Milestone 2: Pluggable `review_skills` (`SkillLoader` strategies `code_smells_v1` and `generic_skill`), path-filtered `merged` and all-or-nothing bounded `parallel` Stage 1 execution, `cli.py` `--full` `scanned_files` fix, and `(file_path, symbol_name)` Stage 2 pre-chunk sorting with cross-skill deduplication.
- [x] (2027-01-01 16:54Z) Milestone 3: Go language support (`tree-sitter-go` analyzer, `go.mod` internal/external package resolution, `<ReceiverType>.<MethodName>` symbol identity, co-located `*_test.go` exclusion and mirror check, isolated `go_coverprofile` coverage runner, Stage 4 Go context extraction, and example Go profile).
- [x] (2027-01-01 17:04Z) Milestone 4: TypeScript and Next.js support (`tree-sitter-typescript` TS/TSX analyzer, JSONC `tsconfig.json` `extends`/`paths` and ESM/extensionless/index resolution, `import type` exclusion, barrel re-exports, transitive Next.js `'use client'` to server-only boundary check with `'use server'` exemption, isolated `js_coverage_summary` coverage runner, Stage 4 TS/TSX context extraction, example Next.js profile, and `OPERATOR.md` update).

## Surprises & Discoveries

- Observation: Self-dogfooding `waltz-smell-audit` on its own `src/waltz_smell_audit/` tree revealed that `stage0._module_name()` produces `src.waltz_smell_audit.*` while Python imports use `from waltz_smell_audit.*`, causing `_match_internal()` to miss all internal edges in `src/`-layout Python repositories.
  Evidence: Running `waltz-smell-audit scan --profile waltz-smell-audit --arch-only` on `2aaea9265a28` scanned 10 Python files and detected LOC/mirror findings, but internal `waltz_smell_audit.*` imports were not matched against `src.waltz_smell_audit.*` keys in `known`.

- Observation: `profile._resolve_git_common_root()` only recognizes `common_dir.name == ".git"`, so bare-repository linked worktrees (`repos/<name>.git` + `worktrees/<name>/<task>`) always return `None` and fail `match_profile_for_repo()` auto-matching unless `--profile` is explicitly passed.
  Evidence: `src/waltz_smell_audit/profile.py` lines 143–145 (`if common_dir.name == ".git": return common_dir.parent.resolve()`).

- Observation: `stage0._is_excluded`, `stage0._matches_glob`, and `smells_ref._matches_any` implement three slightly different glob matchers, and `smells_ref._matches_any("app/page.tsx", ["app/**/*.tsx"])` returns `False` because zero-subdirectory `/**/` is not handled.
  Evidence: `src/waltz_smell_audit/smells_ref.py` lines 14–20 and `src/waltz_smell_audit/stage0.py` lines 29–38 and 524–533.

- Observation: Existing unit tests (`tests/test_stage0.py` and `tests/test_stage12_stage4.py`) instantiate `RepoProfile(...)` directly without going through `load_profile()`, and `cli.py:170` currently passes `scanned_files=None` on `--full`, which would auto-resolve findings in files excluded by `review_skills` path globs.
  Evidence: `tests/test_stage0.py` line 18, `tests/test_stage12_stage4.py` line 25, and `src/waltz_smell_audit/cli.py` line 170.

- Observation: Each `agy` worker call incurs roughly 19,700 fixed input tokens of system/tool overhead, so running multiple Stage 1 skills unconditionally as separate workers multiplies fixed token cost.
  Evidence: Verified spike recorded in `docs/DESIGN.md` Section 4 (`19,710` input tokens on a ~1 KB sample).

## Decision Log

- Decision: Split `LanguageIR` into `files: dict[str, FileIR]` (keyed by repo-relative POSIX file path) and `unit_to_files: dict[str, list[str]]` (keyed by logical graph unit ID such as Go package directory or Python dotted module).
  Rationale: Go imports and layers operate on package directories, whereas `store.py` (`file_snapshots`, `file_locs`) and `stage4.py` (`target.is_file()`) strictly require every finding's `file_path` to be a real file. Separating file records from logical graph units supports package-level Go cycles without breaking SQLite reconciliation or Stage 4 snippets.
  Date/Author: 2027-01-01 / Advisor review & coordinator.

- Decision: Use `tree-sitter>=0.23,<0.26` with `tree-sitter-go>=0.23` and `tree-sitter-typescript>=0.23` via direct `Node` child/field traversal rather than external compiler subprocesses or `QueryCursor` S-expressions.
  Rationale: Keeps Stage 0 AST parsing fast, deterministic, and dependency-free at runtime (no `go` or `node` binary required for static AST scans), while avoiding `QueryCursor` API differences across `tree-sitter` 0.23–0.25.
  Date/Author: 2027-01-01 / Advisor review & coordinator.

- Decision: Limit new abstractions to three small Protocols (`LanguageAnalyzer`, `CoverageRunner`, `SkillLoader`) with explicit static registries, and keep `run_stage0()` as direct sequential function calls without a `Stage0Check` class wrapper.
  Rationale: Preserves KISS/YAGNI on a ~2,500 LOC codebase. `run_stage0()` has five fixed sequential steps with heterogeneous inputs, so a generic check-class wrapper adds boilerplate without real extensibility.
  Date/Author: 2027-01-01 / Advisor review & coordinator.

- Decision: Append all new `RepoProfile` fields with safe defaults after existing fields, and synthesize legacy `code_smells` / `pytest_cmd` fallbacks via helper methods rather than only inside `load_profile()`.
  Rationale: Keeps direct `RepoProfile(...)` callers in existing tests working without `TypeError` and ensures programmatic callers get identical legacy fallback behavior.
  Date/Author: 2027-01-01 / Advisor review & coordinator.

- Decision: Support both `merged` (default) and `parallel` (opt-in, bounded `ThreadPoolExecutor`) execution modes for `review_skills`, with explicit `shutdown(wait=True, cancel_futures=True)` on error, always passing `scanned_files=set(s12.scanned_files)` to `reconcile_findings()`, and sorting verified candidates by `(file_path, symbol_name)` before Stage 2 chunking without splitting same-file groups across chunks when avoidable.
  Rationale: `merged` avoids paying the ~19k fixed `agy` prompt overhead multiple times per batch, while `parallel` gives specialist skills isolated attention without risking partial auto-resolution on worker failure, `--full` over-resolution on path-filtered skills, or cross-chunk duplicate leaks in Stage 2.
  Date/Author: 2027-01-01 / Advisor review & coordinator.

- Decision: Exempt top-level `'use server'` target modules from Next.js `server_only_patterns` before checking target path globs, and filter any Stage 0 finding carrying `details["files"]` in `cli._filter_stage0_for_diff()`.
  Rationale: Next.js explicitly permits `'use client'` components to import `'use server'` Server Action modules; checking `details["files"]` for all Stage 0 findings ensures transitive `client-imports-server` leaks are caught in `review` even when a PR only edits an intermediate helper file.
  Date/Author: 2027-01-01 / Advisor review & coordinator.

- Decision: Scope `languages/tsconfig.py` strictly to the 85–90% Next.js App Router sweet spot (JSONC comments/trailing commas, local `extends` chains, `baseUrl`/`paths`, extensionless/index/`.js`→`.ts` probing) and explicitly exclude `package.json` `exports`/`imports`, workspace symlinks, `tsconfig` `references`, and dynamic `import(expr)`.
  Rationale: Avoids reimplementing the full TypeScript resolver spec in Python under KISS/YAGNI; unresolved bare specifiers degrade cleanly to `external_pkg`, and a future opt-in official TS resolver can swap in behind `tsconfig.py` if ever needed.
  Date/Author: 2027-01-01 / User & coordinator.

## Outcomes & Retrospective

All four milestones (M1–M4) were implemented, independently verified (`ruff`, `pytest -rs`, self-dogfooding `waltz-smell-audit review`, and `hermes-waltz` fingerprint regression checks), and approved via independent code review with zero blocking issues and zero SQLite DDL migrations.

- **M1 (PR #2):** Extracted `LanguageAnalyzer`, split File/Unit `LanguageIR`, `evaluate_architecture`, `CoverageRunner`, and `glob_utils`; fixed Python `src/`-layout module resolution and bare-repo linked worktree auto-matching; decoupled `cli.py` from `stage0._module_name`.
- **M2 (PR #3):** Added pluggable `review_skills` (`code_smells_v1`, `generic_skill` with deterministic heading slugs and symlink confinement), `merged` and fail-fast bounded `parallel` Stage 1 execution, `--full` `scanned_files` safety, and Stage 2 cross-skill deduplication.
- **M3 (PR #4):** Added `tree-sitter-go` `GoAnalyzer`, `go.mod` resolution, `<ReceiverType>.<MethodName>` identity, isolated `GoCoverprofileRunner`, and `profiles/go-service.example.yaml` with zero edits to core pipeline files (`stage0.py`, `evaluator.py`, `stage4.py`, `cli.py`).
- **M4 (PR #5):** Upgraded `TypeScriptAnalyzer` to `tree-sitter-typescript` (TS/TSX) with lean JSONC `tsconfig.py`, transitive Next.js `'use client'` → server-only boundary checking (exempting `'use server'`), isolated `JsCoverageSummaryRunner`, `profiles/nextjs-app.example.yaml`, and updated `OPERATOR.md`.

Key lesson: Front-loading M1's `LanguageAnalyzer` and `CoverageRunner` Protocols plus advisor reviews on both `DESIGN.md` and the ExecPlan eliminated structural churn — M3 required zero changes to core pipeline modules, and self-dogfooding caught the Python `src/`-layout bug before M1 even started.

## Context and Orientation

`waltz-smell-audit` is a Python 3.11+ CLI package managed with `uv` (`pyproject.toml`, `uv.lock`). Its source tree lives under `src/waltz_smell_audit/` and its pytest suite lives under `tests/`. All runtime state lives outside target repositories under `~/.local/share/waltz-smell-audit/` (SQLite database `audit.db`, generated markdown plans under `plans/`, and vendored review skills under `vendor/`), and repository profiles live under `~/.config/waltz-smell-audit/profiles/<name>.yaml` (with example templates under `profiles/`).

The existing modules and their responsibilities are as follows. `src/waltz_smell_audit/models.py` defines exit codes (`EXIT_OK = 0`, `EXIT_ERROR = 1`, `EXIT_REFUSED = 2`), `SEVERITY_RANK`, `RawFinding`, and `compute_fingerprint(stage, rule_id, file_path, symbol_name)`. `src/waltz_smell_audit/profile.py` loads and validates YAML profiles into frozen dataclasses (`RepoProfile`, `LayerRule`, `SecurityPatternRule`, `TestMirrorRule`, `DeteriorationPolicy`) and provides `match_profile_for_repo(repo_path)` for stateless PR reviews. `src/waltz_smell_audit/stage0.py` is currently a 650-line monolith containing file collection, Tarjan SCC cycle detection (`_find_sccs`), Python AST scanning (`_scan_python`), lightweight JS/TS regex scanning (`_scan_javascript`), regex security pattern scanning (`_scan_security_patterns`), Python-only mirrored test checking (`_scan_test_mirrors`), and pytest-only dynamic coverage (`_scan_dynamic_coverage`). `src/waltz_smell_audit/smells_ref.py` loads the compact smell index (`## Quick Smell Index`) and conditional category headings (`references/smells-<cat>.md`) strictly from `barlevysh/code-smells-skill`. `src/waltz_smell_audit/worker.py` runs isolated `agy` CLI child processes over stdin/stdout `stream-json` with a per-call `NamedTemporaryFile` JSON Schema, `cwd=tempfile.gettempdir()`, and a minimal environment whitelist; it is already thread-safe. `src/waltz_smell_audit/stage12.py` selects changed files (by content SHA-256 or `git diff`), groups them into token-bounded batches (`build_batches`), invokes Stage 1 `agy` workers, verifies every `evidence_quote` verbatim against disk (`verify_evidence_mechanically`), and runs Stage 2 Devil's Advocate verification in 30-item chunks. `src/waltz_smell_audit/stage4.py` collects bounded source snippets and mirrored test names (currently hardcoded to Python `ast.parse` plus a fallback JS regex) and invokes a Stage 4 `agy` planner worker to write a local markdown proposal. `src/waltz_smell_audit/store.py` manages the SQLite SSOT (`runs`, `file_snapshots`, `findings`, `triage_decisions`, `plans`), file locking, finding reconciliation, and deterioration reopen checks; no DDL changes are required for v0.2. `src/waltz_smell_audit/cli.py` exposes `scan`, `pending`, `triage`, `plan`, and `review`, and currently imports private helper `stage0._module_name` inside `_filter_stage0_for_diff()` to match Python cycle findings against changed files.

Three terms of art recur throughout this plan. A **Normalized IR (`LanguageIR`)** is a language-neutral intermediate representation produced by each `LanguageAnalyzer` so a single `evaluate_architecture()` function can check LOC, layer boundaries, forbidden external imports, and cyclic dependencies identically across Python, Go, and TypeScript. A **logical graph unit (`unit_id`)** is the dependency-graph node identity for a language: dotted module path for Python (`waltz.kernel.engine` or `waltz_smell_audit.models`), repo-relative package directory for Go (`internal/store`, or `.` for the module root), and repo-relative POSIX file path for TypeScript/JavaScript (`app/page.tsx`). A **bare-repo linked worktree** is a Git checkout created with `git worktree add` from a bare repository (`repos/<name>.git`), where `git rev-parse --git-common-dir` returns `.../repos/<name>.git` rather than `.../.git`.

## Plan of Work

The work is divided into four sequential, independently verifiable milestones. Each milestone should be implemented and merged as its own PR so CI (`ruff check`, `ruff format --check`, `pytest -rs`) stays green at every step.

### Milestone 1 — Internal Adapter Refactor, `src/`-Layout Fix & Bare-Worktree Auto-Match

Goal: Refactor deterministic Stage 0 and Stage 4 internals around `LanguageAnalyzer`, split File/Unit `LanguageIR`, `evaluate_architecture`, `CoverageRunner`, and a unified glob helper while preserving 100% of v0.1 behavior and `audit.db` fingerprints, plus fixing Python `src/`-layout module resolution and bare-repo linked worktree auto-matching.

Create `src/waltz_smell_audit/glob_utils.py` containing `matches_glob(rel_path: str, pattern: str) -> bool` and `matches_any_glob(rel_path: str, patterns: Sequence[str]) -> bool`. The helper must handle `/**/` with zero or more intermediate directories (so `app/**/*.tsx` matches both `app/page.tsx` and `app/a/b/page.tsx`), leading `**/`, trailing `/**` (matching both `dir/...` and `dir` itself), and standard `fnmatch` wildcards. Replace `_is_excluded` and `_matches_glob` in `stage0.py` and `_matches_any` in `smells_ref.py` with calls to `glob_utils`.

Create `src/waltz_smell_audit/languages/` with `base.py`, `python.py`, and `typescript.py`. In `base.py`, define `FunctionMetric`, `ImportRef`, `FileIR`, `SyntaxErrorRecord`, `LanguageIR`, the `LanguageAnalyzer` Protocol, and the static `ANALYZER_REGISTRY: dict[str, LanguageAnalyzer]`. In `python.py`, migrate Python AST scanning from `stage0._scan_python`, Python symbol/outline extraction from `stage4.py`, and Python mirrored-test resolution and test-name listing. When a Python file belongs to a `python_roots` entry equal to `"src"` or starting with `"src/"`, compute its `unit_id` relative to `repo_path / "src"` (so `src/waltz_smell_audit/models.py` becomes `unit_id = "waltz_smell_audit.models"`, aligning `known`, relative imports, `layers`, and cycle labels with canonical Python imports), while keeping non-`src/` roots relative to `repo_path` so v0.1 profiles such as `hermes-waltz` remain byte-for-byte identical. Also remove the `top_pkg not in stdlib` skip on `ast.ImportFrom` so `from subprocess import run` is caught by `forbidden_external_imports` identically to `import subprocess`. In `typescript.py`, migrate the existing v0.1 JS/TS regex scanner and Stage 4 snippet fallback for `.mjs`, `.js`, `.jsx`, `.ts`, and `.tsx` with `is_frontend=True` on every emitted `FileIR`, so M1 requires zero new third-party dependencies.

Create `src/waltz_smell_audit/evaluator.py` implementing `evaluate_architecture(profile: RepoProfile, ir: LanguageIR) -> list[RawFinding]` and `deduplicate_findings(findings: list[RawFinding]) -> list[RawFinding]`. Preserve all v0.1 `rule_id` and `symbol_name` formats so existing `audit.db` `ignored` baselines never orphan: files from `ir.language == "typescript"` (where `file.is_frontend` is `True`) emit `god-frontend-component` (threshold `max_frontend_component_loc`, `symbol_name = Path(rel_path).stem`) and `frontend-cycle` (with `details["files"]`), while Python and Go emit `god-file-loc` (threshold `max_file_loc`, `symbol_name = file.unit_id` for Python and `file.rel_path` for Go) and `runtime-cycle` (anchoring `file_path = min(ir.unit_to_files[scc[0]])` and populating both `details["modules"]` and `details["files"]` with all participating repo-relative file paths across every unit in the SCC). Match `LayerRule.match` via `glob_utils.matches_glob` against either `unit_id` or `rel_path`, and allow `_layer_allows` to match `tgt_rule.name`, `tgt_unit`, or `.`- or `/`-bounded suffixes of `tgt_unit`. Match `forbidden_external_imports` using exact or boundary-aware prefix matching (`pkg == banned`, `pkg.startswith(banned + "/")`, or `pkg.startswith(banned + ".")`) and set `symbol_name = banned` (the matched rule entry, e.g., `"urllib"`, `"fastapi"`, `"net/http"`) so v0.1 fingerprints do not drift when full specifiers like `"urllib.request"` are stored in `ImportRef.external_pkg`. Guard internal cycle edges with `target_internal_unit in ir.unit_to_files and target_internal_unit != file.unit_id`. In `deduplicate_findings()`, sort duplicates sharing a `fingerprint` deterministically by `(SEVERITY_RANK.get(f.severity, 99), CONFIDENCE_RANK.get(f.confidence, 99), -(f.metric_value or 0.0), f.summary)` and keep the first entry.

Create `src/waltz_smell_audit/coverage/` with `base.py` (`CoverageRunner` Protocol and `COVERAGE_RUNNERS` registry) and `pytest_runner.py` (`PytestJsonCoverageRunner`). `PytestJsonCoverageRunner` runs inside `tempfile.TemporaryDirectory()` with `env={**os.environ, "COVERAGE_FILE": str(tmp / ".coverage"), "CI": "1"}`, explicit timeout (default 300s), and `--cov-report=json:<tmp>/cov.json` so `.coverage` is never written into the target repository, then normalizes report paths to repo-relative POSIX paths filtered by `exclude_paths`.

Update `src/waltz_smell_audit/profile.py` by appending new optional fields to `RepoProfile` *after* all existing fields with safe defaults (`go_roots: tuple[str, ...] = ()`, `typescript_roots: tuple[str, ...] = ()`, `nextjs: NextJsBoundaryConfig | None = None`, `coverage: CoverageConfig | None = None`, `review_skills: ReviewSkillsConfig | None = None`) so direct `RepoProfile(...)` callers in existing tests keep working without `TypeError`. Add helper methods `effective_coverage_config()` (synthesizing a `pytest_json` `CoverageConfig` from legacy `pytest_cmd` when `coverage is None`) and `effective_review_skills()` (synthesizing a single `code_smells_v1` pack in M2 when `review_skills is None`). Add optional `language: str = "python"` and `test_pattern: str | None = None` to `TestMirrorRule`, and change the default `SecurityPatternRule.paths` from `["**/*.py"]` to `["**/*"]`. Fix `match_profile_for_repo()` by running `git rev-parse --git-common-dir --show-prefix` on both `target_repo` and each existing `profile.repo_path`: parse `proc.stdout.splitlines()` without pre-stripping (`common_dir_raw = lines[0]`, `prefix = lines[1] if len(lines) > 1 else ""`), resolve relative `common_dir_raw` against the command `cwd`, catch `OSError` when a profile's `repo_path` does not exist on disk, and match on `(resolved_common_dir, prefix)`.

Update `src/waltz_smell_audit/stage0.py` to keep `run_stage0()` as a direct sequential pipeline: collect files per language root (merging and deduplicating `profile.javascript_roots + profile.typescript_roots` for the `typescript` analyzer, ignoring non-analyzer tags like `sql`), invoke each active analyzer, call `evaluate_architecture`, run `_scan_security_patterns`, run `_scan_test_mirrors` (delegating to `ANALYZER_REGISTRY[rule.language].resolve_mirror_test` where `source_rel` and the returned `Path` are both repo-relative POSIX paths), run the active `CoverageRunner` when `with_cov=True`, and deduplicate with `deduplicate_findings`. Preserve v0.1 `Stage0Result.stats` keys (`python_files`, `js_files`, `stage0_findings`, `with_cov`) alongside new `go_files` and `ts_files` counts. Update `src/waltz_smell_audit/stage4.py` to delegate `_extract_source_snippet` and `_resolve_mirror_test_context` to `ANALYZER_REGISTRY`. Update `src/waltz_smell_audit/cli.py` to remove `from waltz_smell_audit.stage0 import _module_name` and filter any Stage 0 finding carrying `details["files"]` in `_filter_stage0_for_diff()` via `bool(set(f.details.get("files") or ()) & changed_set)`.

Result and proof: All existing tests pass without modification to v0.1 fingerprints, `cli.py` no longer imports private symbols from `stage0.py`, and new unit tests prove Python `src/`-layout internal import and layer detection, zero-subdirectory `/**/` globs, boundary-aware `forbidden_external_imports`, isolated `COVERAGE_FILE`, and bare-repo linked worktree auto-matching.

### Milestone 2 — Pluggable `review_skills` (`merged` & `parallel`)

Goal: Replace the hard-coded `code-smells-skill` assumption with pluggable `ReviewSkillPack` entries configured under `review_skills:` in the profile YAML, supporting both low-cost `merged` prompts and opt-in bounded `parallel` workers with all-or-nothing atomicity, accurate `--full` `scanned_files` reconciliation, and cross-skill Stage 2 deduplication.

In `src/waltz_smell_audit/profile.py`, define `ReviewSkillPack` and `ReviewSkillsConfig` (detailed in `Interfaces and Dependencies`), parse `review_skills:` in `load_profile()`, validate that `mode in ("merged", "parallel")`, `loader in ("code_smells_v1", "generic_skill")`, `max_parallel_workers >= 1`, `max_chars >= 500`, and pack IDs are unique, and implement `RepoProfile.effective_review_skills(skill_dir_override: Path | None = None) -> ReviewSkillsConfig` so both YAML profiles without `review_skills:` and programmatic `RepoProfile(...)` callers automatically synthesize a single `code_smells_v1` pack from `profile.code_smells` (honoring `skill_dir_override` for tests).

In `src/waltz_smell_audit/smells_ref.py`, define `LoadedSkillRef`, the `SkillLoader` Protocol, and the static `SKILL_LOADERS` registry containing `code_smells_v1` and `generic_skill`. The `code_smells_v1` loader wraps the existing `extract_compact_index`, `select_conditional_categories`, and `load_category_headings` behavior unchanged. The `generic_skill` loader accepts either a local directory (`SKILL.md` plus sorted `references/*.md`) or a single `.md` file; for directories, it resolves every candidate path and refuses any symlink or path escaping `pack.path.resolve()`, caps per-file reads at 256 KB, extracts `##` and `###` headings plus concise rule summaries within `pack.max_chars` (default `6000`), and derives deterministic kebab-case slugs (`f"{pack.id}/{slugify(heading)}"`) emitted inline alongside each heading and in `LoadedSkillRef.allowed_slugs` so Stage 1 chooses stable `smell_id` values across runs.

Update `src/waltz_smell_audit/stage12.py` and `src/waltz_smell_audit/cli.py`. First, add an optional `"skill_id": {"type": "string"}` property to `STAGE1_SCHEMA` items (keeping existing required fields unchanged so older mock outputs remain valid; when omitted by a worker, infer `skill_id` from the `<pack.id>/` prefix of `smell_id` or fall back to the single/primary pack ID for that task). Second, filter `changed_files` against each configured pack's `paths` globs via `glob_utils.matches_any_glob` and set `Stage12Result.scanned_files` to the sorted union of files matched by at least one pack. Update `cli.py:170` to always pass `scanned_files=set(s12.scanned_files)` to `store.reconcile_findings()` even when `--full` is set (deleted files still auto-resolve via `row_fp not in file_locs` in `store.py:449`, while files intentionally excluded by `review_skills` `paths` globs are never falsely auto-resolved). Third, group files into batches using `review_skills.batch_max_tokens`: for each batch with one or more matching `merged` packs, enqueue a single Stage 1 task whose prompt concatenates each pack's loaded reference under a labeled section (`### Skill: <id> (Applies ONLY to files matching: <paths>)`) with untrusted-data framing; for each `parallel` pack, batch only the files matching that pack's `paths` glob and enqueue independent Stage 1 tasks honoring any per-pack `model` override. Fourth, execute all Stage 1 tasks through one `ThreadPoolExecutor(max_workers=review_skills.max_parallel_workers)` without relying on context-manager exit semantics: wrap submission/collection in `try / except`, and on any exception call `executor.shutdown(wait=True, cancel_futures=True)` explicitly before re-raising so queued batches are cancelled immediately and `cli.py` exits `1` without mutating `audit.db`. Aggregate `usage_acc`, `by_skill` usage (keyed by pack ID for single-skill tasks and `"merged:<id1>+<id2>"` for multi-pack merged tasks), and `verified_candidates` on the main thread in deterministic submission order, mechanically verifying both `cand["file_path"] in task_batch_files` and verbatim `evidence_quote` presence. Fifth, sort `verified_candidates` by `(file_path, symbol_name)` before splitting into Stage 2 chunks of up to 30 items, keeping same-`file_path` groups together in the same chunk whenever a group fits within 30 items; instruct `_build_stage2_prompt()` to reject cross-skill semantic duplicates on the same file/symbol (keeping the more specific finding), attach `details["skill_id"]`, and deduplicate kept findings via `deduplicate_findings()`.

Result and proof: Mock worker unit tests prove legacy `code_smells:` fallback (including `skill_dir` override), `generic_skill` deterministic heading slugs and directory-escape rejection, `merged` single-worker multi-skill prompting, `parallel` concurrent execution with cross-skill Stage 2 deduplication across >30 candidates, `--full` preservation of findings on skill-excluded files, and all-or-nothing abort with `cancel_futures=True` when one parallel worker fails.

### Milestone 3 — Go Language Support

Goal: Enable full Stage 0, Stage 4, and `--with-cov` support for Go repositories with in-process `tree-sitter-go` parsing, package-level dependency/layer/cycle analysis, co-located `*_test.go` mirroring, and isolated `go test -coverprofile` execution.

Add `tree-sitter>=0.23,<0.26` and `tree-sitter-go>=0.23` to `dependencies` in `pyproject.toml` and refresh `uv.lock` via `uv lock`.

Implement `src/waltz_smell_audit/languages/go.py` (`GoAnalyzer`) and register it under `ANALYZER_REGISTRY["go"]`. Collect `.go` files under `profile.go_roots`, using `is_production_source(rel_path)` to skip `*_test.go`, `*.pb.go`, and `*_gen.go` from both the production `LanguageIR` and `TestMirrorCheck` source enumeration. Locate `go.mod` starting from `profile.repo_path` or the nearest ancestor of each `scan_roots.go` entry, and parse the `module <module_path>` directive (ignoring trailing comments). Parse each `.go` file in-process with `tree-sitter-go` using direct `Node` child/field traversal. Record syntax errors whenever `tree.root_node.has_error` is `True`. Extract `function_declaration` (`symbol_name = func_name`) and `method_declaration` (`symbol_name = f"{receiver_type}.{method_name}"`, unwrapping `pointer_type` → `generic_type` → `type_identifier` so generic pointer receivers like `func (m *Map[K, V]) Get()` resolve cleanly to `Map.Get`). Extract `import_spec` string literals (unquoted): if an import equals `module_path`, set `target_internal_unit = "."`; if it starts with `module_path + "/"`, set `target_internal_unit` to the repo-relative package directory (matching the target directory's `unit_id`); otherwise set `external_pkg` to the full import path (e.g., `net/http`, `os/exec`, `github.com/org/pkg`) so boundary-aware `forbidden_external_imports` rules work cleanly for both stdlib and third-party modules. Populate `LanguageIR.files` keyed by exact repo-relative `.go` path and `LanguageIR.unit_to_files` keyed by repo-relative package directory (`"."` for root package files). Implement `resolve_mirror_test` (defaulting to `{stem}_test.go` in the same directory when `rule.test_pattern` is unset), `list_test_names` (parsing top-level `func Test...`, `func Benchmark...`, and `func Fuzz...` via `tree-sitter-go`), and `extract_symbol_snippet` (matching top-level functions, `Receiver.Method`, or `type <Name>` declarations, falling back to package + import + exported declaration outline).

Implement `src/waltz_smell_audit/coverage/go_runner.py` (`GoCoverprofileRunner`) and register it under `COVERAGE_RUNNERS["go_coverprofile"]`. Replace any existing `-coverprofile` flag or insert `-coverprofile=<tmp>/cover.out` right after `go test` in the configured command, run inside a `TemporaryDirectory` with `CI=1` and explicit timeout (default 300s), skip the `mode:` header line, merge duplicate `(file, range)` coverprofile blocks by summing execution counts (matching `go tool cover` behavior under `-coverpkg`), compute per-file covered statement percentages (guarding `total_stmts == 0`), strip the `go.mod` module prefix to produce repo-relative POSIX paths, and filter out excluded or non-production files (`exclude_paths` and `not GoAnalyzer.is_production_source(rel)`).

Add `profiles/go-service.example.yaml` demonstrating `scan_roots.go`, package-path `layers`, `forbidden_external_imports` (forbidding `os/exec` and `net/http` in domain packages), co-located `*_test.go` `mirror_rules`, and `coverage.runner: go_coverprofile`.

Result and proof: Unit and integration tests on a temporary multi-package Go fixture repository verify Go `god-file-loc`, `god-function-loc` (including distinct `Receiver.Method` and generic `*Map[K, V].Get` symbols without collision), multi-file package `runtime-cycle` and `layer-violation`, `forbidden-external-import` (`net/http`, `github.com/acme/badpkg`), co-located `*_test.go` and `*.pb.go` exclusion plus `missing-mirror-test`, `go_coverprofile` parsing with block merging and module-prefix stripping, and Stage 4 Go snippet/test context extraction.

### Milestone 4 — TypeScript / Next.js Support & Operator Docs

Goal: Upgrade the `typescript` analyzer from regex heuristics to `tree-sitter-typescript` (TS and TSX grammars) with full JSONC `tsconfig.json` resolution, `import type` exclusion, transitive Next.js `'use client'` to server-only boundary checking, isolated Vitest/Jest coverage support, Stage 4 TS/TSX context extraction, and updated operator documentation.

Add `tree-sitter-typescript>=0.23` to `dependencies` in `pyproject.toml` and refresh `uv.lock`.

Create `src/waltz_smell_audit/languages/tsconfig.py` implementing a self-contained JSONC `tsconfig.json` loader and module specifier resolver. It finds the nearest `tsconfig.json` walking upward from a source file to `repo_path`, strips `//` and `/* */` comments and trailing commas using a string-literal-aware scanner (never corrupting URLs or regexes containing `//`), follows `"extends"` chains including TypeScript 5.0 array `"extends": [...]` (cycle-guarded, gracefully skipping unresolvable `node_modules` base presets during static scans), preserves the directory of each config file that defined `baseUrl`/`paths`, resolves `compilerOptions.paths` relative to `baseUrl` or the defining `tsconfig.json` directory when `baseUrl` is omitted, and resolves extensionless paths, `/index.{ts,tsx,js,jsx,mjs}`, and TypeScript ESM `.js`→`.ts`/`.tsx` mappings.

Upgrade `src/waltz_smell_audit/languages/typescript.py` (`TypeScriptAnalyzer`) to parse `.tsx`/`.jsx` with `language_tsx()` and `.ts`/`.js`/`.mjs` with `language_typescript()` via direct `Node` child/field traversal. Use `is_production_source(rel_path)` to skip co-located tests (`*.test.*`, `*.spec.*`, `__tests__/**`) and ambient declarations (`*.d.ts`) from the production `LanguageIR` and `TestMirrorCheck` source enumeration. Extract top-level directive prologues (`'use client'`, `'use server'`), function and component LOC (`function_declaration`, `method_definition`, and top-level/exported `lexical_declaration` arrow or function expressions such as `const Page = () => { ... }`), and static imports/re-exports (`import_statement`, `export_statement` with `source`). Mark `import type ...`, `export type ...`, and inline all-type named imports (`import { type A, type B }`) as `is_type_only=True` — critically guarding inline all-type detection with `bool(specifiers) and all(s.is_type for s in specifiers)` and no default/namespace clause so side-effect imports such as `import 'server-only'` (which have zero specifiers) are NEVER misclassified as `is_type_only=True` via `all([]) == True`. Capture runtime barrel re-exports (`export { x } from './x'`, `export * from './x'`) as non-type-only internal edges. Normalize unresolved bare specifiers into `ImportRef.external_pkg` (stripping a leading `node:` prefix so `node:fs` matches `fs`, while preserving scoped and subpath specifiers like `@prisma/client` and `next/headers`). Implement `resolve_mirror_test` (when `rule.test_pattern` is unset, check existing co-located candidates `{stem}.test{ext}`, `{stem}.spec{ext}`, `__tests__/{stem}.test{ext}`, and `__tests__/{stem}.spec{ext}` before reporting `{stem}.test{ext}` as missing), `list_test_names` (extracting string literal titles from `test(...)` and `it(...)` calls), and `extract_symbol_snippet` (matching function declarations, arrow/const components, classes, and interfaces, falling back to import/export outline).

Extend `src/waltz_smell_audit/stage0.py` and `src/waltz_smell_audit/cli.py` for Next.js client-to-server boundaries. Implement `_scan_nextjs_boundaries(profile: RepoProfile, ts_ir: LanguageIR) -> list[RawFinding]` called from `run_stage0()` whenever any file in `ts_ir` declares `'use client'` in `directives` (even if `server_only_patterns` is empty, so `import 'server-only'` is always enforced). Starting from each `'use client'` file, traverse non-`is_type_only` internal edges via BFS. Before testing a target file's path against `server_only_patterns`, check `"use server" in target.directives` and **skip** traversal into that module (exempting Next.js Server Actions placed under paths like `server/actions.ts`). Whenever a reachable file matches `server_only_patterns` (via `glob_utils.matches_any_glob`) or imports an external package matching `server_only_patterns` or `"server-only"`, emit a `RawFinding` with `stage="arch"`, `rule_id="client-imports-server"`, `category="layering"`, `severity="critical"`, `confidence="high"`, `file_path=<client_rel_path>`, `symbol_name=<violated server-only rel_path or external_pkg>`, `metric_value=1.0`, `is_count_metric=True`, `details={"chain": [...], "files": sorted_chain_files}`. Add `"client-imports-server"` to `_BLOCKING_ARCH_RULES` in `cli.py` so PR reviews classify transitive client-to-server leaks as blocking even when only an intermediate helper file changed.

Implement `src/waltz_smell_audit/coverage/js_runner.py` (`JsCoverageSummaryRunner`) and register it under `COVERAGE_RUNNERS["js_coverage_summary"]`. Run the configured Vitest or Jest command with `CI=1`, explicit timeout (default 300s), and `{report_dir}` placeholder substitution; when `{report_dir}` is omitted, detect `"jest"` vs `"vitest"` in the command and append `--coverageDirectory=<tmp> --coverageReporters=json-summary` for Jest or `--coverage.reportsDirectory=<tmp> --coverage.reporter=json-summary` for Vitest. Parse `<tmp>/coverage-summary.json`, skip `"total"`, skip entries where `lines.pct` is non-numeric (such as Istanbul's `"Unknown"` for 0-line files), convert absolute filesystem paths to repo-relative POSIX paths, and filter by `exclude_paths`.

Add `profiles/nextjs-app.example.yaml` demonstrating `scan_roots.typescript`, App Router `layers`, `architecture.nextjs.server_only_patterns`, `review_skills` (`code-smells` merged plus an optional Next.js specialist skill), and `js_coverage_summary`. Update `OPERATOR.md` to document multi-language `--with-cov` support and bare-repo linked worktree auto-matching.

Result and proof: Unit and integration tests on a temporary Next.js App Router fixture verify JSONC `tsconfig.json` `@/*` alias and array `extends` resolution, `import type` exclusion from `frontend-cycle`, `import 'server-only'` non-type-only handling, barrel re-export tracking, transitive `'use client'` → `helper.ts` → `lib/db.ts` `client-imports-server` detection (including in `review` when only `helper.ts` changed), `'use server'` Server Action exemption under `server/actions.ts`, React arrow component `god-function-loc` and Stage 4 snippets, isolated `js_coverage_summary` parsing (handling `"Unknown"` pct and Jest vs Vitest flags), and full backward compatibility with `tests/test_stage0.py` and `profiles/hermes-waltz.example.yaml`.

## Concrete Steps

All commands run from the dedicated task worktree root (for example `/home/filepang/workspaces/39claw/kb/worktrees/waltz-smell-audit/<task>`).

Before making code edits in any milestone, sync the dev environment and verify the baseline:

    uv sync --group dev
    uv run ruff check src tests
    uv run ruff format --check src tests
    uv run pytest -rs

After updating `pyproject.toml` in Milestones 3 and 4 (`tree-sitter`, `tree-sitter-go`, `tree-sitter-typescript`), refresh the lockfile and environment:

    uv lock
    uv sync --group dev

After each milestone, run the full CI gate plus self-dogfooding Stage 0 verification:

    uv run ruff check src tests
    uv run ruff format --check src tests
    uv run pytest -rs
    uv run waltz-smell-audit review --repo . --base master --arch-only --json

Expected output: `ruff check` and `ruff format --check` exit `0` with no errors; `pytest -rs` exits `0` with zero unexpected skips; `waltz-smell-audit review --repo . --base master --arch-only --json` exits `0` with `"status": "ok"` and auto-matches `~/.config/waltz-smell-audit/profiles/waltz-smell-audit.yaml` (when that local profile is installed on the operator machine; otherwise it exits `0` with `"status": "skipped", "reason": "no_matching_profile"` unless `--profile` or `--profiles-dir` is passed).

## Validation and Acceptance

Each milestone is accepted only when all of the following observable checks pass:

1. **Zero regression on v0.1 profiles and fingerprints (M1–M4):** All existing tests in `tests/test_stage0.py`, `tests/test_stage12_stage4.py`, `tests/test_store.py`, `tests/test_worker.py`, and `tests/test_cli.py` pass without modifying direct `RepoProfile(...)` calls or v0.1 `BigView.mjs` / Python assertions, and running `scan --profile hermes-waltz --arch-only` against a scratch DB produces identical `fingerprint` values for existing Python/JS findings.
2. **Bare-repo worktree auto-matching & Python `src/` layout (M1):** Running `waltz-smell-audit review --repo <linked-worktree> --base master --arch-only --json` without `--profile` resolves the matching profile instead of returning `no_matching_profile`, and a `src/pkg/a.py` importing `from pkg.b import x` emits a `layer-violation` when disallowed by profile layers.
3. **Pluggable `review_skills` atomicity, `--full` safety, and cross-skill dedupe (M2):** Unit tests with mock workers demonstrate (a) `merged` mode invokes `worker_fn` once per batch with labeled multi-skill sections, (b) `parallel` mode executes distinct skills concurrently and deduplicates overlapping same-file findings inside Stage 2 even when total verified candidates exceed 30, (c) `--full` preserves open findings on files excluded by `review_skills` `paths` globs, and (d) a `WorkerError` in one parallel skill cancels remaining futures and aborts the scan with exit code `1` without calling `reconcile_findings`.
4. **Go end-to-end static & coverage checks (M3):** Running Stage 0 on a fixture Go repo detects multi-file package cycles, package layer violations, `forbidden_external_imports` on `net/http` and `github.com/org/pkg`, `Receiver.Method` and generic `*Map[K, V].Get` `god-function-loc`, and missing `*_test.go` mirrors while ignoring `*_test.go` and `*.pb.go` in the production graph. Running `GoCoverprofileRunner` returns repo-relative file percentages and leaves zero files in the target repo.
5. **TypeScript / Next.js end-to-end static & coverage checks (M4):** Running Stage 0 on a fixture Next.js App Router repo resolves JSONC `tsconfig.json` `@/*` paths and array `extends`, ignores `import type` cycles, catches transitive `'use client'` → `helper.ts` → `lib/db.ts` as `critical` `client-imports-server` (including in `review` when only `helper.ts` changes), exempts `'use server'` Server Actions under `server/actions.ts`, detects arrow-component `god-function-loc`, and parses `js_coverage_summary` into repo-relative paths while leaving zero `coverage/` artifacts in the target repo.
6. **CI parity:** `uv run ruff check src tests`, `uv run ruff format --check src tests`, and `uv run pytest -rs` all exit `0`.

## Idempotence and Recovery

Every milestone is strictly additive to the profile YAML schema and requires no SQLite DDL migration (`audit.db` remains compatible across v0.1 and v0.2). Running `scan --arch-only` or `review` repeatedly is idempotent. If a milestone fails mid-way or introduces an unexpected regression, the dedicated git task worktree can be reset or discarded without touching `worktrees/waltz-smell-audit/master` or `~/.local/share/waltz-smell-audit/audit.db`. Dynamic coverage tests and dogfooding checks must always point `--db` to a scratch path (never the live `audit.db`) and verify `git status --porcelain` in fixture repositories remains empty after `--with-cov`.

## Artifacts and Notes

Reference baseline from `worktrees/waltz-smell-audit/master` (`2aaea9265a28`):

    uv run pytest -rs
    # Baseline test suite lives in tests/test_{cli,stage0,stage12_stage4,store,worker}.py

    waltz-smell-audit scan --profile waltz-smell-audit --arch-only --db /tmp/check.db --json
    # stage0: python_files=10, stage0_findings=8 (god-function-loc x3, missing-mirror-test x5)

Target backward-compatible YAML profile schema (all new sections are optional):

    scan_roots:
      python: ["waltz"]
      go: ["cmd", "internal"]
      typescript: ["app", "components", "lib"]

    architecture:
      nextjs:
        server_only_patterns: ["lib/db/**", "server/**", "next/headers", "fs"]
      # existing layers, forbidden_external_imports, forbid_runtime_cycles, thresholds

    test_coverage:
      mirror_rules:
        - source_root: internal
          test_root: internal
          language: go
          test_pattern: "{stem}_test.go"
          ignore_files: ["doc.go"]
      coverage:
        runner: go_coverprofile   # pytest_json | go_coverprofile | js_coverage_summary
        cmd: ["go", "test", "./..."]
        min_module_line_coverage: 70.0
        timeout_sec: 300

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

Milestone 1 verification (`feat/m1-adapter-refactor`):

    .venv/bin/ruff check src tests            # All checks passed!
    .venv/bin/ruff format --check src tests   # 34 files already formatted
    .venv/bin/pytest -rs                      # 39 passed in 0.48s (0 skipped)
    # hermes-waltz --arch-only fingerprint diff vs master: old=12 new=12 only_old=[] only_new=[]
    # self-dogfood review --repo . --base master --arch-only: auto-matched waltz-smell-audit, blocking_count=0

Milestone 2 verification (`feat/m2-pluggable-skills`):

    .venv/bin/ruff check src tests            # All checks passed!
    .venv/bin/ruff format --check src tests   # 35 files already formatted
    .venv/bin/pytest -rs                      # 58 passed in 0.60s (0 skipped)
    # self-dogfood review --repo . --base master --arch-only: auto-matched waltz-smell-audit, blocking_count=0

Milestone 3 verification (`feat/m3-go-support`):

    .venv/bin/ruff check src tests            # All checks passed!
    .venv/bin/ruff format --check src tests   # 39 files already formatted
    .venv/bin/pytest -rs                      # 67 passed in 0.64s (0 skipped)
    # self-dogfood review --repo . --base master --arch-only: blocking_count=0, advisory_count=0, diff_findings=0

Milestone 4 verification (`feat/m4-ts-nextjs`):

    .venv/bin/ruff check src tests            # All checks passed!
    .venv/bin/ruff format --check src tests   # 43 files already formatted
    .venv/bin/pytest -rs                      # 81 passed in 0.69s (0 skipped)
    # self-dogfood review --repo . --base master --arch-only: blocking_count=0, 0 new findings
    # hermes-waltz --arch-only backward compat: all 12 v0.1 fingerprints match byte-for-byte, 0 syntax errors across 24 .mjs files

Update this section with concise transcripts as each milestone completes.

## Interfaces and Dependencies

Third-party Python dependencies in `pyproject.toml`:
- Existing: `PyYAML>=6.0`
- Added in M3: `tree-sitter>=0.23,<0.26`, `tree-sitter-go>=0.23`
- Added in M4: `tree-sitter-typescript>=0.23`

In `src/waltz_smell_audit/glob_utils.py`, define:

    def matches_glob(rel_path: str, pattern: str) -> bool: ...
    def matches_any_glob(rel_path: str, patterns: Sequence[str]) -> bool: ...

In `src/waltz_smell_audit/profile.py`, define and extend (appending all new `RepoProfile` fields with defaults after existing fields):

    @dataclass(frozen=True)
    class TestMirrorRule:
        __test__ = False
        source_root: str
        test_root: str
        ignore_files: tuple[str, ...] = ()
        language: str = "python"
        test_pattern: str | None = None

    @dataclass(frozen=True)
    class NextJsBoundaryConfig:
        server_only_patterns: tuple[str, ...] = ()

    @dataclass(frozen=True)
    class CoverageConfig:
        runner: str = "pytest_json"  # pytest_json | go_coverprofile | js_coverage_summary
        cmd: tuple[str, ...] = ()
        min_module_line_coverage: float = 70.0
        timeout_sec: int = 300

    @dataclass(frozen=True)
    class ReviewSkillPack:
        id: str
        path: Path
        loader: str = "generic_skill"  # code_smells_v1 | generic_skill
        paths: tuple[str, ...] = ("**/*",)
        mode: str = "merged"  # merged | parallel
        max_chars: int = 6000
        model: str | None = None
        always_categories: tuple[str, ...] = ()
        conditional_categories: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @dataclass(frozen=True)
    class ReviewSkillsConfig:
        max_parallel_workers: int = 2
        batch_max_tokens: int = 35000
        packs: tuple[ReviewSkillPack, ...] = ()

    # Appended to RepoProfile after code_smells:
    # go_roots: tuple[str, ...] = ()
    # typescript_roots: tuple[str, ...] = ()
    # nextjs: NextJsBoundaryConfig | None = None
    # coverage: CoverageConfig | None = None
    # review_skills: ReviewSkillsConfig | None = None
    #
    # Helper methods on RepoProfile:
    # def effective_coverage_config(self) -> CoverageConfig | None: ...
    # def effective_review_skills(self, skill_dir_override: Path | None = None) -> ReviewSkillsConfig: ...

In `src/waltz_smell_audit/languages/base.py`, define:

    @dataclass(frozen=True)
    class FunctionMetric:
        symbol_name: str
        loc: int
        lineno: int
        quote: str

    @dataclass(frozen=True)
    class ImportRef:
        target_internal_unit: str | None
        external_pkg: str | None
        is_type_only: bool = False
        is_private: bool = False
        private_symbol: str = ""
        lineno: int = 0
        quote: str = ""

    @dataclass(frozen=True)
    class FileIR:
        rel_path: str
        unit_id: str
        loc: int
        is_frontend: bool = False
        directives: tuple[str, ...] = ()
        functions: tuple[FunctionMetric, ...] = ()
        imports: tuple[ImportRef, ...] = ()

    @dataclass(frozen=True)
    class SyntaxErrorRecord:
        rel_path: str
        message: str

    @dataclass
    class LanguageIR:
        language: str
        files: dict[str, FileIR]
        unit_to_files: dict[str, list[str]]
        file_snapshots: dict[str, tuple[str, int]]
        syntax_errors: list[SyntaxErrorRecord]

    class LanguageAnalyzer(Protocol):
        name: str
        suffixes: tuple[str, ...]

        def is_production_source(self, rel_path: str) -> bool: ...
        def collect_and_parse(self, profile: RepoProfile, files: list[Path]) -> LanguageIR: ...
        def resolve_mirror_test(
            self, profile: RepoProfile, rule: TestMirrorRule, source_rel: Path
        ) -> Path | None: ...
        def list_test_names(self, test_path: Path) -> list[str]: ...
        def extract_symbol_snippet(
            self, file_path: Path, symbol_name: str, max_lines: int = 120
        ) -> str: ...

    ANALYZER_REGISTRY: dict[str, LanguageAnalyzer]

In `src/waltz_smell_audit/evaluator.py`, define:

    def evaluate_architecture(profile: RepoProfile, ir: LanguageIR) -> list[RawFinding]: ...
    def deduplicate_findings(findings: list[RawFinding]) -> list[RawFinding]: ...

In `src/waltz_smell_audit/coverage/base.py`, define:

    class CoverageRunner(Protocol):
        name: str

        def run(self, profile: RepoProfile, config: CoverageConfig) -> dict[str, float]: ...

    COVERAGE_RUNNERS: dict[str, CoverageRunner]

In `src/waltz_smell_audit/smells_ref.py`, define:

    @dataclass(frozen=True)
    class LoadedSkillRef:
        skill_id: str
        paths: tuple[str, ...]
        content: str
        allowed_slugs: tuple[str, ...] = ()

    class SkillLoader(Protocol):
        name: str

        def load_for_batch(
            self, pack: ReviewSkillPack, batch_files: list[str]
        ) -> LoadedSkillRef: ...

    SKILL_LOADERS: dict[str, SkillLoader]

---

Revision note (2027-01-01): Incorporated Step 4 advisor review findings — embedded complete `profile.py` dataclass contracts and YAML schema for full `PLANS.md` self-containment, preserved direct `RepoProfile(...)` test compatibility via defaulted trailing fields and helper synthesis, extended `cli._filter_stage0_for_diff()` to all `details["files"]` findings (including transitive `client-imports-server`), fixed `cli.py` `--full` `scanned_files` over-resolution, added explicit `import 'server-only'` non-type-only guard, and tightened Go/TS/coverage edge cases.
