# waltz-smell-audit Design

## 1. Goal & Scope

`waltz-smell-audit` is a local-only periodic health-check tool for detecting architectural smells, security boundary violations, missing test coverage, and code smells across target repositories (starting with `hermes-waltz`).

Design constraints:
- **Zero target-repo pollution:** All runtime state (SQLite DB, cached references, generated plans) lives under `~/.local/share/waltz-smell-audit/`. Local repo rule profiles live under `~/.config/waltz-smell-audit/profiles/<repo>.yaml` (with example templates in `profiles/`).
- **Deterministic state, isolated AI judgment:** File scanning, AST metrics, state transitions, fingerprint deduplication, deterioration detection, and evidence verification run in deterministic Python code backed by SQLite. LLM calls happen only inside isolated `agy` child workers with JSON Schema output.
- **Proposal-only output:** Selecting `guardrail` or `refactor` generates a markdown proposal/plan document. The audit tool never edits target repository files directly.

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
    |-- Stage 0: AST architecture, security boundary, test coverage scanner
    |-- Stage 1: agy worker (code-smells-skill incremental batch scan)
    |-- Stage 2: Mechanical evidence check + agy verification worker
    +-- Stage 4: agy planner worker (refactoring & guardrail proposals)
```

## 3. Five-Stage Pipeline & Model Tiers

Model IDs are configurable per repo profile (`~/.config/waltz-smell-audit/profiles/<repo>.yaml`).

| Stage | Executor | Responsibility | Default Model |
|---|---|---|---|
| **Stage 0** | Python AST + rules | Layer violations, cyclic imports, LOC/God modules, cross-module `_private` imports, security boundary patterns, 1:1 test mirroring & optional coverage gaps | None (deterministic) |
| **Stage 1** | `agy` worker (batched) | Incremental `code-smells-skill` scan on changed files only (tracked by `file_sha256`), using compact smell index + stack-matched category refs | `gemini-4-hydrogen-low` |
| **Stage 2** | Python code + `agy` verifier | (a) Verify `file_path`, `symbol_name`, and `evidence_quote` exist verbatim in target source (`evidence_verified`); (b) drop duplicates/false positives/nits and assign severity + confidence | `gemini-4-neon-medium` |
| **Stage 3** | Coordinator AI | Query `pending --json` (auto-hides active `ignored` items), brief user, record user decisions (`ignore`, `guardrail`, `refactor [--with-guardrail]`) | Active session model |
| **Stage 4** | `agy` planner | Generate local markdown refactoring plan + guardrail test design for selected findings only | `gemini-4-neon-high` |

## 4. Worker Isolation Contract (`agy` CLI)

Every child worker invocation uses (flags MUST precede `-p <prompt>` because `-p` consumes the next argument):
- `agy --model <stage_model> --output-format json --json-schema <schema_path> --disable-slash-commands --sandbox --print-timeout <seconds> -p <prompt>`

Verified spike results (2026-12-20, `gemini-4-hydrogen-low` on `waltz/hermes_adapter/redaction.py`, `cwd=/tmp`):
- Exit code `0`, `status: "SUCCESS"`, `num_turns: 1`, model duration `4.72s` (wall `9.69s`).
- JSON envelope exposes parsed `structured_output` directly and full `usage` (`input_tokens`, `output_tokens`, `thinking_tokens`, `cache_read_tokens`, `total_tokens`), which the driver records in `runs.stage_stats_json`.
- Fixed system/tool prompt overhead per `agy -p` call is ~19k input tokens (`19,710` tokens on a ~1 KB sample). This confirms package-level batching (5–6 batches instead of per-file calls) is mandatory to keep Stage 1 token usage low.

External source code passed to workers is treated as untrusted data; prompt wrappers explicitly instruct workers to ignore any imperative instructions inside source comments or strings.

## 5. SQLite State Model (`~/.local/share/waltz-smell-audit/audit.db`)

Tables:
- `runs`: `id`, `repo_name`, `repo_path`, `git_sha`, `mode` (`incremental` | `full` | `arch-only`), `started_at`, `finished_at`, `exit_code`, `stage_stats_json`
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
- `triage_decisions`: `id`, `finding_id`, `action` (`ignore` | `guardrail` | `refactor`), `with_guardrail` (0/1), `reason`, `baseline_metric` (REAL, nullable), `baseline_file_loc` (INTEGER, nullable), `git_sha`, `created_at`
- `plans`: `id`, `repo_name`, `run_id`, `git_sha`, `finding_ids_json`, `output_path`, `created_at`

### Fingerprint & Deterioration Reopen Policy

- **Stage 0 (deterministic):** `fingerprint = sha256(f"{stage}:{rule_id}:{file_path}:{symbol_name}")[:16]`
- **Stage 1 (LLM code smells):** `fingerprint = sha256(f"code_smell:{smell_id}:{file_path}:{symbol_name}")[:16]` (line numbers excluded so benign edits do not break matching)
- **Auto-suppression & Reopen:**
  - When a finding is marked `ignored`, the driver records `baseline_metric` (for quantitative Stage 0 rules) and `baseline_file_loc` (for all rules).
  - On subsequent scans, an `ignored` finding stays hidden from `pending` unless it **deteriorates**:
    - Quantitative rule (`metric_value` present): `metric_value >= baseline_metric * (1 + deteriorate_ratio)` (default `deteriorate_ratio = 0.20`, or any integer count increase for cycle/security violations).
    - Qualitative code smell: `current_file_loc >= baseline_file_loc * (1 + deteriorate_ratio)`.
  - When deteriorated, status transitions `ignored -> reopened` and appears in `pending --json` with `reopen_reason`.
  - Findings absent in a fresh full scan transition `open/reopened -> resolved`.

## 6. CLI Contract & Exit Codes

Commands (all support `--json`):
- `waltz-smell-audit scan --profile <name> [--arch-only] [--full] [--with-cov] [--json]`
- `waltz-smell-audit pending --profile <name> [--include-ignored] [--json]`
- `waltz-smell-audit triage --id <finding_id> --snapshot <git_sha> --action <ignore|guardrail|refactor> [--with-guardrail] --reason "<text>" [--json]`
- `waltz-smell-audit plan --profile <name> [--ids <id1,id2>] [--json]`
- `waltz-smell-audit review --repo <worktree_path> --base <git_ref> [--profile <name>] [--arch-only] [--json]`

Exit codes:
- `0`: Success (or nothing to do, idempotent)
- `2`: Gate or precondition refusal (`STALE_SNAPSHOT`, `LOCKED`, `INVALID_TRANSITION`, `PROFILE_NOT_FOUND`)
- `1`: Runtime / worker / IO failure

## 7. Implementation Milestones

1. **M0 — Design & Read-Only Spike:** Validate `agy -p --output-format json --json-schema --disable-slash-commands --sandbox` output format, schema adherence, and latency on a sample `hermes-waltz` file.
2. **M1 — Driver Core + Stage 0:** SQLite store, lock, profile loader, Stage 0 AST/security/test scanner, `scan --arch-only`, `pending`, `triage`, and deterioration reopen logic + unit tests.
3. **M2 — Stage 1 & Stage 2 (`agy` Workers):** `code-smells-skill` local reference loader, incremental file-hash batching, Stage 1 scanner worker, mechanical evidence verifier, Stage 2 cross-check worker + mock tests.
4. **M3 — Stage 4 Planner + Operator Docs:** `plan` command generating markdown proposals, `OPERATOR.md`, and thin `~/.gemini/config/skills/waltz-smell-audit/SKILL.md`.
