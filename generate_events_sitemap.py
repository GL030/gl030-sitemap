#!/usr/bin/env python3
"""
GL030 Event-Sitemap-Generator (Phase 2, ueberarbeitet 31.07.2026 / C5)

Liest die serverseitig gerenderten Tages-Seiten, extrahiert alle Event-Detail-URLs
der naechsten 14 Tage (DE + EN), ermittelt die ES-URLs ueber die hreflang-Links der
DE-Detailseiten (ES-Slugs sind uebersetzt - Muster-Konstruktion wuerde tote URLs
erzeugen; die ES-TAGESLISTEN leiten um, die ES-DETAILSEITEN existieren mit
Self-Canonical), schreibt sitemap-events.xml mit <lastmod> (= Datum des ersten
Auftauchens der URL, persistiert in first-seen.json) und pingt neue URLs per
IndexNow an Bing & Co.

Persistente Zustandsdateien im Repo:
  - hreflang-es-map.json : {de_pfad: es_pfad} - einmal ermittelt, nie neu gecrawlt
  - first-seen.json      : {pfad: JJJJ-MM-TT} - Basis fuer ehrliches lastmod

Laeuft taeglich als GitHub Action. Keine Abhaengigkeiten ausser stdlib.
"""
import os
import re
import sys
import time
import hashlib
from html.parser import HTMLParser
import json
import urllib.request
from datetime import date, timedelta

BASE = "https://www.gaesteliste030.de"
LANGS = ["de", "en"]  # ES-Tageslisten leiten um; ES-Details kommen ueber hreflang
DAYS_AHEAD = 60  # 03.09.2026: 14 -> 60 (Audit #3: Halloween-Events standen sonst erst ab ~17.10. in der Sitemap)
SITEMAP_FILE = "sitemap-events.xml"
ES_MAP_FILE = "hreflang-es-map.json"
FIRST_SEEN_FILE = "first-seen.json"
# 09.10.2026: lastmod bei echten Aenderungen (Microdata-Pruefsumme) (Google: bekannte URLs werden nur ~alle 30 Tage neu gecrawlt,
# Absagen/Zeitaenderungen/nachtraegliche Gaestelisten muessen per lastmod + IndexNow signalisiert werden).
FINGERPRINT_FILE = "event-fingerprint.json"   # {pfad: sha1 der Event-Kerndaten aus dem JSON-LD}
LAST_CHANGED_FILE = "last-changed.json"       # {pfad: JJJJ-MM-TT der letzten substanziellen Aenderung}
# 28.12.2026: Datumsseiten (/party/TT-MM-JJ) in die Sitemap, DE/EN/ES. Bisher fehlten sie komplett.
DAY_PAGES_FILE = "day-pages.json"             # {pfad: {"h": sha1 der Event-Pfade des Tages, "d": JJJJ-MM-TT der letzten Aenderung}}
DAY_PAGE_MIN_EVENTS = 3                       # duenne Tage nicht einreichen
DAY_PAGE_PATHS = ["/de/berlin/events/party/", "/en/berlin/events/party/", "/es/berlin/eventos/fiesta/"]
DAY_PAGE_SKIP = {(30, 10), (31, 10), (31, 12)}  # dort ist die Themen-Tagesseite die Zielseite
MAX_DETAIL_FETCHES = 500  # Schutz gegen Amok-Laeufe; Erstlauf ~400 DE-Seiten
UA = ("Mozilla/5.0 (compatible; GL030-SitemapBot/1.0; "
      "+https://www.gaesteliste030.de)")
INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
INDEXNOW_KEY = os.environ.get("INDEXNOW_KEY", "").strip()
BYPASS_TOKEN = os.environ.get("GL030_BYPASS_TOKEN", "").strip()

DETAIL_RE = re.compile(
    r'href="(/(?:de|en)/berlin/events/[a-z0-9-]+/\d{2}-\d{2}-\d{2}/[a-z0-9-]+)"'
)
# Themen-Kategorien (Halloween/Silvester): Event-Detailseiten liegen unter
# /events/{theme}/{location-slug} (ohne Jahr = aktuelles Jahr) und sind 200 self-canonical;
# die Standard-Detail-URLs (/{theme}/{date}/{slug}) leiten 301 dorthin.
# 24.09.2026: Clubs mit mehreren Themen-Events haben Unterseiten /{theme}/{location}/{TT-MM-JJJJ}
# (plus die Uebersicht /{theme}/{location}) - fehlten bisher; Slugs duerfen Punkte enthalten
# (greifswalder-str.-23a163); ES laeuft unter /eventos/ (halloween, nochevieja).
THEMED = {"de": ["halloween", "silvester"], "en": ["halloween", "silvester"],
          "es": ["halloween", "nochevieja"]}
THEMED_RE = re.compile(
    r'href="(/(?:de|en)/berlin/events/(?:halloween|silvester)/(?!\d{4}(?:/|"))[a-z0-9.-]+(?:/\d{2}-\d{2}-\d{4})?)"'
    r'|href="(/es/berlin/eventos/(?:halloween|nochevieja)/(?!\d{4}(?:/|"))[a-z0-9.-]+(?:/\d{2}-\d{2}-\d{4})?)"'
)
# 22.12.2026: Einzelne Clubs haben ihre gueltige Themen-Seite nur unter der Adresse mit Jahr
# (/silvester/2026/{location}). Andere Jahres-URLs leiten weiter -> Statuspruefung in themed_year_paths().
THEMED_YEAR_RE = re.compile(
    r'href="(/(?:de|en)/berlin/events/(?:halloween|silvester)/(\d{4})/[a-z0-9.-]+(?:/\d{2}-\d{2}-\d{4})?)"'
    r'|href="(/es/berlin/eventos/(?:halloween|nochevieja)/(\d{4})/[a-z0-9.-]+(?:/\d{2}-\d{2}-\d{4})?)"'
)
# 22.12.2026: Extern eingereichte Events sind in den Listen nur ueber /party/TT-MM-JJ/{slug}-{id} verlinkt;
# die Adresse leitet auf die Detail-URL /de/berlin/events/... weiter.
SHORT_RE = re.compile(r'href="(/party/\d{2}-\d{2}-\d{2}/[A-Za-z0-9._-]+)"')
THEMED_MULTI_RE = re.compile(r'^(.+)/\d{2}-\d{2}-\d{4}$')
# Themen-Fenster: Detail-URLs (/party/TT-MM-JJ/slug) aus diesen Zeitraeumen koennen per Canonical auf die
# Themen-URL zeigen (seit 24.09.2026) - solche Doppel-URLs gehoeren nicht in die Sitemap.
CANONICAL_RE = re.compile(r'rel="canonical" href="(?:https?://www\.gaesteliste030\.de)?([^"]+)"')
DATE_IN_PATH_RE = re.compile(r'/(\d{2})-(\d{2})-(\d{2})/')
HREFLANG_ES_RE = re.compile(
    r'hreflang="es"\s+href="(?:https?://www\.gaesteliste030\.de)?'
    r'(/es/berlin/eventos/[a-z0-9-]+/\d{2}-\d{2}-\d{2}/[a-z0-9-]+)"'
)


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if BYPASS_TOKEN:
        req.add_header("X-GL030-Auth", BYPASS_TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            if r.status != 200:
                return ""
            return r.read().decode("utf-8", errors="replace")
    except Exception as e:
        print(f"  WARN {url}: {e}", file=sys.stderr)
        return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Weiterleitungen NICHT folgen - sonst sieht eine 302-URL wie 200 aus."""

    def redirect_request(self, *args, **kwargs):
        return None


_no_redirect_opener = urllib.request.build_opener(_NoRedirect)


def status_of(url: str) -> int:
    """HTTP-Status ohne Redirect-Folgen. 0 = Netzwerkfehler (nicht bewertbar)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if BYPASS_TOKEN:
        req.add_header("X-GL030-Auth", BYPASS_TOKEN)
    try:
        with _no_redirect_opener.open(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        print(f"  WARN Status {url}: {e}", file=sys.stderr)
        return 0


def load_json(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"  WARN {path} unlesbar ({e}) - starte leer.", file=sys.stderr)
        return {}


def save_json(path: str, data: dict):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=0, sort_keys=True)
        f.write("\n")


def themed_year_paths(html: str, min_year: int) -> set:
    """Themen-URLs mit Jahr ab min_year; nur solche, die selbst mit 200 antworten (nicht weiterleiten)."""
    found = set()
    for a, year_a, b, year_b in THEMED_YEAR_RE.findall(html):
        path = a or b
        if int(year_a or year_b) >= min_year and path not in found and status_of(BASE + path) == 200:
            found.add(path)
    return found


def resolve_short_paths(short_paths: set) -> set:
    """Kurz-URLs (/party/...) auf ihre Detail-URL aufloesen; DE und EN aufnehmen, sofern mit 200 erreichbar."""
    resolved = set()
    for short in sorted(short_paths):
        req = urllib.request.Request(BASE + short, headers={"User-Agent": UA})
        if BYPASS_TOKEN:
            req.add_header("X-GL030-Auth", BYPASS_TOKEN)
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                target = r.geturl().replace(BASE, "").split("?")[0]
        except Exception as e:
            print(f"  WARN Kurz-URL {short}: {e}", file=sys.stderr)
            continue
        if not DETAIL_RE.fullmatch(f'href="{target}"'):
            print(f"  Kurz-URL ohne Detailseite: {short} -> {target}")
            continue
        for lang in LANGS:
            path = re.sub(r"^/(?:de|en)/", f"/{lang}/", target)
            if status_of(BASE + path) == 200:
                resolved.add(path)
        time.sleep(0.7)
    print(f"Kurz-URLs: {len(short_paths)} gefunden, {len(resolved)} Detail-URLs")
    return resolved


def update_day_page(state: dict, d: date, event_paths: set) -> set:
    """Zustand der Datumsseiten eines Tages fortschreiben; gibt neue/geaenderte Seiten zurueck."""
    dstr = d.strftime("%d-%m-%y")
    own = sorted(p for p in event_paths if f"/{dstr}/" in p)
    if len(own) < DAY_PAGE_MIN_EVENTS or (d.day, d.month) in DAY_PAGE_SKIP:
        return set()
    digest = hashlib.sha1("\n".join(own).encode("utf-8")).hexdigest()
    changed = set()
    for prefix in DAY_PAGE_PATHS:
        path = prefix + dstr
        if state.get(path, {}).get("h") != digest:
            state[path] = {"h": digest, "d": date.today().isoformat()}
            changed.add(path)
    return changed


def prune_day_pages(state: dict, today: date) -> dict:
    """Nur Seiten behalten, deren Tag nach heute liegt (Event-Seiten stehen ohnehin ab heute drin)."""
    keep = {}
    for path, entry in state.items():
        dd, mm, yy = (int(x) for x in path.rsplit("/", 1)[1].split("-"))
        if date(2000 + yy, mm, dd) > today:
            keep[path] = entry
    return keep


def collect_event_paths(day_state: dict, day_changed: set) -> set:
    paths = set()
    short_paths = set()
    today = date.today()
    for offset in range(DAYS_AHEAD + 1):
        d = today + timedelta(days=offset)
        dstr = d.strftime("%d-%m-%y")
        for lang in LANGS:
            url = f"{BASE}/{lang}/berlin/events/party/{dstr}"
            html = fetch(url)
            found = set(DETAIL_RE.findall(html))
            short_paths |= set(SHORT_RE.findall(html))
            paths |= found
            if lang == "de" and offset > 0:
                day_changed |= update_day_page(day_state, d, found)
            print(f"  {url}: {len(found)} Events")
            time.sleep(1.5)  # hoeflich bleiben
    # Themen-Kategorien ohne Datumsfenster (Audit #3, 03.09.2026)
    for lang, themes in THEMED.items():
        seg = "eventos" if lang == "es" else "events"
        for theme in themes:
            url = f"{BASE}/{lang}/berlin/{seg}/{theme}"
            html = fetch(url)
            found = {a or b for a, b in THEMED_RE.findall(html)}
            # Mehrfach-Clubs: Uebersichtsseite /{theme}/{location} zusaetzlich aufnehmen
            found |= {m.group(1) for m in map(THEMED_MULTI_RE.match, list(found)) if m}
            found |= themed_year_paths(html, today.year)
            short_paths |= set(SHORT_RE.findall(html))
            paths |= found
            print(f"  {url}: {len(found)} Themen-URLs")
            time.sleep(1.5)
    return paths | resolve_short_paths(short_paths)


def in_theme_window(path: str) -> bool:
    m = DATE_IN_PATH_RE.search(path)
    if not m:
        return False
    dd, mm = int(m.group(1)), int(m.group(2))
    return (mm == 10 and dd >= 24) or (mm == 11 and dd <= 2) or (mm == 12 and dd >= 28) or (mm == 1 and dd <= 3)


def drop_themed_duplicates(paths: set) -> set:
    """Detail-URLs im Themen-Fenster, deren Canonical auf eine andere URL zeigt, entfernen."""
    candidates = sorted(p for p in paths if DETAIL_RE.fullmatch(f'href="{p}"') and in_theme_window(p))
    dropped = set()
    for p in candidates[:MAX_DETAIL_FETCHES]:
        html = fetch(BASE + p)
        m = CANONICAL_RE.search(html)
        if m and m.group(1) != p:
            dropped.add(p)
            print(f"  Doppel-URL (Canonical -> {m.group(1)}): {p}")
        time.sleep(0.7)
    print(f"Themen-Doppel-URLs: {len(dropped)} von {len(candidates)} geprueften entfernt")
    return paths - dropped


def resolve_es_paths(de_paths: set, es_map: dict) -> set:
    """ES-Pfade ueber hreflang der DE-Detailseiten; Ergebnisse werden gecacht.
    Fehlschlaege werden NICHT gecacht (naechster Lauf versucht es erneut)."""
    missing = sorted(p for p in de_paths if p not in es_map)
    if missing:
        todo = missing[:MAX_DETAIL_FETCHES]
        print(f"hreflang-Aufloesung: {len(todo)} neue DE-Details "
              f"({len(missing) - len(todo)} zurueckgestellt)")
        for p in todo:
            html = fetch(BASE + p)
            m = HREFLANG_ES_RE.search(html)
            if m:
                es_map[p] = m.group(1)
            else:
                print(f"  WARN kein hreflang-es: {p}", file=sys.stderr)
            time.sleep(0.7)
    # Gecachte Zuordnungen validieren: ES-Slugs aendern sich, wenn eine
    # Uebersetzung nachgezogen oder ein Event umbenannt wird. Ohne Pruefung
    # bleibt eine tote URL dauerhaft in der Sitemap (08.08.2026: 5x 302 + 3x 404,
    # GSC-Meldung "Seite mit Weiterleitung"). Fehlerhafte Eintraege werden neu
    # ueber hreflang aufgeloest; klappt das nicht, fliegt der Eintrag raus,
    # statt eine kaputte URL zu listen.
    cached = sorted(p for p in de_paths if p in es_map)
    revalidated = dropped = 0
    for p in cached:
        st = status_of(BASE + es_map[p])
        if st == 200 or st == 0:  # 0 = Netzwerkfehler: Bestand nicht wegwerfen
            continue
        print(f"  ES-Pfad ungueltig (HTTP {st}): {es_map[p]} - loese neu auf")
        html = fetch(BASE + p)
        m = HREFLANG_ES_RE.search(html)
        if m:
            es_map[p] = m.group(1)
            revalidated += 1
        else:
            es_map.pop(p, None)
            dropped += 1
            print(f"  WARN kein hreflang-es bei Neuaufloesung: {p}",
                  file=sys.stderr)
        time.sleep(0.7)
    if revalidated or dropped:
        print(f"Revalidierung: {revalidated} korrigiert, {dropped} entfernt "
              f"({len(cached)} geprueft)")

    # Nur ES-Pfade zurueckgeben, deren DE-Quelle aktuell in der Sitemap ist
    return {es_map[p] for p in de_paths if p in es_map}


class _MicrodataProps(HTMLParser):
    """Sammelt itemprop-Werte (content/href/src/datetime) NUR innerhalb des ersten Event-Elements der Seite
    (Hauptevent). Die Eventseiten nutzen Microdata (schema.org/DanceEvent); darunter folgen weitere Events
    ("Weitere Events") - die duerfen die Pruefsumme nicht beeinflussen."""
    KEEP = {"eventStatus", "startDate", "endDate", "doorTime", "image", "name", "price", "lowPrice", "priceCurrency",
            "availability", "validFrom", "validThrough", "eventAttendanceMode"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.props = []
        self.has_event = False
        self.depth = 0          # aktuelle Verschachtelungstiefe (ohne void-Elemente)
        self.event_depth = None # Tiefe, auf der das Hauptevent geoeffnet wurde
        self.done = False
        self.skip_depth = None  # Tiefe eines verschachtelten Events, dessen Inhalt ignoriert wird

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        is_event = "Event" in (a.get("itemtype") or "")
        if not self.done and self.event_depth is None and is_event:
            self.has_event = True
            self.event_depth = self.depth
        elif self.event_depth is not None and not self.done and self.skip_depth is None and is_event:
            self.skip_depth = self.depth   # verschachteltes Event ("Weitere Events") komplett ueberspringen
        if self.event_depth is not None and not self.done and self.skip_depth is None:
            prop = a.get("itemprop")
            if prop in self.KEEP:
                val = a.get("content") or a.get("datetime") or a.get("href") or a.get("src")
                if val:
                    self.props.append((prop, val.strip()))
        if tag not in self.VOID:
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.depth -= 1

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        self.depth -= 1
        if self.skip_depth is not None and self.depth <= self.skip_depth:
            self.skip_depth = None
        if self.event_depth is not None and not self.done and self.depth <= self.event_depth:
            self.done = True


def fetch_patient(url: str) -> str:
    """Wie fetch(), aber bei HTTP 429 (Cloudflare-Drosselung) bis zu 3x mit Pause neu versuchen."""
    for wait in (0, 5, 15, 30):
        if wait:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        if BYPASS_TOKEN:
            req.add_header("X-GL030-Auth", BYPASS_TOKEN)
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.read().decode("utf-8", errors="replace") if r.status == 200 else ""
        except urllib.error.HTTPError as e:
            if e.code != 429:
                return ""
        except Exception:
            return ""
    return ""


def fingerprint(path: str):
    """sha1 der Event-Kerndaten (Microdata) oder None (nicht abrufbar / kein Event -> alter Stand bleibt)."""
    time.sleep(0.3)  # 09.10.2026: sanft abrufen - mit 8 Workern drosselte Cloudflare (429) 2/3 der Seiten
    html = fetch_patient(BASE + path)
    if not html:
        return None
    parser = _MicrodataProps()
    try:
        parser.feed(html)
    except Exception:
        return None
    if not parser.has_event or not any(k == "startDate" for k, _ in parser.props):
        return None
    blob = json.dumps(sorted(set(parser.props)), ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def detect_changes(paths: set) -> set:
    """Vergleicht Prueffsummen mit dem Vorlauf; setzt last-changed bei Aenderung. Erster Lauf: nur Bestand anlegen."""
    from concurrent.futures import ThreadPoolExecutor
    old = load_json(FINGERPRINT_FILE)
    last_changed = load_json(LAST_CHANGED_FILE)
    today_str = date.today().isoformat()
    changed = set()
    with ThreadPoolExecutor(max_workers=3) as ex:
        results = dict(zip(sorted(paths), ex.map(fingerprint, sorted(paths))))
    new = {}
    for p in paths:
        fp = results.get(p)
        if fp is None:
            if p in old:
                new[p] = old[p]          # nicht abrufbar -> alten Stand behalten, nichts melden
            continue
        if p in old and old[p] != fp:
            last_changed[p] = today_str
            changed.add(p)
        new[p] = fp
    save_json(FINGERPRINT_FILE, new)
    save_json(LAST_CHANGED_FILE, {p: d for p, d in last_changed.items() if p in paths})
    print(f"Pruefsummen: {len(new)} von {len(paths)} URLs, {len(changed)} substanziell geaendert")
    return changed


def write_sitemap(paths: set, first_seen: dict, day_state: dict) -> None:
    today_str = date.today().isoformat()
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for p in sorted(paths):
        if p not in first_seen:
            first_seen[p] = today_str
        loc = (BASE + p).replace("&", "&amp;")
        lastmod = max(first_seen[p], LAST_CHANGED.get(p, first_seen[p]))
        lines.append(f"  <url><loc>{loc}</loc>"
                     f"<lastmod>{lastmod}</lastmod></url>")
    for p in sorted(day_state):
        lines.append(f"  <url><loc>{BASE + p}</loc><lastmod>{day_state[p]['d']}</lastmod></url>")
    lines.append("</urlset>")
    with open(SITEMAP_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def read_previous_paths() -> set:
    if not os.path.exists(SITEMAP_FILE):
        return set()
    with open(SITEMAP_FILE, encoding="utf-8") as f:
        content = f.read()
    return set(
        m.replace(BASE, "")
        for m in re.findall(r"<loc>([^<]+)</loc>", content)
    )


def ping_indexnow(new_paths: set):
    if not INDEXNOW_KEY:
        print("Kein INDEXNOW_KEY gesetzt - Ping uebersprungen.")
        return
    if not new_paths:
        print("Keine neuen URLs - kein Ping noetig.")
        return
    url_list = [BASE + p for p in sorted(new_paths)][:9500]  # API-Limit 10K
    payload = json.dumps({
        "host": "www.gaesteliste030.de",
        "key": INDEXNOW_KEY,
        "keyLocation": f"{BASE}/{INDEXNOW_KEY}.txt",
        "urlList": url_list,
    }).encode("utf-8")
    req = urllib.request.Request(
        INDEXNOW_ENDPOINT, data=payload,
        headers={"Content-Type": "application/json; charset=utf-8",
                 "User-Agent": UA},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            print(f"IndexNow-Ping: HTTP {r.status} fuer {len(url_list)} URLs")
    except Exception as e:
        print(f"IndexNow-Ping fehlgeschlagen: {e}", file=sys.stderr)


def main():
    print(f"Sammle Events fuer {DAYS_AHEAD + 1} Tage ab {date.today()} ...")
    previous = read_previous_paths()
    day_state = prune_day_pages(load_json(DAY_PAGES_FILE), date.today())
    day_changed = set()
    current = collect_event_paths(day_state, day_changed)
    if not current:
        print("FEHLER: 0 Events gefunden - Sitemap wird NICHT ueberschrieben "
              "(vermutlich Blockierung oder Strukturaenderung).", file=sys.stderr)
        sys.exit(1)

    current = drop_themed_duplicates(current)

    es_map = load_json(ES_MAP_FILE)
    de_paths = {p for p in current if p.startswith("/de/")}
    es_paths = resolve_es_paths(de_paths, es_map)
    print(f"ES-Klasse: {len(es_paths)} URLs "
          f"(Map-Bestand: {len(es_map)} Zuordnungen)")
    current |= es_paths

    first_seen = load_json(FIRST_SEEN_FILE)
    new_paths = current - previous
    try:
        changed = detect_changes(current)
    except Exception as e:
        print(f"  WARN Aenderungserkennung uebersprungen: {e}", file=sys.stderr)
        changed = set()
    LAST_CHANGED.clear()
    LAST_CHANGED.update(load_json(LAST_CHANGED_FILE))
    write_sitemap(current, first_seen, day_state)
    save_json(DAY_PAGES_FILE, day_state)
    # first_seen auf aktuellen Bestand beschneiden (haelt die Datei klein)
    first_seen = {p: d for p, d in first_seen.items() if p in current}
    save_json(FIRST_SEEN_FILE, first_seen)
    # es_map ebenfalls beschneiden: nur DE-Pfade der letzten Sitemap behalten
    es_map = {p: v for p, v in es_map.items() if p in current}
    save_json(ES_MAP_FILE, es_map)

    print(f"Datumsseiten: {len(day_state)} in der Sitemap, {len(day_changed)} neu oder geaendert")
    print(f"Sitemap geschrieben: {len(current)} URLs "
          f"({len(new_paths)} neu gegenueber Vorlauf)")
    ping_indexnow(new_paths | changed | day_changed)


LAST_CHANGED = {}

if __name__ == "__main__":
    main()
