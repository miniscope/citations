#!/usr/bin/env python3
"""Push generated wikitext pages to a MediaWiki instance via the Action API.

Reads the manifest produced by bib_to_wikitext.py, logs in with bot credentials,
and creates/updates pages. Performs field-level merge: BibTeX fields always win,
but wiki-only fields added inside the template are preserved.

Pass --dry-run to preview: pages are read without logging in (only
WIKI_API_URL is needed), nothing is written, and each update prints its diff.
"""

import difflib
import json
import os
import re
import sys
from pathlib import Path

import requests

from bib_utils import AUTHOR_TEMPLATE, PUBLICATION_TEMPLATE, build_template_call

MARKER_START = "<!-- citations-sync start -->"
MARKER_END = "<!-- citations-sync end -->"
MARKER_PATTERN = re.compile(
    re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END),
    re.DOTALL,
)
# Sentinel returned by WikiClient.delete_page for the idempotent "already
# absent" case so the caller can distinguish it from a real delete.
MISSING_PAGE = "__already_missing__"
TEMPLATE_PARAMS_RE = re.compile(
    r"\|([^=|]+)=([^|]*?)(?=\n\||\n\}\}|\}\})", re.DOTALL
)


def get_credentials():
    """Read wiki credentials from environment variables."""
    api_url = os.environ.get("WIKI_API_URL")
    username = os.environ.get("WIKI_BOT_USERNAME")
    password = os.environ.get("WIKI_BOT_PASSWORD")
    if not all([api_url, username, password]):
        print(
            "Error: set WIKI_API_URL, WIKI_BOT_USERNAME, WIKI_BOT_PASSWORD",
            file=sys.stderr,
        )
        sys.exit(1)
    return api_url, username, password


class WikiClient:
    """Minimal MediaWiki API client for page editing."""

    def __init__(self, api_url):
        self.api_url = api_url
        self.session = requests.Session()

    def login(self, username, password):
        """Log in via the MediaWiki Action API."""
        resp = self.session.get(
            self.api_url,
            params={"action": "query", "meta": "tokens", "type": "login", "format": "json"},
        )
        login_token = resp.json()["query"]["tokens"]["logintoken"]

        resp = self.session.post(
            self.api_url,
            data={
                "action": "login",
                "lgname": username,
                "lgpassword": password,
                "lgtoken": login_token,
                "format": "json",
            },
        )
        login_obj = resp.json().get("login", {})
        result = login_obj.get("result")
        if result != "Success":
            # MW returns a `reason` field on Failed/Aborted responses that
            # explains the actual cause (wrong password, account locked, IP
            # restriction, bot password deleted, etc.). Surface it so CI
            # failures are diagnosable from the logs without re-running.
            # The `details` field carries additional context when present.
            reason = login_obj.get("reason", "(no reason returned)")
            details = login_obj.get("details")
            extra = f" — {details}" if details else ""
            print(f"Login failed: {result} — {reason}{extra}", file=sys.stderr)
            sys.exit(1)

    def get_csrf_token(self):
        resp = self.session.get(
            self.api_url,
            params={"action": "query", "meta": "tokens", "format": "json"},
        )
        return resp.json()["query"]["tokens"]["csrftoken"]

    def get_page_content(self, title):
        """Fetch current page content, or None if the page doesn't exist."""
        resp = self.session.get(
            self.api_url,
            params={
                "action": "query",
                "titles": title,
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "format": "json",
            },
        )
        pages = resp.json()["query"]["pages"]
        for page_id, page_data in pages.items():
            if page_id == "-1":
                return None
            revisions = page_data.get("revisions", [])
            if revisions:
                return revisions[0]["slots"]["main"]["*"]
        return None

    def edit_page(self, title, content, summary, csrf_token):
        """Create or update a wiki page."""
        resp = self.session.post(
            self.api_url,
            data={
                "action": "edit",
                "title": title,
                "text": content,
                "summary": summary,
                "bot": "1",
                "token": csrf_token,
                "format": "json",
            },
        )
        result = resp.json()
        if "error" in result:
            return False, result["error"]["info"]
        edit_info = result.get("edit", {})
        return True, edit_info.get("result", "Unknown")

    def delete_page(self, title, reason, csrf_token):
        """Delete a wiki page.

        Idempotent: if the page is already absent (manual deletion, prior
        sync, etc.) the call is treated as success rather than error — the
        post-state matches the intent regardless of who removed the page.

        Returns (success, marker). On true success, marker is the page title
        the wiki echoed back. For the already-absent case, marker is the
        sentinel `MISSING_PAGE` so the caller can log it differently and
        keep it out of the deleted-count.
        """
        resp = self.session.post(
            self.api_url,
            data={
                "action": "delete",
                "title": title,
                "reason": reason,
                "token": csrf_token,
                "format": "json",
            },
        )
        result = resp.json()
        if "error" in result:
            if result["error"].get("code") == "missingtitle":
                return True, MISSING_PAGE
            return False, result["error"]["info"]
        return True, result.get("delete", {}).get("title", title)


def parse_template_params(template_block):
    """Extract parameter key=value pairs from a {{TemplateName|...}} block."""
    params = {}
    for match in TEMPLATE_PARAMS_RE.finditer(template_block):
        key = match.group(1).strip()
        value = match.group(2).strip()
        params[key] = value
    return params


def extract_template_blocks(content):
    """Extract the main Publication template and author subobject blocks from marker content."""
    # Get content between markers
    marker_match = re.search(
        re.escape(MARKER_START) + r"\n(.*?)\n" + re.escape(MARKER_END),
        content, re.DOTALL,
    )
    if not marker_match:
        return None, []

    inner = marker_match.group(1)

    # Find main Publication template (not the subobject ones)
    main_match = re.search(
        r"\{\{" + re.escape(PUBLICATION_TEMPLATE) + r"\n(.*?)\}\}", inner, re.DOTALL
    )
    main_block = main_match.group(0) if main_match else None

    # Find all author subobject blocks
    author_blocks = re.findall(
        r"\{\{" + re.escape(AUTHOR_TEMPLATE) + r"\n.*?\}\}", inner, re.DOTALL
    )

    return main_block, author_blocks


def merge_with_existing(new_content, existing_content):
    """Merge new BibTeX content with existing wiki page content.

    Strategy:
    - Content outside markers is always preserved from existing page
    - Main Publication template: BibTeX fields override, wiki-only fields preserved
    - Author subobjects: always replaced from BibTeX (authoritative source)
    """
    if existing_content is None:
        return new_content

    # If existing page has no markers, just use new content
    if not MARKER_PATTERN.search(existing_content):
        return new_content

    # Extract template data from both
    existing_main, _ = extract_template_blocks(existing_content)
    new_main, new_author_blocks = extract_template_blocks(new_content)

    if not new_main:
        return new_content

    # Merge: start with existing wiki-only fields, BibTeX fields always win
    existing_params = parse_template_params(existing_main) if existing_main else {}
    new_params = parse_template_params(new_main)
    merged_params = {**existing_params, **new_params}

    # Rebuild marker block
    merged_main = build_template_call(PUBLICATION_TEMPLATE, merged_params)
    marker_content = merged_main
    if new_author_blocks:
        marker_content += "\n\n" + "\n\n".join(new_author_blocks)

    new_marker_block = f"{MARKER_START}\n{marker_content}\n{MARKER_END}"

    # Replace marker block in existing page, preserving everything outside
    return MARKER_PATTERN.sub(new_marker_block, existing_content)


def main():
    repo_root = Path(__file__).resolve().parent.parent
    output_dir = repo_root / "output"
    manifest_path = output_dir / "manifest.json"

    if not manifest_path.exists():
        print("Error: run bib_to_wikitext.py first to generate output/", file=sys.stderr)
        sys.exit(1)

    with open(manifest_path) as f:
        raw = json.load(f)

    # Support envelope format {"entries": ..., "deleted": ...}
    if "entries" in raw:
        manifest = raw["entries"]
        deleted_entries = raw.get("deleted", [])
    else:
        manifest = raw
        deleted_entries = []

    if not manifest and not deleted_entries:
        print("No entries to push or delete.")
        return

    dry_run = "--dry-run" in sys.argv
    if dry_run:
        # Read-only preview: page reads need no login, and nothing is written.
        api_url = os.environ.get("WIKI_API_URL")
        if not api_url:
            print("Error: set WIKI_API_URL", file=sys.stderr)
            sys.exit(1)
        client = WikiClient(api_url)
        csrf_token = None
    else:
        api_url, username, password = get_credentials()
        client = WikiClient(api_url)
        client.login(username, password)
        csrf_token = client.get_csrf_token()

    created = 0
    updated = 0
    skipped = 0
    errors = 0

    for key, info in manifest.items():
        title = info["page_title"]
        wikitext_path = output_dir / info["file"]
        new_content = wikitext_path.read_text(encoding="utf-8")

        existing = client.get_page_content(title)
        final_content = merge_with_existing(new_content, existing)

        if existing is not None and final_content == existing:
            skipped += 1
            continue

        if dry_run:
            if existing is None:
                created += 1
                print(f"  + {title} (would create)")
            else:
                updated += 1
                print(f"  ~ {title} (would update)")
                diff = difflib.unified_diff(
                    existing.splitlines(), final_content.splitlines(),
                    lineterm="", n=0,
                )
                for line in list(diff)[2:]:
                    if not line.startswith("@@"):
                        print(f"      {line}")
            continue

        success, result = client.edit_page(
            title, final_content, "citations-sync: update from BibTeX", csrf_token
        )
        if success:
            if existing is None:
                created += 1
                print(f"  + {title}")
            else:
                updated += 1
                print(f"  ~ {title}")
        else:
            errors += 1
            print(f"  ! {title}: {result}", file=sys.stderr)

    # Delete pages for removed citations
    deleted = 0
    already_missing = 0
    for entry in deleted_entries:
        title = entry["page_title"]
        if dry_run:
            deleted += 1
            print(f"  - {title} (would delete)")
            continue
        success, result = client.delete_page(
            title, "citations-sync: removed from BibTeX", csrf_token
        )
        if success:
            if result == MISSING_PAGE:
                # Page was already absent — idempotent no-op, not an error.
                already_missing += 1
                print(f"  - {title} (already absent)")
            else:
                deleted += 1
                print(f"  - {title}")
        else:
            errors += 1
            print(f"  ! {title} (delete): {result}", file=sys.stderr)

    missing_note = f", {already_missing} already absent" if already_missing else ""
    prefix = "Dry run (nothing written)" if dry_run else "Done"
    print(
        f"\n{prefix}: {created} created, {updated} updated, {skipped} unchanged, "
        f"{deleted} deleted{missing_note}, {errors} errors"
    )

    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
