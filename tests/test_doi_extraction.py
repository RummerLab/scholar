"""DOI extraction from URLs and page metadata."""

from types import SimpleNamespace

import pytest
import requests

from src import doi

WILEY = "https://onlinelibrary.wiley.com/doi"
OUP = "https://academic.oup.com/conphys"
SICI = "10.1002/(sici)1097-0010(199601)70:1<1::aid-jsfa1>3.0.co;2-x"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # Wiley
        (f"{WILEY}/10.1111/gcb.15127", "10.1111/gcb.15127"),
        (f"{WILEY}/10.1111/GCB.15127/full", "10.1111/gcb.15127"),
        (f"{WILEY}/full/10.1111/gcb.15127", "10.1111/gcb.15127"),
        (f"{WILEY}/epdf/10.1111/jfb.13985", "10.1111/jfb.13985"),
        (f"{WILEY}/10.1111/jfb.13985/EPDF", "10.1111/jfb.13985"),
        (f"{WILEY}/abs/10.1111/jfb.13985?casa_token=abc:def", "10.1111/jfb.13985"),
        (f"{WILEY}/10.1111%2Fgcb.15127", "10.1111/gcb.15127"),
        (f"{WILEY}/10.1111%252Fgcb.15127/abstract", "10.1111/gcb.15127"),
        (f"{WILEY}/{SICI}", SICI),
        (
            f"{WILEY}/10.1002/(SICI)1097-0010(199601)70:1%3C1::AID-JSFA1%3E3.0.CO;2-X/abstract",
            SICI,
        ),
        (f"{WILEY}/10.1111/gcb.15127;jsessionid=0A1B2C", "10.1111/gcb.15127"),
        # OUP, including the trailing article number and title slug
        (f"{OUP}/article/doi/10.1093/conphys/coab030", "10.1093/conphys/coab030"),
        (f"{OUP}/article/doi/10.1093/conphys/coaa138/6067462", "10.1093/conphys/coaa138"),
        (f"{OUP}/article-abstract/doi/10.1093/icb/icz100/5524666", "10.1093/icb/icz100"),
        (f"{OUP}/article-lookup/doi/10.1093/conphys/coab030", "10.1093/conphys/coab030"),
        (
            f"{OUP}/article-pdf/doi/10.1093/conphys/coaa138/34612345/coaa138.pdf",
            "10.1093/conphys/coaa138",
        ),
        ("https://academic.oup.com/x/article/doi/10.1242/123456/6067462", "10.1242/123456"),
        # Company of Biologists
        (
            "https://journals.biologists.com/jeb/article/doi/10.1242/jeb.243973/277264/A-title",
            "10.1242/jeb.243973",
        ),
        # Frontiers
        (
            "https://www.frontiersin.org/articles/10.3389/fmars.2021.724913/full",
            "10.3389/fmars.2021.724913",
        ),
        (
            "https://www.frontiersin.org/journals/marine-science/articles/10.3389/FMARS.2021.724913/pdf",
            "10.3389/fmars.2021.724913",
        ),
        # Springer and Nature
        (
            "https://link.springer.com/article/10.1007/s00227-020-03740-8",
            "10.1007/s00227-020-03740-8",
        ),
        (
            "https://link.springer.com/content/pdf/10.1007/s00227-020-03740-8.pdf",
            "10.1007/s00227-020-03740-8",
        ),
        (
            "https://link.springer.com/chapter/10.1007/978-3-030-12345-6_5",
            "10.1007/978-3-030-12345-6_5",
        ),
        ("https://www.nature.com/articles/nclimate2195", None),
        # Elsevier
        ("https://doi.org/10.1016/S0140-6736(20)30183-5", "10.1016/s0140-6736(20)30183-5"),
        ("https://www.sciencedirect.com/science/article/pii/S1095643313002031", None),
        (
            "https://www.thelancet.com/journals/lancet/article/PIIS0140-6736(20)30183-5/fulltext",
            None,
        ),
        # bioRxiv
        (
            "https://www.biorxiv.org/content/10.1101/2020.01.01.123456v1",
            "10.1101/2020.01.01.123456",
        ),
        (
            "https://www.biorxiv.org/content/10.1101/2020.01.01.123456v2.full.pdf",
            "10.1101/2020.01.01.123456",
        ),
        (
            "https://www.biorxiv.org/content/10.1101/123456v1.abstract",
            "10.1101/123456",
        ),
        ("https://www.biorxiv.org/content/10.1101/123456v1.full-text", "10.1101/123456"),
        ("https://www.biorxiv.org/content/10.1101/123456v1.full.pdf+html", "10.1101/123456"),
        (
            "https://www.medrxiv.org/content/10.1101/123456v3.supplementary-material",
            "10.1101/123456",
        ),
        # Emerald and De Gruyter
        (
            "https://www.emerald.com/insight/content/doi/10.1108/BFJ-01-2020-0001/full/html",
            "10.1108/bfj-01-2020-0001",
        ),
        (
            "https://www.degruyter.com/document/doi/10.1515/mammalia-2020-0001/html",
            "10.1515/mammalia-2020-0001",
        ),
        # Versions that are part of the DOI
        (
            "https://www.researchsquare.com/article/10.21203/rs.3.rs-12345/v1",
            "10.21203/rs.3.rs-12345/v1",
        ),
        ("https://doi.org/10.6084/m9.figshare.123456.v1", "10.6084/m9.figshare.123456.v1"),
        # PLOS
        (
            "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0012345",
            "10.1371/journal.pone.0012345",
        ),
        (
            "https://journals.plos.org/plosone/article/file?id=10.1371%2Fjournal.pone.0012345&type=printable",
            "10.1371/journal.pone.0012345",
        ),
        # Royal Society, and Taylor & Francis
        (
            "https://royalsocietypublishing.org/doi/full/10.1098/rspb.2020.0001",
            "10.1098/rspb.2020.0001",
        ),
        (
            "https://royalsocietypublishing.org/doi/pdf/10.1098/rsos.200000?download=true",
            "10.1098/rsos.200000",
        ),
        (
            "https://www.tandfonline.com/doi/full/10.1080/10236244.2020.1234567?needAccess=true",
            "10.1080/10236244.2020.1234567",
        ),
        (
            "https://www.tandfonline.com/doi/abs/10.1080/02755947.2012.675902",
            "10.1080/02755947.2012.675902",
        ),
        # Others
        ("https://dx.doi.org/10.14288/1.0071389", "10.14288/1.0071389"),
        ("https://open.library.ubc.ca/collections/x/10.14288/1.0071389", "10.14288/1.0071389"),
        ("https://example.org/view/doi:10.1000/abc.def", "10.1000/abc.def"),
        ("https://example.org/redirect?doi=doi:10.1000/abc", "10.1000/abc"),
        ("https://example.org/version/110.12345/abc", None),
        ("https://example.org/no-doi-here", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_doi_from_url(url, expected):
    assert doi.extract_doi_from_url(url) == expected


IOP = "10.1088/1748-9326/4/4/045101"


def _handle_api(monkeypatch, state):
    """Fake the handle API: unknown DOIs are a 404, ``failing`` ones raise."""

    def fetch(url):
        value = url.split("/api/handles/")[1]
        if state["down"]:
            raise requests.ConnectionError("down")
        if failure := state["failing"].get(value):
            raise failure
        if value not in state["registered"]:
            raise requests.HTTPError(response=SimpleNamespace(status_code=404))
        return {"values": [{"type": "URL", "data": {"value": "https://elsewhere.test/x"}}]}

    monkeypatch.setattr(doi, "_fetch_json", fetch)


@pytest.fixture
def registry(monkeypatch):
    state = {"registered": set(), "down": False, "failing": {}}
    _handle_api(monkeypatch, state)
    monkeypatch.setattr(doi, "get_url_content", lambda url: None)
    return state


@pytest.mark.parametrize(
    ("url", "registered", "expected"),
    [
        (f"https://iopscience.iop.org/article/{IOP}", {IOP}, IOP),
        (f"https://iopscience.iop.org/article/{IOP}/pdf", {IOP}, IOP),
        ("https://x.test/10.1000/abc/12345", {"10.1000/abc"}, "10.1000/abc"),
        ("https://x.test/10.1000/abc/12345", set(), None),
    ],
)
def test_trailing_number_is_resolved_by_the_handle_api(registry, url, registered, expected):
    registry["registered"] = registered

    assert doi.get_doi(url, "Rummer") == expected


def test_trailing_number_is_not_guessed_during_an_outage(registry):
    registry["down"] = True

    assert doi.get_doi("https://x.test/10.1000/abc/12345", "Rummer") is None


UNAVAILABLE = [
    requests.Timeout("slow"),
    requests.HTTPError(response=SimpleNamespace(status_code=503)),
]


@pytest.mark.parametrize("failure", UNAVAILABLE)
def test_shorter_doi_is_not_taken_when_the_longer_cannot_be_checked(registry, failure):
    longer = "10.5061/dryad.abc/1"
    registry["registered"] = {"10.5061/dryad.abc", longer}
    registry["failing"] = {longer: failure}

    assert doi.get_doi(f"https://x.test/{longer}", "Rummer") is None
    assert doi.correct_stored_doi(longer) == longer


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '<meta name="prism.doi" content="10.1111/one">'
            '<meta name="DC.identifier" content="10.1111/two">',
            ["10.1111/one", "10.1111/two"],
        ),
        (
            '<meta name="citation_doi" content="10.1111/one">'
            '<meta name="DC.identifier" content="10.1111/two">',
            ["10.1111/one"],
        ),
        ("<meta content='doi:10.1111/One' name='dc.identifier' />", ["10.1111/one"]),
        (
            '<meta name="citation_doi" content="10.1111/ONE">'
            '<meta name="dc.identifier" content="doi:10.1111/one">',
            ["10.1111/one"],
        ),
        (
            '<meta name="citation_doi" content="10.1002/(SICI)1097-0010(199601)70:1'
            '&lt;1::AID-JSFA1&gt;3.0.CO;2-X">',
            [SICI],
        ),
        ('<meta name="citation_reference" content="citation_doi=10.1111/ref">', []),
        (
            '<a class="doi" href="https://doi.org/10.1111/A">a</a>',
            ["10.1111/a"],
        ),
    ],
)
def test_extract_doi_metadata(html, expected):
    assert doi.extract_doi_metadata(html) == expected


def test_short_doi_response_without_the_key(monkeypatch):
    monkeypatch.setattr(doi, "get_doi_short_api", lambda d: {"error": "x"})

    assert doi.get_doi_short("10.1000/x") is None


def test_failed_handle_lookup_is_not_cached(monkeypatch):
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"values": []}

    def get(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise requests.ConnectionError("down")
        return Response()

    monkeypatch.setattr(doi.requests, "get", get)
    monkeypatch.setattr(doi.time, "sleep", lambda s: None)
    monkeypatch.setattr(doi, "last_scraped", {})

    assert doi.get_doi_api("10.1000/outage") is None
    assert doi.get_doi_api("10.1000/outage") == {"values": []}
    assert doi.get_doi_api("10.1000/outage") == {"values": []}
    assert len(calls) == 2
