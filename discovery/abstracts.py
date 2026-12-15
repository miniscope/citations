"""Fill in missing abstracts on pipeline papers from OpenAlex.

Candidates crawled before abstracts were stored have none, so papers without
full text were judged from the title alone. Run this after the full-text
pre-fetch (both rewrite the same YAML files):

    .venv/bin/python -m discovery.abstracts            # candidates/
    .venv/bin/python -m discovery.abstracts --stage reviewed
"""

import argparse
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


def backfill(stage="candidates", pipeline_root=None, email=None):
    paths = [p for p in list_citations(stage, pipeline_root)]
    missing = {}
    for p in paths:
        data = load_citation(p)
        if not data.get("abstract") and data.get("doi"):
            missing[p] = normalize_doi(data["doi"])
    abstracts = fetch_abstracts(missing.values(), email=email)
    filled = 0
    for p, doi in missing.items():
        if doi in abstracts:
            data = load_citation(p)
            data["abstract"] = abstracts[doi]
            save_citation(p, data)
            filled += 1
    return len(paths), len(missing), filled


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", default="candidates")
    args = ap.parse_args()
    email = load_discovery_config().get("apis", {}).get("openalex_email")
    total, missing, filled = backfill(args.stage, email=email)
    print(f"{args.stage}: {total} papers, {missing} without an abstract, {filled} filled from OpenAlex")


if __name__ == "__main__":
    main()
