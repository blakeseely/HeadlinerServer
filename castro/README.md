# The Castro Theatre (venue adapter)

Venue-specific part of the shared Headliners pipeline. The Castro
(`thecastro.com`) books music, film, and comedy; its calendar is
server-rendered (fetch-friendly) but its detail pages are
Cloudflare-protected (need a real browser).

| Step | File | Output |
|------|------|--------|
| 1. Fetch | `fetch_calendar.py` | `cache/calendar.json` (per card: title, date, doors/show times, topline/bottomline, ticket link + status) |
| 2. Details | `fetch_calendar.py` (incremental GET per new slug) | `cache/details.json` (per event page: `desc` venue-stamp zone + `bio` body). Was a manual browser step; it silently went stale and a 35mm film screening shipped as music (audit 2026-12-20) |
| 3. Build | `build.py` | `data/shows.json` (shared format; `stats.event_types` block) |

```
python3 fetch_calendar.py   # re-pull the calendar
python3 build.py            # rebuild data/shows.json
# view: http://127.0.0.1:8050/castro/   (root serve.py)
```

## What's venue-specific here

- `classify()` — the site has **no category labels** in its markup, so the
  type (music/film/comedy/other) is derived from the event text. The one
  clean invariant: movie screenings carry a VENUE stamp in the `desc`
  field ("Film format subject to change.", "Rated R.**", 35mm/70mm) and/or
  a festival credit in the topline (SFFILM, Frameline, Criterion). Music and
  comedy events' `desc` is the all-ages stub; their real body is the `bio`.
  Cascade (first hit wins): DJ title → film stamp → music evidence →
  comedy evidence → soft film words → spoken-word/awards → music default
  (`needs_review` when the body is only the generic stub). Title signals
  beat bio signals (the billed name is the strongest evidence: "Fred
  Armisen: Comedy for Musicians" is comedy even though his bio says
  "musician").
- `split_name_title()` — "Artist: ShowTitle" with pins for colons that are
  part of the work's own name (`2001: A Space Odyssey`).
- `split_support()` — support from the calendar bottom line; a film's bottom
  line is format/credits, so support only applies to music events.
- `age_rating()` — 18+ / 16+ / R / all-ages from the description.

Apple Music matching is on for **music + comedy** performers (the shared
engine, via `common/lookup.py` → `cache/lookup.json`); the billed names of
**film** events are the movie or its director, which the artist catalog
doesn't cover, so those stay plain-name records. Best-effort by design —
a handful of unresolvable names is expected, and the `stats.apple_music`
block reports the real coverage.


## Notes

- The Castro is `thecastro.com` (the `.org` is a parked squatter).
- `cache/calendar_raw.html` (bulky snapshot) is git-ignored.
- 13 detail pages returned only the generic stub (no `bio`/`desc`); those
  shows are flagged `needs_review` rather than guessed at.
