"""Tests for the wiki DOI check that keeps discovery from duplicating wiki-side additions."""

import responses

from discovery.wiki_pages import fetch_wiki_dois, normalize_doi

API = "https://wiki.example/api.php"


def test_normalize_doi():
    assert normalize_doi(" https://doi.org/10.1/ABC ") == "10.1/abc"
    assert normalize_doi("doi:10.1/x") == "10.1/x"
    assert normalize_doi(None) == ""


@responses.activate
def test_fetch_wiki_dois_reads_category_pages():
    responses.add(responses.GET, API, json={"query": {"categorymembers": [
        {"title": "Publication/a"}, {"title": "Publication/b"}]}})
    responses.add(responses.GET, API, json={"query": {"pages": {
        "1": {"title": "Publication/a", "revisions": [{"slots": {"main": {"*": "{{Publication\n|has_doi=10.1/A\n}}"}}}]},
        "2": {"title": "Publication/b", "revisions": [{"slots": {"main": {"*": "no doi here"}}}]},
    }}})
    assert fetch_wiki_dois(API) == {"10.1/a": "Publication/a"}
