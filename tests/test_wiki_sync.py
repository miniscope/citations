"""Tests for the BibTeX -> wikitext converter and the wiki merge step.

The merge test guards a regression where push_to_wiki.py looked for an
author template name the converter no longer emitted, so every update of an
existing page silently dropped all of its authors.
"""

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

from bib_to_wikitext import entry_to_wikitext, parse_author_name  # noqa: E402
from bib_utils import AUTHOR_TEMPLATE  # noqa: E402
from push_to_wiki import extract_template_blocks, merge_with_existing  # noqa: E402

REPO_ROOT = Path(__file__).parent.parent

ENTRY = {
    "ID": "smith_2024_novel",
    "ENTRYTYPE": "article",
    "title": "A {Novel} Miniscope",
    "author": "Smith, Jane A. and Doe, John and Lee, Sarah K.",
    "year": "2024",
    "journal": "Journal Name",
    "pages": "100--115",
    "doi": "10.1234/example",
    "project": "Miniscope V4",
}


def test_converter_emits_main_template_and_authors():
    page = entry_to_wikitext(ENTRY)
    assert "|has_title=A Novel Miniscope" in page
    assert "|has_pages=100–115" in page
    assert "|has_publication_type=Journal Article" in page
    assert page.count("{{" + AUTHOR_TEMPLATE) == 3
    assert page.endswith("[[Category:Publication]]")


def test_preprint_status_for_unpublished():
    page = entry_to_wikitext({**ENTRY, "ENTRYTYPE": "unpublished"})
    assert "|has_publication_status=Preprint" in page


@pytest.mark.parametrize("name,expected", [
    ("Smith, Jane A.", {"has_last_name": "Smith", "has_first_name": "Jane", "has_middle_name": "A."}),
    ("Jane A. Smith", {"has_last_name": "Smith", "has_first_name": "Jane", "has_middle_name": "A."}),
    ("Plato", {"has_last_name": "Plato"}),
])
def test_parse_author_name(name, expected):
    assert parse_author_name(name) == expected


def test_extract_finds_converter_author_blocks():
    main, authors = extract_template_blocks(entry_to_wikitext(ENTRY))
    assert main is not None and main.startswith("{{Publication\n")
    assert len(authors) == 3


def test_merge_keeps_authors_and_manual_content():
    new = entry_to_wikitext(ENTRY)
    existing = (
        new.replace("|has_title=A Novel Miniscope", "|has_title=Old title")
        .replace("|has_doi=10.1234/example", "|has_doi=10.1234/example\n|has_publication_date=2024-03-01")
        + "\n== Related tools ==\n* [[Miniscope V4]]"
    )
    merged = merge_with_existing(new, existing)

    assert merged.count("{{" + AUTHOR_TEMPLATE) == 3       # authors kept
    assert "|has_title=A Novel Miniscope" in merged         # BibTeX wins
    assert "|has_publication_date=2024-03-01" in merged     # wiki-only field kept
    assert merged.endswith("== Related tools ==\n* [[Miniscope V4]]")  # outside markers kept


def test_merge_is_noop_when_page_matches():
    page = entry_to_wikitext(ENTRY)
    assert merge_with_existing(page, page) == page


def test_merge_new_page():
    page = entry_to_wikitext(ENTRY)
    assert merge_with_existing(page, None) == page


@pytest.mark.parametrize(
    "path", sorted(REPO_ROOT.glob("pipeline/*/*.yaml")), ids=lambda p: f"{p.parent.name}/{p.name}"
)
def test_pipeline_yaml_parses(path):
    """Every tracked pipeline file must load; one bad file breaks candidate dedup."""
    assert isinstance(yaml.safe_load(path.read_text(encoding="utf-8")), dict)
