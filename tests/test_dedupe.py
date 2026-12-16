"""Tests for setting aside duplicates and non-papers."""

import yaml
import pytest

from discovery import dedupe

PAPER_TEXT = "Methods: imaging with a miniscope. " * 300
TITLE = "Hippocampal place cells remap during a novel navigation task"


def _write(pipeline, stage, name, doi, title=TITLE, year=2022, text=None, **extra):
    d = pipeline / stage
    d.mkdir(parents=True, exist_ok=True)
    data = {"doi": doi, "title": title, "year": year, "stage": stage, "fulltext": {}, **extra}
    (d / f"{name}.yaml").write_text(yaml.safe_dump(data))
    if text:
        (d / f"{name}.txt").write_text(text)
    return d / f"{name}.yaml"


@pytest.fixture
def pipeline(tmp_path):
    p = tmp_path / "pipeline"
    for s in ("candidates", *dedupe.STAGES):
        (p / s).mkdir(parents=True)
    return p


def _plan(pipeline):
    return {(a[0].name, a[1]): a for a in dedupe.plan(pipeline, bib_path=None)}


def test_not_a_paper(pipeline):
    _write(pipeline, "candidates", "a", "10.7554/elife.88053.2.sa1", title="eLife Assessment: Drift of ensembles")
    _write(pipeline, "candidates", "b", "10.3410/f.734996995.793567218", title="Faculty Opinions recommendation of X")
    assert set(_plan(pipeline)) == {("a.yaml", "not_a_paper"), ("b.yaml", "not_a_paper")}


def test_published_version_kept_and_gets_preprint_text(pipeline):
    _write(pipeline, "candidates", "pre", "10.1101/2021.01.01.1", year=2021, text=PAPER_TEXT)
    _write(pipeline, "candidates", "pub", "10.1038/s1", year=2022)
    plan = _plan(pipeline)
    assert ("pre.yaml", "duplicate") in plan
    assert plan[("pub.yaml", "copy_text")][3].name == "pre.yaml"
    dedupe.apply(list(plan.values()), pipeline)
    assert (pipeline / "candidates" / "pub.txt").read_text() == PAPER_TEXT
    moved = yaml.safe_load((pipeline / "rejected" / "pre.yaml").read_text())
    assert moved["analysis"]["analyzed_by"] == "dedupe"
    assert moved["analysis"]["duplicate_of"] == "candidates/pub.yaml"
    assert (pipeline / "rejected" / "pre.txt").exists()


def test_duplicate_of_decided_record(pipeline):
    _write(pipeline, "approved", "x", "10.1038/s1")
    _write(pipeline, "candidates", "x_a", "10.1038/s1-copy")
    assert _plan(pipeline)[("x_a.yaml", "duplicate")][2] == "approved/x.yaml"


def test_published_candidate_not_set_aside_for_decided_preprint(pipeline):
    _write(pipeline, "rejected", "pre", "10.1101/2021.01.01.1", year=2021)
    _write(pipeline, "candidates", "pub", "10.1038/s1")
    assert _plan(pipeline) == {}


def test_published_doi_links_retitled_preprint(pipeline):
    _write(pipeline, "candidates", "pre", "10.1101/2021.01.01.1", title="An early title that differs a lot",
           published_doi="10.1038/s1")
    _write(pipeline, "candidates", "pub", "10.1038/s1")
    assert set(_plan(pipeline)) == {("pre.yaml", "duplicate")}


def test_short_titles_and_distant_years_not_merged(pipeline):
    _write(pipeline, "candidates", "a", "10.1/a", title="Editorial", year=2020)
    _write(pipeline, "candidates", "b", "10.1/b", title="Editorial", year=2020)
    _write(pipeline, "candidates", "c", "10.1/c", year=2015)
    _write(pipeline, "candidates", "d", "10.1/d", year=2024)
    assert _plan(pipeline) == {}


def test_matches_references_bib(pipeline, tmp_path):
    bib = tmp_path / "references.bib"
    bib.write_text("@article{smith2022, title={" + TITLE + "}, year={2022}, doi={10.1/zz}}\n")
    _write(pipeline, "candidates", "a", "10.1/other")
    actions = dedupe.plan(pipeline, bib_path=bib)
    assert [(a[0].name, a[1], a[2]) for a in actions] == [("a.yaml", "duplicate", "references.bib:smith2022")]


def test_punctuation_spacing_and_near_titles_match(pipeline):
    _write(pipeline, "approved", "pub", "10.1117/x", title="Toward a brighter constellation: multi-organ neuroimaging", year=2024)
    _write(pipeline, "candidates", "pre", "10.1101/2023.1", title="Towards a Brighter Constellation: Multi-Organ Neuroimaging", year=2023)
    _write(pipeline, "candidates", "lc", "10.1101/2021.2", title="A locus coeruleus- dorsal CA1 dopaminergic circuit modulates memory", year=2021)
    _write(pipeline, "approved", "lc_pub", "10.1038/y", title="A locus coeruleus-dorsal CA1 dopaminergic circuit modulates memory", year=2022)
    plan = _plan(pipeline)
    assert plan[("pre.yaml", "duplicate")][2] == "approved/pub.yaml"
    assert plan[("lc.yaml", "duplicate")][2] == "approved/lc_pub.yaml"


def test_never_matches_a_record_dedupe_set_aside(pipeline):
    _write(pipeline, "rejected", "x_a", "10.1/a", analysis={"analyzed_by": "dedupe", "skip_reason": "duplicate"})
    _write(pipeline, "candidates", "x", "10.1/b")
    assert _plan(pipeline) == {}
