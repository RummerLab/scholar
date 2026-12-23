import io
import re
import time
from functools import lru_cache
from urllib.parse import parse_qsl, urlparse

import pdfplumber
import requests
import requests_cache
from googlesearch import search

from .logger import print_error, print_info, print_misc, print_warn

# List of websites that block web scrapers
sites_blocking_scrappers = ["www.sciencedirect.com", "journals.biologists.com"]

# Dic of domains and times last scraped
last_scraped = {}

# Kept short: the daily cron job reaches this
CAPTCHA_MAX_ATTEMPTS = 4
CAPTCHA_RETRY_DELAY_SECONDS = 10

# Challenge page markup, and challenge page titles. A page that only loads reCAPTCHA
# or embeds its widget is an ordinary page. The lookarounds skip "recaptcha-form".
CAPTCHA_PAGE_PATTERN = re.compile(
    r"gs_captcha_ccl|rc-doscaptcha-body|(?<![\w-])captcha-form(?![\w-])"
    r"|<title[^>]*>[^<]*"
    r"(?:are you a (?:robot|human)|robot check|captcha challenge|verify (?:that )?you are)",
    re.IGNORECASE,
)

# Hosts that doi.org registers for articles served from another host
HOST_ALIASES = {"linkinghub.elsevier.com": "www.sciencedirect.com"}

# Query parameters that do not identify an article (utm_* is ignored too)
TRACKING_PARAMS = frozenset(
    "af casa_token casaa_token cookieset dgcid download fbclid fr gclid guestaccesskey "
    "jsessionid login mobileui needaccess redirectedfrom ref rr rss sessionid sid src "
    "token via".split()
)


def get_url_content(url):
    """
    Fetch the HTML content from a URL. Uses requests-cache for caching.
    """
    if urlparse(url).hostname not in sites_blocking_scrappers:
        html = get_url_content_using_requests(url)
    else:
        html = None
    if html is None:
        print_misc(f"Trying to fetch content via Scrapling (headless browser) {url}")
        time.sleep(10)
        html = get_url_content_using_scrapling(url)
    if html is None:
        print_error(f"Failed to fetch content for {url}")
        return None
    return html


def get_doi(url, author):
    """Get DOI from URL or page content."""
    # First try to extract DOI from URL
    doi = extract_doi_from_url(url)
    if doi:
        print_info(f"Found DOI in URL: {doi}")
        return doi

    # Then try to get it from page content
    html = get_url_content(url)
    if not html:
        return None

    # Try to get DOI from metadata
    dois_in_metadata = extract_doi_metadata(html)
    if dois_in_metadata:
        if len(dois_in_metadata) == 1:
            print_info(f"Found single DOI in metadata: {dois_in_metadata[0]}")
            return dois_in_metadata[0]

        # If multiple DOIs found, try to find the most relevant one
        for doi in dois_in_metadata:
            if check_doi_via_api(doi, url):
                print_info(f"Verified DOI via API: {doi}")
                return doi

    # Parse the page for DOIs
    dois_parsed = parse_dois(html, url, author)
    if dois_parsed:
        for doi in dois_parsed:
            if check_doi_via_api(doi, url):
                print_info(f"Verified DOI via API: {doi}")
                return doi

    print_warn(f"No verified DOI found for {url}")
    return None


def get_doi_from_title(pub_title, author):
    """
    Get DOI for a publication by title. Tries Crossref API first, then Google Search.
    """
    if not pub_title or not pub_title.strip():
        return None

    # Try Crossref API first (fast, no rate limits for reasonable use)
    from .crossref import search_doi_by_title

    author_last = author.strip().split()[-1] if author and author.strip() else ""
    doi = search_doi_by_title(pub_title.strip(), author_last)
    if doi:
        print_info(f"Found DOI via Crossref title search: {doi}")
        return doi

    # Fall back to Google Search
    print_misc(f"Crossref found nothing. Trying Google Search for: {pub_title[:60]}...")
    domain = "google.com"
    if domain in last_scraped and time.time() - last_scraped[domain] < 30:
        print_misc(f"Sleeping for 1 second to avoid being blocked by {domain}")
        time.sleep(1)
    last_scraped[domain] = time.time()

    results = search(pub_title)
    for result in results:
        print_warn(f"Getting DOI from Google Search result {result}")
        doi = get_doi(result, author)
        if doi:
            return doi
    return None


def get_content_from_pdf(pdf_bytes, url):
    try:
        # Handle both string and bytes input
        if isinstance(pdf_bytes, str):
            pdf_bytes = pdf_bytes.encode("utf-8")

        pdf_file = io.BytesIO(pdf_bytes)
        with pdfplumber.open(pdf_file) as pdf:
            # get page from url hash - e.g., https://repository.library.noaa.gov/view/noaa/42440/noaa_42440_DS1.pdf#page=124
            page_num = url.split("#page=")[-1] if "#page=" in url else None
            if page_num:
                if not page_num.isdigit():
                    print_warn(f"Invalid page number: {page_num}")
                try:
                    target_page = pdf.pages[
                        int(page_num) - 1
                    ]  # Convert page number from 1-based to 0-based index
                    return target_page.extract_text()
                except IndexError:
                    print_warn(f"Page {page_num} not found in PDF")

            text = ""
            for page in pdf.pages:
                text += page.extract_text() + " "
            return text.strip()
    except Exception as e:
        print_error(f"An error occurred while extracting text from PDF: {e}")
        return None


def _evict_from_http_cache(response):
    """Remove a response, and any redirect hops leading to it, from the global cache."""
    if not requests_cache.is_installed():
        return
    cache = requests_cache.get_cache()
    hops = [*response.history, response]
    keys = [key for hop in hops if (key := getattr(hop, "cache_key", None))]
    cache.delete(*keys, requests=[hop.request for hop in hops])


def _get_unless_captcha(url, **kwargs):
    """
    requests.get that returns None for a CAPTCHA page and keeps it out of the global
    cache. A CAPTCHA cached by an earlier run is evicted and requested again.
    """
    resp = requests.get(url, **kwargs)
    for _ in range(2):
        is_html = "text/html" in resp.headers.get("Content-Type", "")
        # Error statuses are not cached, and the caller tracks sites that answer 403
        if not (resp.ok and is_html and has_captcha(resp.text)):
            return resp
        _evict_from_http_cache(resp)
        if not getattr(resp, "from_cache", False):
            break
        resp = requests.get(url, **kwargs)
    print_warn(f"Captcha page returned for {url}")
    return None


@lru_cache(maxsize=1000)
def get_url_content_using_requests(url):
    """Fetch the HTML content using requests (cached via requests-cache)."""

    domain = urlparse(url).hostname
    if domain in last_scraped and time.time() - last_scraped[domain] < 30:
        print_misc(f"Sleeping for 10 seconds to avoid being blocked by {domain}")
        time.sleep(10)

    last_scraped[domain] = time.time()

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        resp = _get_unless_captcha(url, headers=headers, timeout=30)
        if resp is None:
            return None
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")

        if "application/pdf" in content_type or url.lower().endswith(".pdf"):
            print_misc(f"Extracting text from PDF {url}")
            return get_content_from_pdf(resp.content, url)
        if "text/html" in content_type:
            return resp.text

        print_error(f"Unsupported content type: {content_type}")
        return None
    except requests.HTTPError as err:
        print_error(f"Error fetching content from {url}: {err}")
        if err.response is not None and err.response.status_code == 403:
            site = urlparse(url).hostname
            print_warn(f"Adding {site} to sites_blocking_scrappers to prevent future attempts")
            sites_blocking_scrappers.append(site)
        return None
    except requests.RequestException as e:
        print_error(f"Request error: {e}")
        return None


def _get_html_from_scrapling_response(page) -> str | None:
    """Extract raw HTML string from a Scrapling fetcher response."""
    try:
        if hasattr(page, "body") and page.body is not None:
            encoding = getattr(page, "encoding", None) or "utf-8"
            return page.body.decode(encoding, errors="replace")
        text = getattr(page, "text", None)
        if isinstance(text, str):
            return text
        if hasattr(page, "html"):
            return page.html
        if hasattr(page, "root") and page.root is not None:
            from lxml import etree

            return etree.tostring(page.root, encoding="unicode", method="html")
    except Exception:
        pass
    return None


def _fetch_html_with_stealthy_fetcher(url: str) -> str | None:
    """Fetch HTML with Scrapling's browser engine when it is usable."""
    try:
        from scrapling.fetchers import StealthyFetcher
    except ImportError:
        print_misc("[ERROR] Scrapling fetchers not available; run: pip install scrapling[fetchers]")
        return None
    except Exception as e:
        print_misc(f"[WARN] Scrapling browser fetcher unavailable: {e}")
        return None

    try:
        page = StealthyFetcher.fetch(url, headless=True, timeout=60000)
        return _get_html_from_scrapling_response(page)
    except Exception as e:
        print_misc(f"[WARN] Scrapling browser fetch failed: {e}")
        return None


def _fetch_html_with_fetcher_session(url: str) -> str | None:
    """Fetch HTML with Scrapling's static engine as a lightweight fallback."""
    try:
        from scrapling.fetchers import FetcherSession
    except ImportError:
        print_misc("[ERROR] Scrapling fetchers not available; run: pip install scrapling[fetchers]")
        return None
    except Exception as e:
        print_misc(f"[ERROR] Scrapling static fetcher unavailable: {e}")
        return None

    try:
        with FetcherSession(
            impersonate="chrome",
            timeout=60,
            stealthy_headers=True,
            follow_redirects=True,
            retries=2,
            retry_delay=1,
            verify=True,
        ) as session:
            response = session.get(url)
        status_code = int(getattr(response, "status_code", 0) or 0)
        if status_code and not 200 <= status_code < 400:
            print_misc(f"[WARN] Scrapling static fetch returned status {status_code} for {url}")
            return None
        return _get_html_from_scrapling_response(response)
    except Exception as e:
        print_misc(f"[ERROR] Scrapling static fetch failed: {e}")
        return None


@lru_cache(maxsize=1000)
def get_url_content_using_scrapling(url):
    """Fetch HTML content using Scrapling when plain requests fail."""

    domain = urlparse(url).hostname
    if domain in last_scraped and time.time() - last_scraped[domain] < 30:
        print_misc(f"Sleeping for 10 seconds to avoid being blocked by {domain}")
        time.sleep(10)
    last_scraped[domain] = time.time()

    try:
        if url.lower().endswith(".pdf"):
            print_misc(f"Browser: Extracting text from PDF {url}")
            try:
                resp = _get_unless_captcha(url, timeout=60)
                if resp is None:
                    return None
                resp.raise_for_status()
                if resp.content:
                    return get_content_from_pdf(resp.content, url)
            except requests.RequestException as e:
                print_error(f"Error downloading PDF: {e}")
                return None

        for fetch in (_fetch_html_with_stealthy_fetcher, _fetch_html_with_fetcher_session):
            html = fetch(url)
            if html and not has_captcha(html):
                return html
        return None
    except Exception as e:
        print_misc(f"[ERROR] An error occurred in get_url_content_using_scrapling: {e}")
        return None


def extract_doi_metadata(html):
    if html is None:
        return []

    # <meta name="prism.doi" content="doi:10.1038/nclimate2195"/>
    # <meta name="dc.identifier" content="doi:10.1038/nclimate2195"/>
    # <meta name="DOI" content="10.1038/nclimate2195"/>
    # <meta name="citation_doi" content="10.1038/nclimate2195"/>
    # pattern = r'<meta name="[^"]*doi[^"]*" content="doi:?(10.\d{4,9}/[-._()/:A-Z0-9]+)"'
    # pattern = r'<meta name="[^"]*doi[^"]*" content="doi:?(10\.\d{4,9}/[-._()/:A-Z0-9]+)"'

    # Check HTML meta tags for DOIs
    pattern = r"<meta name=\".*\" content=\"(?:doi:)?(10\.\d{4,9}/[-._()/:a-zA-Z0-9]+)\""
    matches = list(dict.fromkeys(re.findall(pattern, html, re.IGNORECASE)))
    if matches:
        return matches

    # Check HTML for DOIs a tag with class doi e.g., a.doi on https://www.sciencedirect.com/science/article/abs/pii/S1095643313002031
    pattern = r'<a[^>]*class="[^"]*doi[^"]*"[^>]*href="https://doi.org/([^"]+)"'
    matches = list(dict.fromkeys(re.findall(pattern, html, re.IGNORECASE)))
    if matches:
        return matches

    return []


def parse_dois(html, url, author):
    # Check rest of HTML for DOIs, note that some of these will be references to other papers and not the current paper
    pattern = r"(?:https://doi.org/[^\/])?(10.\d{4,9}/[-._()/:a-zA-Z0-9]+)"
    # In page order, without any trailing /full
    found = re.findall(pattern, html, re.IGNORECASE)
    matches = list(dict.fromkeys(match.split("/full")[0] for match in found))
    if matches:
        print_warn(f"MIGHT BE WRONG DOI: {matches}")
        # Check to see if DOI is valid and has author name in the html
        slug = urlparse(url).path.rstrip("/").split("/")[-1]
        for doi in matches:
            if slug and slug in doi:
                # A short slug also appears in references, so only stop here if the
                # DOI really points at this page; otherwise keep looking.
                print_warn(f"DOI CONTAINS SLUG: {doi}")
                if check_doi_via_api(doi, url):
                    return [doi]
                continue
            # Remove matches that are too long to be DOIs
            if len(doi) > 60:
                print_warn(f"DOI TOO LONG ({len(doi)} characters): {doi}")
                continue
            print_warn(f"Checking DOI: {doi}")
            if not check_doi_via_api(doi, url):
                print_warn(f"Failed to verify DOI via API: {doi}")
                continue
            if not check_doi_via_redirect(
                doi, url, html, author
            ):  # Check if the DOI redirects to the URL
                print_warn(f"Failed to verify DOI via redirect: {doi} goes to {url}")
                continue
            # Check html contains author name
            link = get_doi_link(doi)
            print_misc(link)
            doi_html = get_url_content(link) if link else None
            if not doi_html:
                print_warn(f"Failed to verify DOI: Could not fetch {link}")
                continue
            if author not in doi_html:
                print_warn(f"Failed to verify DOI: Author not found in HTML of {link}")
                continue
            return [doi]
    return []


def normalise_url(url):
    replacements = {
        "/abs/": "/",
        "/article/": "/",
        "/articles/": "/",
        "http://": "https://",
        "//www.": "//",
    }
    parsed_url = urlparse(url)
    # Remove query and fragment parts
    normalized_url = parsed_url._replace(query="", fragment="").geturl()
    normalized_url = normalized_url.rstrip("/")
    for old, new in replacements.items():
        normalized_url = normalized_url.replace(old, new)
    return normalized_url


def _canonical_path_parts(parts):
    """Treat article-abstract and article-lookup path segments as article."""
    return ["article" if p in ("article-abstract", "article-lookup") else p for p in parts]


def _matches_doi_lookup(lookup, other):
    """
    Match <journal>/article-lookup/doi/<prefix>/.../<id> against
    <journal>/article(-abstract)/.../<id>/..., which share no other path shape.
    """
    if "article-lookup" not in lookup:
        return False
    i = lookup.index("article-lookup")
    doi_parts = lookup[i + 2 :]
    if i == 0 or lookup[i + 1 : i + 2] != ["doi"] or len(doi_parts) < 2:
        return False
    return (
        other[:i] == lookup[:i]
        and other[i : i + 1] in (["article"], ["article-abstract"])
        and doi_parts[-1] in other[i + 1 :]
    )


def _identifying_params(url):
    """Query parameters that may identify an article, keyed by name."""
    params: dict[str, set[str]] = {}
    for key, value in parse_qsl(urlparse(url).query, keep_blank_values=True):
        name = key.lower()
        # ScienceDirect's "?via%3Dihub" decodes to a bare "via=ihub"
        if name.split("=")[0] in TRACKING_PARAMS or name.startswith("utm_"):
            continue
        if not value:  # A bare "?123" is itself the identifier
            name, value = "", key
        params.setdefault(name, set()).add(value)
    return params


def _queries_conflict(url1, url2):
    """True if a parameter carried by both URLs identifies different things."""
    params1, params2 = _identifying_params(url1), _identifying_params(url2)
    return any(params1[name] != params2[name] for name in params1.keys() & params2.keys())


def are_urls_equal(url1, url2):
    """Return True if two URLs appear to point at the same article."""
    if _queries_conflict(url1, url2):
        return False
    if normalise_url(url1) == normalise_url(url2):
        return True

    parsed_url1 = urlparse(url1)
    parsed_url2 = urlparse(url2)
    host1 = HOST_ALIASES.get(parsed_url1.hostname, parsed_url1.hostname)
    host2 = HOST_ALIASES.get(parsed_url2.hostname, parsed_url2.hostname)
    if not host1 or host1 != host2:
        return False

    parts1 = [p for p in parsed_url1.path.split("/") if p]
    parts2 = [p for p in parsed_url2.path.split("/") if p]
    if not parts1 or not parts2:
        return False
    if len(parts1) > 1 and parts1[-2:] == parts2[-2:]:
        return True
    if _canonical_path_parts(parts1) == _canonical_path_parts(parts2):
        return True
    return _matches_doi_lookup(parts1, parts2) or _matches_doi_lookup(parts2, parts1)


def extract_doi_from_url(url):
    """Extract DOI from URL."""
    # Common DOI patterns in URLs
    patterns = [
        r"10\.\d{4,9}/[-._;()/:A-Z0-9]+(?![.][a-z]+)",  # Basic DOI pattern
        r"doi/(?:abs/|full/|pdf/)?([^?#]+)",  # DOI in path
        r"doi:([^?#/]+/[^?#/]+)",  # DOI with prefix
    ]

    for pattern in patterns:
        matches = re.findall(pattern, url, re.IGNORECASE)
        if matches:
            # Take the first match that looks like a valid DOI
            for match in matches:
                if isinstance(match, tuple):
                    match = match[0]
                if re.match(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", match):
                    return match

    return None


@lru_cache(maxsize=1000)
def check_doi_via_redirect(doi, expected_url, expected_html, author):
    """Check that the DOI redirects to the expected URL or to a page naming the author."""
    if not doi:
        return False

    domain = "doi.org"
    if domain in last_scraped and time.time() - last_scraped[domain] < 30:
        print_misc(f"Sleeping for 1 second to avoid being blocked by {domain}")
        time.sleep(1)
    last_scraped[domain] = time.time()

    short_url = f"https://doi.org/{doi}"
    headers = {"User-Agent": "Googlebot/2.1 (+http://www.google.com/bot.html)"}
    try:
        for attempt in range(1, CAPTCHA_MAX_ATTEMPTS + 1):
            # Not requests.get: src.cache_config patches it, which would store CAPTCHA
            # pages (including on redirect hops) and replay them to every retry.
            with requests_cache.OriginalSession() as session:
                resp = session.get(short_url, headers=headers, timeout=100)
            resp.raise_for_status()
            page_html = resp.text
            if not has_captcha(page_html):
                break
            print_warn(f"Captcha encountered on {doi} attempt {attempt}")
            if attempt == CAPTCHA_MAX_ATTEMPTS:
                print_misc(f"Failed to verify DOI {doi} against {expected_url}. Returning False.")
                return False
            delay = CAPTCHA_RETRY_DELAY_SECONDS * attempt
            print_misc(f"Sleeping for {delay} seconds")
            time.sleep(delay)

        if are_urls_equal(resp.url, expected_url):  # Redirected to the expected URL
            return True

        if author in page_html:
            print_warn(f"Verifying DOI: '{author}' found in HTML of {doi}.")
            return True
    except requests.HTTPError as err:
        print_misc(f"HTTP error {err.response.status_code} for DOI {doi}: {err}")
    except requests.RequestException:
        pass
    return False


def has_captcha(html):
    return bool(CAPTCHA_PAGE_PATTERN.search(html))


@lru_cache(maxsize=1000)
def get_doi_api(doi):
    if not doi:
        return None

    domain = "doi.org"
    if domain in last_scraped and time.time() - last_scraped[domain] < 30:
        print_misc(f"Sleeping for 1 second to avoid being blocked by {domain}")
        time.sleep(1)
    last_scraped[domain] = time.time()

    api_url = f"https://doi.org/api/handles/{doi}"
    try:
        resp = requests.get(api_url, timeout=30)
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as err:
        print_error(f"HTTP error {err.response.status_code} for DOI {doi}: {err}")
        return None
    except requests.RequestException as e:
        print_error(f"Request error for DOI {doi}: {e}")
        return None


def get_doi_resolved_link(doi):
    if not doi:
        return None
    data = get_doi_api(doi)
    if not data:
        return None
    link = None
    try:
        for value in data["values"]:
            if value["type"] == "URL":
                link = value["data"]["value"]
    except Exception as e:
        print_error(f"Failed to get resolved link for DOI {doi}: {e}")
    return link


# Verify the DOI against the URL
def check_doi_via_api(doi, expected_url):
    """Verify DOI points to expected URL using the doi.org handle API."""
    try:
        resolved_url = get_doi_resolved_link(doi)
        if not resolved_url:
            return False

        return are_urls_equal(resolved_url, expected_url)
    except Exception as e:
        print_warn(f"Error checking DOI via API: {str(e)}")
        return False


def get_doi_link(doi):
    if not doi:
        return None
    link = get_doi_resolved_link(doi)
    if link:
        return "https://doi.org/" + doi
    return None


@lru_cache(maxsize=1000)
def get_doi_short_api(doi):
    if not doi:
        return None

    domain = "shortdoi.org"
    if domain in last_scraped and time.time() - last_scraped[domain] < 30:
        print_misc(f"Sleeping for 1 second to avoid being blocked by {domain}")
        time.sleep(1)
    last_scraped[domain] = time.time()

    short_doi_url = f"https://shortdoi.org/{doi}?format=json"
    try:
        resp = requests.get(short_doi_url, timeout=30)
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as err:
        print_error(f"HTTP error {err.response.status_code} for short DOI {doi}: {err}")
        return None
    except requests.RequestException as e:
        print_error(f"get_doi_short_api() request error: {e}")
        return None


def get_doi_short(doi):
    if not doi:
        return None
    data = get_doi_short_api(doi)
    if data:
        return data["ShortDOI"]
    return None


def get_doi_short_link(doi_short):
    if not doi_short:
        return None
    return "https://doi.org/" + doi_short
