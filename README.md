# waltz-smell-audit

Local-only periodic audit driver for detecting architecture smells, security boundary violations, missing test coverage, and code smells across target repositories (starting with `hermes-waltz`).

All runtime state (SQLite DB, cached references, generated proposal plans) lives under `~/.local/share/waltz-smell-audit/` so target repositories stay clean.

## Pipeline Overview

`waltz-smell-audit` separates deterministic scanning and state management from isolated AI judgment:

| Stage | Executor | Scope | Default Model |
|---|---|---|---|
| **Stage 0** | Python AST + rules | Layer boundaries, forbidden external imports, runtime import cycles (`TYPE_CHECKING` excluded), God file/function/component LOC, cross-module `_private` imports, security boundary patterns, 1:1 test mirror gaps, optional `--with-cov` | None (0 tokens) |
| **Stage 1** | Isolated `agy` worker | Incremental file-hash batched scan using a compact index and stack-matched categories from `barlevysh/code-smells-skill` | `gemini-4-hydrogen-low` |
| **Stage 2** | Python code + `agy` verifier | Mechanical verbatim `evidence_quote` verification against source files, followed by cross-check filtering to drop false positives, duplicates, and trivial nits | `gemini-4-neon-medium` |
| **Stage 3** | Coordinator AI + User | Brief `pending --json` findings (hiding active `ignored` items), record explicit decisions (`ignore`, `guardrail`, `refactor --with-guardrail`) | Active session |
| **Stage 4** | Isolated `agy` planner | Generate a local markdown refactoring and guardrail proposal for selected items (never edits target repo files) | `gemini-4-neon-high` |

Model IDs are configurable per repository profile (`~/.config/waltz-smell-audit/profiles/<name>.yaml`) and must match `agy models`.

## Deterioration Reopen Policy

When a finding is triaged as `ignore`, the driver stores its current `metric_value` and `file_loc` baseline. Subsequent scans keep the finding hidden from `pending` unless it deteriorates:

- **Count-based rules** (cycles, private imports, security hits): reopens on any count increase.
- **Quantitative rules** (LOC, uncovered percentage): reopens when the metric grows by `>= 20%` (configurable via `deterioration.metric_growth_ratio`).
- **Qualitative code smells**: reopens when the target file's LOC grows by `>= 20%` (configurable via `deterioration.file_loc_growth_ratio`).

Use `pending --include-ignored` to inspect suppressed items at any time.

## Setup

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/). Stage 0 (`--arch-only`) runs with pure Python and requires no LLM CLI; Stage 1/2/4 workers require the `agy` CLI.

```bash
git clone https://github.com/HatsuneMiku3939/waltz-smell-audit.git
cd waltz-smell-audit
uv sync
```

Create your local repository profile under `~/.config/waltz-smell-audit/profiles/` (searched before the repository's `profiles/` directory; overridable with `WALTZ_SMELL_AUDIT_PROFILES_DIR`):

```bash
mkdir -p ~/.config/waltz-smell-audit/profiles
cp profiles/hermes-waltz.example.yaml ~/.config/waltz-smell-audit/profiles/hermes-waltz.yaml
# Edit repo_path in ~/.config/waltz-smell-audit/profiles/hermes-waltz.yaml
```

Cache the `code-smells-skill` reference repository locally (used by Stage 1):

```bash
mkdir -p ~/.local/share/waltz-smell-audit/vendor
git clone --depth 1 https://github.com/barlevysh/code-smells-skill.git \
  ~/.local/share/waltz-smell-audit/vendor/code-smells-skill
```

## CLI Usage

```bash
# Full audit (Stage 0 deterministic + Stage 1/2 incremental code smells)
.venv/bin/waltz-smell-audit scan --profile hermes-waltz --json

# Fast deterministic Stage 0 scan only (0 LLM tokens)
.venv/bin/waltz-smell-audit scan --profile hermes-waltz --arch-only --json

# Scan only files changed since a git ref (injects bounded git diff focus hints)
.venv/bin/waltz-smell-audit scan --profile hermes-waltz --since HEAD~1 --json

# Force full Stage 1/2 rescan and include dynamic pytest coverage
.venv/bin/waltz-smell-audit scan --profile hermes-waltz --full --with-cov --json

# Fetch canonical pending/reopened findings for briefing
.venv/bin/waltz-smell-audit pending --profile hermes-waltz --json

# Record a triage decision (requires exact snapshot SHA from pending output)
.venv/bin/waltz-smell-audit triage \
  --id f_ff12cb58 \
  --snapshot <git_sha> \
  --action refactor \
  --with-safety-net \
  --with-guardrail \
  --reason "Lock behavior before refactor, break cycle, and add AST guardrail test" \
  --json

# Generate local markdown refactoring & guardrail proposal (read-only on target repo)
.venv/bin/waltz-smell-audit plan --profile hermes-waltz --json

# Stateless diff-scoped PR review (auto-matches profile from --repo, read-only on audit.db)
.venv/bin/waltz-smell-audit review --repo /path/to/repo-or-worktree --base master --json
```

### Exit Codes

- `0`: Success (or idempotent no-op)
- `2`: Gate or precondition refusal (`STALE_SNAPSHOT`, `LOCKED`, `PROFILE_NOT_FOUND`, `NO_PLANNED_FINDINGS`, `INVALID_TRANSITION`)
- `1`: Runtime or worker failure

## Adding Another Repository

Copy [`profiles/hermes-waltz.example.yaml`](profiles/hermes-waltz.example.yaml) to `~/.config/waltz-smell-audit/profiles/<repo-name>.yaml` and update `name`, `repo_path`, `scan_roots`, `layers`, `forbidden_external_imports`, `security_boundaries`, and `test_coverage`.

## Repository Layout

```text
waltz-smell-audit/
├── docs/DESIGN.md                     # Architecture, schema, and spike measurements
├── OPERATOR.md                        # Canonical operator manual for the Coordinator AI
├── profiles/hermes-waltz.example.yaml # Example per-repo rules and model tier overrides
├── skill/SKILL.md                     # Thin Coordinator AI entry skill
├── src/waltz_smell_audit/             # Driver implementation (Stage 0, 1/2, 4, SQLite, CLI)
└── tests/                             # Unit and mocked worker tests
```

To install the thin Coordinator AI entry skill, symlink [`skill/SKILL.md`](skill/SKILL.md) into your skills directory (for example, `~/.gemini/config/skills/waltz-smell-audit/SKILL.md`). Operational details live in [`OPERATOR.md`](OPERATOR.md).

## Development

```bash
.venv/bin/pytest -rs
.venv/bin/ruff check src tests
```
