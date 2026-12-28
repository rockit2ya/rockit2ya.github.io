#!/usr/bin/env python3
"""Catalog auto-refresh for rockit2ya.com.

Keeps the site's catalog in sync with Johnny's SoundCloud profile:
new tracks are added (newest first), counts are updated, and tracks
that vanish from SoundCloud are FLAGGED in the run summary, never
auto-deleted. YouTube rows are managed by hand (the public channel
listing hides unlisted videos and includes previews that are not
catalog releases), so this script never touches them.

State lives in tools/catalog.json: one entry per catalog row, in row
order, holding the row's exact card HTML and its queue entries.
Existing rows are re-emitted verbatim; only new rows are rendered
from the templates below. That is what makes a no-change run produce
a zero diff.

Usage:
  refresh_catalog.py --bootstrap   build catalog.json from index.html (once)
  refresh_catalog.py --verify      regenerate index.html from catalog.json
                                   and report the diff (no fetching)
  refresh_catalog.py --sync        fetch SoundCloud, add new tracks,
                                   rewrite index.html + catalog.json,
                                   write refresh-summary.txt
Env:
  CATALOG_YTDLP_EXTRA  extra yt-dlp args (e.g. --no-check-certificate
                       on hosts behind a TLS-intercepting proxy)
"""
import json, os, re, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(ROOT, "index.html")
CATALOG = os.path.join(ROOT, "tools", "catalog.json")
SUMMARY = os.path.join(ROOT, "refresh-summary.txt")
SC_USER_URL = "https://soundcloud.com/johnnyrockit2ya"
SC_TRACKS_URL = SC_USER_URL + "/tracks"

# ---------------------------------------------------------------- fetch

def ytdlp_json(args):
    extra = os.environ.get("CATALOG_YTDLP_EXTRA", "").split()
    cmd = ["yt-dlp", "--no-warnings"] + extra + args
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
    if out.returncode != 0:
        raise RuntimeError("yt-dlp failed: " + out.stderr.strip()[-400:])
    return json.loads(out.stdout)

def fetch_sc_listing():
    data = ytdlp_json(["--flat-playlist", "-J", SC_TRACKS_URL])
    entries = data.get("entries") or []
    return [{"url": e["url"], "title": e.get("title") or ""} for e in entries if e.get("url")]

def fetch_sc_track(url):
    d = ytdlp_json(["-J", url])
    art = d.get("thumbnail") or ""
    art = re.sub(r"-(original|large|t\d+x\d+)\.(jpg|png)$", r"-t500x500.\2", art)
    return {
        "url": url,
        "title": d.get("title") or "",
        "duration_s": int(d.get("duration") or 0),
        "plays": int(d.get("view_count") or 0),
        "artwork": art,
    }

# ---------------------------------------------------------------- format

def fmt_duration(s):
    s = int(round(s))
    if s >= 3600:
        return "%d:%02d:%02d" % (s // 3600, (s % 3600) // 60, s % 60)
    return "%d:%02d" % (s // 60, s % 60)

def esc_js(t):    # title inside a single-quoted JS string in an HTML attribute
    return t.replace("&", "&amp;").replace("'", "\\&#x27;")

def esc_attr(t):  # title inside an HTML attribute
    return t.replace("&", "&amp;").replace("'", "&#x27;")

def esc_text(t):  # title as HTML text
    return t.replace("&", "&amp;")

def render_sc_card(track):
    u, t = track["url"], track["title"]
    meta = "%s · %d plays" % (fmt_duration(track["duration_s"]), track["plays"])
    return (
        '<article class="card">\n'
        '  <button class="art" onclick="playSC(\'%s\',\'%s\')" aria-label="Play %s">\n'
        '    <img src="%s" alt="%s artwork" loading="lazy" width="500" height="500">\n'
        '    <span class="playbtn">▶</span>\n'
        '  </button>\n'
        '  <h3><a href="#" onclick="playSC(\'%s\',\'%s\'); return false;">%s</a></h3>\n'
        '  <p class="meta">%s</p>\n'
        '  <div class="badges"><button type="button" class="badge audio" onclick="playSC(\'%s\',\'%s\')" aria-label="Play audio of %s">▶ AUDIO</button></div>\n'
        '</article>'
    ) % (u, esc_js(t), esc_attr(t), track["artwork"], esc_attr(t),
         u, esc_js(t), esc_text(t), meta, u, esc_js(t), esc_attr(t))

# ---------------------------------------------------------------- regions

def split_regions(html):
    """Return (head, cards_block, tail) splitting out the catalog grid,
    and separately handle the QUEUE line and count strings at write time."""
    sec = html.index('<section id="catalog">')
    gstart = html.index('<div class="grid">\n', sec) + len('<div class="grid">\n')
    gend = html.index('\n    </div>', gstart)
    return html[:gstart], html[gstart:gend], html[gend:]

def render_queue(rows):
    parts = []
    for i, row in enumerate(rows):
        for e in row["queue"]:
            if e.get("raw"):
                # existing entry: reuse its exact source text, renumber row
                parts.append(re.sub(r'"row":\d+\}$', '"row":%d}' % i, e["raw"]))
            else:
                ordered = {"t": e["t"], "ref": e["ref"], "title": e["title"], "row": i}
                parts.append(json.dumps(ordered, ensure_ascii=False, separators=(",", ":")))
    return "  var QUEUE = [" + ",".join(parts) + "];"

def update_counts(html, rows):
    n_sc = sum(1 for r in rows for e in r["queue"] if e["t"] == "sc")
    n_yt = sum(1 for r in rows for e in r["queue"] if e["t"] == "yt")
    k = len(rows)
    html = re.sub(r"all \d+ SoundCloud tracks and all \d+ YouTube videos, merged into \d+ songs",
                  "all %d SoundCloud tracks and all %d YouTube videos, merged into %d songs"
                  % (n_sc, n_yt, k), html, count=1)
    html = re.sub(r"every one of the <strong>\d+ tracks</strong>",
                  "every one of the <strong>%d tracks</strong>" % n_sc, html, count=1)
    return html

def rebuild(html, rows):
    head, _cards, tail = split_regions(html)
    html = head + "\n".join(r["card_html"] for r in rows) + tail
    q = render_queue(rows)
    html = re.sub(r"^  var QUEUE = \[.*\];$", lambda m: q, html, count=1, flags=re.M)
    html = update_counts(html, rows)
    return html

# ---------------------------------------------------------------- modes

def load_catalog():
    with open(CATALOG, encoding="utf-8") as f:
        return json.load(f)

def save_catalog(rows):
    with open(CATALOG, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)

def bootstrap():
    with open(INDEX, encoding="utf-8") as f:
        html = f.read()
    _head, cards_block, _tail = split_regions(html)
    cards = re.findall(r'<article class="card">.*?</article>', cards_block, flags=re.S)
    m = re.search(r"^  var QUEUE = \[(.*)\];$", html, flags=re.M)
    arr = m.group(1)
    queue = []
    dec = json.JSONDecoder()
    idx = 0
    while idx < len(arr):
        obj, end = dec.raw_decode(arr, idx)
        obj["raw"] = arr[idx:end]
        queue.append(obj)
        idx = end + 1  # skip the comma
    rows = []
    for i, card in enumerate(cards):
        entries = [e for e in queue if e["row"] == i]
        rows.append({"card_html": card, "queue": entries})
    save_catalog(rows)
    print("bootstrap: %d rows, %d queue entries" % (len(rows), len(queue)))

def verify():
    with open(INDEX, encoding="utf-8") as f:
        html = f.read()
    rows = load_catalog()
    out = rebuild(html, rows)
    if out == html:
        print("verify: ZERO DIFF — regeneration is faithful")
        return 0
    import difflib
    diff = list(difflib.unified_diff(html.splitlines(), out.splitlines(), lineterm=""))
    print("verify: %d diff lines" % len(diff))
    for line in diff[:60]:
        print(line)
    return 1

def sync():
    with open(INDEX, encoding="utf-8") as f:
        html = f.read()
    rows = load_catalog()
    known = {e["ref"] for r in rows for e in r["queue"] if e["t"] == "sc"}
    listing = fetch_sc_listing()
    live_urls = [e["url"] for e in listing]
    new_urls = [u for u in live_urls if u not in known]
    missing = [u for u in known if u not in set(live_urls)]
    notes = []
    new_rows = []
    for u in new_urls:  # listing is newest-first; keep that order
        tr = fetch_sc_track(u)
        row = {"card_html": render_sc_card(tr),
               "queue": [{"t": "sc", "ref": tr["url"], "title": tr["title"], "row": 0}]}
        new_rows.append(row)
        notes.append("added: %s (%s)" % (tr["title"], tr["url"]))
    if missing:
        for u in sorted(missing):
            notes.append("WARNING flagged, kept on site (no longer on SoundCloud listing): %s" % u)
    if new_rows:
        rows = new_rows + rows
        save_catalog(rows)
        out = rebuild(html, rows)
        with open(INDEX, "w", encoding="utf-8") as f:
            f.write(out)
    with open(SUMMARY, "w", encoding="utf-8") as f:
        f.write("\n".join(notes) if notes else "no changes")
    print("\n".join(notes) if notes else "no changes")
    return 0

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "--bootstrap":
        bootstrap()
    elif mode == "--verify":
        sys.exit(verify())
    elif mode == "--sync":
        sys.exit(sync())
    else:
        print(__doc__)
        sys.exit(2)
