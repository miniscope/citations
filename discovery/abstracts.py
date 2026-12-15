"""Fill in missing abstracts on pipeline papers.

OpenAlex is asked first, in batches. Papers it has no abstract for are then
looked up one at a time in Europe PMC, Crossref, bioRxiv and Semantic
Scholar, in that order (in a December 2026 sample these four found an
abstract for 33 of 40 papers OpenAlex lacked).

Candidates crawled before abstracts were stored have none, so papers without
full text were judged from the title alone. Run this after the full-text
pre-fetch (both rewrite the same YAML files):

    .venv/bin/python -m discovery.abstracts            # candidates/
    .venv/bin/python -m discovery.abstracts --stage reviewed
"""

import argparse
import html
import re
import time

import requests

from discovery.analysis import list_citations, load_citation, save_citation
from discovery.config import load_discovery_config
from discovery.openalex import OPENALEX_BASE, abstract_from_inverted_index
from discovery.wiki_pages import normalize_doi

BATCH = 50


def fetch_abstracts(dois, email=None):
    """Return {normalized DOI: abstract} for the DOIs OpenAlex has an abstract for."""
    found = {}
    dois = sorted({normalize_doi(d) for d in dois if d})
    for i in range(0, len(dois), BATCH):
        chunk = dois[i:i + BATCH]
        params = {"filter": "doi:" + "|".join(chunk), "select": "doi,abstract_inverted_index",
                  "per-page": BATCH}
        if email:
            params["mailto"] = email
        resp = requests.get(f"{OPENALEX_BASE}/works", params=params, timeout=60)
        resp.raise_for_status()
        for work in resp.json().get("results", []):
            text = abstract_from_inverted_index(work.get("abstract_inverted_index"))
            if text and work.get("doi"):
                found[normalize_doi(work["doi"])] = text
        time.sleep(0.2)
    return found


MIN_ABSTRACT_CHARS = 200


def _clean(text):
    """Strip JATS/HTML tags and a leading 'Abstract' label."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"^abstract[:.]?\s+", "", text, flags=re.I)


def _europepmc(session, doi):
    r = session.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search", timeout=30,
                    params={"query": f'DOI:"{doi}"', "format": "json", "resultType": "core"})
    hits = r.json().get("resultList", {}).get("result", [])
    return hits[0].get("abstractText") if hits else None


def _crossref(session, doi):
    r = session.get(f"https://api.crossref.org/works/{doi}", timeout=30)
    return r.json()["message"].get("abstract") if r.ok else None


def _biorxiv(session, doi):
    if not doi.startswith("10.1101/"):
        return None
    collection = session.get(f"https://api.biorxiv.org/details/biorxiv/{doi}", timeout=30).json().get("collection")
    return collection[-1].get("abstract") if collection else None


def _semantic_scholar(session, doi):
    r = session.get(f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}",
                    params={"fields": "abstract"}, timeout=30)
    time.sleep(1.0)  # unauthenticated limit: about one request a second
    return r.json().get("abstract") if r.ok else None


FALLBACKS = [("europepmc", _europepmc), ("crossref", _crossref),
             ("biorxiv", _biorxiv), ("semanticscholar", _semantic_scholar)]


def fetch_abstract_fallback(doi, session=None):
    """Return (abstract, source) from the first fallback that has one, else (None, None)."""
    session = session or requests.Session()
    for name, fetch in FALLBACKS:
        try:
            text = _clean(fetch(session, doi))
        except (requests.RequestException, ValueError, KeyError):
            continue
        if len(text) >= MIN_ABSTRACT_CHARS:
            return text, name
    return None, None


def backfill(stage="candidates", pipeline_root=None, email=None, fallbacks=True):
    paths = [p for p in list_citations(stage, pipeline_root)]
    missing = {}
    for p in paths:
        data = load_citation(p)
        if not data.get("abstract") and data.get("doi"):
            missing[p] = normalize_doi(data["doi"])
    abstracts = {d: (a, "openalex") for d, a in fetch_abstracts(missing.values(), email=email).items()}
    session = requests.Session()
    filled = {}
    for p, doi in missing.items():
        text, source = abstracts.get(doi) or (
            fetch_abstract_fallback(doi, session) if fallbacks else (None, None))
        if text:
            data = load_citation(p)
            data["abstract"] = text
            data["abstract_source"] = source
            save_citation(p, data)
            filled[source] = filled.get(source, 0) + 1
    return len(paths), len(missing), filled


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", default="candidates")
    ap.add_argument("--openalex-only", action="store_true", help="skip the per-paper fallbacks")
    args = ap.parse_args()
    email = load_discovery_config().get("apis", {}).get("openalex_email")
    total, missing, filled = backfill(args.stage, email=email, fallbacks=not args.openalex_only)
    by_source = ", ".join(f"{k} {v}" for k, v in sorted(filled.items())) or "none"
    print(f"{args.stage}: {total} papers, {missing} without an abstract, "
          f"{sum(filled.values())} filled ({by_source})")


if __name__ == "__main__":
    main()
