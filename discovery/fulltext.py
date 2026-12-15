"""Pre-fetch full text and BibTeX for citation candidates.

Separates data fetching (needs network) from analysis (needs only local files).
Run this before dispatching sub-agents so they only need Read permission.

Each candidate YAML file gets companion files saved alongside it:
  - {name}.bib  -- BibTeX from CrossRef
  - {name}.txt  -- Full text (from PMC, Unpaywall, or bioRxiv)

Usage:
    # Pre-fetch all candidates
    python -m discovery.fulltext

    # Pre-fetch specific files
    python -m discovery.fulltext pipeline/candidates/smith_2024_example.yaml
"""

import re
import sys
import time
from pathlib import Path

import pymupdf
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))


def fetch_and_save_bibtex(yaml_path):
    """Fetch BibTeX from CrossRef for a candidate and save as companion .bib file.

    Also updates the YAML file with bibtex_raw and bibtex_source fields.
    Returns the path to the .bib file, or None if fetching failed.
    """
    yaml_path = Path(yaml_path)
    data = yaml.safe_load(yaml_path.read_text())
    doi = data.get("doi")
    if not doi:
        return None

    # Fetch from CrossRef via content negotiation
    try:
        resp = requests.get(
            f"https://doi.org/{doi}",
            headers={"Accept": "application/x-bibtex"},
            timeout=30,
            allow_redirects=True,
        )
        if resp.status_code != 200:
            return None
        bibtex = resp.text
    except (requests.RequestException, ConnectionError):
        return None

    if not bibtex or "@" not in bibtex:
        return None

    # Normalize month names to the lowercase 3-letter abbreviations that
    # bibtexparser's `common_strings=True` recognizes. CrossRef sometimes
    # emits `month=July` (capitalized full name) or `month=Sept` (the
    # non-standard 4-letter abbreviation), either of which would raise
    # UndefinedString during parsing.
    _MONTH_VARIANTS = {
        "January": "jan", "February": "feb", "March": "mar", "April": "apr",
        "May": "may", "June": "jun", "July": "jul", "August": "aug",
        "September": "sep", "October": "oct", "November": "nov",
        "December": "dec",
        "Sept": "sep",  # non-standard CrossRef abbreviation
    }
    for _variant, _abbr in _MONTH_VARIANTS.items():
        bibtex = re.sub(rf"(month\s*=\s*){_variant}\b", rf"\g<1>{_abbr}", bibtex, flags=re.IGNORECASE)

    # Save companion .bib file
    bib_path = yaml_path.with_suffix(".bib")
    bib_path.write_text(bibtex, encoding="utf-8")

    # Update YAML
    data["bibtex_raw"] = bibtex
    data["bibtex_source"] = "crossref"
    with open(yaml_path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

    return bib_path


MIN_FULLTEXT_CHARS = 5000
JUNK_MARKERS = ("client challenge", "javascript is disabled", "enable javascript",
                "access denied", "are you a robot", "captcha")


def looks_like_paper(text):
    """True when fetched text is plausibly a whole paper, not a stub or a block page.

    PMC returns only the front matter for articles outside its open subset,
    and some publishers return a bot-check page with status 200.
    """
    if not text or len(text) < MIN_FULLTEXT_CHARS:
        return False
    head = text[:3000].casefold()
    return not any(marker in head for marker in JUNK_MARKERS)


MAX_DOWNLOAD_SECONDS = 60
MAX_DOWNLOAD_BYTES = 40 * 1024 * 1024


class _Capped:
    """The parts of a response the fetchers use, read under a total time and size cap."""

    def __init__(self, status_code, headers, content):
        self.status_code, self.headers, self.content = status_code, headers, content

    @property
    def text(self):
        return self.content.decode("utf-8", errors="replace")


def _get_capped(url, **kwargs):
    """GET with a cap on total time and size.

    requests' timeout bounds each read, not the whole download, so a server
    that trickles bytes would otherwise stall a run indefinitely.
    Raises requests.RequestException on failure or when a cap is hit.
    """
    deadline = time.monotonic() + MAX_DOWNLOAD_SECONDS
    with requests.get(url, stream=True, timeout=kwargs.pop("timeout", 30), **kwargs) as resp:
        chunks, size = [], 0
        for chunk in resp.iter_content(64 * 1024):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_DOWNLOAD_BYTES or time.monotonic() > deadline:
                raise requests.RequestException(f"download cap hit for {url}")
        return _Capped(resp.status_code, resp.headers, b"".join(chunks))


def _strip_html(html):
    """Crude HTML tag removal for extracting readable text."""
    text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _extract_text_from_pdf(pdf_bytes):
    """Extract text from PDF bytes using PyMuPDF."""
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        pages = [page.get_text() for page in doc]
        doc.close()
        text = "\n".join(pages)
        text = re.sub(r"\s+", " ", text).strip()
        return text if len(text) > 50 else None
    except Exception:
        return None


def _fetch_pmc_fulltext(pmcid):
    """Fetch full text from PubMed Central via the OA web service."""
    if not pmcid:
        return None
    # Use NCBI E-utilities to get full text XML
    url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    params = {"db": "pmc", "id": pmcid, "rettype": "xml"}
    try:
        resp = _get_capped(url, params=params, timeout=30)
        if resp.status_code == 200 and len(resp.text) > 500:
            # Strip XML tags to get readable text
            return _strip_html(resp.text)
    except (requests.RequestException, ConnectionError):
        pass
    return None


def _resolve_pmcid(doi):
    """Try to resolve a DOI to a PMCID via NCBI ID converter."""
    url = "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/"
    params = {"ids": doi, "format": "json"}
    try:
        resp = requests.get(url, params=params, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            records = data.get("records", [])
            if records and records[0].get("pmcid"):
                return records[0]["pmcid"]
    except (requests.RequestException, ConnectionError, ValueError):
        pass
    return None


def _fetch_url_text(url):
    """Fetch one URL and return its text (from HTML or PDF), or None."""
    try:
        resp = _get_capped(url, timeout=30, headers={"User-Agent": "CitationDiscovery/1.0"})
    except (requests.RequestException, ConnectionError):
        return None
    if resp.status_code != 200:
        return None
    content_type = resp.headers.get("content-type", "")
    if "pdf" in content_type or resp.content[:5] == b"%PDF-":
        return _extract_text_from_pdf(resp.content)
    return _strip_html(resp.text) if len(resp.text) > 100 else None


def _unpaywall_urls(doi, email):
    """OA URLs from Unpaywall, best location first, PDF before landing page."""
    try:
        resp = requests.get(f"https://api.unpaywall.org/v2/{doi}",
                            params={"email": email}, timeout=15)
        if resp.status_code != 200:
            return []
        data = resp.json()
    except (requests.RequestException, ConnectionError, ValueError):
        return []
    locations = [data.get("best_oa_location")] + list(data.get("oa_locations") or [])
    urls = []
    for loc in locations:
        for key in ("url_for_pdf", "url"):
            url = (loc or {}).get(key)
            if url and url not in urls:
                urls.append(url)
    return urls


def _fetch_unpaywall_text(doi, email):
    """Try each Unpaywall OA location until one yields a whole paper."""
    for url in _unpaywall_urls(doi, email):
        text = _fetch_url_text(url)
        if looks_like_paper(text):
            return text, "unpaywall"
    return None, None


EUROPEPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"


def _europepmc_pmcid(doi):
    """DOI -> PMCID via Europe PMC, for papers NCBI's converter misses."""
    try:
        resp = requests.get(f"{EUROPEPMC}/search", timeout=30, params={
            "query": f'DOI:"{doi}"', "format": "json", "resultType": "lite"})
        for hit in resp.json().get("resultList", {}).get("result", []):
            if hit.get("pmcid"):
                return hit["pmcid"]
    except (requests.RequestException, ConnectionError, ValueError):
        pass
    return None


def _fetch_europepmc_text(pmcid):
    """Full text XML from Europe PMC (open-access subset)."""
    try:
        resp = _get_capped(f"{EUROPEPMC}/{pmcid}/fullTextXML", timeout=60)
        if resp.status_code == 200:
            return _strip_html(resp.text)
    except (requests.RequestException, ConnectionError):
        pass
    return None


def _fetch_biorxiv_text(doi):
    """Fetch bioRxiv preprint text via the JATS XML endpoint."""
    if not doi or not doi.startswith("10.1101/"):
        return None
    # bioRxiv provides JATS XML at a predictable URL
    xml_url = f"https://www.biorxiv.org/content/{doi}v1.source.xml"
    try:
        resp = _get_capped(xml_url, timeout=30)
        if resp.status_code == 200 and len(resp.text) > 500:
            return _strip_html(resp.text)
    except (requests.RequestException, ConnectionError):
        pass
    return None


def fetch_and_save_fulltext(yaml_path, email=None):
    """Fetch full text for a candidate and save as companion .txt file.

    Tries sources in order: PMC > Europe PMC > Unpaywall (every OA location) > bioRxiv.
    Updates the YAML with fulltext.source.
    Returns path to .txt file, or None if no full text available.
    """
    yaml_path = Path(yaml_path)
    data = yaml.safe_load(yaml_path.read_text())
    doi = data.get("doi")
    pmcid = data.get("pmcid")

    resolved_pmcid = False
    if not pmcid and doi:
        pmcid = _resolve_pmcid(doi) or _europepmc_pmcid(doi)
        if pmcid:
            data["pmcid"] = pmcid
            resolved_pmcid = True

    # Each source is tried in turn; text that is a stub or a block page
    # (see looks_like_paper) does not stop the search.
    sources = []
    if pmcid:
        sources += [("pmc", lambda: _fetch_pmc_fulltext(pmcid)),
                    ("europepmc", lambda: _fetch_europepmc_text(pmcid))]
    if doi and email:
        sources.append(("unpaywall", lambda: _fetch_unpaywall_text(doi, email)[0]))
    if doi:
        sources.append(("biorxiv", lambda: _fetch_biorxiv_text(doi)))

    text = source = None
    for name, fetch in sources:
        candidate = fetch()
        if looks_like_paper(candidate):
            text, source = candidate, name
            break

    if not text:
        if resolved_pmcid:  # keep the identifier even without text
            with open(yaml_path, "w", encoding="utf-8") as f:
                yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        return None

    # Save companion .txt file
    txt_path = yaml_path.with_suffix(".txt")
    txt_path.write_text(text, encoding="utf-8")

    # Update YAML
    data["fulltext"]["source"] = source
    with open(yaml_path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

    return txt_path


def prefetch_candidate(yaml_path, email=None):
    """Pre-fetch both BibTeX and full text for a single candidate.

    Returns (bib_path, txt_path) -- either may be None.
    """
    existing_bib = Path(yaml_path).with_suffix(".bib")
    bib_path = existing_bib if existing_bib.exists() else fetch_and_save_bibtex(yaml_path)
    txt_path = fetch_and_save_fulltext(yaml_path, email=email)
    return bib_path, txt_path


def main():
    """Pre-fetch full text and BibTeX for candidates."""
    import argparse

    parser = argparse.ArgumentParser(description="Pre-fetch full text and BibTeX")
    parser.add_argument("files", nargs="*", help="Specific YAML files to process")
    parser.add_argument("--email", help="Email for Unpaywall API")
    parser.add_argument("--stage", default="candidates",
                        help="Pipeline stage to process (default: candidates)")
    parser.add_argument("--repair", action="store_true",
                        help="Re-fetch only candidates whose .txt is missing, a stub or a block page")
    parser.add_argument("--workers", type=int, default=4,
                        help="papers fetched at once (default: 4)")
    args = parser.parse_args()

    # Load email from config if not provided
    if not args.email:
        repo_root = Path(__file__).resolve().parent.parent
        config_path = repo_root / "discovery_config.yaml"
        if config_path.exists():
            config = yaml.safe_load(config_path.read_text())
            args.email = config.get("apis", {}).get("unpaywall_email")

    if args.files:
        yaml_files = [Path(f) for f in args.files]
    else:
        repo_root = Path(__file__).resolve().parent.parent
        stage_dir = repo_root / "pipeline" / args.stage
        yaml_files = sorted(stage_dir.glob("*.yaml"))

    if args.repair:
        # Only process candidates with missing or binary (PDF) .txt files
        def _needs_repair(yaml_path):
            txt_path = yaml_path.with_suffix(".txt")
            if not txt_path.exists():
                return True
            return not looks_like_paper(txt_path.read_text(encoding="utf-8", errors="ignore"))

        yaml_files = [f for f in yaml_files if _needs_repair(f)]
        print(f"Repair mode: {len(yaml_files)} candidates need full text re-fetch")

    stats = {"bibtex": 0, "fulltext": 0, "total": 0}

    def _one(yaml_path):
        bib_path, txt_path = prefetch_candidate(yaml_path, email=args.email)
        time.sleep(0.5)  # be polite to APIs
        parts = []
        if bib_path:
            parts.append("bib")
        if txt_path:
            parts.append(f"txt ({yaml.safe_load(yaml_path.read_text())['fulltext']['source']})")
        return yaml_path, bib_path, txt_path, parts

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for yaml_path, bib_path, txt_path, parts in pool.map(_one, yaml_files):
            stats["total"] += 1
            stats["bibtex"] += bool(bib_path)
            stats["fulltext"] += bool(txt_path)
            print(f"  [{stats['total']}/{len(yaml_files)}] {yaml_path.name}... "
                  f"{', '.join(parts) if parts else 'no data available'}", flush=True)

    print(f"\nDone: {stats['total']} processed, "
          f"{stats['bibtex']} BibTeX fetched, "
          f"{stats['fulltext']} full text fetched")


if __name__ == "__main__":
    main()
