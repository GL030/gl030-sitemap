"""KI-Panel (09.10.2026, Brief "kein einheitliches AI-Ranking"): misst je Absichtsgruppe, ob ChatGPT (OpenAI-API mit
Websuche, Standort Berlin) Gaesteliste030 nennt und gaesteliste030.de zitiert, und welche Drittquellen es zitiert.
Woechentlich REPEATS Durchlaeufe je Prompt (Antworten schwanken stark - Einzelabfragen sind wertlos).
Erfolgskriterium (Brief): Verbesserung erst gelten lassen, wenn sie 3 Wochen in >= 2 Gruppen haelt.
Perplexity/Gemini folgen spaeter (eigene Funktionen ergaenzen)."""
import collections, datetime, json, os, re, sys, time, urllib.parse, urllib.request

KEY = os.environ.get("OPENAI_API_KEY", "").strip()
REPEATS = int(os.environ.get("REPEATS", "5"))
MODELS = [m for m in os.environ.get("MODELS", "gpt-4.1-mini,gpt-4o-mini").split(",") if m]
TOOLS = ["web_search", "web_search_preview"]
BRAND_RE = re.compile(r"g(ä|ae)steliste\s?030|gl030", re.I)
OUT_DIR = "reports/ki-panel"
# 01.01.2027 (Robert: GL030 ist Gaesteliste UND Tickets): Gruppe "tickets" kam neu dazu. Die Gesamtquote ("Kern")
# zaehlt weiter nur die 24 Fragen seit 12.10.2026, sonst waere die Zeitreihe nicht mehr vergleichbar.
NEW_GROUPS = {"tickets"}


def call(model, tool, prompt):
    body = {"model": model, "input": prompt,
            "tools": [{"type": tool, "user_location": {"type": "approximate", "country": "DE", "city": "Berlin"}}]}
    req = urllib.request.Request("https://api.openai.com/v1/responses", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def parse(resp):
    text, urls = [], []
    for item in resp.get("output", []):
        for c in item.get("content", []) or []:
            if c.get("type") == "output_text":
                text.append(c.get("text", ""))
                for a in c.get("annotations", []) or []:
                    if a.get("type") == "url_citation" and a.get("url"):
                        urls.append(a["url"])
    t = "\n".join(text)
    urls += re.findall(r"https?://[^\s)\]>\"']+", t)
    clean = []
    for u in urls:
        if "://" not in u:
            continue
        pr = urllib.parse.urlparse(u)
        q = urllib.parse.urlencode([(k, v) for k, v in urllib.parse.parse_qsl(pr.query) if not k.startswith("utm_")])
        clean.append(urllib.parse.urlunparse(pr._replace(query=q, fragment="")).rstrip("/"))
    clean = sorted(set(clean))
    domains = sorted({urllib.parse.urlparse(u).netloc.lower().removeprefix("www.") for u in clean})
    return t, domains, clean


def summary(name, sub):
    """Eine Zeile je Fragenblock: Zitatquote von uns, zum Vergleich friendslist.de."""
    n = len(sub)
    if not n:
        return f"- {name}: keine Antworten"
    c = sum(r["cited"] for r in sub)
    f = sum("friendslist.de" in r["domains"] for r in sub)
    return f"- {name}: gaesteliste030.de in {c} von {n} ({100 * c / n:.0f} %), friendslist.de in {f} ({100 * f / n:.0f} %)"


def main():
    if not KEY:
        print("OPENAI_API_KEY fehlt", file=sys.stderr); sys.exit(1)
    prompts = json.load(open("tools/ki_panel_prompts.json", encoding="utf-8"))
    # Modell + Werkzeug einmal ermitteln (erstes, das antwortet)
    combo = None
    for m in MODELS:
        for t in TOOLS:
            try:
                call(m, t, "Berlin"); combo = (m, t); break
            except urllib.error.HTTPError as e:
                print(f"  {m}/{t}: HTTP {e.code} {e.read()[:200]!r}", file=sys.stderr)
        if combo: break
    if not combo:
        print("Kein Modell/Werkzeug nutzbar - Schluessel/Guthaben pruefen", file=sys.stderr); sys.exit(2)
    print("Nutze", combo)
    rows = []
    for group, langs in prompts.items():
        for lang, plist in langs.items():
            for p in plist:
                for i in range(REPEATS):
                    try:
                        t, doms, urls = parse(call(combo[0], combo[1], p))
                        rows.append({"group": group, "lang": lang, "prompt": p, "run": i + 1,
                                     "mention": bool(BRAND_RE.search(t)), "cited": "gaesteliste030.de" in doms,
                                     "domains": doms, "urls": urls,
                                     "ours": [u for u in urls if "gaesteliste030.de" in u],
                                     "chars": len(t), "text": t[:2500]})
                    except Exception as e:
                        rows.append({"group": group, "lang": lang, "prompt": p, "run": i + 1, "error": str(e)[:200]})
                    time.sleep(1)
    day = datetime.date.today().isoformat()
    os.makedirs(OUT_DIR, exist_ok=True)
    json.dump({"date": day, "system": "chatgpt", "model": combo[0], "tool": combo[1], "repeats": REPEATS, "rows": rows},
              open(f"{OUT_DIR}/{day}-chatgpt.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    ok = [r for r in rows if "error" not in r]
    lines = [f"# KI-Panel ChatGPT – {day}", "", f"Modell {combo[0]} mit {combo[1]}, {REPEATS} Durchläufe je Prompt, "
             f"{len(ok)} Antworten, {len(rows) - len(ok)} Fehler.", "",
             summary("Kern (24 Fragen seit 12.10.2026)", [r for r in ok if r["group"] not in NEW_GROUPS]),
             summary("Tickets (6 Fragen seit 01/2027)", [r for r in ok if r["group"] == "tickets"]), "",
             "| Gruppe | Sprache | Antworten | Nennung GL030 | Zitat gaesteliste030.de |", "|---|---|---|---|---|"]
    for group in prompts:
        for lang in ("de", "en"):
            sub = [r for r in ok if r["group"] == group and r["lang"] == lang]
            if sub:
                m = sum(r["mention"] for r in sub); c = sum(r["cited"] for r in sub)
                lines.append(f"| {group} | {lang} | {len(sub)} | {m} ({100 * m / len(sub):.0f} %) | {c} ({100 * c / len(sub):.0f} %) |")
    dom = collections.Counter(d for r in ok for d in r["domains"])
    lines += ["", "## Häufigste zitierte Domains", ""] + [f"- {d}: {n}" for d, n in dom.most_common(15)]
    ours = collections.Counter(u for r in ok for u in r.get("ours", []))
    rivals = collections.Counter(u for r in ok for u in r.get("urls", []) if "gaesteliste030.de" not in u)
    lines += ["", "## Unsere zitierten Seiten", ""] + [f"- {u} ({n}×)" for u, n in ours.most_common(15)]
    lines += ["", "## Konkurrenz-Seiten (meistzitiert)", ""] + [f"- {u} ({n}×)" for u, n in rivals.most_common(15)]
    open(f"{OUT_DIR}/latest.md", "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
