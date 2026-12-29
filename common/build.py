"""Shared build pipeline — the common part every venue goes through.

A venue adapter (independent/build.py, castro/build.py, or any future
theater) does ONE thing: map its venue's raw capture into a list of show
records in the shared shape below, then call run_build() with:

  run_build(venue, venue_id, venue_url, source_url, shows, stats)

which sorts, stamps the shared top-level document (venue, venue_id,
scraped_at, count, shows, stats), and writes data/shows.json.

Adding a new theater:
  1. write <new>/fetch*.py to capture the schedule into <new>/cache/
  2. write <new>/build.py that maps the cache into the show shape
  3. register <new> in common/venues.py
  4. if it should get Apple Music links: run common/lookup.py from <new>/
     and shape artists with apple_music.artist_obj()

Everything else — record shape, stats, JSON writer, viewer, picker —
is shared and already there.
"""
import os
import re
from collections import Counter
from . import apple_music
from . import venues
from . import spotify
from . import spotify_api


def canonical_time(t):
    """Light-touch time canonicalization ONLY: '7 PM' / '8:00PM' / '7:00 PM'
    -> 'H:MM pm' (the feed's canonical form). Unparseable values pass through
    unchanged — doors/show_time stay free strings (the venue's own text wins);
    we only collapse case/case-space variants of the same moment."""
    if not t or not isinstance(t, str):
        return t
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", t.strip(), re.I)
    if not m:
        return t
    h, mi, ampm = int(m.group(1)), m.group(2) or "00", m.group(3).lower()
    if not (1 <= h <= 12):
        return t
    return f"{h}:{mi} {ampm}m"


# Pure case/separator duplicates of the real ticket states, folded to one
# form. Only the duplicates the data actually shows; new raw values (a new
# state the venue starts publishing) pass through un-mangled.
_STATUS_CANON = {
    "on sale": "on sale",
    "on sale soon": "on sale soon",
    "not on sale": "not on sale",
    "sold out": "sold out",
    "coming soon": "coming soon",
    "presale": "presale",
    "cancelled": "cancelled",
    "waitlist": "waitlist",
}


def canonical_status(t):
    """Collapse pure case/separator duplicates of ticket_status to one form;
    every other value passes through verbatim (free string — the venue's own
    wording is preserved, so 'PRESALE 10/22|29' stays as-is). This kills the
    12-variant domain down to the real states while keeping raw wording
    (H3/M-light)."""
    if not t or not isinstance(t, str):
        return t
    norm = re.sub(r"[\s\-]+", " ", t.strip().lower())
    return _STATUS_CANON.get(norm, t)


# A '&' inside ONE band name is not a compound bill. Band-name patterns the
# crude "&-in-head" heuristic misflags (audit 2026-12-29 LOW): possessive
# connector ('Big Sandy & His Fly-Rite Boys'), the solo+backing-band '& The X'
# convention ('Glen Matlock & The Maestros', 'Tommy Castro & The Painkillers'),
# and comma-punctuated band names ('Earth, Wind & Fire'). Genuine co-bills
# ('Jason Isbell and the 400 Unit & Drive-By Truckers', 'Fred Tackett & Scott
# Sharrard') keep flagging true.
_BAND_CONNECTOR_RE = re.compile(r"&\s*(?:his|her|their|our|my|the)\b", re.I)


def multi_from_head(head):
    """True when an '&' in a headline string separates two billed acts."""
    if not head or "&" not in head:
        return False
    if _BAND_CONNECTOR_RE.search(head):
        return False
    if "," in head:
        return False
    return True


def canonical_presenters(p):
    """Strip stray trailing/leading dashes and collapse spaces in presenter
    strings (L3: 'Young the Giant -' from a '<name> -' capture)."""
    return [re.sub(r"[\s\-–—]+$", "", re.sub(r"^\s*[\-–—\s]+", "", re.sub(r"\s+", " ", p))).strip()
            for p in (p or []) if isinstance(p, str) and re.sub(r"[\s\-–—]+", "", p)]

# --------------------------------------------------------------------------
# The shared show record shape (superset; null where a venue has no field)
# --------------------------------------------------------------------------
SHOULD_FIELDS = [
    "event_type",       # str|null: music | film | comedy | other
    "needs_review",     # bool: venue-flagged for human review
    "headline_artists", # [{name, apple_music, spotify, confidence, matched, apple_label, spotify_label, spotify_source}]
    "support_artists",  # same shape
    "multi_artist",     # bool
    "show_title",       # str|null: tour/show title when billed separately
    "presenters",       # [str]: "X PRESENTS"
    "set_format",       # str|null: "Live + DJ" style
    "date",             # YYYY-MM-DD|null
    "doors",            # str|null
    "show_time",        # str|null
    "ticket_link",      # str|null
    "ticket_status",    # str|null: on sale | sold out | ...
    "event_page",       # str: the venue's own page for this event
    "room",             # str|null: room/stage name for multi-room venues (e.g. "Swedish American Hall (upstairs)")
    "age_rating",       # str|null
    "note",             # str|null
    "description",      # str|null  (the show's own blurb, from the site)
    "artist_bio",       # str|null  (the MAIN artist's own description, from the site)
]

# Fields whose absence is a problem in the reviewer (drives status flags):
MISSING_BAD = ("date", "headline_artists")


def _name_key(n):
    import re as _re
    return _re.sub(r"[^a-z0-9@ ]", "", (n or "").lower()).strip()


STATUS_WORDS = {"POSTPONED", "CANCELED", "CANCELLED"}


def rekey_status_headliner(name, show_title):
    """A status word in the headliner slot is a marker, never an artist.

    "POSTPONED - Sawyer Hill" / "POSTPONED: Dogma" => the real headliner is
    the show title. Returns (name, show_title, note_fragment); the re-key
    belongs in the venue's build, BEFORE the Apple Music / Spotify lookup
    (which keys off the billed name) — so the real act is what gets looked
    up, not the literal word (a real Apple Music artist named "Postponed"
    exists and used to be happily linked). show() also applies
    _promote_status_headliner() as a safety net for builds that re-key
    later. Idempotent.
    """
    if not name or not show_title:
        return name, show_title, None
    n0 = str(name).strip()
    s0 = str(show_title).strip()
    if n0.upper() in STATUS_WORDS and _name_key(s0) != _name_key(n0):
        return s0, None, n0.upper().capitalize()
    return name, show_title, None


def _promote_status_headliner(rec):
    """Safety net for builds that shape the artist before re-keying:
    re-key a status-word headliner to the show title and reset the bogus
    lookup fields (a real Apple artist named "Postponed" exists)."""
    heads = rec.get("headline_artists") or []
    st = (rec.get("show_title") or "").strip()
    if not st or len(heads) != 1 or not isinstance(heads[0], dict):
        return
    nm, st2, note = rekey_status_headliner(heads[0].get("name"), st)
    if nm == heads[0].get("name"):
        return
    a = heads[0]
    a["name"] = nm
    for k in ("apple_music", "spotify"):
        a[k] = None
    a["confidence"] = None
    a["matched"] = None
    rec["show_title"] = st2
    if note and not rec.get("note"):
        rec["note"] = note


def show(event_type=None, needs_review=False,
         headline_artists=None, support_artists=None, multi_artist=False,
         show_title=None, presenters=None, set_format=None,
         date=None, doors=None, show_time=None,
         ticket_link=None, ticket_status=None, event_page=None,
         room=None, age_rating=None, note=None, description=None,
         artist_bio=None):
    """Build one show record in the shared shape (missing values -> None)."""
    import datetime as _dt
    rec = {
        "event_type": event_type,
        "needs_review": bool(needs_review),
        "headline_artists": list(headline_artists or []),
        "support_artists": list(support_artists or []),
        "multi_artist": bool(multi_artist),
        "show_title": show_title,
        "presenters": list(presenters or []),
        "set_format": set_format,
        "date": date,
        "doors": doors,
        "show_time": show_time,
        "ticket_link": ticket_link,
        "ticket_status": ticket_status,
        "event_page": event_page,
        "room": room,
        "age_rating": age_rating,
        "note": note,
        "description": description,
        "artist_bio": artist_bio,
    }
    _promote_status_headliner(rec)
    return rec


# --------------------------------------------------------------------------
# Schema uniformity (enforced in ONE place — run_build/normalize — so every
# venue's shows.json has the exact same shapes regardless of its adapter)
# --------------------------------------------------------------------------
# event_types is a CONTROLLED 4-value enum, reported in every file with all
# four keys present (zeros included) so clients switch on a fixed key set.
EVENT_TYPES = ("music", "comedy", "film", "other")


def event_type_stats(shows):
    """Uniform stats.event_types block: all four enum keys, zeros included."""
    c = Counter()
    for s in shows:
        et = s.get("event_type")
        if et in EVENT_TYPES:
            c[et] += 1
    return {k: c.get(k, 0) for k in EVENT_TYPES}


def field_hints():
    """Per-field schema hints for clients (the controlled-vs-raw contract).

    controlled   — the value comes from a fixed vocabulary; safe to
                   `switch`/filter on without normalization.
    free_string  — text pulled from the venue's own page; it keeps the
                   venue's spelling (we only collapse case/separator
                   duplicates and strip capture artifacts). Clients that
                   need a fixed vocabulary should normalize client-side.
    """
    return {
        "event_type": "controlled",       # music | comedy | film | other
        "needs_review": "bool",
        "headline_artists": "artist[]",   # billed headliners (uniform 8-key artist)
        "support_artists": "artist[]",    # support acts (uniform 8-key artist)
        "multi_artist": "bool",           # true when 2+ headliners are billed
        "show_title": "free_string",
        "presenters": "string[]",         # "X Presents"
        "set_format": "free_string",
        "date": "date",                   # YYYY-MM-DD (or null)
        "doors": "free_string",           # canonicalized to 'H:MM pm' when parseable
        "show_time": "free_string",       # canonicalized to 'H:MM pm' when parseable
        "ticket_link": "free_string",     # URL, or the venue's button text
        "ticket_status": "free_string",   # case-folded, raw vocabulary otherwise
        "event_page": "url_or_null",      # the venue's own page for this event;
                                          # NULL for calendar placeholder rows
                                          # (e.g. bellyup "Private Event" — no
                                          # detail page in the promoter's feed)
        "room": "free_string",
        "age_rating": "free_string",
        "note": "free_string",
        "description": "free_string",
        "artist_bio": "free_string",   # the MAIN artist's own description (venue text)
        "artist.name": "free_string",     # as billed
        "artist.apple_music": "url",
        "artist.spotify": "url",
        "artist.confidence": "float",     # null=not attempted, 0.0=no match, else 0-1
        "artist.matched": "free_string",  # catalog artist name the link resolves to
        "artist.apple_label": "free_string",
        "artist.spotify_label": "free_string",
        "artist.spotify_source": "controlled",  # venue | api | feed | null
    }


def normalize(shows):
    """Ensure every show record carries the full shared field set and the
    controlled-value contracts (unknown extra fields are kept; missing ones
    are added as None/False). Also canonicalizes doors/show_time/ticket_status
    and trims presenter artifacts, and reshapes artist dicts to the uniform
    key set (8 keys always present)."""
    for s in shows:
        for f in SHOULD_FIELDS:
            if f == "needs_review":
                s.setdefault("needs_review", False)
            elif f == "presenters":
                s.setdefault("presenters", [])
                s["presenters"] = canonical_presenters(s["presenters"])
            elif f in ("headline_artists", "support_artists"):
                s.setdefault(f, [])
                for a in s[f]:
                    if isinstance(a, dict):
                        a.setdefault("spotify", None)
                        a.setdefault("spotify_source", None)
                        a.setdefault("apple_label", None)
                        a.setdefault("spotify_label", None)
                        a.setdefault("confidence", None)
                        a.setdefault("matched", None)
                        a.setdefault("apple_music", None)
                        a.setdefault("name", None)
            elif f == "multi_artist":
                # Derived centrally (schema 6): 2+ billed artists appearing
                # in the record (headline+support) implies multi. A venue's
                # own True flag is honored (the '(Multiple Artists)' pseudo-
                # bill, or a '&'/'and' compound co-headline held as one
                # artist), so the field is a function of shows[] itself —
                # never per-venue local heuristics, which had drifted apart.
                s["multi_artist"] = bool(s.get("multi_artist")) or (
                    len(s.get("headline_artists") or [])
                    + len(s.get("support_artists") or [])) >= 2
            elif f == "doors":
                s.setdefault(f, None)
                if s.get(f):
                    s[f] = canonical_time(s[f])
            elif f == "show_time":
                s.setdefault(f, None)
                if s.get(f):
                    s[f] = canonical_time(s[f])
            elif f == "ticket_status":
                s.setdefault(f, None)
                if s.get(f):
                    s[f] = canonical_status(s[f])
            elif f in ("note", "description", "artist_bio"):
                s.setdefault(f, None)
                # Capture-artifact cleanup only (the description caps leave
                # trailing spaces; HTML parsing leaks nbsp). Interior spacing
                # and wording are the venue's own text — untouched.
                if isinstance(s.get(f), str):
                    s[f] = re.sub(r"[ \t]+\n", " ", s[f]).replace(
                        "\u00a0", " ").strip()
                    # uniform hard ceiling on the long free-text fields
                    # (bios can run 6KB+ on STG/AEG pages); venue-side caps
                    # stay where they are — this is the outer bound.
                    if f in ("description", "artist_bio") and len(s[f]) > 2000:
                        # the ellipsis counts toward the cap — final value
                        # stays <=2000 chars (audit 2026-12-09 caught the
                        # 2001-char off-by-one)
                        s[f] = s[f][:1999].rstrip() + "…"
            else:
                s.setdefault(f, None)
    return shows


def effective_fetch_dt(cache_path):
    """Datetime of the last real fetch of a capture file: the NEWER of the
    `.fetched_at` stamp and the capture's own mtime. update_all is the only
    stamp writer, so a `fetch.py` run directly refreshed the capture but left
    a stale stamp behind — trusting the stamp alone under-counted freshness
    (and scraped_at). None only when there is no capture at all."""
    import datetime as _dt
    t = None
    stamp = cache_path + ".fetched_at"
    if os.path.exists(stamp):
        try:
            t = _dt.datetime.fromisoformat(open(stamp).read().strip())
        except Exception:
            t = None
    if os.path.exists(cache_path):
        mt = _dt.datetime.fromtimestamp(os.path.getmtime(cache_path))
        if t is None or mt > t:
            t = mt
    return t


def _fetch_date(venue_id):
    """scraped_at must answer 'as of when is this data current?', so return
    when the capture was FETCHED, not when the build ran: rebuilds of a stale
    cache were indistinguishable from fresh crawls (a 13-day-old rickshawstop
    feed claimed a fresh scraped_at every night, found 2026-11-05). Falls
    back to the build date only when no capture exists."""
    import datetime as _dt
    try:
        entry = venues.VENUES.get(venue_id) or {}
        cache = os.path.join(os.getcwd(), "cache",
                             entry.get("cache") or "vfinal.json")
        t = effective_fetch_dt(cache)
        if t:
            return t.date().isoformat()
    except Exception:
        pass
    return _dt.date.today().isoformat()


def run_build(venue, venue_id, venue_url, source_url, shows, stats):
    """Sort, drop past shows, recompute stats, write data/shows.json.

    Venue adapters call this at the end of their build. Returns the path.

    Uniform top-level contract (same keys in every file, every release):
      venue, venue_id, venue_url, source_url, city, metro, neighborhood,
      address, schema, field_hints, scraped_at, count, shows, stats
    `stats` is always exactly {event_types, apple_music, spotify} and is
    RECOMPUTED from the file's actual (post-filter) shows — the adapter's
    passed-in values are ignored — so stats always match what clients read.
    Past shows (date < build date) are dropped: the feed is upcoming-only.
    """
    shows = normalize(list(shows))
    shows.sort(key=lambda s: (s.get("date") or "9999", s.get("doors") or ""))
    import datetime as _dt
    import json
    # Upcoming-only feed (schema 5): drop shows whose date is strictly before
    # the build date. The feed is a "what's coming up" listing, not a
    # historical archive — a stale "on sale" status on a past show could
    # mislead a client into offering tickets for an event that already
    # happened. Shows with no date are KEPT (honest gap, not provably past).
    today = _dt.date.today().isoformat()
    shows = [s for s in shows if not (s.get("date") and s["date"] < today)]
    # Geo tags for the iOS app: specific city + metro market (+ neighborhood
    # when useful). Comes from the registry; safe against a missing key.
    try:
        g = venues.geo(venue_id)
    except Exception:
        g = {"city": None, "metro": None, "neighborhood": None}
    # Recompute ALL stats from the (post-filter) shows, not from the
    # adapter's pre-filter lists. The adapters compute stats before the
    # past-drop runs, so without this their apple_music/spotify blocks would
    # still count artists that only appear in dropped shows — a block that no
    # longer matches the shows[] the client actually reads. Recomputing here
    # makes stats a guaranteed function of the file's shows[] (the invariant
    # clients rely on: stats.apple_music.found == exact + close + flagged over
    # the artists present).
    new_stats = {
        "event_types": event_type_stats(shows),
        "apple_music": apple_music.apple_music_stats(shows),
        "spotify": spotify.stats(shows),
    }
    if isinstance(stats, dict):
        stats.clear()
        stats.update(new_stats)  # keep the caller's reference in sync (its
                                 # post-build summary prints read it)
    else:
        stats = new_stats
    doc = {
        "venue": venue,
        "venue_id": venue_id,
        "venue_url": venue_url,
        "source_url": source_url,
        "city": g.get("city"),
        "metro": g.get("metro"),
        "neighborhood": g.get("neighborhood"),
        "address": g.get("address"),
        "schema": 8,  # incremented on any schema change; clients gate on it
                      # 8 (2026-12-09) — added `artist_bio` to the show record
                      # (nullable free-string): the MAIN artist's own
                      # description as published on the venue's site, kept
                      # SEPARATE from `description` (the show's own blurb).
                      # Show records are now 19 keys; field_hints 27.
                      # Venues whose site text is the artist's bio populate
                      # artist_bio and leave description null; venues whose
                      # text is the show blurb keep description and leave
                      # artist_bio null. Feed top-level is still 14 keys.
                      # 7 (2026-11-11) — added `address` (top-level, from
                      # registry): the venue's street address, confirmed
                      # once when the venue was added. Feed files are now
                      # 14 keys (was 13).
                      # 6 (2026-11-05) — multi_artist derived centrally:
                      # (headline+support billed count >= 2) OR an explicit
                      # venue flag. Values only gained True vs venue-local
                      # rules; no show lost a flag. Shape unchanged.
                      # 5 (2026-10-24) — upcoming-only retention (past shows
                      # dropped) + field_hints covers all 26 fields; show
                      # records are still 18 keys, artists still 8.
        "field_hints": field_hints(),
        "scraped_at": _fetch_date(venue_id),
        "count": len(shows),
        "shows": shows,
        "stats": stats,
    }
    # The venue registry is the single source of truth for WHERE a venue's
    # data lives (CWD-relative writes silently collided when builds ran from
    # the repo root, 2026-11-07: every feed overwrote one ./data/shows.json).
    try:
        base = venues.get_venue(venue_id)["dir"]
    except Exception:
        base = os.getcwd()
    path = os.path.join(base, "data", "shows.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
    return path


def apply_spotify_lookup(shows, cache_path):
    """Attach Spotify API-lookup links (from <venue>/cache/spotify_lookup.json)
    to artists that carry no venue-published link. Called by the builds of
    venues whose sites publish nothing (registry `has_spotify_lookup`).

    Venue-published links ALWAYS win over a searched one: merge_lookup()
    skips any artist that already has a link. Below-floor API matches are
    not applied (honest null; the reviewer gets the near-miss label).
    Returns the number of links applied (0 when the cache is absent).
    """
    cache = apple_music.load_lookup_cache(cache_path)
    return spotify_api.merge_lookup(shows, cache)
