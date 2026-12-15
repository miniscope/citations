"""Tests for discovery.record, the CLI analysis agents use to record verdicts."""

import pytest
import yaml

from discovery import record as rec

GOOD_TEXT = "Methods. We imaged CA1 with a UCLA Miniscope V4. " * 200


def make_paper(tmp_path, text=None, bib=None, abstract=None):
    pdir = tmp_path / "pipeline" / "in-progress"
    pdir.mkdir(parents=True)
    path = pdir / "smith_2024_x.yaml"
    path.write_text(yaml.safe_dump({"doi": "10.1/x", "title": "X", "stage": "in-progress",
                                    "abstract": abstract, "analysis": {"status": "pending"}}))
    if text is not None:
        path.with_suffix(".txt").write_text(text)
    if bib is not None:
        path.with_suffix(".bib").write_text(bib)
    return path


def run(path, *extra):
    rec.main([str(path), *extra])


def related_args(**over):
    args = {"--related": "yes", "--confidence": "0.9", "--paper-type": "science",
            "--project": "miniscope v4", "--keywords": "Calcium Imaging, Made Up Tag",
            "--reasoning": "Methods name the V4.", "--evidence": "We imaged CA1"}
    args.update(over)
    return [x for kv in args.items() for x in kv]


def test_related_paper_goes_to_reviewed_with_companions(tmp_path):
    path = make_paper(tmp_path, text=GOOD_TEXT, bib="@article{x}")
    run(path, *related_args(), "--model", "haiku")
    dest = tmp_path / "pipeline" / "reviewed" / path.name
    data = yaml.safe_load(dest.read_text())
    a = data["analysis"]
    assert not path.exists()
    assert (dest.with_suffix(".txt")).exists() and (dest.with_suffix(".bib")).exists()
    assert a["suggested_project"] == "Miniscope V4"          # canonical spelling
    assert a["suggested_keywords"] == ["Calcium Imaging"]
    assert a["proposed_keywords"] == ["Made Up Tag"]          # unknown kept as proposal
    assert a["analyzed_by"] == "haiku" and a["fulltext_used"] is True
    assert data["bibtex_raw"] == "@article{x}"
    assert data["stage"] == "reviewed"


def test_unrelated_with_fulltext_is_rejected(tmp_path):
    path = make_paper(tmp_path, text=GOOD_TEXT)
    run(path, "--related", "no", "--confidence", "0.9", "--paper-type", "unrelated",
        "--reasoning", "Silicon probes only.")
    assert (tmp_path / "pipeline" / "rejected" / path.name).exists()


@pytest.mark.parametrize("text", [None, "Client Challenge. JavaScript is disabled." * 300, "too short"])
def test_unrelated_without_real_fulltext_goes_to_a_human(tmp_path, text):
    path = make_paper(tmp_path, text=text)
    run(path, "--related", "no", "--confidence", "0.3", "--paper-type", "unrelated",
        "--reasoning", "Title only.")
    dest = tmp_path / "pipeline" / "reviewed" / path.name
    a = yaml.safe_load(dest.read_text())["analysis"]
    assert a["needs_human"] is True and a["fulltext_used"] is False


def test_abstract_only_science_confidence_is_capped(tmp_path):
    path = make_paper(tmp_path)
    run(path, *related_args())
    a = yaml.safe_load((tmp_path / "pipeline" / "reviewed" / path.name).read_text())["analysis"]
    assert a["confidence"] == 0.5


@pytest.mark.parametrize("over", [
    {"--project": "Not A Project"},
    {"--paper-type": "banana"},
    {"--confidence": "1.5"},
    {"--paper-type": "unrelated"},
])
def test_invalid_verdicts_are_refused_and_file_untouched(tmp_path, over):
    path = make_paper(tmp_path, text=GOOD_TEXT)
    before = path.read_text()
    with pytest.raises(SystemExit) as exc:
        run(path, *related_args(**over))
    assert exc.value.code == 2
    assert path.read_text() == before


def test_second_opinion_keeps_history(tmp_path):
    path = make_paper(tmp_path, text=GOOD_TEXT)
    run(path, *related_args(), "--model", "haiku")
    reviewed = tmp_path / "pipeline" / "reviewed" / path.name
    run(reviewed, "--related", "no", "--confidence", "0.9", "--paper-type", "unrelated",
        "--reasoning", "Commercial scope.", "--model", "sonnet")
    rejected = tmp_path / "pipeline" / "rejected" / path.name
    a = yaml.safe_load(rejected.read_text())["analysis"]
    assert not reviewed.exists()
    assert a["analyzed_by"] == "sonnet"
    assert [h["analyzed_by"] for h in a["history"]] == ["haiku"]
    assert rejected.with_suffix(".txt").exists()


@pytest.mark.parametrize("confidence,stage", [("0.9", "rejected"), ("0.6", "reviewed")])
def test_abstract_only_rejection_needs_confidence(tmp_path, confidence, stage):
    path = make_paper(tmp_path, abstract="We recorded with silicon probes in CA1.")
    run(path, "--related", "no", "--confidence", confidence, "--paper-type", "unrelated",
        "--reasoning", "Electrophysiology only.")
    a = yaml.safe_load((tmp_path / "pipeline" / stage / path.name).read_text())["analysis"]
    assert a["evidence_basis"] == "abstract"
    assert a["needs_human"] is (stage == "reviewed")
