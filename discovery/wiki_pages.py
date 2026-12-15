"""DOIs of the Publication pages that already exist on the wiki.

Papers are added on the wiki directly too (by curators and by imports), not
only through references.bib. Discovery and approval skip any DOI that
already has a page, so the sync never creates a second page for a paper.
Reading needs no login.
"""

import json
import re
from pathlib import Path

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
DOI_PARAM_RE = re.compile(r"\|\s*has_doi\s*=\s*([^\n|}]+)", re.IGNORECASE)
USER_AGENT = "miniscope-citations/0.1 (wiki DOI check)"


def normalize_doi(doi):
    """Lowercase a DOI and strip URL prefixes, so the same paper always compares equal.

    eLife gives each reviewed-preprint version its own DOI (10.7554/elife.88439.3);
    those collapse to the article DOI. Review material (.saN) is left alone.
    """
    doi = (doi or "").strip().lower()
    doi = re.sub(r"^(https?://)?(dx\.)?doi\.org/", "", doi)
    doi = doi.removeprefix("doi:").strip()
    return re.sub(r"^(10\.7554/elife\.\d+)\.\d+$", r"\1", doi)


def _api_url():
    with open(REPO_ROOT / "config.json", encoding="utf-8") as f:
        return json.load(f)["wiki_api_url"]


def fetch_wiki_dois(api_url=None, category="Publication", session=None):
    """Return {normalized DOI: page title} for every page in Category:<category>.

    Raises requests.RequestException (or KeyError on an unexpected reply), so
    callers decide whether a failed check may be skipped.
    """
    api_url = api_url or _api_url()
    s = session or requests.Session()
    s.headers.setdefault("User-Agent", USER_AGENT)

    titles, cont = [], {}
    while True:
        r = s.get(api_url, params={
            "action": "query", "list": "categorymembers", "cmtitle": f"Category:{category}",
            "cmlimit": 500, "format": "json", **cont,
        }, timeout=30)
        r.raise_for_status()
        data = r.json()
        titles += [m["title"] for m in data["query"]["categorymembers"]]
        if "continue" not in data:
            break
        cont = data["continue"]

    dois = {}
    for i in range(0, len(titles), 50):
        r = s.get(api_url, params={
            "action": "query", "titles": "|".join(titles[i:i + 50]), "prop": "revisions",
            "rvprop": "content", "rvslots": "main", "format": "json",
        }, timeout=60)
        r.raise_for_status()
        for page in r.json()["query"]["pages"].values():
            revs = page.get("revisions") or []
            if not revs:
                continue
            m = DOI_PARAM_RE.search(revs[0]["slots"]["main"].get("*", ""))
            if m and normalize_doi(m.group(1)):
                dois[normalize_doi(m.group(1))] = page["title"]
    return dois
