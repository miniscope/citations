"""Set aside candidates that need no analysis: duplicates and non-papers.

    python -m discovery.dedupe                  # report only
    python -m discovery.dedupe --check-biorxiv  # also ask bioRxiv which preprints were published
    python -m discovery.dedupe --apply          # move them to rejected/

A candidate is set aside when it is:

- not a research paper: eLife review material (DOI ending .saN) or a
  Faculty Opinions recommendation (10.3410/f.*);
- the same paper as an entry in references.bib (same title);
- the same paper as a record already analysed or decided in the pipeline,
  unless that record is a preprint and the candidate is the published
  version (then the candidate is the one to keep);
- one of several candidates for the same paper (preprint, versions,
  SSRN copy): the published, full-text-richest one stays.

"Same paper" means the same normalised title (at least 25 characters, years
at most 3 apart), or a bioRxiv preprint whose published DOI (from
--check-biorxiv, stored as published_doi) matches. When the kept candidate
has no full text and a duplicate does, the duplicate's text is copied over,
because a preprint's Methods name the same scope as the paper's.

Set-aside records go to rejected/ with analyzed_by: dedupe and a
skip_reason, so they never count as model verdicts and the review page's
spot-check queue leaves them out.
"""

import argparse
import difflib
import re
import shutil
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from bib_utils import load_bib_entries, normalize_title  # noqa: E402

from discovery.analysis import load_citation, save_citation  # noqa: E402
from discovery.fulltext import looks_like_paper  # noqa: E402
from discovery.wiki_pages import normalize_doi  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
PIPELINE = REPO_ROOT / "pipeline"
STAGES = ("approved", "reviewed", "rejected", "in-progress")

NOT_A_PAPER_DOI = re.compile(r"\.sa\d+$|^10\.3410/f\.", re.I)
PREPRINT_PREFIXES = ("10.1101/", "10.2139/", "10.21203/", "10.31234/", "10.48550/",
                     "10.20944/", "10.36227/")
MIN_TITLE_CHARS = 25
MAX_YEAR_GAP = 3


def is_preprint(doi):
    return normalize_doi(doi).startswith(PREPRINT_PREFIXES)


def _year(data):
    try:
        return int(data.get("year"))
    except (TypeError, ValueError):
        return None


FUZZY_MIN_RATIO = 0.95


def _key(title):
    """Title reduced to letters and digits, so spacing and punctuation never matter."""
    key = re.sub(r"[^a-z0-9]", "", normalize_title(title or ""))
    return key if len(key) >= MIN_TITLE_CHARS else None


def _similar(a, b):
    """Same key, or nearly the same title (Toward/Towards, a dropped word)."""
    if not a or not b:
        return False
    if a == b:
        return True
    m = difflib.SequenceMatcher(None, a, b)
    return m.real_quick_ratio() >= FUZZY_MIN_RATIO and m.quick_ratio() >= FUZZY_MIN_RATIO \
        and m.ratio() >= FUZZY_MIN_RATIO


def _close_years(a, b):
    return a is None or b is None or abs(a - b) <= MAX_YEAR_GAP


def _has_text(path):
    txt = Path(path).with_suffix(".txt")
    return txt.exists() and looks_like_paper(txt.read_text(encoding="utf-8", errors="ignore"))


def check_biorxiv(paths, pause=0.15):
    """Store published_doi on bioRxiv candidates from the bioRxiv API."""
    updated = 0
    session = requests.Session()
    for path in paths:
        data = load_citation(path)
        doi = normalize_doi(data.get("doi"))
        if not doi.startswith("10.1101/") or "published_doi" in data:
            continue
        try:
            resp = session.get(f"https://api.biorxiv.org/details/biorxiv/{doi}", timeout=30)
            collection = resp.json().get("collection") or []
        except (requests.RequestException, ValueError):
            continue
        published = (collection[-1] if collection else {}).get("published")
        data["published_doi"] = normalize_doi(published) if published not in (None, "", "NA") else None
        save_citation(path, data)
        updated += 1
        time.sleep(pause)
    return updated


def plan(pipeline=PIPELINE, bib_path=REPO_ROOT / "references.bib"):
    """Return [(candidate_path, reason, duplicate_of, text_from)] without changing anything.

    text_from is set on the kept candidate when it should receive a duplicate's text.
    """
    candidates = sorted((pipeline / "candidates").glob("*.yaml"))
    cand = {p: load_citation(p) for p in candidates}
    # Records dedupe itself set aside are not decisions: never match against them.
    others = {p: d for s in STAGES for p in sorted((pipeline / s).glob("*.yaml"))
              if (d := load_citation(p)).get("analysis", {}).get("analyzed_by") != "dedupe"}

    bib_titles, bib_dois = {}, {}
    if bib_path and Path(bib_path).exists():
        for e in load_bib_entries([Path(bib_path)]).values():
            k = _key(e.get("title", "").replace("{", "").replace("}", ""))
            y = _year(e)
            if k:
                bib_titles[k] = (e.get("ID"), y)
            if e.get("doi"):
                bib_dois[normalize_doi(e["doi"])] = e.get("ID")

    doi_to_record = {normalize_doi(d.get("doi")): p for p, d in {**others, **cand}.items() if d.get("doi")}
    actions, set_aside = [], set()

    def aside(path, reason, dup):
        actions.append((path, reason, dup, None))
        set_aside.add(path)

    # 1. not papers
    for p, d in cand.items():
        if NOT_A_PAPER_DOI.search(normalize_doi(d.get("doi"))):
            aside(p, "not_a_paper", None)

    # 2. already in references.bib or analysed in the pipeline
    for p, d in cand.items():
        if p in set_aside:
            continue
        k, y = _key(d.get("title")), _year(d)
        published = d.get("published_doi")
        if published and published in bib_dois:
            aside(p, "duplicate", f"references.bib:{bib_dois[published]}")
            continue
        if published and published in doi_to_record and doi_to_record[published] in others:
            aside(p, "duplicate", str(doi_to_record[published].relative_to(pipeline)))
            continue
        bib_hit = next((v for bk, v in bib_titles.items()
                        if _similar(k, bk) and _close_years(y, v[1])), None)
        if bib_hit:
            aside(p, "duplicate", f"references.bib:{bib_hit[0]}")
            continue
        for q, od in others.items():
            if _similar(k, _key(od.get("title"))) and _close_years(y, _year(od)):
                if is_preprint(od.get("doi")) and not is_preprint(d.get("doi")):
                    continue  # the candidate is the published version: keep it
                aside(p, "duplicate", str(q.relative_to(pipeline)))
                break

    # 3. several candidates for one paper
    groups = defaultdict(list)
    remaining = [p for p in cand if p not in set_aside]
    for p in remaining:
        k = _key(cand[p].get("title"))
        if k:
            groups[k].append(p)
    for p in remaining:  # a preprint joins its published version's group
        published = cand[p].get("published_doi")
        q = doi_to_record.get(published) if published else None
        if q in cand and q not in set_aside and q != p:
            kq = _key(cand[q].get("title")) or str(q)
            kp = _key(cand[p].get("title"))
            if kp != kq:
                if kp and p in groups.get(kp, []):
                    groups[kp].remove(p)
                groups[kq].append(p)
    for members in groups.values():
        if len(members) < 2:
            continue
        years = [_year(cand[m]) for m in members]
        known = [y for y in years if y is not None]
        if known and max(known) - min(known) > MAX_YEAR_GAP:
            continue
        ranked = sorted(members, key=lambda m: (
            is_preprint(cand[m].get("doi")),          # published first
            not _has_text(m),                          # then with full text
            -(_year(cand[m]) or 0),                    # then the latest
            m.name))
        keep = ranked[0]
        for m in ranked[1:]:
            aside(m, "duplicate", str(keep.relative_to(pipeline)))
        if not _has_text(keep):
            donor = next((m for m in ranked[1:] if _has_text(m)), None)
            if donor:
                actions.append((keep, "copy_text", None, donor))
    return actions


def apply(actions, pipeline=PIPELINE):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Copy text before moving anything, since the donor may be moved below.
    actions = sorted(actions, key=lambda a: a[1] != "copy_text")
    for path, reason, dup, donor in actions:
        if reason == "copy_text":
            shutil.copyfile(donor.with_suffix(".txt"), path.with_suffix(".txt"))
            data = load_citation(path)
            data.setdefault("fulltext", {})["source"] = f"copied from {donor.stem} (same paper)"
            save_citation(path, data)
            continue
        data = load_citation(path)
        why = ("Not a research paper (review material or a recommendation)."
               if reason == "not_a_paper" else f"Same paper as {dup}.")
        data["analysis"] = {
            "status": "done", "related_to_project": False, "confidence": 1.0,
            "paper_type": None, "skip_reason": reason, "duplicate_of": dup,
            "reasoning": why, "evidence": [], "evidence_basis": "metadata",
            "needs_human": False, "analyzed_by": "dedupe", "analyzed_at": now,
        }
        data["stage"] = "rejected"
        data.setdefault("stage_history", []).append({"stage": "rejected", "timestamp": now})
        dest = pipeline / "rejected" / path.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        save_citation(dest, data)
        path.unlink()
        for suffix in (".txt", ".bib"):
            companion = path.with_suffix(suffix)
            if companion.exists():
                companion.rename(dest.with_suffix(suffix))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="move set-aside candidates to rejected/")
    parser.add_argument("--check-biorxiv", action="store_true",
                        help="look up published versions of bioRxiv candidates first")
    args = parser.parse_args()
    if args.check_biorxiv:
        n = check_biorxiv(sorted((PIPELINE / "candidates").glob("*.yaml")))
        print(f"bioRxiv: looked up {n} preprints")
    actions = plan()
    counts = defaultdict(int)
    for path, reason, dup, donor in actions:
        counts[reason] += 1
        target = f" -> {dup}" if dup else (f" <- text from {donor.name}" if donor else "")
        print(f"  {reason:12} {path.name}{target}")
    print("\n" + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) if counts else "Nothing to set aside.")
    if args.apply:
        apply(actions)
        print("Applied.")
    elif actions:
        print("Report only; run with --apply to move them.")


if __name__ == "__main__":
    main()
