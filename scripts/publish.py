#!/usr/bin/env python3
"""
Publish The Platero Brief: a public daily site built from the daily
intelligence briefs in /Users/jp/jose-cerebro/daily/.

Every run re-renders the WHOLE site from every day that has at least
one core brief: issue pages with anchored headings, an orientation
block, prev/next navigation, a month-grouped archive, and an RSS feed.
Re-rendering everything keeps prev/next links correct as new days
appear, and the render is deterministic: no model in the loop, so the
daily automation can never hallucinate content.

Briefs may carry figures: a Markdown image alone on its line. A remote
https image is a credited source image; a local one is a diagram the
research agent drew into daily/figures/, copied here to assets/figures/.

Only the four research briefs are ever published (plus the Monday
landscape scan). Triage and distilled notes are personal and excluded.

Usage:
  python3 scripts/publish.py                  # gate on today (America/Toronto)
  python3 scripts/publish.py --date 2026-08-02  # gate on a specific day
  python3 scripts/publish.py --backfill       # no gate, render all and push
  python3 scripts/publish.py --backfill --no-push

The --date gate exits nonzero if that day lacks the 4 core briefs, so
the daily pipeline retries on its next fire. --backfill skips the gate.
"""
import argparse
import html
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, time
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# The cloud run points this at its own checkout of the brain.
BRAIN_DAILY = Path(os.environ.get("BRIEF_DAILY_DIR", "/Users/jp/jose-cerebro/daily"))
SITE_ROOT = Path(__file__).resolve().parent.parent
ARCHIVE_DIR = SITE_ROOT / "archive"
BASE = "https://thejoseplatero.github.io/platero-brief/"
FIGURES_SRC = BRAIN_DAILY / "figures"
FIGURES_OUT = SITE_ROOT / "assets" / "figures"
TZ = ZoneInfo("America/Toronto")
WPM = 220

# slug -> (display name, css class). Page order is fixed; missing briefs skip.
SECTIONS = [
    ("executive-pulse", "Executive Pulse", "exec"),
    ("practitioner-pulse", "Practitioner Pulse", "prac"),
    ("ai-stack-daily", "AI Stack Daily", "stack"),
    ("markets-signal", "Markets Signal", "mkts"),
    ("landscape-scan", "Landscape Scan", "land"),
]
CORE = {"executive-pulse", "practitioner-pulse", "ai-stack-daily", "markets-signal"}
META_KEYS = ("date:", "type:", "tags:", "related:", "source:", "escalate:")

FONTS = ('<link rel="preconnect" href="https://fonts.googleapis.com">\n'
         '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
         '<link href="https://fonts.googleapis.com/css2?family=Literata:ital,wght@0,400;0,700;1,400'
         '&family=Hanken+Grotesk:wght@400;700&family=JetBrains+Mono:wght@400;700&display=swap" rel="stylesheet">')

# The family pixel mark, dark-adapted: light pixels where BWJ uses ink.
MARK = """<span class="mark" aria-hidden="true"><svg width="16" height="16" viewBox="0 0 11 11" shape-rendering="crispEdges">
<g fill="#e2e0dc"><rect x="1" y="1" width="2" height="2"/><rect x="3" y="1" width="2" height="2"/><rect x="5" y="1" width="2" height="2"/><rect x="1" y="3" width="2" height="2"/><rect x="7" y="3" width="2" height="2"/><rect x="1" y="5" width="2" height="2"/><rect x="3" y="5" width="2" height="2"/><rect x="5" y="5" width="2" height="2"/><rect x="1" y="7" width="2" height="2"/><rect x="7" y="7" width="2" height="2"/></g>
<rect x="7" y="1" width="2" height="2" fill="#ff4a1c"/></svg></span>"""

# Jose's documented aphorisms (voice doc, jose-cerebro/notes/jose-tone-voice.md).
# One closes each issue, rotating by day of year. Deterministic, no invention.
APHORISMS = [
    "Signal, not noise.",
    "Slow down to go fast.",
    "Think in decades, act in small loops.",
    "Find the pain, not the solution.",
    "Fear of loss moves faster than fear of gain.",
    "Draw the line before you ship, not after.",
    "The system is the product, not the products it produces.",
    "Decisions and escalations: the only dashboard that matters.",
    "Small loops to big loops.",
    "What do I really have?",
]


# ---------- source handling ----------

def strip_frontmatter(text: str) -> str:
    text = text.strip()
    text = re.sub(r"\A---\s*\n.*?\n---\s*\n?", "", text, flags=re.DOTALL)
    lines = text.split("\n")
    i = 0
    while i < len(lines) and lines[i].strip().lower().startswith(META_KEYS):
        i += 1
    if i > 0:
        while i < len(lines) and lines[i].strip() == "":
            i += 1
        text = "\n".join(lines[i:])
    text = re.sub(r"\A#\s+[^\n]+\n+", "", text)  # section chip replaces the H1
    return text.strip()


def normalize_dashes(text: str) -> str:
    # Brand rule: no em dashes anywhere published. Periods, commas, colons.
    text = re.sub(r"\s*—\s*", ", ", text)
    text = re.sub(r"(?<=\w)\s*–\s*(?=\w)", " to ", text)
    return text


def slugify(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:60] or "s"


def md_inline(s: str) -> str:
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
               r'<a href="\2" target="_blank" rel="noopener">\1</a>', s)
    return s


# A figure is a Markdown image alone on its line; the optional "title" is the
# caption. Remote sources are hotlinked with credit. Local sources are drawn
# diagrams in jose-cerebro/daily/figures/, copied into assets/figures/.
FIGURE_RE = re.compile(r'^!\[([^\]]*)\]\(\s*(\S+?)(?:\s+"([^"]*)")?\s*\)\s*$')
FIGURE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.(svg|png|jpg|jpeg|gif)")


def figure_html(alt: str, src: str, caption: str) -> str:
    """One <figure>, or "" when the image cannot be shown."""
    if src.startswith("https://"):
        url = html.escape(src, quote=True)
        # A hotlinked image that later disappears removes itself, caption and all.
        guard = ' referrerpolicy="no-referrer" onerror="this.closest(\'figure\').remove()"'
        cls = "fig src"
    else:
        name = Path(src).name
        source = FIGURES_SRC / name
        if not FIGURE_NAME_RE.fullmatch(name) or not source.exists():
            return ""
        # send_brief.py rasterizes each diagram on the Mac before this runs.
        # Prefer that PNG so every reader sees the same fonts the email used.
        png = source.with_suffix(".png")
        if source.suffix == ".svg" and png.exists():
            source, name = png, png.name
        FIGURES_OUT.mkdir(parents=True, exist_ok=True)
        target = FIGURES_OUT / name
        if not target.exists() or target.read_bytes() != source.read_bytes():
            shutil.copyfile(source, target)
        url = f"{BASE}assets/figures/{name}"
        guard = ""
        cls = "fig drawn"
    cap = f"<figcaption>{md_inline(caption)}</figcaption>" if caption else ""
    return (f'<figure class="{cls}"><img src="{url}" alt="{html.escape(alt, quote=True)}" '
            f'loading="lazy"{guard}>{cap}</figure>')


def without_figures(md: str) -> str:
    return "\n".join(l for l in md.split("\n") if not FIGURE_RE.match(l.strip()))


def md_to_html(md: str, anchor_prefix: str):
    """Returns (html, [(anchor_id, heading_text)], word_count).

    Issue pages use h1 for the date and h2 for the brief names, so the
    source's ## headings render as h3 and ### as h4: one clean hierarchy
    for readers and crawlers alike.
    """
    out, para, heads = [], [], []
    list_tag = None  # None | "ul" | "ol"
    quote = []
    words = len(re.findall(r"\S+", without_figures(md)))

    def flush_para():
        nonlocal para
        if para:
            out.append("<p>" + md_inline(" ".join(para)) + "</p>")
            para = []

    def close_list():
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    def flush_quote():
        nonlocal quote
        if quote:
            out.append("<blockquote><p>" + md_inline(" ".join(quote)) + "</p></blockquote>")
            quote = []

    def open_list(tag):
        nonlocal list_tag
        if list_tag != tag:
            close_list()
            out.append(f"<{tag}>")
            list_tag = tag

    for raw in md.split("\n"):
        stripped = raw.strip()
        if not stripped:
            flush_para(); close_list(); flush_quote()
            continue
        if stripped.startswith("> "):
            flush_para(); close_list()
            quote.append(stripped[2:])
            continue
        flush_quote()
        fig = FIGURE_RE.match(stripped)
        if fig:
            flush_para(); close_list()
            block = figure_html(fig.group(1).strip(), fig.group(2), (fig.group(3) or "").strip())
            if block:
                out.append(block)
            continue
        if stripped.startswith("### "):
            flush_para(); close_list()
            out.append("<h4>" + md_inline(stripped[4:]) + "</h4>")
        elif stripped.startswith("## "):
            flush_para(); close_list()
            title = stripped[3:].strip()
            aid = f"{anchor_prefix}-{slugify(title)}"
            heads.append((aid, title))
            out.append(f'<h3 id="{aid}"><a class="anch" href="#{aid}" aria-label="Link to this section">#</a>'
                       + md_inline(title) + "</h3>")
        elif stripped.startswith(("- ", "* ")):
            flush_para(); open_list("ul")
            out.append("<li>" + md_inline(stripped[2:]) + "</li>")
        elif re.match(r"\d+\.\s", stripped):
            flush_para(); open_list("ol")
            out.append("<li>" + md_inline(re.sub(r"^\d+\.\s+", "", stripped)) + "</li>")
        else:
            para.append(stripped)
    flush_para(); close_list(); flush_quote()
    return "\n".join(out), heads, words


def plain_excerpt(md: str, limit: int = 155) -> str:
    """First real sentence(s) of a brief as plain text, for meta descriptions."""
    text = re.sub(r"^#{1,4}\s+[^\n]+$", "", without_figures(md), flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"^[-*>]\s+", "", text, flags=re.MULTILINE)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return cut[:cut.rfind(" ")].rstrip(".,;:") + "..."


class Brief:
    def __init__(self, slug, name, css, body_md):
        self.slug, self.name, self.css = slug, name, css
        self.html, self.heads, self.words = md_to_html(body_md, css)
        self.minutes = max(1, round(self.words / WPM))
        self.excerpt = plain_excerpt(body_md)


def load_day(day: str):
    briefs = []
    for slug, name, css in SECTIONS:
        path = BRAIN_DAILY / f"{day}-{slug}.md"
        if slug == "markets-signal" and not path.exists():
            weekly = BRAIN_DAILY / f"{day}-markets-signal-weekly.md"
            if weekly.exists():
                path = weekly
        if not path.exists():
            continue
        body = normalize_dashes(strip_frontmatter(path.read_text(encoding="utf-8")))
        if body:
            briefs.append(Brief(slug, name, css, body))
    return briefs


def all_days():
    days = sorted({m.group(1) for p in BRAIN_DAILY.glob("*.md")
                   if (m := re.match(r"(\d{4}-\d{2}-\d{2})-", p.name))})
    return [d for d in days
            if any((BRAIN_DAILY / f"{d}-{s}.md").exists() for s in CORE)
            or (BRAIN_DAILY / f"{d}-markets-signal-weekly.md").exists()]


# ---------- frozen issues ----------
# An issue whose page is already published but whose source briefs are not on
# this machine (the cloud run has no copy of older Mac-written briefs). Its
# page is kept exactly as published; only its place in the numbering, the
# archive list, prev/next links and the feed is carried forward.

class FrozenBrief:
    html = ""
    heads = ()

    def __init__(self, css, words):
        self.css, self.words = css, words
        self.slug, self.name = next(((sl, nm) for sl, nm, c in SECTIONS if c == css), (css, css))
        self.minutes = max(1, round(words / WPM))
        self.excerpt = ""


def load_frozen(day: str):
    path = ARCHIVE_DIR / f"{day}.html"
    if not path.exists():
        return []
    page = path.read_text(encoding="utf-8")
    found = re.findall(r'<section class="brief (\w+)" id="[^"]*">.*?<span class="wc">([\d,]+) words</span>',
                       page, flags=re.DOTALL)
    return [FrozenBrief(css, int(words.replace(",", ""))) for css, words in found]


def frozen_days(have: set):
    if not ARCHIVE_DIR.exists():
        return []
    return sorted(m.group(1) for p in ARCHIVE_DIR.glob("*.html")
                  if (m := re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.html", p.name))
                  and m.group(1) not in have)


def link_frozen_forward(day: str, next_day: str, next_no: int):
    """Give a frozen page its 'next issue' link once a newer issue exists."""
    path = ARCHIVE_DIR / f"{day}.html"
    page = path.read_text(encoding="utf-8")
    link = (f'<a class="next" href="../archive/{next_day}.html">No. {next_no} &rarr;'
            f'<b>{human_date(next_day)}</b></a>')
    m = re.search(r'(<div class="nav-row">)(.*?)(</div>)', page, flags=re.DOTALL)
    if not m or 'class="next"' in m.group(2):
        return
    body = m.group(2).rstrip() + "\n      " + link + "\n    "
    path.write_text(page[:m.start(2)] + body + page[m.end(2):], encoding="utf-8")


def existing_feed_items():
    """url -> <item> block from the feed already published."""
    feed = SITE_ROOT / "feed.xml"
    if not feed.exists():
        return {}
    items = re.findall(r"<item>.*?</item>", feed.read_text(encoding="utf-8"), flags=re.DOTALL)
    return {m.group(1): it for it in items if (m := re.search(r"<link>([^<]+)</link>", it))}


# ---------- rendering ----------

def human_date(day: str) -> str:
    return datetime.strptime(day, "%Y-%m-%d").strftime("%A, %B %-d, %Y")


def head_block(title: str, desc: str, canonical: str, css_prefix: str,
               og_type: str = "article", jsonld: str = "", pub_date: str = "") -> str:
    article_meta = (f'\n<meta property="article:published_time" content="{pub_date}T08:00:00-04:00">'
                    if pub_date else "")
    return f"""<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="{html.escape(desc, quote=True)}">
<meta name="author" content="Jose Platero">
<title>{html.escape(title)}</title>
<link rel="canonical" href="{canonical}">
<link rel="alternate" type="application/rss+xml" title="The Platero Brief" href="{BASE}feed.xml">
<meta property="og:type" content="{og_type}">
<meta property="og:site_name" content="The Platero Brief">
<meta property="og:url" content="{canonical}">
<meta property="og:title" content="{html.escape(title, quote=True)}">
<meta property="og:description" content="{html.escape(desc, quote=True)}">{article_meta}
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{html.escape(title, quote=True)}">
<meta name="twitter:description" content="{html.escape(desc, quote=True)}">
{jsonld}{FONTS}
<link rel="stylesheet" href="{css_prefix}assets/brief.css">"""


def article_jsonld(day: str, issue_no: int, desc: str, canonical: str, words: int) -> str:
    import json
    data = {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": f"The Platero Brief No. {issue_no}: {human_date(day)}",
        "description": desc,
        "datePublished": f"{day}T08:00:00-04:00",
        "wordCount": words,
        "url": canonical,
        "isPartOf": {"@type": "Blog", "name": "The Platero Brief", "url": BASE},
        "author": {"@type": "Person", "name": "Jose Platero", "url": "https://joseplatero.com"},
        "publisher": {"@type": "Person", "name": "Jose Platero", "url": "https://joseplatero.com"},
    }
    return f'<script type="application/ld+json">{json.dumps(data, ensure_ascii=False)}</script>\n'


def slot_block() -> str:
    """Sponsor slot. If sponsor.json exists it fills the slot; otherwise the
    house ad runs. Monetization is a config change, not a code change."""
    import json
    sponsor_file = SITE_ROOT / "sponsor.json"
    if sponsor_file.exists():
        s = json.loads(sponsor_file.read_text(encoding="utf-8"))
        label = html.escape(s.get("label", "Presented by"))
        text = html.escape(s.get("text", ""))
        url = s.get("url", "")
        name = html.escape(s.get("name", ""))
        return (f'<div class="slot"><p class="k">{label}</p>'
                f'<p><a href="{url}" target="_blank" rel="noopener sponsored">{name}</a>. {text}</p></div>')
    return ('<div class="slot"><p class="k">Also by Jose</p>'
            '<p>The weekly synthesis with my own take is '
            '<a href="https://loopsandletters.substack.com" target="_blank" rel="noopener">Loops &amp; Letters</a>. '
            'And if you are landing your first North American product job, I built '
            '<a href="https://joseplatero.com/build/" target="_blank" rel="noopener">Build with Jose</a> for you.</p></div>')


def top_bar(css_prefix: str, right: str) -> str:
    return f"""<div id="progress"></div>
<header class="top">
  <div class="top-in">
    <a class="wordmark" href="{css_prefix if css_prefix else './'}">{MARK}The Platero Brief</a>
    <div class="top-meta">{right}</div>
  </div>
</header>"""


def issue_page(day, briefs, issue_no, prev_day, next_day, prev_no, next_no,
               css_prefix, canonical, recent=()):
    total_words = sum(b.words for b in briefs)
    minutes = max(1, round(total_words / WPM))
    has_land = any(b.slug == "landscape-scan" for b in briefs)
    badge = '<span class="badge">Landscape Scan</span>' if has_land else ""

    toc_rows = "\n".join(
        f'<div class="row"><i style="background:var(--{b.css})"></i><div class="body">'
        f'<a class="name" href="#{b.css}" style="color:var(--{b.css}-t)">{html.escape(b.name)}'
        f'<small>{b.minutes} min</small></a>'
        f'<div class="heads">' +
        '<span class="sep">&middot;</span>'.join(
            f'<a href="#{aid}">{html.escape(t)}</a>' for aid, t in b.heads) +
        "</div></div></div>"
        for b in briefs
    )

    side_items = []
    for b in briefs:
        side_items.append(
            f'<li class="grp"><a href="#{b.css}"><i style="background:var(--{b.css})"></i>{html.escape(b.name)}</a></li>')
        side_items.extend(
            f'<li class="sub"><a href="#{aid}">{html.escape(t)}</a></li>' for aid, t in b.heads)
    sidebar = ('<aside class="side"><div class="side-in">'
               '<p class="side-k">In this issue</p><ul>' + "\n".join(side_items) +
               "</ul></div></aside>")

    body = "\n".join(
        f'<section class="brief {b.css}" id="{b.css}">\n'
        f'<h2 class="kick"><span class="k">{html.escape(b.name)}</span>'
        f'<span class="wc">{b.words:,} words</span></h2>\n'
        f'<div class="rule"></div>\n{b.html}\n</section>'
        for b in briefs
    )

    prev_link = (f'<a class="prev" href="{css_prefix}archive/{prev_day}.html">&larr; No. {prev_no}'
                 f'<b>{human_date(prev_day)}</b></a>') if prev_day else "<span></span>"
    next_link = (f'<a class="next" href="{css_prefix}archive/{next_day}.html">No. {next_no} &rarr;'
                 f'<b>{human_date(next_day)}</b></a>') if next_day else ""

    doy = datetime.strptime(day, "%Y-%m-%d").timetuple().tm_yday
    aphorism = APHORISMS[doy % len(APHORISMS)]
    signoff = (f'<div class="signoff"><p class="k">Pinned to the wall</p>'
               f'<p class="q">{html.escape(aphorism)}</p></div>')

    prevly = ""
    if recent:
        rows = "\n".join(
            f'<li><a href="{css_prefix}archive/{d}.html"><span class="d">{human_date(d)}</span>'
            f'<span class="n">No. {n} &middot; {w:,} words</span></a></li>'
            for d, n, w in recent)
        prevly = (f'<div class="prevly"><p class="k">Previously</p><ul>\n{rows}\n</ul>'
                  f'<a class="all" href="{css_prefix}archive/">All issues &rarr;</a></div>')

    # Homepage gets the keyword title; permalinks get the issue title.
    is_home = css_prefix == ""
    title = ("The Platero Brief: daily AI, product, and markets intelligence"
             if is_home else f"The Platero Brief No. {issue_no}: {human_date(day)}")
    desc = briefs[0].excerpt if briefs else ""
    desc = f"Issue No. {issue_no}, {human_date(day)}. {desc}"
    jsonld = article_jsonld(day, issue_no, desc, canonical, total_words)

    return f"""<!doctype html>
<html lang="en">
<head>
{head_block(title, desc, canonical, css_prefix, jsonld=jsonld, pub_date=day)}
</head>
<body>
{top_bar(css_prefix, f'<span>{day}</span><a href="{css_prefix}archive/">Archive</a><a href="{BASE}feed.xml">RSS</a>')}
<div class="layout">
{sidebar}
<main>
  <div class="issue-head">
    <p class="no">No. {issue_no}</p>
    <h1>{human_date(day)}{badge}</h1>
    <p class="meta">{total_words:,} words &middot; {minutes} min read</p>
  </div>
  <div class="toc">
    <p class="toc-k">In this issue</p>
{toc_rows}
  </div>
{body}
{signoff}
{slot_block()}
{prevly}
  <footer class="foot">
    <div class="nav-row">
      {prev_link}
      {next_link}
    </div>
    <p class="fine">Researched and written each morning by the agent pipeline Jose Platero built on his second brain. Curated, not hand-polished. The weekly synthesis with his own take is <a href="https://loopsandletters.substack.com" target="_blank" rel="noopener">Loops &amp; Letters</a>.</p>
    <p class="fine">Jose Platero &middot; <a href="https://joseplatero.com" target="_blank" rel="noopener">joseplatero.com</a> &middot; <a href="{css_prefix}archive/">All issues</a></p>
  </footer>
</main>
</div>
<script src="{css_prefix}assets/brief.js" defer></script>
</body>
</html>
"""


def render_archive_index(rendered):
    """rendered: list of (day, issue_no, briefs) newest first."""
    by_month = {}
    for day, no, briefs in rendered:
        key = day[:7]
        by_month.setdefault(key, []).append((day, no, briefs))

    blocks = []
    for month in sorted(by_month, reverse=True):
        label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
        rows = []
        for day, no, briefs in sorted(by_month[month], reverse=True):
            words = sum(b.words for b in briefs)
            core_n = sum(1 for b in briefs if b.slug in CORE)
            dots = "".join(f'<i style="background:var(--{b.css})"></i>' for b in briefs)
            partial = f" &middot; {core_n} of 4 briefs" if core_n < 4 else ""
            rows.append(
                f'<li><a href="{day}.html"><span class="d">{human_date(day)}</span>'
                f'<span class="m"><span class="dots">{dots}</span>'
                f'<span class="n">No. {no} &middot; {words:,} words{partial}</span></span></a></li>')
        blocks.append(f'<p class="arch-month">{label}</p>\n<ul class="arch-list">\n'
                      + "\n".join(rows) + "\n</ul>")

    (ARCHIVE_DIR / "index.html").write_text(f"""<!doctype html>
<html lang="en">
<head>
{head_block("The Platero Brief Archive: every daily issue", "Every issue of The Platero Brief, newest first. Daily AI, product, and markets intelligence by Jose Platero.", f"{BASE}archive/", "../", og_type="website")}
</head>
<body>
{top_bar("../", f'<a href="../">Latest issue</a><a href="{BASE}feed.xml">RSS</a>')}
<div class="layout">
<main>
  <div class="arch-head">
    <h1>Archive</h1>
    <p>Every issue, newest first. {len(rendered)} issues so far.</p>
  </div>
{chr(10).join(blocks)}
  <footer class="foot" style="border-top:none;">
    <p class="fine">Jose Platero &middot; <a href="https://joseplatero.com" target="_blank" rel="noopener">joseplatero.com</a></p>
  </footer>
</main>
</div>
</body>
</html>
""", encoding="utf-8")


def render_feed(rendered):
    """RSS 2.0, newest 30, full content."""
    items = []
    kept = existing_feed_items()
    for day, no, briefs in rendered[:30]:
        url = f"{BASE}archive/{day}.html"
        if briefs and isinstance(briefs[0], FrozenBrief):
            if url in kept:
                items.append(kept[url])
            continue
        pub = format_datetime(datetime.combine(
            datetime.strptime(day, "%Y-%m-%d").date(), time(8, 0), tzinfo=TZ))
        content = "\n".join(
            f"<h1>{html.escape(b.name)}</h1>\n{b.html}" for b in briefs)
        items.append(f"""<item>
<title>The Platero Brief, No. {no}: {human_date(day)}</title>
<link>{url}</link>
<guid isPermaLink="true">{url}</guid>
<pubDate>{pub}</pubDate>
<description>{html.escape(f"{sum(b.words for b in briefs):,} words across {len(briefs)} briefs.")}</description>
<content:encoded><![CDATA[{content}]]></content:encoded>
</item>""")
    (SITE_ROOT / "feed.xml").write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:atom="http://www.w3.org/2005/Atom">
<channel>
<title>The Platero Brief</title>
<link>{BASE}</link>
<atom:link href="{BASE}feed.xml" rel="self" type="application/rss+xml"/>
<description>The daily intelligence brief Jose Platero's research pipeline writes each morning. Executive, practitioner, AI stack, and markets.</description>
<language>en</language>
{chr(10).join(items)}
</channel>
</rss>
""", encoding="utf-8")


def render_sitemap(rendered):
    """rendered: (day, no, briefs) newest first. Home, archive, every issue."""
    latest = rendered[0][0] if rendered else ""
    urls = [f"<url><loc>{BASE}</loc><lastmod>{latest}</lastmod><changefreq>daily</changefreq><priority>1.0</priority></url>",
            f"<url><loc>{BASE}archive/</loc><lastmod>{latest}</lastmod><changefreq>daily</changefreq><priority>0.6</priority></url>"]
    urls += [f"<url><loc>{BASE}archive/{d}.html</loc><lastmod>{d}</lastmod><priority>0.7</priority></url>"
             for d, _, _ in rendered]
    (SITE_ROOT / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls) + "\n</urlset>\n", encoding="utf-8")
    (SITE_ROOT / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\n\nSitemap: {BASE}sitemap.xml\n", encoding="utf-8")


# ---------- main ----------

def git(args):
    return subprocess.run(["git", "-C", str(SITE_ROOT)] + args,
                          capture_output=True, text=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--backfill", action="store_true", help="render all days, no gate")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    if not args.backfill:
        gate_day = args.date or datetime.now(TZ).strftime("%Y-%m-%d")
        gate = load_day(gate_day)
        if sum(1 for b in gate if b.slug in CORE) < 4:
            print(f"{gate_day}: fewer than 4 core briefs present, not publishing",
                  file=sys.stderr)
            sys.exit(1)

    days = all_days()
    if not days:
        print("no briefs found", file=sys.stderr)
        sys.exit(1)

    ARCHIVE_DIR.mkdir(exist_ok=True)
    frozen = set(frozen_days(set(days)))
    every = sorted(set(days) | frozen)
    loaded = [(d, i + 1, load_frozen(d) if d in frozen else load_day(d))
              for i, d in enumerate(every)]
    loaded = [(d, n, b) for d, n, b in loaded if b]

    def recent_before(idx):
        """The 7 issues before position idx, newest first: (day, no, words)."""
        return [(d, n, sum(b.words for b in bs))
                for d, n, bs in reversed(loaded[max(0, idx - 7):idx])]

    for idx, (day, no, briefs) in enumerate(loaded):
        prev_day, prev_no = (loaded[idx - 1][0], loaded[idx - 1][1]) if idx > 0 else (None, None)
        next_day, next_no = (loaded[idx + 1][0], loaded[idx + 1][1]) if idx + 1 < len(loaded) else (None, None)
        if day in frozen:
            if next_day:
                link_frozen_forward(day, next_day, next_no)
            continue
        (ARCHIVE_DIR / f"{day}.html").write_text(
            issue_page(day, briefs, no, prev_day, next_day, prev_no, next_no,
                       "../", f"{BASE}archive/{day}.html",
                       recent=recent_before(idx)), encoding="utf-8")

    latest_day, latest_no, latest_briefs = loaded[-1]
    if latest_day in frozen:
        print(f"newest issue {latest_day} has no source briefs here, nothing new to publish",
              file=sys.stderr)
        sys.exit(1)
    prev_day, prev_no = (loaded[-2][0], loaded[-2][1]) if len(loaded) > 1 else (None, None)
    (SITE_ROOT / "index.html").write_text(
        issue_page(latest_day, latest_briefs, latest_no, prev_day, None, prev_no, None,
                   "", BASE, recent=recent_before(len(loaded) - 1)), encoding="utf-8")

    newest_first = list(reversed(loaded))
    render_archive_index(newest_first)
    render_feed(newest_first)
    render_sitemap(newest_first)
    print(f"rendered {len(loaded) - len(frozen)} issues, kept {len(frozen)} as published, "
          f"latest {latest_day} (No. {latest_no})")

    if args.no_push:
        return
    git(["add", "-A"])
    if not git(["diff", "--cached", "--name-only"]).stdout.strip():
        print("no changes to commit")
        return
    git(["commit", "-m", f"Publish through {latest_day} (No. {latest_no})"])
    r = git(["push"])
    print("pushed" if r.returncode == 0 else f"push failed: {r.stderr.strip()}")


if __name__ == "__main__":
    main()
