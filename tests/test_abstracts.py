"""Tests for the abstract fallbacks."""

import responses

from discovery import abstracts

LONG = "We imaged hippocampal neurons in freely moving mice. " * 6
DOI = "10.1016/j.neuron.2020.01.001"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


@responses.activate
def test_falls_through_to_crossref_and_strips_jats():
    responses.add(responses.GET, EPMC, json={"resultList": {"result": [{"abstractText": "too short"}]}})
    responses.add(responses.GET, f"https://api.crossref.org/works/{DOI}",
                  json={"message": {"abstract": f"<jats:title>Abstract</jats:title><jats:p>{LONG}</jats:p>"}})
    text, source = abstracts.fetch_abstract_fallback(DOI)
    assert source == "crossref"
    assert text.startswith("We imaged") and "<" not in text


@responses.activate
def test_none_when_nobody_has_one(monkeypatch):
    monkeypatch.setattr(abstracts.time, "sleep", lambda s: None)
    responses.add(responses.GET, EPMC, json={"resultList": {"result": []}})
    responses.add(responses.GET, f"https://api.crossref.org/works/{DOI}", status=404)
    responses.add(responses.GET, f"https://api.semanticscholar.org/graph/v1/paper/DOI:{DOI}", status=404)
    assert abstracts.fetch_abstract_fallback(DOI) == (None, None)


@responses.activate
def test_biorxiv_used_for_preprints():
    doi = "10.1101/2021.01.01.123"
    responses.add(responses.GET, EPMC, status=500)
    responses.add(responses.GET, f"https://api.crossref.org/works/{doi}", json={"message": {}})
    responses.add(responses.GET, f"https://api.biorxiv.org/details/biorxiv/{doi}",
                  json={"collection": [{"abstract": "old"}, {"abstract": LONG}]})
    assert abstracts.fetch_abstract_fallback(doi) == (LONG.strip(), "biorxiv")
