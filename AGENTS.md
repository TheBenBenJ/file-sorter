# file-sorter — Agent Instructions

Operational guide for modifying `file-sorter` cleanly and safely. Full behavior reference: `README.md`.

## 1. Repository Map

| Path | Role |
|---|---|
| `sort.py` | Root CLI entrypoint (`--dry-run`, `--decide`, `--apply`, `--deposit`) and public re-exports (invoked by systemd/launchd jobs) |
| `sorter/activity.py` | Atomic JSONL activity journal (`activity.jsonl`) and `run-status.json` step report writer (read by Dashboard) |
| `sorter/config.py` | Environment variables, paths, thresholds, text assets (`settings.json`, `convention.md`, `rules.md`, `review-rules.md`), core JSON/log/notify helpers |
| `sorter/files.py` | Inbox discovery, OOXML/PDF/text extraction, deduplication, safe path checks, `plan.json` action builder |
| `sorter/topics.py` | Topics (`topics.json`, optional): folders by subject, their part of the filing question, their threshold and tag |
| `sorter/screens.py` | Screenshots of a topic, recognised by OCR on the server (`tesseract`, never a model), planned for the Mac |
| `sorter/moves.py` | Moves the owner asked for (`moves.json`, optional), planned once for the Mac; names found whatever their spelling |
| `sorter/kept.py` | Kept files to ask again when the rules change, daily comparison with the filed documents (`kept-again.json`) |
| `sorter/drive.py` | Google Drive write operations via `rclone` (`DriveError`, `drive_unique`, `drive_move`) |
| `sorter/models.py` | LLM prompts, strict JSON schemas, local OpenAI-compatible model + Antigravity/Claude/Codex CLI routing (stand-ins when the selected agent is signed out, at its limit or missing), shadow comparison, validation |
| `sorter/journal.py` | Dashboard activity journal formatters (`activity.jsonl`) and public French error summaries (`run-status.json`) |
| `sorter/review.py` | Theme-folder review state machine (`Review`), confidence/copy safeguards, and `BILAN` logging |
| `sorter/runner.py` | Execution modes (`main`, `decide`, `apply_plan`, `apply_action`, `deposit`, `move_downloads`, `prune`) |
| `sorter/audit.py` | Read-only tidiness audit (`python3 -m sorter.audit`, writes `tidiness-state.json` for Dashboard) |
| `sorter/rename.py` | Bulk renaming helper (`python3 -m sorter.rename plan\|apply\|undo`) |
| `sorter/apply_plan.py` | Standalone tidying plan applier (`python3 -m sorter.apply_plan verify\|apply\|undo`) |
| `tests/test_sorter.py`, `tests/test_models_and_files.py`, `tests/test_topics.py`, `tests/test_cloud_fallback.py` | Offline `python3 -I` test suites (run in `.github/workflows/ci.yml`) |
| `pyproject.toml` | Ruff and strict mypy configuration (Python 3.14 target, 120-char line length) |

## 2. Invariant Rules & Engineering Standards
- **Root entrypoint**: never rename or move `sort.py` (invoked directly by systemd/launchd jobs and the Mac relay). Keep `sort.py` re-exports intact.
- **Zero-dependency standard library**: keep all runtime code stdlib-only (`python3 -I` compatible).
- **Clean structure & typed models**: keep functions concise (~30–100 lines); use stdlib `@dataclass` models with `.to_dict()` for structured payloads rather than building ad-hoc nested dicts inline.
- **Contracts**: keep French log prefixes (`RANGÉ`, `GARDÉ`, `DOUBLON`, `DÉPOSÉ`, `VERSÉ`, `LAISSÉ`, `PLAN`, `MAC`, `ERREUR`, `SANS RÉPONSE`, `ATTENTE`, `TROP GROS`, `À DÉPOSER`, `BILAN`, `RELU`, `REVU`), French JSON contract keys (`plan.json`, `results.json`, `SCHEMA`, `REVIEW_SCHEMA`, `activity.jsonl`), and French user-facing prompts/notifications unchanged.
- **Language**: 100% of code, filenames, comments, docstrings, tests, docs, and commit messages in **English**.
- **Tests & docs**: every new rule, safeguard, or bug fix requires offline tests in `tests/test_*.py`, and `README.md`/`CLAUDE.md`/`AGENTS.md` must stay up to date.
- **Privacy & secrets**: never commit real `settings.json`, `convention.md`, `rules.md`, `review-rules.md`, `topics.json`, `moves.json`, `data/`, logs, or private filenames.
- **Pull requests** (Benjamin, 15/12/2026): use one dedicated branch and pull request per development, link the ticket and checks, merge after applicable CI passes without waiting for human approval, then verify deployment. If CI explicitly skips all changed paths, record the skipped CI and run local checks. Never push directly to `main` or `production`.
- **Validation**: before every commit, run:
  ```sh
  ruff check . && ruff format --check . && mypy .
  python3 -m py_compile sort.py sorter/*.py tests/test_*.py
  python3 -I tests/test_models_and_files.py
  python3 -I tests/test_sorter.py
  python3 -I tests/test_topics.py
  ```
  (Note: `tests/test_sorter.py` expects Linux `notifier` for 2 notification assertions; CI runs all `tests/test_*.py` on Ubuntu.)
