# Scholar API

This project uses a home server cronjob to scrape [Google Scholar](https://scholar.google.com.au/) data via the [scholarly](https://github.com/scholarly-python-package/scholarly) Python package and the Google Sheets to get the journal's impact factor (IF) and the publication's [DOI](https://doi.org/).

The JSON can then be used, for example, by uploading the data to a publicly accessible server via Secure Copy (SCP) or rsync, which serves the JSON data via a Flask application.

News and media coverage for the lab site lives in [rummerlab-website `data/media.ts`](https://github.com/RummerLab/rummerlab-website/blob/main/data/media.ts) — this API no longer scrapes or serves news/media.

See also [Zotero](https://www.zotero.org/), an [open source citation manager](https://github.com/zotero/zotero).

`python3.15 -m venv scholar && source scholar/bin/activate`

## Installation

### Prerequisites

- Python 3.15 (the only supported version)
- Flask
- scholarly
- Wikipedia

### Setup

1. Clone this repository to your local machine.
2. Install the required packages.
3. Setup.

    ```bash
    git clone https://github.com/RummerLab/scholar.git
    cd scholar
    python3.15 -m venv scholar  # Windows: py -3.15 -m venv scholar
    source scholar/bin/activate
    pip install -r requirements.txt
    # Optional: lint + test tools
    pip install -r requirements-dev.txt
    ```

4. Test run.

    ```bash
    python main.py ynWS968AAAAJ
    ```

## Docker

Images are based on the official Python slim image for Debian 13 (trixie); [`base/Dockerfile`](base/Dockerfile) pins the version. The stack includes:

- **web** – Gunicorn + Flask API serving scholar data
- **cron** – Runs the main scraper and DOI metrics revalidation on a schedule

**Cron schedule** ([`scripts/scholar.cron`](scripts/scholar.cron), UTC): full scholar pipeline (`python -u main.py <id>`) at **00:00 daily** for each scholar ID in [`scripts/cron_job.py`](scripts/cron_job.py); DOI metrics revalidation at **02:00 daily**. Jobs run as `app_user` with the container's environment, so `.env` changes apply once the container is recreated. A failed scholar does not stop the others, and a job waits for the previous one to finish. Output and failures (`FAILED ...`) appear in the container logs:

```bash
docker compose logs cron
```

To run a whole job now: `docker compose exec cron python /usr/local/lib/scholar/cron_job.py scrape` (or `revalidate`).

### Odroid / GHCR deployment

The default `docker-compose.yml` pulls release images from GitHub Container Registry:

- `ghcr.io/rummerlab/scholar:latest` — web API
- `ghcr.io/rummerlab/scholar-cron:latest` — scheduled scraper

Both images support **linux/arm64** (including the Odroid-M2 with a 64-bit Ubuntu OS) and **linux/amd64**. Docker selects the correct architecture automatically. Playwright Chromium requires a 64-bit OS; 32-bit ARM is not supported. Images become available after the first successful release containing these changes.

For an existing installation in `~/scholar`, after the changes are merged and the first release images have been published:

```bash
cd ~/scholar
git pull --ff-only
docker compose pull
docker compose up -d --no-build --remove-orphans
docker compose ps
curl --fail http://localhost:8000/health
```

Keep your existing `.env` and `google-credentials.json`. The Compose project name, container names, port **8000**, and named volumes are unchanged, so running these commands from the same directory preserves existing scholar data and caches. If you previously used `-p` or `COMPOSE_PROJECT_NAME`, keep that same project name. Do not remove the volumes. `--remove-orphans` removes the obsolete, exited base service. For a new installation, copy `.env.template` to `.env` and supply your Google credentials before starting.

If either image returns an authentication error, the package owner must make **both** packages public under the RummerLab organization’s Packages → package → Package settings → Change visibility. GHCR packages are initially private even for public repositories ([GitHub documentation](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)). Alternatively, use `docker login ghcr.io` with a classic GitHub token with `read:packages`; private pulls by Watchtower also require its registry authentication configuration ([Watchtower documentation](https://containrrr.dev/watchtower/private-registries/)). No registry token belongs in the repository or image.

### Upgrading from v1.2.31

- In the existing `.env`, set `FRESH_DATA_SECONDS=43200`. The old value, `82800`, can skip a daily scrape. Then run `git pull --ff-only` and `docker compose up -d --no-build`; Watchtower does not apply `.env` or Compose changes.
- `?refresh=1` on the DOI endpoints is ignored unless `ALLOW_REFRESH=1`. `MAX_RETRIES` and `RETRY_BASE_DELAY` are no longer read.
- The DOI endpoints answer `503` when an upstream outage leaves nothing to serve, instead of `401` or `404`. Co-author entries no longer include their publication lists once refetched.
- The `downloaded_files` volume is no longer used. Running without Docker needs Python 3.15.

### Automatic updates with your existing Watchtower

Both services have `com.centurylinklabs.watchtower.enable=true`. Keep your existing Watchtower container: it will monitor these images by default, or when configured with `--label-enable`. If it restricts updates to container names, include **scholar_web** and **scholar_cron**; if it uses `--scope`, add its matching `com.centurylinklabs.watchtower.scope` label to both services. Ensure it is configured to update containers, rather than only monitor them. See [Watchtower container selection](https://containrrr.dev/watchtower/container-selection/).

With `SCHOLAR_IMAGE_TAG=latest` (the default), each successful stable release advances both `latest` tags; Watchtower pulls changed images and recreates the containers on its existing schedule, retaining their volumes and configuration. Each recreation briefly interrupts that service. Watchtower does not apply future Compose or `.env` changes: apply those with `git pull --ff-only` and `docker compose up -d --no-build`.

For a manual update:

```bash
docker compose pull && docker compose up -d --no-build
```

To pin or roll back both services, set `SCHOLAR_IMAGE_TAG` in `.env` to a published version such as `v1.2.3`, then run the same command. A version pin stops following new releases; restore `latest` to resume. Rollback retains the data volumes. The original [containrrr/watchtower project](https://github.com/containrrr/watchtower) is archived; the image labels work with your existing installation.

### Building locally

Local builds remain available through an explicit Compose override. Build the shared runtime first, then build and start web/cron:

```bash
docker compose -f docker-compose.yml -f docker-compose.build.yml build base
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

The override disables Watchtower updates for the locally built containers. For CI-style builds sharing the base automatically, use `docker buildx bake -f docker-bake.hcl --load` (requires Buildx); this produces `scholar:smoke` and `scholar-cron:smoke` for the host architecture.

For local (non-Docker) browser-based DOI fetching on sites that block plain HTTP, install [Scrapling](https://github.com/D4Vinci/Scrapling) browser deps with `scrapling install` after `pip install -r requirements.txt`.

### DOI lookup

A DOI is read from the publication's URL or page, with publisher additions such as `/full`, `.full.pdf`, bioRxiv versions and OUP article numbers removed. A trailing number that could be part of the DOI is kept only if doi.org has that longer DOI registered. If the URL gives nothing, the title is searched on Crossref, then on Google (first 5 results). A title-based match must have the same title, allowing for case, punctuation, markup, truncation with an ellipsis and a missing subtitle. For a Google result, the title is checked against Crossref's record, or against the page if Crossref does not have the DOI.

The Google step is rationed: at most 10 title searches per scholar per run, a title Google had no DOI for is not searched again for 30 days (`cache/google_title_misses.json`), and searching stops for the run when Google returns an error or nothing at all.

### When Google Scholar blocks publication pages

Scholar may answer a publication page with a "Verifying" check. The scraper recognises it and does not retry or try to get past it; after 3 in a row it requests no more publication pages for that scholar's run. Publications without Scholar details are requested first, so later runs reach different ones. Coauthor profile pages are still requested, with the same limit of their own.

Details then come from the profile listing and [Crossref](https://api.crossref.org/documentation):

- A stored record keeps its details and gets the new citation count. Crossref is asked only if it has no authors or no DOI, and only fills empty fields. If a record was completed from Crossref and the listing's title, year or citation text has since changed (a preprint now listed as the journal article, say), it is looked up again, and replaced as a whole only on a confident match.
- A new publication is completed from Crossref only if one work agrees with the listing: the same title, an author with the scholar's full family name and first initial, a year within one of the listed year, the same journal and volume where both give them, and preprint or published version as listed. Records completed this way have `"details_source": "crossref"` and are replaced when the Scholar page can be read again. Their `authors_standardised` is built from Crossref's separate family and given names, and marked `"authors_source": "crossref"` so later runs keep it.
- Otherwise the record holds only what the profile lists (title, year, citation text and citation count). Nothing is parsed out of the citation text, and no Google search is made. Such a title is looked up on Crossref again after 30 days.
- Conference and symposium listings are not looked up and get no DOI.

A run like this is complete if the profile was listed in full. It is not if Crossref could not be asked about most of the publications that needed it.

### Caching

HTTP responses are cached with [requests-cache](https://requests-cache.readthedocs.io/) in `cache/` (SQLite). This includes:

- Scholarly (Google Scholar) requests
- DOI API requests (doi.org, shortdoi.org)
- Scrapling (browser-fetched HTML for DOI extraction)
- Web page fetches for DOI extraction

The `doi.org` redirect check used to verify DOIs bypasses this cache, so that CAPTCHA pages are neither stored nor replayed. CAPTCHA pages met while fetching web pages for DOI extraction are removed from the cache.

Set `CACHE_DIR` to change the cache location; `CACHE_EXPIRE_SECONDS` (default: 30 days) to control expiry.

Wait for containers to be ready (check status with `docker compose ps`). Then to manually run the script:

```bash
# First check if containers are ready
docker compose ps

# If containers are running, execute the script
docker compose exec --user app_user cron python main.py ynWS968AAAAJ

# If you get a "container is restarting" error, check logs
docker compose logs web
```

### Testing SOCKS5 proxies

If you use `SOCKS5_PROXIES` (see `.env.template`), you can test each proxy from inside the web container:

```bash
docker exec scholar_web python -c "
import os, requests
from urllib.parse import quote
raw = os.environ.get('SOCKS5_PROXIES', '').strip()
if not raw:
    print('No SOCKS5_PROXIES set'); exit(0)
for i, entry in enumerate([p.strip() for p in raw.replace(';', chr(10)).splitlines() if p.strip()]):
    parts = entry.split('|', 2)
    if len(parts) < 3:
        print(f'Proxy {i+1}: invalid format'); continue
    host_port, user, passw = parts[0].strip(), parts[1].strip(), parts[2].strip()
    url = 'socks5://' + quote(user, safe='') + ':' + quote(passw, safe='') + '@' + host_port
    try:
        r = requests.get('https://api.altmetric.com/v1/doi/10.1038/nature.2014.14950', proxies={'http': url, 'https': url}, timeout=15)
        print(f'Proxy {i+1} ({host_port}): OK')
    except Exception as e:
        print(f'Proxy {i+1} ({host_port}): FAIL - {e}')
"
```

```bash
docker exec scholar_web python -c "
import os, requests
from urllib.parse import quote
raw = os.environ.get('SOCKS5_PROXIES', '').strip()
if not raw:
    print('No SOCKS5_PROXIES set'); exit(0)
for i, entry in enumerate([p.strip() for p in raw.replace(';', chr(10)).splitlines() if p.strip()]):
    parts = entry.split('|', 2)
    if len(parts) < 3:
        print(f'Proxy {i+1}: invalid format'); continue
    host_port, user, passw = parts[0].strip(), parts[1].strip(), parts[2].strip()
    url = 'socks5://' + quote(user, safe='') + ':' + quote(passw, safe='') + '@' + host_port
    try:
        r = requests.get('https://www.altmetric.com/details/doi/10.1038/s41586-025-08665-0', proxies={'http': url, 'https': url}, timeout=30)
        print(f'Proxy {i+1} ({host_port}): OK status={r.status_code}')
    except Exception as e:
        print(f'Proxy {i+1} ({host_port}): FAIL - {e}')
"
```

Test whether each proxy is blocked by Google Scholar (CAPTCHA / "unusual traffic"). This script **only uses SOCKS5_PROXIES** (it does not use Tor). The revalidation app tries **Tor first**, then SOCKS5, so if Tor is blocked you will see "blocked on all proxies" even when SOCKS5 work in this test. To use SOCKS5 only in the app, unset `TOR_PROXY` in `.env`.

```bash
docker exec scholar_web python -c "
import os, requests
from urllib.parse import quote
raw = os.environ.get('SOCKS5_PROXIES', '').strip()
if not raw:
    print('No SOCKS5_PROXIES set'); exit(0)
headers = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Referer': 'https://scholar.google.com/',
}
block_signals = ('captcha', 'recaptcha', 'unusual traffic', 'automated queries', 'our systems have detected', 'sorry, we have detected')
scholar_url = 'https://scholar.google.com/scholar?hl=en&as_sdt=0%2C5&q=' + quote('10.1111/1365-2435.70147') + '&btnG='
for i, entry in enumerate([p.strip() for p in raw.replace(';', chr(10)).splitlines() if p.strip()]):
    parts = entry.split('|', 2)
    if len(parts) < 3:
        print(f'Proxy {i+1}: invalid format'); continue
    host_port, user, passw = parts[0].strip(), parts[1].strip(), parts[2].strip()
    url = 'socks5://' + quote(user, safe='') + ':' + quote(passw, safe='') + '@' + host_port
    try:
        r = requests.get(scholar_url, headers=headers, proxies={'http': url, 'https': url}, timeout=30)
        lower = r.text.lower()
        blocked = any(s in lower for s in block_signals) or 'scholar.google.com' not in (r.url or '')
        if blocked:
            print(f'Proxy {i+1} ({host_port}): BLOCKED (CAPTCHA or rate limit)')
        else:
            print(f'Proxy {i+1} ({host_port}): OK (not blocked) status={r.status_code}')
    except Exception as e:
        print(f'Proxy {i+1} ({host_port}): FAIL - {e}')
"
```

The app tries **TOR_PROXY first** (up to 3 attempts), then **each SOCKS5 proxy** in order. If Tor is blocked (common), you see 3 blocked warnings then 4 more for SOCKS5; if SOCKS5 also return blocked (e.g. different query or rate limit), you see "blocked on all 7". To try SOCKS5 only: unset `TOR_PROXY` in `.env` and re-run revalidation. To see why a response was treated as blocked, run with `LOG_LEVEL=DEBUG` and check logs for "Blocked response: url=...".

### Revalidating DOI metrics cache

Refreshes Crossref, Altmetric, and Google Scholar cache. Runs daily at 02:00 in the cron container. DOIs are read from `scholar_data` (all publications with a DOI):

```bash
docker exec scholar_web python -u scripts/revalidate_doi_metrics.py
```

- **Phase 1 (every run):** Refetches DOIs with no Google Scholar cache or with a blocked/warning cache (missing or previously failed), so they are retried on each daily run. DOIs never tried go first, then those tried longest ago.
- **Phase 2 (weekly):** Revalidates DOIs whose successful Google Scholar cache is older than a week (the age of the Altmetric cache does not count), oldest first. Each run takes at most a fifth of the successful entries (at least 10), so a backlog is spread over several days.

A DOI skipped because Scholar is blocked is left as it was, including `last_fetch`. The script exits with status 1 only when no DOI it tried could be checked (each raised an error, or returned no data because a lookup failed); old data kept during a block or outage does not count as a failure.

To **remove DOIs from the data and cache** so they no longer appear or get refetched, run `scripts/remove_dois_from_data_and_cache.py DOI [DOI ...]` (e.g. `docker exec scholar_web python scripts/remove_dois_from_data_and_cache.py 10.1093/conphys/coab030 10.14288/1.0071389`). The DOIs, and the Scholar IDs of the publications removed, are added to `scholar_data/excluded_dois.txt`, which later scrapes and revalidation runs honour. To undo a removal, delete both the DOI line and that publication's ID line (the `citation_for_view=` value in its Scholar link) from that file; the publication returns on the next full scrape. The `/altmetric`, `/google-citations` and `/crossref` endpoints still answer requests for an excluded DOI.

Both phases force a fresh Google Scholar lookup (`force_refresh`), so the proxy chain is retried instead of returning a cached warning; the exception is a Phase 1 retry for a DOI whose only warning is from Altmetric, which leaves Scholar alone. If Scholar blocks the request, returns a page that is not a search result (such as a consent wall) or the request fails, a previously cached citation count is kept. A count is only read from a result whose title matches the Crossref title; if neither the DOI nor the title search lists the article, the previous count is also kept, with `last_fetched_result` set to `not_found`. The forced lookup also refetches Crossref, and Phase 2 forces a Crossref refetch of its own. If Crossref is unavailable (network error, rate limit, server error or unreadable response), previously successful Crossref data, citation counts and Altmetric data are kept, even when expired, and Crossref is asked again later; only a 404 or 410 from Crossref is treated as not found. Altmetric is not forced. If the Altmetric page cannot be read (network error, blocked or rate-limited request, server error or unrecognised page), previously successful Altmetric data is kept, even when expired; a DOI with no previous data is returned with a null score. Either is retried by the first API request or daily run after 12 hours. Only a 404 or 410 from Altmetric is treated as not tracked. Altmetric's counts, and sometimes the score, come from a second (badge) request. If that fails for any reason, including a 404, values read from the page are used, the rest keep their previously cached values, and the entry is retried after 12 hours in the same way. A blocked Altmetric request (403, 429 or a server error) is retried through the next proxy. Run manually after fixing proxies to fill in missing DOIs.

## Project structure

- `main.py` – Full Scholar scrape with DOI enrichment and idempotency (`last_fetched`)
- `src/scholar_fetcher.py` – Author, coauthors, publications from scholarly (with retries)
- `src/doi_resolver.py` – DOI lookup and resolution (with retries)
- `src/output.py` – Load/save JSON, `schema_version`, `last_fetched`
- `src/publication_merge.py` – Matching the Scholar listing to stored records
- `src/scholar_block.py` – Recognising Scholar's check page
- `src/crossref_details.py` – Publication details from Crossref when a page is blocked
- `src/google_search_budget.py` – Limit on Google title searches
- `src/checkpoint.py` – Progress of an unfinished scrape
- `src/atomic_json.py` – Atomic writes for the shared JSON files
- `src/time_limit.py` – Wall-clock limit for a scrape
- `src/config.py` – Config loaded from `.env`
- `src/retry.py` – Retry decorator with exponential backoff
- `src/logging_config.py` – Structured logging (text or JSON)
- `src/excluded_dois.py` – Publications removed on purpose
- `src/time_budget.py` – Overall time limit for the upstream requests of one API request

Output JSON includes `schema_version` and `last_fetched`.

## Development

Coding agents should follow [`AGENTS.md`](AGENTS.md) ([format](https://agents.md/)).

### Linting and formatting

This project uses [Ruff](https://docs.astral.sh/ruff/) for linting and formatting. Run after code changes:

```bash
ruff check . --fix && ruff format .
```

### Testing

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -m "not integration and not credentials"
```

This is the same suite used in CI. It includes Flask response contracts and a real local HTTP server for the Rummer, Wu, and Bergseth profiles (`g9B1IoQAAAAJ` for Brock), publications, and DOI metrics. Synthetic data and isolated temporary caches keep these checks independent of production data, credentials, and upstream API availability. Contracts lock website-facing fields used by RummerLab and Nicholas-Wu-Lab: profile citation indices and coauthors, publication `doi`/`bib.title`/`num_citations`, Google Scholar `citations`, Altmetric score plus bibliographic metadata and mention counts, and Crossref `message` metadata (`title`, `container-title`, `author`, `issued`, `URL`, `is-referenced-by-count`). Tests also cover author validation, encoded DOIs, cache revalidation, pagination, missing/corrupt data, and provider error responses.

Tests marked `integration` contact external services or need browsers. Run them explicitly with `python -m pytest tests/ -m integration`; credential tests require `google-credentials.json`. Run lint and format before committing:

```bash
ruff check . && ruff format --check .
```

### Production smoke test and releases

With Docker running, execute from the repository root (works on Windows and Linux):

```bash
python -m tests.smoke_web
```

This builds the actual base and web Dockerfiles, starts the web image with its production Gunicorn command and non-root user, waits for its Docker health check, and verifies profile, publication, and metric responses over HTTP for all three scholars. It mounts synthetic profiles and fresh DOI caches from a temporary directory and disables external networking. The container is removed after the check, including on failures, and its logs are printed. To check an image already built, use `python -m tests.smoke_web --no-build --image scholar-web:smoke`.

GitHub Actions runs Ruff, the offline suite on Python **3.15** (the Docker runtime and only supported version), and production image checks on native **AMD64 and ARM64** runners. Both architectures build the actual web and cron images through `docker-bake.hcl`, verify the web HTTP contracts, launch Chromium without network access, and have the cron daemon run both scheduled jobs (`tests/smoke_cron.py`). These checks run on pull requests, pushes to `main`/`master`, and `v*` tags. The single **Release checks** status fails if any required job fails, is cancelled, or is skipped. Test result XML is uploaded as workflow artifacts. Configure **Release checks** as a required status in the repository's branch protection/ruleset.

To publish, first set the new `version` in `pyproject.toml` through a pull request and merge it. Then push the matching stable tag, choosing an unused version:

```bash
git switch main
git pull --ff-only
git tag v1.2.3
git push origin v1.2.3
```

Pushing the tag starts the **Docker release** workflow; do not start a release workflow as well, or the version is published twice. Watch it with `gh run list --workflow docker-release.yml`.

The workflow rejects branches, prerelease tags and tags that differ from the version in `pyproject.toml`, reruns CI, then builds and tests both architectures before pushing architecture-specific GHCR tags. Only after both succeed does it assemble the versioned multi-platform images, create the GitHub release, and advance the `latest` tags for Watchtower. Version tags include the `v` (for example, `ghcr.io/rummerlab/scholar:v1.2.3`). Publication uses the workflow's `GITHUB_TOKEN` with `packages:write`, with no extra registry secret. The two image tags update sequentially; rerun a failed release run (`gh run rerun <run-id> --failed`) to complete a partial publication. Rerunning an older version whose tag matches its `pyproject.toml` deliberately moves `latest` back to that version.

Use this workflow for releases; direct publication through the GitHub UI bypasses the checks and image publication. The workflow does not SSH to the Odroid: Watchtower handles container updates once the deployment uses GHCR images. No test suite guarantees upstream services or live websites remain available; these checks protect the repository's API contracts and production images.

### Security scanning

GitHub CodeQL default setup is enabled for this repo. Ensure **Python** is included under Settings → Code security → CodeQL analysis (Actions alone will not cover these path-injection findings). Keep secrets out of git: `.env` and `google-credentials.json` are gitignored — use `.env.template` as the template only.

## Starting the API server

**Docker (production-style):** the `web` image starts **[Gunicorn](https://docs.gunicorn.org/)** (`server:app`), not Flask’s development server. Access logs and errors go to stdout/stderr for `docker compose logs`.

```bash
docker compose pull
docker compose up -d --no-build
```

The API is available at `http://localhost:8000` (Docker maps 8000→5000).

**Local development:** use Flask’s built-in server (handy for quick runs; do not use as production):

```bash
python server.py
```

### API Endpoints

Project and contributor credits are available at `/humans.txt`, served as UTF-8 plain text
from the repository's `humans.txt` file.

A guide for AI agents ([llms.txt format](https://llmstxt.org/)) is served at `/llms.txt` from
the repository's `llms.txt` file. It covers this API and links to the news, media and paper
feeds on rummerlab.com. Update it when routes change. `robots.txt` allows only `/llms.txt`
and `/humans.txt`.

| URL | Method | Description |
|-----|--------|-------------|
| `/` | GET | Welcome message |
| `/health` | GET | Health check |
| `/scholars` | GET | List available scholar IDs |
| `/scholar/<id>` | GET | Get scholar data by ID (e.g. `/scholar/ynWS968AAAAJ`) |
| `/scholar/<id>/gscholar` | GET | Profile and citation totals without publications; `?include_publications=1` includes them |
| `/scholar/<id>/publications` | GET | Publications page; `?limit=50&offset=0` (maximum limit 200) |
| `/altmetric/<doi>` | GET | Altmetric score for a DOI (cached 2 weeks). 401 if not Rummer/Bergseth/Wu, 503 if that cannot be checked |
| `/google-citations/<doi>` | GET | Google Scholar citation count for a DOI (cached 2 weeks). 401 if not Rummer/Bergseth/Wu, 503 if that cannot be checked |
| `/crossref/<doi>` | GET | Crossref works API data for a DOI (cached 1 month). 404 if not found, 503 if Crossref is unavailable |

A 503 means an upstream outage stopped the lookup and nothing is cached, so it says nothing about the publication; its `Retry-After` header gives the seconds to wait (300), and it is sent with `Cache-Control: no-store`. 401 and 404 are kept for definite answers.

Clients may cache a DOI response for 1 day, or for 5 minutes when `last_fetched_result` is `error` or `blocked`.

The three DOI endpoints ignore `?refresh=1` and serve from cache as usual, unless the server sets `ALLOW_REFRESH=1`.

A DOI request has 17 seconds for all of its upstream lookups (Crossref, Altmetric, Google Scholar and every proxy attempt), so previously cached data arrives before the website gives up at 20 seconds. Within that time Crossref is limited to 8 seconds and each proxy attempt to 5, and a proxy that has timed out is not tried again for the same request. When the lookup cannot finish, previously cached data is served as after any other failed lookup, and the daily revalidation job retries it with no overall limit, 30 seconds per attempt and the full proxy chain.

### Environment variables

- `SCHOLAR_IMAGE_TAG` – Compose image tag for both services (default: `latest`; use a published version to pin/roll back)
- `FLASK_HOST` – Bind host (default: `0.0.0.0`)
- `FLASK_PORT` – Bind port (default: `5000`)
- `SCHOLAR_DATA_DIR` – Path to scholar JSON files (default: `scholar_data`)
- `CACHE_DIR` – HTTP cache directory (default: `cache`)
- `CACHE_EXPIRE_SECONDS` – Cache expiry (default: 30 days)
- `ALLOW_REFRESH` – Set to `1` to let `?refresh=1` bypass the cache on `/altmetric`, `/google-citations` and `/crossref` (default: off; local development only, as any caller could then force upstream fetches)
- `FRESH_DATA_SECONDS` – Skip full fetch if data is newer (default: 7 days; `.env.template` sets 12 hours, so that the daily run is not skipped when start times move)
- `SCRAPE_TIMEOUT_SECONDS` – Time limit for one scholar's fetch (default: 14400, 4 hours; `0` disables). See [Scraper runs](#scraper-runs)
- `ALLOW_PUBLICATION_SHRINK` – Set to `1` for one run to accept a much shorter publication list (default: off). See [Scraper runs](#scraper-runs)
- `COAUTHOR_DELAY`, `PUBLICATION_DELAY` – Rate limiting (seconds)
- `LOG_FORMAT` – Set to `json` for structured JSON logs (e.g. in Docker)
- `LOG_LEVEL` – Logging level (default: `INFO`). Messages go to stdout; no log files are written by the application

## Scraper runs

`python main.py <id>` fetches the profile, every publication and then every coauthor (profile totals only, not their publications), and writes `scholar_data/<id>.json` once, when the run completes. `last_fetched` is the time that run started.

- **Progress** is saved to `scholar_data/<id>.checkpoint`, which the API never lists or serves. A run that is killed or times out leaves the served file as it was, and the next run continues from the checkpoint (records over 7 days old are fetched again). Delete the file to start over.
- **Matching:** the current Scholar listing decides which publications exist and their order. Stored DOIs are matched on `author_pub_id` and reused without requests; blank links are looked up again, and a stored DOI with a publisher addition is corrected. Publications with no DOI are searched for again on each completed run, within the Google search limit above.
- **Failures:** a publication or coauthor that cannot be fetched keeps its stored record and is tried again on the next run. A blocked page is not a failure (see [above](#when-google-scholar-blocks-publication-pages)). If more than half of either fail, or Crossref fails for most of the publications that needed it, the run exits non-zero, `last_fetched` is not advanced and the checkpoint is kept; a first-ever run then publishes nothing.
- **Shorter lists:** an empty publication list, or one at least 20% (and 3 entries) shorter than the stored one, is treated as a bad response: the run exits non-zero and changes nothing. If the removals are real, run once with `ALLOW_PUBLICATION_SHRINK=1`, for example `docker compose exec --user app_user -e ALLOW_PUBLICATION_SHRINK=1 cron python main.py <id>`. A truncated coauthor list keeps the stored one.
- **Time limit:** Scholar blocks can make `scholarly` retry forever, so each scholar is limited to `SCRAPE_TIMEOUT_SECONDS` (Unix only). As an estimate, 250 publications and 100 coauthors take one to two hours at the default delays, most on a first run with many DOI lookups.
- **Impact factors:** if the Google Sheet cannot be read, stored values are kept.

## Container releases and nightly dependency updates

Production Compose pulls GHCR images with native ARM64 (Odroid) and AMD64 support. After merging this change and publishing the first release, run from the existing deployment directory:

```bash
git pull --ff-only
docker compose pull
docker compose up -d --no-build --remove-orphans
docker compose ps
```

Keep the same Compose project name and existing volumes/bind mounts. Keep your `.env` and credentials; do not delete production data. The existing Watchtower installation can follow `latest` using the containers' `com.centurylinklabs.watchtower.enable=true` labels. If Watchtower filters names or scopes, include these containers in that configuration. No second Watchtower instance is needed. Watchtower applies new images, while future Compose and environment changes still need `git pull` and `docker compose up`. GHCR packages must be public for anonymous pulls; alternatively configure registry authentication in Docker and Watchtower.

Use the Compose tag variable `SCHOLAR_IMAGE_TAG` to pin both services to a published `vMAJOR.MINOR.PATCH` tag for rollback. Local builds use `docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build` (Scholar must first build its base service with the same two files).

`docker-release.yml` publishes stable `v*` tag pushes, manual runs with an existing version tag, and calls from the nightly updater. It checks the exact release commit, validates both native architectures without secrets or upstream services, publishes the GitHub release, then updates the multi-platform `latest` tags. To publish manually, push an unused stable version tag on `main` that matches the version in `pyproject.toml`; see [Production smoke test and releases](#production-smoke-test-and-releases). The normal `GITHUB_TOKEN` needs contents/packages write permission; no PAT is required. Tag publication created by `GITHUB_TOKEN` does not trigger other workflows, so nightly calls the reusable release workflow explicitly.

Nightly updates run at 00:27 Australia/Brisbane. Python direct constraints live in `requirements.txt` and `requirements-dev.txt`; their generated `requirements.lock` and `requirements-dev.lock` pin the full graph with hashes. uv excludes versions uploaded in the last **three days** and keeps upgrades within each locked package's major (within its minor for 0.x), without downgrading. The age gate reduces exposure to newly compromised releases; it does not guarantee package safety.

Only a changed **production** Python graph creates a patch version, tag, GitHub release, and image. This includes transitive and platform-specific runtime changes. Developer tooling and hash-only lock changes are committed after checks but do not release. With no changes, the run does nothing. Tests, lint, and a local production image smoke test run before a production update is committed; the release then checks both architectures. The bot refuses to rebase if `main` changed during validation, and pushes the tested commit/tag atomically. Branch rules must allow this bot to push dependency commits to `main`; failures remain visible in Actions rather than bypassing protections.

To refresh manually, install `uv==0.14.0`, then run `python scripts/dependency_release.py update`. Do not edit generated lockfiles by hand. CI runs `python scripts/dependency_release.py check` (with `requirements-dev.lock` installed) and fails when a lock does not satisfy its requirements file, without looking for newer releases. A Dependabot PR that only raises a floor passes if the locked version already meets it; otherwise run `update` on its branch and commit the locks. Nightly uses existing stable tags when choosing the next patch version, even if project metadata previously lagged behind a release.
