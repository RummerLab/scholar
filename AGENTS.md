# AGENTS.md

Agent-focused guidance for this repository ([AGENTS.md format](https://agents.md/)). Human-facing docs live in `README.md`.

## Project overview

Google Scholar scraper and Flask API (`RummerLab/scholar`). Runtime deps: `requirements.txt`. Lint/test deps: `requirements-dev.txt` (includes runtime via `-r requirements.txt`). Docker base image: official Python slim on Debian trixie (`base/Dockerfile` pins the version). Production Compose pulls web/cron from GHCR; `docker-compose.build.yml` adds local builds using `scholar-base:latest`. CI/release builds use `docker-bake.hcl` to share the base on native AMD64 and ARM64 runners.

## Setup commands

```bash
python3.15 -m venv scholar   # Windows: py -3.15 -m venv scholar
# Windows: scholar\Scripts\activate
source scholar/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt   # ruff + pytest
```

Secrets: copy `.env.template` → `.env`. Never commit `.env` or `google-credentials.json` (both gitignored).

## Lint and format (mandatory)

After every edit to Python files, before considering a task complete:

```bash
ruff check . --fix && ruff format .
```

Or: `python -m ruff check . --fix && python -m ruff format .`

- `ruff check .` — lint (`--fix` where possible)
- `ruff format .` — format
- Fix any remaining Ruff issues before finishing

## Scheduled jobs

`scripts/scholar.cron` (schedule) and `scripts/cron_job.py` (jobs, scholar IDs) are copied root-owned outside `/app` by `cron/Dockerfile`, because cron runs them as root; jobs drop to `app_user`, take their environment from PID 1 and log to `docker logs`. Never write that environment to disk or logs.

## Testing

```bash
pip install -r requirements-dev.txt
pytest tests/ -v
# CI excludes integration tests:
python -m pytest tests/ -m "not integration and not credentials"
# Production image + Gunicorn smoke check (requires Docker):
python -m tests.smoke_web
# Cron daemon runs the scheduled jobs in a built cron image:
python -m tests.smoke_cron --image scholar-cron:smoke
```

Add or update tests for code you change. Fix failures before finishing.

API contracts use synthetic data for Rummer, Wu, and Bergseth in `tests/api_support.py`. Those contracts protect RummerLab and Nicholas-Wu-Lab website consumers of this API. When changing `/scholar/...`, `/altmetric/...`, `/google-citations/...`, or `/crossref/...` response shapes, update the fixtures and shared `assert_website_*` helpers in `tests/api_support.py` so unit tests and `smoke_web` stay aligned—do not thin fixtures below fields those sites read. Keep production smoke tests independent of secrets and upstream services (no live `api.rummerlab.com` checks in CI). Only Python 3.15 is supported. CI checks it (keep the `ci.yml` matrix in step with `base/Dockerfile` and `.github/dependency-policy.json`), plus both container architectures through `images.yml`. To release, set `version` in `pyproject.toml` through a PR, then push the matching `vMAJOR.MINOR.PATCH` tag, which starts `docker-release.yml`; do not also run `Release`, or the version is published twice. Branch rules should require the `Release checks` status. Only tested releases advance the `latest` image tags used by Watchtower.

## Code quality

- Refactor when touching code; remove dead code and obsolete files; keep the repo lean
- Prefer small, focused modules; clear names (`get_doi_from_url` not `fetch`); type hints where helpful
- DRY: extract shared helpers when the same block appears 2+ times
- Error handling: catch explicitly; log and re-raise or return meaningful values
- Comments explain *why*, not *what*; docstrings for public functions
- Python: PEP 8 (Ruff), `snake_case` / `PascalCase`, prefer `pathlib` where practical
- Path containment under user-influenced dirs: use `src.path_safety.safe_path_under` (CodeQL-friendly `realpath` + `startswith`), not only `Path.resolve` / `relative_to`

## README and docs

`README.md` is the primary human documentation. Keep it accurate when you change:

- Features, scripts, setup, env vars (also `.env.template`), API, dependencies, Docker/run commands

Checklist: working examples, current install steps, remove outdated sections.

## Security

- Do not commit secrets, tokens, or service-account JSON
- Do not weaken path/DOI validation without a security-minded reason
- Prefer rotating credentials if they may have been exposed

## Maintaining this file

Treat `AGENTS.md` as living agent docs (replaces former `.cursor/rules/*.mdc`):

- Add guidance when recurring patterns, tooling, or pitfalls emerge
- Update when standards change; remove redundant or conflicting text
- Keep sections focused and actionable; prefer concrete commands over vague advice


## Pull requests

For repository code changes, create a focused branch, commit and push the changes, and open a pull request by default. Do not stop with local-only edits unless the user explicitly asks for that. Leave unrelated working-tree changes out of the commit.

Before merging any pull request:

1. **Read all comments** on the PR — conversation comments, review comments (including those on specific lines), and bot comments. Address or acknowledge them. Do not merge while review feedback is unresolved.
2. **Wait for CI to complete successfully.** GitHub Actions (and other required checks) on the PR must finish and pass. Do not merge while checks are pending, failed, cancelled, or skipped when they are required. If CI fails, fix the cause and wait for a green run before merging.

## Dependency release policy

Images and CI install hash-pinned `requirements*.lock`; direct constraints remain in `requirements*.txt`. Regenerate with `python scripts/dependency_release.py update` using pinned uv, and commit the locks with any `requirements*.txt` change: CI runs `dependency_release.py check`, which fails when they disagree (including Dependabot PRs that raise a floor above the locked version). Preserve the three-day release age, bounded upgrades, production-graph release decision, and exact-commit validation in the nightly workflows. Developer-only updates must not publish a release. Container checks use native ARM64 and AMD64 runners with no credentials or external-service access.
