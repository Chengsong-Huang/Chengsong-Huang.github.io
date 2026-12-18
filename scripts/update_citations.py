#!/usr/bin/env python3
"""Fetch citation count + h-index from Google Scholar and refresh the
hardcoded dashboard stats in index.html. Designed for GitHub Actions cron.

If the fetch fails (Google Scholar blocks the runner, network error, etc.)
the script exits 0 without modifying anything, so the cron simply skips
that run and leaves the previously committed numbers in place.

It also lists Scholar papers that match no homepage card. When the
SCHOLAR_NEW_PAPERS_FILE env var is set, that list is written there as Markdown
(empty when everything is matched) so the workflow can open or close an issue.

Backends (tried in order):
  * scholarly (free, may be blocked by Google on datacenter IPs)
  * SerpApi (reliable) — enabled if SERPAPI_KEY is set
"""
from __future__ import annotations

import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

SCHOLAR_USER_ID = "A7gPbV8AAAAJ"
ROOT = Path(__file__).resolve().parent.parent
INDEX_HTML = ROOT / "index.html"
# Scholar entries that should never be reported as missing from the homepage
# (split clusters, [CITATION] stubs, ...): one title or arXiv id per line.
IGNORE_FILE = ROOT / "scripts" / "scholar_ignore.txt"


def _normalize_title(t: str) -> str:
    """Lowercase and strip everything except alphanumerics — for fuzzy title matching.

    NFKC first so typographic forms match Scholar's plain text (e.g. "Benchmark²"
    vs "Benchmark^ 2").
    """
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", t or "").lower())


_ARXIV_ID = re.compile(r"arXiv:(\d{4}\.\d{4,5})", re.IGNORECASE)


def _add_paper(
    papers: dict[str, int], entries: list[dict], title: str, venue: str, cites: int
) -> None:
    """Index a Scholar entry by normalized title and, when its venue line names an
    arXiv preprint ("arXiv preprint arXiv:2603.09206, 2026"), by "arxiv:<id>" too.
    Also record the raw entry in `entries` for the missing-paper report.

    The arXiv key survives a paper being retitled for camera-ready, which title
    matching does not. Once Scholar swaps the arXiv venue line for the
    conference one, the card needs a data-scholar-title alias instead (e.g.
    MM-Zero, renamed for EMNLP 2026).
    """
    papers[_normalize_title(title)] = cites
    m = _ARXIV_ID.search(venue or "")
    if m:
        key = "arxiv:" + m.group(1)
        papers[key] = max(cites, papers.get(key, 0))
    entries.append(
        {"title": title, "venue": venue, "cites": cites, "arxiv": m.group(1) if m else None}
    )


def fetch_via_serpapi(key: str):
    """Return ((citations, h_index), {normalized_title: paper_citation_count}, entries)
    or (None, None, None).

    A single Google Scholar Author API call returns both the author-level
    metrics AND the paginated list of papers with per-paper citation counts,
    so this costs one SerpApi request per page (author has <100 papers so
    almost always one request per run).
    """
    try:
        from serpapi import GoogleSearch  # type: ignore
    except ImportError:
        print("serpapi package not installed", file=sys.stderr)
        return None, None, None
    try:
        author_stats: tuple[int, int] | None = None
        papers: dict[str, int] = {}
        entries: list[dict] = []
        start = 0
        for _ in range(20):  # safety valve (>2000 papers)
            params = {
                "engine": "google_scholar_author",
                "author_id": SCHOLAR_USER_ID,
                "api_key": key,
                "hl": "en",
                "num": 100,
                "start": start,
            }
            res = GoogleSearch(params).get_dict()
            if "error" in res:
                print(f"SerpApi error: {res['error']}", file=sys.stderr)
                return None, None, None
            if author_stats is None:
                table = res.get("cited_by", {}).get("table", [])
                citations = int(table[0]["citations"]["all"])
                h_index = int(table[1]["h_index"]["all"])
                author_stats = (citations, h_index)
            articles = res.get("articles", []) or []
            if not articles:
                break
            for a in articles:
                title = a.get("title", "") or ""
                cites = int((a.get("cited_by") or {}).get("value", 0) or 0)
                _add_paper(papers, entries, title, a.get("publication", "") or "", cites)
            if len(articles) < 100:
                break
            start += len(articles)
        return author_stats, papers, entries
    except Exception as e:
        print(f"SerpApi fetch failed: {e}", file=sys.stderr)
        return None, None, None


def fetch_via_scholarly():
    """Fallback backend. Returns ((citations, h_index), {norm_title: cites}, entries)."""
    try:
        from scholarly import scholarly  # type: ignore
    except ImportError:
        print("scholarly package not installed", file=sys.stderr)
        return None, None, None
    try:
        author = scholarly.search_author_id(SCHOLAR_USER_ID)
        author = scholarly.fill(author, sections=["indices", "publications"])
        citations = int(author.get("citedby") or 0)
        h_index = int(author.get("hindex") or 0)
        if citations <= 0:
            print("scholarly returned zero citations, treating as failure", file=sys.stderr)
            return None, None, None
        papers: dict[str, int] = {}
        entries: list[dict] = []
        for p in author.get("publications", []) or []:
            bib = p.get("bib") or {}
            _add_paper(
                papers,
                entries,
                bib.get("title", "") or "",
                bib.get("citation", "") or "",
                int(p.get("num_citations") or 0),
            )
        return (citations, h_index), papers, entries
    except Exception as e:
        print(f"scholarly fetch failed: {e}", file=sys.stderr)
        return None, None, None


def fetch_scholar_stats():
    """Try SerpApi first (if key set), else scholarly. Returns (stats, papers, entries)."""
    key = os.environ.get("SERPAPI_KEY")
    if key:
        result = fetch_via_serpapi(key)
        if result[0] is not None:
            return result
        print("SerpApi failed, falling back to scholarly", file=sys.stderr)
    return fetch_via_scholarly()


def rewrite_html(html: str, citations: int, h_index: int, stamp: str) -> str:
    """Replace the hardcoded stat values + as-of date, preserving surrounding markup."""
    new_html = re.sub(
        r'(<div class="stat-num" id="stat-citations">)\d+(</div>)',
        rf"\g<1>{citations}\g<2>",
        html,
    )
    new_html = re.sub(
        r'(<div class="stat-num" id="stat-hindex">)\d+(</div>)',
        rf"\g<1>{h_index}\g<2>",
        new_html,
    )
    new_html = re.sub(
        r"(Google Scholar &middot; as of )[A-Za-z]+ (?:\d{1,2}, )?\d{4}",
        rf"\g<1>{stamp}",
        new_html,
    )
    return new_html


def update_card_citations(html: str, papers: dict[str, int]) -> tuple[str, int]:
    """For every research-card line, look up its citations in `papers` and inject
    or refresh a `data-citations="N"` attribute. Return (new_html, updated_count).

    Cards live one-per-line in index.html, so line-based rewriting is safe.
    Lookup order: the card's data-arxiv id, then exact normalized title (or its
    data-scholar-title alias), then a 30-char title prefix for the occasional
    Scholar/site title mismatch.
    """
    lines = html.splitlines(keepends=True)
    updated = 0
    for i, line in enumerate(lines):
        if '<div class="card"' not in line or "card-title" not in line:
            continue
        m = re.search(r'card-title">([^<]+)', line)
        if not m:
            continue
        title_norm = _normalize_title(m.group(1))
        arxiv = re.search(r'data-arxiv="([^"]+)"', line)
        cites = papers.get("arxiv:" + arxiv.group(1)) if arxiv else None
        alias = re.search(r'data-scholar-title="([^"]+)"', line)
        if cites is None and alias:
            cites = papers.get(_normalize_title(alias.group(1)))
        if cites is None:
            cites = papers.get(title_norm)
        if cites is None:
            for k, v in papers.items():
                if len(title_norm) >= 30 and len(k) >= 30 and title_norm[:30] == k[:30]:
                    cites = v
                    break
        if cites is None:
            continue
        if 'data-citations="' in line:
            new_line = re.sub(
                r'data-citations="\d+"', f'data-citations="{cites}"', line
            )
        else:
            new_line = line.replace(
                '<div class="card"',
                f'<div class="card" data-citations="{cites}"',
                1,
            )
        if new_line != line:
            lines[i] = new_line
            updated += 1
    return "".join(lines), updated


def find_missing_papers(html: str, entries: list[dict]) -> list[dict]:
    """Scholar entries that match no card (same rules as update_card_citations)
    and are not listed in scholar_ignore.txt."""
    card_arxiv: set[str] = set()
    card_titles: set[str] = set()
    for line in html.splitlines():
        if '<div class="card"' not in line or "card-title" not in line:
            continue
        card_arxiv.update(re.findall(r'data-arxiv="([^"]+)"', line))
        for t in re.findall(r'card-title">([^<]+)|data-scholar-title="([^"]+)"', line):
            card_titles.add(_normalize_title(t[0] or t[1]))
    ignored: set[str] = set()
    if IGNORE_FILE.exists():
        for raw in IGNORE_FILE.read_text().splitlines():
            raw = raw.split("#", 1)[0].strip()
            if raw:
                ignored.update({raw, _normalize_title(raw)})

    missing = []
    for e in entries:
        t = _normalize_title(e["title"])
        if not t or t in ignored or (e["arxiv"] and e["arxiv"] in ignored):
            continue
        if e["arxiv"] in card_arxiv or t in card_titles:
            continue
        if len(t) >= 30 and any(len(c) >= 30 and c[:30] == t[:30] for c in card_titles):
            continue
        missing.append(e)
    return missing


def write_missing_report(path: str, missing: list[dict]) -> None:
    """Markdown issue body listing the missing papers (empty file if none)."""
    if not missing:
        Path(path).write_text("")
        return
    rows = []
    for e in sorted(missing, key=lambda e: e["title"].lower()):
        link = f" — https://arxiv.org/abs/{e['arxiv']}" if e["arxiv"] else ""
        rows.append(f"- **{e['title']}** — {e['venue'] or 'no venue'} — {e['cites']} citations{link}")
    Path(path).write_text(
        f"Google Scholar lists {len(missing)} paper(s) that are not on the homepage:\n\n"
        + "\n".join(rows)
        + "\n\nAdd a card for each one to `index.html` (or, for a retitled paper, a "
        "`data-scholar-title` alias on its existing card). To silence an entry that "
        "should not be on the site, add its title or arXiv id to "
        "`scripts/scholar_ignore.txt`. This issue closes itself once the list is empty.\n"
    )


def main() -> int:
    result = fetch_scholar_stats()
    if result[0] is None:
        print("Scholar unreachable — leaving stats unchanged.", file=sys.stderr)
        return 0
    (citations, h_index), papers, entries = result
    if citations <= 0:
        print("Scholar returned zero citations — treating as failure.", file=sys.stderr)
        return 0

    html = INDEX_HTML.read_text()
    now = datetime.now(timezone.utc)
    stamp = f"{now.strftime('%b')} {now.day}, {now.year}"  # e.g., "Jul 8, 2026"
    new_html = rewrite_html(html, citations, h_index, stamp)
    new_html, per_paper_updates = update_card_citations(new_html, papers)

    missing = find_missing_papers(new_html, entries)
    print(f"Scholar papers missing from the homepage: {len(missing)}")
    for e in missing:
        print(f"  - {e['title']} ({e['venue']})")
    report = os.environ.get("SCHOLAR_NEW_PAPERS_FILE")
    if report:
        write_missing_report(report, missing)

    if new_html == html:
        print(
            f"No change (citations={citations}, h-index={h_index}, as of {stamp}, "
            f"per-paper considered={len(papers)})."
        )
        return 0

    INDEX_HTML.write_text(new_html)
    print(
        f"Updated: citations={citations}, h-index={h_index}, as of {stamp}, "
        f"per-paper cards refreshed={per_paper_updates}/{len(papers)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
