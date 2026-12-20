#!/usr/bin/env python3
"""Fetch The Castro Theatre calendar (https://thecastro.com/calendar/).

The calendar page is server-rendered HTML (WordPress + a list of
<article class="event"> cards), so a plain GET with a browser user-agent is
all it takes. Each card carries:

  * detail page URL          <a href=".../events/slug">
  * title                    <h2 class="attraction_title show-title">
  * start datetime           <p itemprop="startDate" content="2026-10-26 20:00">
  * doors / show times       <span class="event__doors-open"> / .event__start-time
  * top line                 <div class="topline">   (tour name, presenter,
                            "Late Show!", festival credit, "in 70mm", ...)
  * bottom line              <div class="bottomline"> (support act,
                            "Directed by ...", "Hosted by ...", format note)
  * ticket link              first ticket-vendor <a> inside .event-data
                            (Buy Tickets / Sold Out!)

Output: cache/calendar.json — one record per unique event. Detail-page text
(desc = venue stamp zone, bio = artist/film body) is captured INCREMENTALLY
into cache/details.json by a plain GET per new slug (the old "browser pass"
was a manual job that silently went stale — 33/58 rows lost their classifier
evidence and Female Trouble, a 35mm film screening, shipped as music,
audit 2026-12-20). build.py classifies against these fields.
"""
import os, re, json, html, time, urllib.request, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import spotify

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "cache", "calendar.json")
DETAILS = os.path.join(ROOT, "cache", "details.json")
SPOTIFY_CACHE = os.path.join(ROOT, "cache", "spotify.json")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 " \
     "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
URL = "https://thecastro.com/calendar/"


def fetch(url=URL):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def clean(s):
    """Strip tags, unescape entities, normalize whitespace; keep <br> as space."""
    if not s:
        return None
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or None


def parse_cards(src):
    """Split the calendar into per-event records (dedup on URL)."""
    parts = re.split(r'(?=<article class="event qtip")', src)
    parts = [p for p in parts if p.startswith("<article")]
    rows, seen = [], set()
    for c in parts:
        def g(pat, flags=0):
            m = re.search(pat, c, flags)
            return m.group(1) if m else None

        url = g(r'href="(https://thecastro\.com/events/[^"]+)"')
        if not url or url in seen:
            continue
        seen.add(url)

        start = g(r'itemprop="startDate"\s+content="([^"]+)"')
        # Ticket vendor buttons inside .event-data (attribute order varies, so
        # parse each <a>'s href + class individually). The "More Info" button
        # points back at the venue's own page — skip it.
        buy, status = None, None
        data_seg = re.search(r'<div class="[^"]*event-data[^"]*">(.*?)</div>', c, re.S)
        if data_seg:
            for m in re.finditer(r'<a\s+([^>]*)>(.*?)</a>', data_seg.group(1), re.S):
                attrs, inner = m.group(1), m.group(2)
                href = re.search(r'href="([^"]+)"', attrs)
                label = clean(inner) or ""
                if re.search(r"sold\s*out", label, re.I) or "soldout" in attrs.lower():
                    status = "sold out"
                    continue  # sold-out buttons may self-link to the event page
                if href and "thecastro.com/events" in href.group(1):
                    continue  # more info
                if href:
                    buy = html.unescape(href.group(1)).replace("&amp;", "&")
                    if re.search(r"\bbuy\b|\bselect seat", label, re.I):
                        status = "on sale"

        rows.append({
            "url": url,
            "title": clean(g(r'<h2[^>]*>(.*?)</h2>', re.S)),
            "start": start,                       # "2026-10-26 20:00"
            "doors": clean(g(r'class="event__doors-open"[^>]*>(.*?)</span>', re.S)),
            "show_time": clean(g(r'class="event__start-time"[^>]*>(.*?)</span>', re.S)),
            "topline": clean(g(r'<div class="topline"[^>]*>(.*?)</div>', re.S)),
            "bottomline": clean(g(r'<div class="bottomline"[^>]*>(.*?)</div>', re.S)),
            "ticket_link": buy,
            "ticket_status": status,
        })
    rows.sort(key=lambda r: (r["start"] or "9999"))
    return rows


def _block_text(seg):
    """Paragraph-preserving text of an HTML fragment (details.json keeps
    real newlines between <p> blocks)."""
    if not seg:
        return None
    s = re.sub(r"<br\s*/?>", "\n", seg, flags=re.I)
    s = re.sub(r"</p\s*>\s*<p[^>]*>", "\n\n", s, flags=re.I)
    s = re.sub(r"</?p[^>]*>", "\n\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.split("\n")]
    out, blank = [], 0
    for ln in lines:
        if ln:
            out.append(ln)
            blank = 0
        elif out and blank < 1:
            blank += 1
    return "\n".join(out).strip() or None


def _first_div_end(seg):
    """Index of the </div> that closes the block whose opener starts seg.
    Both zones hold only <p>/<em>/<strong>, so depth never exceeds 1 and the
    first closer is the right one (verified on live pages 2026-12-20)."""
    depth = 0
    for m in re.finditer(r"<(/?)div\b[^>]*>", seg):
        depth += -1 if m.group(1) else 1
        if depth <= 0:
            return m.start()
    return -1


def _zone(src, class_re, stop_re=None):
    """Text of the first element whose class matches class_re, up to its
    closing </div>; a stop_re (the next sibling block) wins when earlier."""
    m = re.search(r'<div class="' + class_re + r'"[^>]*>', src)
    if not m:
        return None
    seg = src[m.end():]
    end = _first_div_end(seg)
    if stop_re:
        s = re.search(stop_re, seg)
        if s and (end < 0 or s.start() < end):
            end = s.start()
    if end < 0:
        end = len(seg)
    return _block_text(seg[:end])


def fetch_details(url):
    """One detail page -> {title, url, desc, bio}, matching the shape
    details.json already holds. desc is the venue's stamp zone (all-ages /
    rating disclaimer / "Film format subject to change."), bio the body."""
    src = fetch(url)
    if not src:
        return None
    t = re.search(r"<title>(.*?)</title>", src, re.S)
    rec = {
        "title": clean(t.group(1)) if t else None,
        "url": url,
        "desc": _zone(src, r"more-information event-description",
                      r'<div class="share-this-show">'),
        "bio": _zone(src, r"bio"),
    }
    return rec if (rec["desc"] or rec["bio"]) else None


def main():
    src = fetch()
    rows = parse_cards(src)
    open(os.path.join(ROOT, "cache", "calendar_raw.html"), "w").write(src)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(rows, open(OUT, "w"), indent=1, ensure_ascii=False)
    # Detail pages, incremental: only NEW slugs hit the network (the
    # foxoakland/crystalball pattern). A failed page simply stays absent
    # and is retried a night later; build.py then classifies on whatever
    # evidence remains (card topline/bottomline stamps).
    details = {}
    if os.path.exists(DETAILS):
        try:
            details = json.load(open(DETAILS))
        except ValueError:
            details = {}
    new, failed = 0, []
    for r in rows:
        if r["url"] in details:
            continue
        rec = fetch_details(r["url"])
        if rec:
            details[r["url"]] = rec
            new += 1
        else:
            failed.append(r["url"].rsplit("/", 1)[-1])
        time.sleep(0.25)
    if new:
        json.dump(details, open(DETAILS, "w"), indent=1, ensure_ascii=False)
    # Spotify: each event detail page publishes per-attraction links (strategy
    # A in common.spotify). Incremental — only new slugs hit the network; a
    # film page simply yields no link (honest null, like a not-found match).
    spotify.fetch_spotify(rows, SPOTIFY_CACHE, url_key="url")
    no_date = [r["title"] for r in rows if not r["start"]]
    no_buy = [r["title"] for r in rows if not r["ticket_link"]]
    sold = [r["title"] for r in rows if r.get("ticket_status") == "sold out"]
    print(f"events: {len(rows)}")
    print(f"first: {rows[0]['start']}  {rows[0]['title']}")
    print(f"last:  {rows[-1]['start']}  {rows[-1]['title']}")
    print(f"missing date: {len(no_date)} {no_date[:5]}")
    print(f"missing ticket link: {len(no_buy)} {no_buy[:8]}")
    print(f"sold out: {len(sold)}")
    for r in rows:
        print(f"  {r['start']}  {r['title']!r:55} bl={r['bottomline']!r}")


if __name__ == "__main__":
    main()
