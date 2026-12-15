"""Local review page for approving or rejecting analysed papers.

    .venv/bin/python -m discovery.review            # opens http://127.0.0.1:8765 (or the next free port)

Two queues: "To review" holds pipeline/reviewed/ (papers the agents called
related, and unsure rejections flagged needs_human). "Spot-check rejections"
holds agent rejections nobody has looked at, those whose full text mentions a
miniscope first. A decision is written into the paper's YAML as a `curation`
block next to the agent's verdict (which is kept, so agent accuracy can be
measured), and the file moves to approved/ or rejected/. Git stays the store:
commit after a sitting, then run `python -m discovery.approve`.

Keys: A approve, R reject, S skip, N focus the note, J/K next/previous.
"""

import argparse
import getpass
import secrets
import json
import re
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import yaml

from discovery.analysis import list_citations, load_citation, save_citation
from discovery.record import has_real_fulltext, load_vocabulary

REPO_ROOT = Path(__file__).resolve().parent.parent
PIPELINE = REPO_ROOT / "pipeline"
PAPER_TYPES = ["Science", "Methods", "Software", "Analysis Pipeline", "Tool Paper",
               "Review", "Opinion", "Protocol"]
_TYPE_FROM_AGENT = {t.lower().replace(" ", "_"): t for t in PAPER_TYPES}
# Per-run token: the page carries it, and every API call must send it back.
# Other websites open in the browser cannot read it, so they cannot drive the API.
TOKEN = secrets.token_urlsafe(24)
SPOT_CHECK_TERMS = re.compile(r"miniscope|ucla|minian", re.IGNORECASE)


def _norm(text):
    return re.sub(r"\s+", " ", re.sub(r"[‐-―-]", "-", text or "")).strip().casefold()


def quote_checks(path, data):
    """For each evidence quote, say whether it appears in the full text or abstract."""
    txt = path.with_suffix(".txt")
    source = txt.read_text(encoding="utf-8", errors="ignore") if has_real_fulltext(path) else ""
    haystack = _norm(source + " " + (data.get("abstract") or ""))
    title = _norm(data.get("title"))
    out = []
    for q in (data.get("analysis") or {}).get("evidence") or []:
        q = q.get("text", "") if isinstance(q, dict) else str(q)
        nq = _norm(q)
        status = "title" if nq and nq in title else ("found" if nq and nq in haystack else "missing")
        out.append({"quote": q, "found": status == "found", "status": status})
    return out


def card(path):
    data = load_citation(path)
    a = data.get("analysis") or {}
    doi = data.get("doi")
    links = {}
    if doi:
        links["DOI"] = f"https://doi.org/{doi}"
    if (data.get("open_access") or {}).get("oa_url"):
        links["Open access"] = data["open_access"]["oa_url"]
    if data.get("pmcid"):
        links["PMC"] = f"https://www.ncbi.nlm.nih.gov/pmc/articles/{data['pmcid']}/"
    authors = data.get("authors") or []
    names = ", ".join(f"{x.get('first', '')} {x.get('last', '')}".strip() for x in authors[:6])
    if len(authors) > 6:
        names += f", … (+{len(authors) - 6})"
    # Links come from external metadata; only http(s) may reach an href.
    links = {k: v for k, v in links.items()
             if urlparse(str(v)).scheme in ("http", "https")}
    return {
        "file": path.name,
        "stage": path.parent.name,
        "title": data.get("title"),
        "authors": names,
        "journal": data.get("journal"),
        "year": data.get("publication_year"),
        "abstract": data.get("abstract"),
        "links": links,
        "has_fulltext": has_real_fulltext(path),
        "agent": {
            "related": a.get("related_to_project"),
            "confidence": a.get("confidence"),
            "paper_type": _TYPE_FROM_AGENT.get(str(a.get("paper_type") or "").lower(), ""),
            "project": a.get("suggested_project") or "",
            "keywords": a.get("suggested_keywords") or [],
            "proposed_keywords": a.get("proposed_keywords") or [],
            "reasoning": a.get("reasoning"),
            "needs_human": a.get("needs_human", False),
            "basis": a.get("evidence_basis") or ("fulltext" if a.get("fulltext_used") else ""),
            "model": a.get("analyzed_by"),
            "second_opinions": len(a.get("history") or []),
        },
        "quotes": quote_checks(path, data),
    }


def review_queue():
    """Reviewed papers: confident related calls first, unsure ones last."""
    def order(p):
        a = load_citation(p).get("analysis") or {}
        return (bool(a.get("needs_human")), -(a.get("confidence") or 0), p.name)
    return sorted(list_citations("reviewed", PIPELINE), key=order)


def spot_check_queue():
    """Agent rejections nobody has checked; those mentioning a miniscope first."""
    items = []
    for p in list_citations("rejected", PIPELINE):
        data = load_citation(p)
        by = (data.get("analysis") or {}).get("analyzed_by")
        if data.get("curation") or not by or by == "dedupe":
            continue  # decided by a person, from before agent records, or a duplicate
        txt = p.with_suffix(".txt")
        text = txt.read_text(encoding="utf-8", errors="ignore") if txt.exists() else ""
        hit = bool(SPOT_CHECK_TERMS.search(text + (data.get("abstract") or "")))
        items.append((not hit, p.name, p))
    return [p for *_, p in sorted(items)]


def decide(filename, decision, project="", paper_type="", keywords=(), note="", reviewer=None):
    """Record a person's decision and move the paper. Returns the new path."""
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject")
    if Path(filename).name != filename or not filename.endswith(".yaml"):
        raise ValueError("bad file name")
    src = next((PIPELINE / s / filename for s in ("reviewed", "rejected", "in-progress")
                if (PIPELINE / s / filename).exists()), None)
    if src is None:
        raise FileNotFoundError(filename)

    projects, vocab_keywords = load_vocabulary()
    lookup_p = {p.casefold(): p for p in projects}
    lookup_k = {k.casefold(): k for k in vocab_keywords}
    proj = [lookup_p.get(p.strip().casefold()) for p in project.split(",") if p.strip()]
    if None in proj:
        raise ValueError(f"unknown project in {project!r}")
    if paper_type and paper_type not in PAPER_TYPES:
        raise ValueError(f"unknown paper type {paper_type!r}")
    kws = [lookup_k.get(k.strip().casefold(), k.strip()) for k in keywords if k.strip()]
    if decision == "approve" and not paper_type:
        raise ValueError("pick a paper type to approve")

    data = load_citation(src)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data["curation"] = {
        "decision": decision,
        "by": reviewer or getpass.getuser(),
        "at": now,
        "project": ", ".join(proj),
        "paper_type": paper_type or None,
        "keywords": kws,
        "note": note.strip() or None,
        "was_stage": src.parent.name,
    }
    stage = "approved" if decision == "approve" else "rejected"
    data["stage"] = stage
    data.setdefault("stage_history", []).append({"stage": stage, "timestamp": now, "by": "curator"})
    dest = PIPELINE / stage / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    save_citation(dest, data)
    if dest != src:
        src.unlink()
        for ext in (".txt", ".bib"):
            if src.with_suffix(ext).exists():
                src.with_suffix(ext).rename(dest.with_suffix(ext))
    return dest


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype="application/json", status=200):
        raw = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass

    def _allowed(self, need_token=True):
        """Only same-host localhost requests, and API calls must carry the token."""
        host = self.headers.get("Host", "")
        if not host.startswith(("127.0.0.1:", "localhost:")):
            return False
        return not need_token or secrets.compare_digest(self.headers.get("X-Review-Token", ""), TOKEN)

    def do_GET(self):
        if not self._allowed(need_token=self.path != "/"):
            return self._send('{"error": "forbidden"}', status=403)
        if self.path == "/":
            return self._send(PAGE.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        if self.path.startswith("/api/queue"):
            spot = "spot" in self.path
            files = spot_check_queue() if spot else review_queue()
            projects, keywords = load_vocabulary()
            return self._send(json.dumps({
                "cards": [card(p) for p in files],
                "projects": projects, "keywords": keywords, "paper_types": PAPER_TYPES,
                "counts": {"review": len(list_citations("reviewed", PIPELINE)),
                           "candidates": len(list_citations("candidates", PIPELINE)),
                           "approved": len(list_citations("approved", PIPELINE))},
            }))
        self._send('{"error": "not found"}', status=404)

    def do_POST(self):
        if not self._allowed():
            return self._send('{"error": "forbidden"}', status=403)
        if self.path != "/api/decide":
            return self._send('{"error": "not found"}', status=404)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        try:
            dest = decide(body["file"], body["decision"], body.get("project", ""),
                          body.get("paper_type", ""), body.get("keywords", []), body.get("note", ""))
        except (ValueError, FileNotFoundError, KeyError) as e:
            return self._send(json.dumps({"error": str(e)}), status=400)
        self._send(json.dumps({"ok": True, "stage": dest.parent.name}))


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Citation review</title>
<style>
  :root { --ink:#1d2433; --muted:#667085; --line:#e4e7ec; --bg:#f7f8fa; --ok:#1a7f4e; --no:#b42318; --warn:#b54708; }
  * { box-sizing: border-box; }
  body { margin:0; font:15px/1.5 -apple-system, "Segoe UI", sans-serif; color:var(--ink); background:var(--bg); }
  header { display:flex; gap:16px; align-items:center; padding:10px 24px; background:#fff; border-bottom:1px solid var(--line); position:sticky; top:0; }
  header h1 { font-size:15px; margin:0 12px 0 0; }
  .tab { border:0; background:none; padding:6px 10px; border-radius:6px; cursor:pointer; color:var(--muted); font:inherit; }
  .tab.on { background:var(--ink); color:#fff; }
  .counts { margin-left:auto; color:var(--muted); font-size:13px; }
  main { max-width:880px; margin:20px auto; padding:0 16px; }
  .card { background:#fff; border:1px solid var(--line); border-radius:10px; padding:22px 26px; }
  .title { font-size:19px; font-weight:600; margin:0 0 4px; }
  .meta { color:var(--muted); font-size:13px; }
  .links a { margin-right:12px; font-size:13px; }
  .verdict { display:flex; gap:8px; flex-wrap:wrap; margin:14px 0; }
  .pill { font-size:12px; padding:2px 8px; border-radius:99px; background:var(--bg); border:1px solid var(--line); }
  .pill.ok { color:var(--ok); border-color:#abefc6; background:#ecfdf3; }
  .pill.no { color:var(--no); border-color:#fecdca; background:#fef3f2; }
  .pill.warn { color:var(--warn); border-color:#fedf89; background:#fffaeb; }
  h3 { font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); margin:16px 0 6px; }
  .quote { border-left:3px solid var(--line); padding:2px 10px; margin:6px 0; }
  .quote.found { border-color:var(--ok); } .quote.missing { border-color:var(--no); } .quote.title { border-color:var(--warn); }
  .quote small { color:var(--muted); }
  .abstract { color:#344054; font-size:14px; max-height:9em; overflow:auto; }
  form { display:grid; grid-template-columns:110px 1fr; gap:8px 12px; align-items:center; margin-top:18px; padding-top:16px; border-top:1px solid var(--line); }
  select, input, textarea { font:inherit; padding:5px 8px; border:1px solid var(--line); border-radius:6px; width:100%; }
  input[type=checkbox] { width:auto; padding:0; margin:0 4px 0 0; vertical-align:-1px; }
  .kw label { display:inline-flex; align-items:center; }
  .kw { display:flex; flex-wrap:wrap; gap:4px 10px; font-size:13px; }
  .kw label { white-space:nowrap; }
  .actions { display:flex; gap:10px; margin-top:16px; }
  .actions button { font:inherit; padding:8px 18px; border-radius:7px; border:1px solid var(--line); cursor:pointer; background:#fff; }
  .actions .approve { background:var(--ok); color:#fff; border-color:var(--ok); }
  .actions .reject { background:var(--no); color:#fff; border-color:var(--no); }
  kbd { font-size:11px; opacity:.8; margin-left:6px; }
  .empty { text-align:center; color:var(--muted); padding:60px; }
  #msg { color:var(--no); margin-top:8px; min-height:1.5em; }
</style></head><body>
<header><h1>Citation review</h1>
  <button class="tab on" data-q="review">To review</button>
  <button class="tab" data-q="spot">Spot-check rejections</button>
  <span class="counts" id="counts"></span></header>
<main id="main"><div class="empty">Loading…</div></main>
<script>
let Q = "review", cards = [], i = 0, vocab = {};
const H = { "X-Review-Token": "__TOKEN__", "Content-Type": "application/json" };
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function load() {
  const r = await (await fetch("/api/queue?" + Q, { headers: H })).json();
  cards = r.cards; vocab = r; i = Math.min(i, Math.max(cards.length - 1, 0));
  $("#counts").textContent = `${r.counts.review} to review · ${r.counts.candidates} not yet analysed · ${r.counts.approved} approved`;
  render();
}
function render() {
  const c = cards[i];
  if (!c) { $("#main").innerHTML = `<div class="empty">Nothing in this queue.</div>`; return; }
  const a = c.agent, projSel = new Set(a.project.split(",").map(s => s.trim()).filter(Boolean));
  const kwSel = new Set(a.keywords);
  const verdict = a.related ? `<span class="pill ok">agent: related</span>` : `<span class="pill no">agent: not related</span>`;
  $("#main").innerHTML = `<div class="card">
    <div class="meta">${i + 1} of ${cards.length} · ${esc(c.file)}</div>
    <p class="title">${esc(c.title)}</p>
    <div class="meta">${esc(c.authors)}</div>
    <div class="meta">${esc(c.journal)} ${esc(c.year)}</div>
    <div class="links">${Object.entries(c.links).map(([k, v]) => /^https?:\/\//i.test(v) ? `<a href="${esc(v)}" target="_blank" rel="noopener noreferrer">${esc(k)} ↗</a>` : "").join("")}</div>
    <div class="verdict">${verdict}
      <span class="pill">confidence ${a.confidence ?? "?"}</span>
      <span class="pill ${a.basis === "fulltext" ? "" : "warn"}">from ${esc(a.basis || "?")}</span>
      ${a.needs_human ? `<span class="pill warn">unsure: needs you</span>` : ""}
      <span class="pill">${esc(a.model || "?")}${a.second_opinions ? " (second opinion)" : ""}</span></div>
    <h3>Agent reasoning</h3><div>${esc(a.reasoning)}</div>
    <h3>Evidence</h3>${c.quotes.length ? c.quotes.map(q => `<div class="quote ${q.status}">${esc(q.quote)}
      <small>${{found: "✓ found in text", missing: "✗ not found in text", title: "only the title"}[q.status]}</small></div>`).join("") : `<div class="meta">none recorded</div>`}
    ${c.abstract ? `<h3>Abstract</h3><div class="abstract">${esc(c.abstract)}</div>` : ""}
    <form onsubmit="return false">
      <label>Project</label><div class="kw">${vocab.projects.map(p => `<label><input type="checkbox" name="proj" value="${esc(p)}" ${projSel.has(p) ? "checked" : ""}> ${esc(p)}</label>`).join("")}</div>
      <label>Paper type</label><select id="ptype"><option value=""></option>${vocab.paper_types.map(t => `<option ${t === a.paper_type ? "selected" : ""}>${t}</option>`).join("")}</select>
      <label>Keywords</label><div class="kw">${vocab.keywords.map(k => `<label><input type="checkbox" name="kw" value="${esc(k)}" ${kwSel.has(k) ? "checked" : ""}> ${esc(k)}</label>`).join("")}
        ${a.proposed_keywords.map(k => `<label title="proposed by the agent, not in the vocabulary"><input type="checkbox" name="kw" value="${esc(k)}"> <i>${esc(k)}?</i></label>`).join("")}</div>
      <label>Note</label><input id="note" placeholder="why (optional; becomes a rule if it recurs)">
    </form>
    <div class="actions"><button class="approve" onclick="act('approve')">Approve<kbd>A</kbd></button>
      <button class="reject" onclick="act('reject')">Reject<kbd>R</kbd></button>
      <button onclick="step(1)">Skip<kbd>S</kbd></button></div>
    <div id="msg"></div></div>`;
}
async function act(decision) {
  const c = cards[i]; if (!c) return;
  const body = { file: c.file, decision,
    project: [...document.querySelectorAll("input[name=proj]:checked")].map(x => x.value).join(", "),
    paper_type: $("#ptype").value,
    keywords: [...document.querySelectorAll("input[name=kw]:checked")].map(x => x.value),
    note: $("#note").value };
  const r = await fetch("/api/decide", { method: "POST", headers: H, body: JSON.stringify(body) });
  const j = await r.json();
  if (!r.ok) { $("#msg").textContent = j.error; return; }
  cards.splice(i, 1); if (i >= cards.length) i = Math.max(cards.length - 1, 0); render();
}
function step(d) { i = (i + d + cards.length) % Math.max(cards.length, 1); render(); }
document.addEventListener("keydown", e => {
  if (["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) { if (e.key === "Escape") e.target.blur(); return; }
  const k = e.key.toLowerCase();
  if (k === "a") act("approve"); else if (k === "r") act("reject");
  else if (k === "s" || k === "j") step(1); else if (k === "k") step(-1);
  else if (k === "n") { e.preventDefault(); $("#note").focus(); }
});
document.querySelectorAll(".tab").forEach(b => b.onclick = () => {
  document.querySelectorAll(".tab").forEach(x => x.classList.remove("on")); b.classList.add("on");
  Q = b.dataset.q; i = 0; $("#main").innerHTML = `<div class="empty">Loading…</div>`; load(); });
load();
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    for port in range(args.port, args.port + 20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    else:
        raise SystemExit(f"No free port in {args.port}-{args.port + 19}")
    url = f"http://127.0.0.1:{port}/"
    print(f"Review page: {url}  (Ctrl-C to stop)", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
