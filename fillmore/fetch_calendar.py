#!/usr/bin/env python3
"""Fetch The Fillmore San Francisco schedule (https://www.thefillmore.com/shows).

The page is a Next.js app. Its React-server (RSC) flight payload — the
self.__next_f.push([1,"..."]) chunks — embeds the full event list as a JSON
array under "data":, with per event:

  * name                 billed event title ("Pouya - The Forever Glades Tour 2026")
  * url                  the Ticketmaster event page (ticket link + event page)
  * start_date_local / start_time_local / timezone
  * status_code          onsale | soldout | ...
  * segment              Music | Arts & Theatre (the site's own categorization)
  * genre
  * important_info       "Doors 7:00pm / Show 8:00pm Support = X" style string
  * artists              the FULL billed bill — headliner(s) + support acts,
                         the venue's own lineup, so no bill parsing of names
  * venue

Output: cache/calendar.json — one record per event.
Fetch chain (since 2026-12-08): plain GET first; if the response is the
Vercel Security Checkpoint (HTTP 429/403 + checkpoint title, walled since
2026-11-26), fall back to fetch_safari() — the real Safari via AppleScript,
which clears the checkpoint unattended (~25 s). Headless Chrome-for-Testing
(fetch_browser) no longer clears it (re-walled; fillmore fetches failed
2026-12-07/-08) but stays as last resort. curl/urllib and plain
system-Chrome headless do NOT pass; clearance is per-browser (no
cookie/IP to replay).
"""
import os, re, json, html, socket, subprocess, sys, tempfile, time
import urllib.request, urllib.error

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "cache", "calendar.json")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 " \
     "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
URL = "https://www.thefillmore.com/shows"

def _chrome_candidates():
    import glob as _glob
    def _ver(p):
        m = re.search(r"chromium-(\d+)", p)
        return int(m.group(1)) if m else 0
    found = sorted(_glob.glob(
        os.path.expanduser("~/.hermes/tools") + "/chromium-*/chrome-mac-arm64/"
        "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
        key=_ver, reverse=True)  # newest Hermes Chromium first: older chromium-*
    return found + [                            # builds never bind the debug port
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]

CHROME_CANDIDATES = _chrome_candidates()


def is_checkpoint(body):
    head = body[:4000]
    return ("Vercel Security Checkpoint" in head
            or "This page is having a slideshow" in head)


def fetch(url=URL):
    """Plain GET; raises VercelWalled when the checkpoint answers."""
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace") if e.fp else ""
        if is_checkpoint(body):
            raise VercelWalled(f"HTTP {e.code} checkpoint")
        raise
    if is_checkpoint(body):
        raise VercelWalled("checkpoint served with HTTP 200")
    return body


class VercelWalled(RuntimeError):
    pass


# --- minimal stdlib CDP client (handshake + single text frames) ---------------
def _ws_connect(ws_url):
    m = re.match(r"ws://([^:/]+):(\d+)(/\S*)", ws_url)
    if not m:
        raise RuntimeError(f"unparsable ws url: {ws_url}")
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    s = socket.create_connection((host, port), timeout=30)
    key = "AAAA" + "a1" * 11  # any 24-char base64 key
    s.sendall(("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key)).encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        d = s.recv(4096)
        if not d:
            raise RuntimeError("WS handshake failed")
        buf += d
    return s


def _ws_send(s, msg):
    payload = msg.encode("utf-8")
    hdr = bytearray([0x81])  # FIN + text
    n = len(payload)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126); hdr += n.to_bytes(2, "big")
    else:
        hdr.append(0x80 | 127); hdr += n.to_bytes(8, "big")
    mask = b"\x37\xfa\x21\x3d"
    hdr += mask
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    s.sendall(bytes(hdr) + masked)


def _ws_recv(s):
    def rd(n):
        b = b""
        while len(b) < n:
            d = s.recv(n - len(b))
            if not d:
                raise RuntimeError("WS closed")
            b += d
        return b
    fin = False
    out = b""
    while not fin:
        b0, b1 = rd(2)
        fin = bool(b0 & 0x80)
        op = b0 & 0x0F
        n = b1 & 0x7F
        if n == 126:
            n = int.from_bytes(rd(2), "big")
        elif n == 127:
            n = int.from_bytes(rd(8), "big")
        if op == 0x8:  # close
            raise RuntimeError("WS close frame")
        out += rd(n)
    return out.decode("utf-8", "replace")


def _cdp_eval(s, mid, expr):
    _ws_send(s, json.dumps({"id": mid, "method": "Runtime.evaluate",
                            "params": {"expression": expr,
                                       "returnByValue": True}}))
    while True:
        msg = json.loads(_ws_recv(s))
        if msg.get("id") == mid:
            if "error" in msg:
                raise RuntimeError(f"CDP error: {msg['error']}")
            return msg["result"]["result"].get("value")


# --- Safari (AppleScript) transport --------------------------------------------
# Added 2026-12-08: Vercel re-walled headless Chrome-for-Testing — the
# checkpoint no longer clears inside the 90 s budget (fillmore fetch failed
# on the 12-07 and 12-08 nightlies; guard kept the 12-06 capture). Real
# Safari passes the checkpoint in ~25 s and Safari AppleScript control runs
# unattended on this machine (Allow JavaScript from Apple Events is on).
# Order after a walled plain GET: Safari first (proven), headless CfT last.
# Polls the TAB WE OPENED (never "current tab of front window": another
# window stealing focus made the old script read — and return — a different
# tab's source). Every Safari read is wrapped in `with timeout`: the Vercel
# checkpoint runs JS continuously, and an unguarded `source of tab` against a
# busy page BLOCKS THE APPLE EVENT FOREVER — try{} does not catch a hang, so
# osascript never returned within budget (observed 2026-12-07..-09: page
# cleared in Safari, fetcher stayed hung, tab leaked). With the timeout the
# event errors out after N seconds, the loop keeps polling, and once the
# checkpoint clears the read returns immediately. Cleared-ness is judged on
# SOURCE CONTENT, not tab title (the checkpoint can show the real title).
_SAFARI_SCRIPT = '''
on run argv
    set theURL to item 1 of argv
    set maxWait to (item 2 of argv) as integer
    tell application "Safari"
        activate
        if (count of windows) is 0 then
            make new document with properties {URL:theURL}
            set tabIdx to 1
            set theWin to front window
        else
            set theWin to front window
            tell theWin to make new tab with properties {URL:theURL}
            set tabIdx to (count of tabs of theWin)
        end if
        set waited to 0
        repeat while waited < maxWait
            delay 3
            set waited to waited + 3
            set src to ""
            try
                with timeout of 8 seconds
                    set src to source of tab tabIdx of theWin
                end timeout
            end try
            if (count of src) > 20000 and src does not contain "Vercel Security Checkpoint" and src does not contain "This page is having a slideshow" then
                try
                    close tab tabIdx of theWin
                end try
                return src
            end if
        end repeat
        try
            close tab tabIdx of theWin
        end try
        error "safari checkpoint did not clear within " & maxWait & "s"
    end tell
end run
'''


def fetch_safari(url=URL, budget_s=120):
    """Drive the real Safari via osascript; return the cleared page HTML."""
    p = subprocess.run(["osascript", "-e", _SAFARI_SCRIPT, url, str(budget_s)],
                       capture_output=True, text=True, timeout=budget_s + 40)
    if p.returncode != 0:
        raise VercelWalled("safari fallback: " + (p.stderr or "").strip()[:200])
    src = p.stdout
    if is_checkpoint(src):
        raise VercelWalled("safari fallback returned the checkpoint page")
    if len(src) < 20000:
        raise VercelWalled("safari fallback returned only %d bytes" % len(src))
    return src


def _headless_probe(exe, wait_s=10):
    """True if this headless build actually RENDERS a page over CDP.
    chromium-1254 (Chrome 158, installed ~2026-12) creates the /json/new
    target but its headless renderer never navigates off about:blank
    (forever '<html><head></head><body></body></html>', empty title) — it
    masqueraded as "checkpoint did not clear" while the wall was fine
    (fillmore freeze 2026-12-10/-11). data: URL smoke test, no network."""
    import http.client
    try:
        with tempfile.TemporaryDirectory(prefix="fm_probe_") as udd:
            srv = socket.socket(); srv.bind(("127.0.0.1", 0)); port = srv.getsockname()[1]; srv.close()
            proc = subprocess.Popen(
                [exe, "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run",
                 f"--remote-debugging-port={port}", f"--user-data-dir={udd}", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                def hj(path, method="GET"):
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    c.request(method, path)
                    d = c.getresponse().read().decode()
                    c.close()
                    return json.loads(d) if d else None
                up = False
                for _ in range(wait_s):
                    try:
                        hj("/json/version")
                        up = True
                        break
                    except Exception:
                        time.sleep(1)
                if not up:
                    return False
                try:
                    hj("/json/new?data:text/html,fmprobe", "PUT")
                except Exception:
                    hj("/json/new?data:text/html,fmprobe")
                for _ in range(6):
                    time.sleep(1)
                    try:
                        for t in (hj("/json/list") or []):
                            if (t.get("type") == "page"
                                    and (t.get("url") or "").startswith("data:text/html")
                                    and t.get("webSocketDebuggerUrl")):
                                s = _ws_connect(t["webSocketDebuggerUrl"])
                                v = _cdp_eval(s, 1, "document.body ? document.body.textContent : ''")
                                s.close()
                                if v and "fmprobe" in v:
                                    return True
                    except Exception:
                        pass
                return False
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except Exception:
                    proc.kill()
    except Exception:
        return False


def fetch_browser(url=URL, budget_s=90):
    """Headless Chrome-for-Testing solves the checkpoint's JS; grab the DOM.
    Try every candidate binary: a build that fails the render probe is
    skipped outright, and a candidate that cannot clear the wall falls
    through to the next (clearance is per-browser anyway)."""
    last = None
    for exe in CHROME_CANDIDATES:
        if not os.path.exists(exe):
            continue
        if not _headless_probe(exe):
            continue
        try:
            return _fetch_browser_one(exe, url, budget_s)
        except VercelWalled as e:
            last = e
    if last is not None:
        raise last
    raise VercelWalled("no Chromium-family binary passed the render probe")


def _fetch_browser_one(exe, url, budget_s):
    import http.client
    with tempfile.TemporaryDirectory(prefix="fm_cdp_") as udd:
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); port = srv.getsockname()[1]; srv.close()
        proc = subprocess.Popen(
            [exe, "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run",
             f"--remote-debugging-port={port}", f"--user-data-dir={udd}",
             "--disable-blink-features=AutomationControlled", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            def http_json(path, method="GET"):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request(method, path)
                r = c.getresponse()
                data = r.read().decode()
                c.close()
                return json.loads(data) if data else None

            targets = None
            for _ in range(30):
                try:
                    http_json("/json/version")
                    # Chrome >= 111 requires PUT on /json/new
                    try:
                        targets = http_json("/json/new?" + url, "PUT")
                    except Exception:
                        targets = http_json("/json/new?" + url)
                    break
                except Exception:
                    time.sleep(1)
            if targets is None:
                raise VercelWalled("CDP endpoint never came up")
            ws = None
            deadline = time.time() + budget_s
            while time.time() < deadline:
                try:
                    pages = http_json("/json/list") or []
                    tgt = next((t for t in pages
                                if t.get("type") == "page" and url.split("/")[2] in (t.get("url") or "")), None)
                    if tgt and "Checkpoint" not in (tgt.get("title") or "") \
                            and (tgt.get("title") or "").strip() \
                            and tgt.get("webSocketDebuggerUrl"):
                        ws = tgt["webSocketDebuggerUrl"]
                        break
                except Exception:
                    pass
                time.sleep(2)
            if not ws:
                raise VercelWalled("checkpoint did not clear within budget")
            # one retry grace: title can flip a beat after /json/list
            s = _ws_connect(ws)
            html_src = ""
            for _ in range(3):
                html_src = _cdp_eval(s, 1, "document.documentElement.outerHTML") or ""
                if html_src and not is_checkpoint(html_src) and len(html_src) > 20000:
                    break
                time.sleep(4)
            s.close()
            if not html_src or is_checkpoint(html_src):
                raise VercelWalled("DOM still served the checkpoint after clearing")
            return html_src
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()




def rsc_payload(src):
    """Decode the RSC flight chunks into one payload string.

    Each push body is a JS double-quoted string: \\uXXXX for a codepoint,
    \\ for backslash/quote, and standard \\n \\r \\t escapes. Unescape at
    the BYTE level (\\x is a single byte) then UTF-8-decode the result —
    that keeps multibyte names ("José Madero") intact. (Decoding the text
    first with Python's unicode_escape corrupts them into mojibake.)
    """
    SIMPLE = {ord(k): bytes([v]) for k, v in
              {"n": 10, "r": 13, "t": 9, "b": 8, "f": 12, "v": 11}.items()}
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', src, re.S)
    out = []
    for c in chunks:
        b = bytearray()
        i, n = 0, len(c)
        while i < n:
            ch = c[i]
            if ch == "\\" and i + 1 < n:
                nx = c[i + 1]
                if nx == "u" and i + 5 < n:
                    b += chr(int(c[i + 2:i + 6], 16)).encode("utf-8")
                    i += 6
                    continue
                b += SIMPLE.get(ord(nx), bytes([ord(nx)]))
                i += 2
                continue
            b += ch.encode("utf-8")
            i += 1
        out.append(bytes(b).decode("utf-8", "replace"))
    return "".join(out)


def extract_events(payload):
    """Bracket-scan the '"data":[ ... ]' event array out of the payload."""
    i = payload.find('"data":[')
    if i < 0:
        raise RuntimeError("no event array found in the RSC payload")
    start = i + len('"data":')
    depth, j = 0, start
    in_str, esc = False, False
    while j < len(payload):
        c = payload[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    break
        j += 1
    return json.loads(payload[start:j + 1])


def norm_event(e):
    arts = []
    for a in e.get("artists") or []:
        nm = (a.get("name") or "").strip()
        if nm:
            arts.append({"name": nm,
                         "segment": a.get("segment"),
                         "genre": a.get("genre")})
    return {
        "tm_id": e.get("tm_id"),
        "name": (e.get("name") or "").strip(),
        "url": e.get("url"),
        "start": f"{e.get('start_date_local') or ''} {e.get('start_time_local') or ''}".strip() or None,
        "timezone": e.get("timezone"),
        "status_code": e.get("status_code"),
        "genre": e.get("genre"),
        "segment": e.get("segment"),
        "important_info": e.get("important_info"),
        "artists": arts,
    }


def main():
    try:
        src = fetch()
    except VercelWalled as w:
        print(f"plain GET walled ({w}); falling back to Safari transport…")
        try:
            src = fetch_safari()
        except Exception as s_err:
            print(f"safari fallback failed ({s_err}); trying headless browser…")
            src = fetch_browser()
    payload = rsc_payload(src)
    events = [norm_event(e) for e in extract_events(payload)]
    # dedup on tm_id + date, keep order, sort by date
    seen, rows = set(), []
    for e in events:
        k = (e["tm_id"], e["start"])
        if k in seen:
            continue
        seen.add(k)
        rows.append(e)
    rows.sort(key=lambda r: (r["start"] or "9999"))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(rows, open(OUT, "w"), indent=1, ensure_ascii=False)
    print(f"events: {len(rows)}")
    print(f"first: {rows[0]['start']}  {rows[0]['name']}")
    print(f"last:  {rows[-1]['start']}  {rows[-1]['name']}")
    print(f"missing date: {sum(1 for r in rows if not r['start'])}")
    for r in rows:
        sup = ", ".join(a["name"] for a in r["artists"][1:])
        print(f"  {r['start']}  {r['name'][:48]:48} {r['status_code'] or '?':10} "
              f"sup: {sup or '-'}")


if __name__ == "__main__":
    main()
