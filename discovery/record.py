"""Record an analysis verdict on a citation and move it to its next stage.

Analysis agents call this instead of editing YAML by hand, so every verdict
is checked against vocabulary.yaml, written atomically, and moved together
with its companion .txt/.bib files. Hand edits by agents have corrupted
pipeline files before (unescaped quotes, interleaved writes).

    .venv/bin/python -m discovery.record pipeline/in-progress/smith_2024_x.yaml \\
        --related yes --confidence 0.9 --paper-type science \\
        --project "Miniscope V4" --keywords "Calcium Imaging, Hippocampus" \\
        --tools "Miniscope V4" --reasoning "Methods state ..." \\
        --evidence "We imaged CA1 with a UCLA Miniscope V4" --model haiku

Related papers go to reviewed/ (a human approves them), unrelated ones to
rejected/. An unrelated call made without real full text goes to reviewed/
with needs_human set, unless it is a confident call from a real abstract,
because a title-only or unsure rejection is a guess. The file may sit in any stage: recording again (for example a
second opinion from a stronger model) keeps the earlier verdict in
analysis.history.
"""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

from discovery.analysis import load_citation, save_citation

REPO_ROOT = Path(__file__).resolve().parent.parent
PAPER_TYPES = ["science", "methods", "software", "analysis_pipeline", "tool_paper",
               "review", "opinion", "protocol", "unrelated"]
ABSTRACT_ONLY_MAX_CONFIDENCE = 0.5
CONFIDENT_REJECTION = 0.8
# A fetched "full text" shorter than this, or one that is a bot-challenge or
# paywall page, is treated as missing.
MIN_FULLTEXT_CHARS = 5000
JUNK_MARKERS = ("client challenge", "javascript is disabled", "enable javascript",
                "access denied", "are you a robot", "captcha")


def has_real_fulltext(yaml_path):
    """True when the companion .txt looks like an actual paper."""
    txt = Path(yaml_path).with_suffix(".txt")
    if not txt.exists():
        return False
    text = txt.read_text(encoding="utf-8", errors="ignore")
    if len(text) < MIN_FULLTEXT_CHARS:
        return False
    head = text[:3000].casefold()
    return not any(marker in head for marker in JUNK_MARKERS)


def load_vocabulary(path=None):
    with open(path or REPO_ROOT / "vocabulary.yaml", encoding="utf-8") as f:
        vocab = yaml.safe_load(f)
    projects = [p["name"] for p in vocab.get("projects", [])]
    keywords = list(vocab.get("keywords", []))
    return projects, keywords


def _split(value):
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _match(value, allowed):
    """Return the canonical spelling of value from allowed (case-insensitive), or None."""
    lookup = {a.casefold(): a for a in allowed}
    return lookup.get(value.casefold())


def build_analysis(args, projects, keywords, has_fulltext, has_abstract=False):
    """Validate CLI arguments and return (analysis dict, list of errors)."""
    errors = []
    basis = "fulltext" if has_fulltext else ("abstract" if has_abstract else "title")
    related = args.related == "yes"

    paper_type = args.paper_type.strip().lower().replace(" ", "_")
    if paper_type not in PAPER_TYPES:
        errors.append(f"--paper-type {args.paper_type!r} must be one of: {', '.join(PAPER_TYPES)}")
    if related and paper_type == "unrelated":
        errors.append("--related yes cannot have --paper-type unrelated")

    if not 0.0 <= args.confidence <= 1.0:
        errors.append("--confidence must be between 0 and 1")
    confidence = args.confidence
    if not has_fulltext and related and paper_type == "science":
        confidence = min(confidence, ABSTRACT_ONLY_MAX_CONFIDENCE)

    project_list = []
    for p in _split(args.project):
        canon = _match(p, projects)
        if canon:
            project_list.append(canon)
        else:
            errors.append(f"--project {p!r} is not in vocabulary.yaml projects: {', '.join(projects)}")

    known, proposed = [], []
    for k in _split(args.keywords):
        canon = _match(k, keywords)
        (known.append(canon) if canon else proposed.append(k))

    if not args.reasoning.strip():
        errors.append("--reasoning is required")
    if related and not args.evidence:
        errors.append("a related paper needs at least one --evidence quote")

    analysis = {
        "status": "done",
        "related_to_project": related,
        "confidence": round(confidence, 2),
        "paper_type": paper_type,
        "suggested_project": ", ".join(project_list) or None,
        "suggested_keywords": known,
        "proposed_keywords": proposed,
        "tools_identified": _split(args.tools),
        "evidence": list(args.evidence or []),
        "reasoning": args.reasoning.strip(),
        "fulltext_used": has_fulltext,
        # Without full text a "not related" call rests on the abstract or only
        # the title, and a wrong rejection is never seen again. Only a
        # confident call from a real abstract may reject; the rest go to a human.
        "evidence_basis": basis,
        "needs_human": (not related and basis != "fulltext"
                        and (basis == "title" or confidence < CONFIDENT_REJECTION)),
        "analyzed_by": args.model,
        "analyzed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return analysis, errors


def record(path, analysis):
    """Write analysis into the citation at path and move it (with companions)."""
    path = Path(path)
    pipeline_root = path.parent.parent
    data = load_citation(path)

    previous = data.get("analysis") or {}
    if previous.get("status") == "done":
        history = previous.pop("history", [])
        analysis["history"] = history + [previous]
    data["analysis"] = analysis

    companion_bib = path.with_suffix(".bib")
    if companion_bib.exists() and not data.get("bibtex_raw"):
        data["bibtex_raw"] = companion_bib.read_text(encoding="utf-8")
        data["bibtex_source"] = data.get("bibtex_source") or "crossref"

    related_or_unsure = analysis["related_to_project"] or analysis.get("needs_human")
    stage = "reviewed" if related_or_unsure else "rejected"
    data["stage"] = stage
    data.setdefault("stage_history", []).append({
        "stage": stage, "timestamp": analysis["analyzed_at"],
    })

    dest_dir = pipeline_root / stage
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / path.name
    save_citation(dest, data)
    if dest != path:
        path.unlink()
    for suffix in (".txt", ".bib"):
        companion = path.with_suffix(suffix)
        if companion.exists() and companion.parent != dest_dir:
            companion.rename(dest_dir / companion.name)
    return dest


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", help="citation YAML, in any pipeline stage")
    ap.add_argument("--related", required=True, choices=["yes", "no"])
    ap.add_argument("--confidence", required=True, type=float)
    ap.add_argument("--paper-type", required=True)
    ap.add_argument("--project", default="", help="comma-separated vocabulary.yaml project names")
    ap.add_argument("--keywords", default="", help="comma-separated vocabulary.yaml keywords; unknown ones are kept as proposals")
    ap.add_argument("--tools", default="", help="comma-separated tool names found in the text")
    ap.add_argument("--reasoning", required=True)
    ap.add_argument("--evidence", action="append", help="an exact quote from the paper; repeat for more")
    ap.add_argument("--model", default="unknown", help="model that made the call, e.g. haiku or sonnet")
    ap.add_argument("--dry-run", action="store_true", help="validate and print, move nothing")
    args = ap.parse_args(argv)

    path = Path(args.file)
    if not path.exists():
        sys.exit(f"error: {path} not found")
    projects, keywords = load_vocabulary()
    has_abstract = bool((load_citation(path).get("abstract") or "").strip())
    analysis, errors = build_analysis(args, projects, keywords, has_real_fulltext(path), has_abstract)
    if errors:
        print("Not recorded. Fix and rerun:", *[f"  - {e}" for e in errors], sep="\n", file=sys.stderr)
        sys.exit(2)

    if args.dry_run:
        print(yaml.safe_dump(analysis, sort_keys=False, allow_unicode=True))
        return
    dest = record(path, analysis)
    print(
        f"RESULT: {path.name} | related={'true' if analysis['related_to_project'] else 'false'}"
        f" | type={analysis['paper_type']} | confidence={analysis['confidence']:.2f}"
        f" | fulltext={'yes' if analysis['fulltext_used'] else 'no'}"
        f" | model={analysis['analyzed_by']}"
        f"{' | needs_human' if analysis['needs_human'] else ''} | -> {dest.parent.name}/"
    )


if __name__ == "__main__":
    main()
