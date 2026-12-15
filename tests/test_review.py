"""Tests for the review page's decide step and its HTTP API."""

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
import yaml

from discovery import review


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    for s in ("reviewed", "rejected", "approved", "candidates"):
        (tmp_path / s).mkdir()
    monkeypatch.setattr(review, "PIPELINE", tmp_path)
    p = tmp_path / "reviewed" / "smith_2024_x.yaml"
    p.write_text(yaml.safe_dump({
        "doi": "10.1/x", "title": "A paper", "abstract": "We imaged CA1 with a UCLA Miniscope.",
        "analysis": {"related_to_project": True, "confidence": 0.9, "paper_type": "science",
                     "suggested_project": "Miniscope V4", "suggested_keywords": ["Calcium Imaging"],
                     "evidence": ["imaged CA1 with a UCLA Miniscope", "a quote that is not there"],
                     "analyzed_by": "haiku"}}))
    p.with_suffix(".txt").write_text("short")
    return tmp_path


def test_decide_approve_keeps_agent_verdict(pipeline):
    dest = review.decide("smith_2024_x.yaml", "approve", project="miniscope v3",
                         paper_type="Science", keywords=["calcium imaging"], note="V3 era", reviewer="dan")
    data = yaml.safe_load(dest.read_text())
    assert dest.parent.name == "approved" and dest.with_suffix(".txt").exists()
    assert data["curation"]["project"] == "Miniscope V3"
    assert data["curation"]["keywords"] == ["Calcium Imaging"]
    assert data["analysis"]["suggested_project"] == "Miniscope V4"   # agent verdict kept
    assert data["curation"]["was_stage"] == "reviewed"


@pytest.mark.parametrize("kwargs", [
    {"decision": "approve", "paper_type": ""},
    {"decision": "approve", "paper_type": "Science", "project": "Nope"},
    {"decision": "maybe"},
    {"decision": "reject", "filename": "../approved/smith_2024_x.yaml"},
])
def test_decide_rejects_bad_input(pipeline, kwargs):
    filename = kwargs.pop("filename", "smith_2024_x.yaml")
    with pytest.raises(ValueError):
        review.decide(filename, **kwargs)
    assert (pipeline / "reviewed" / "smith_2024_x.yaml").exists()


def test_quote_checks_use_abstract_when_no_real_fulltext(pipeline):
    p = pipeline / "reviewed" / "smith_2024_x.yaml"
    checks = review.quote_checks(p, yaml.safe_load(p.read_text()))
    assert [c["found"] for c in checks] == [True, False]


def test_http_queue_and_decide(pipeline):
    server = ThreadingHTTPServer(("127.0.0.1", 0), review.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        h = {"X-Review-Token": review.TOKEN}
        with pytest.raises(urllib.error.HTTPError):   # no token: refused
            urllib.request.urlopen(base + "/api/queue?review")
        q = json.load(urllib.request.urlopen(urllib.request.Request(base + "/api/queue?review", headers=h)))
        assert [c["file"] for c in q["cards"]] == ["smith_2024_x.yaml"]
        assert "Miniscope V4" in q["projects"]
        req = urllib.request.Request(base + "/api/decide", method="POST", headers=h, data=json.dumps(
            {"file": "smith_2024_x.yaml", "decision": "reject", "note": "competing scope"}).encode())
        assert json.load(urllib.request.urlopen(req))["stage"] == "rejected"
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "<title>Citation review</title>" in page and review.TOKEN in page
    finally:
        server.shutdown()


def test_card_drops_non_http_links(pipeline):
    p = pipeline / "reviewed" / "smith_2024_x.yaml"
    data = yaml.safe_load(p.read_text())
    data["open_access"] = {"oa_url": "javascript:alert(1)"}
    p.write_text(yaml.safe_dump(data))
    assert review.card(p)["links"] == {"DOI": "https://doi.org/10.1/x"}
