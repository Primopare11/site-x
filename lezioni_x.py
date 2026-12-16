#!/usr/bin/env python3
"""Lezioni → post per X (via Buffer).

Legge il feed JSON del sito (o la sitemap), trova le lezioni nuove, scarica la GIF di anteprima, la converte in MP4 e prepara il testo del post.
Non pubblica niente: scrive in `uscita/` (testo e titolo della issue) e il video in `video/`.
Uso:  python3 lezioni_x.py            giro normale (la prima volta segna tutto come già visto e si ferma)
      python3 lezioni_x.py --prova    non scrive lo stato: mostra cosa farebbe
"""
import argparse, html, json, os, random, re, subprocess, sys, urllib.error, urllib.request, xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin, urlparse

RADICE = Path(__file__).parent
STATO = RADICE / "stato" / "visti.json"
# Lo script si presenta con il suo nome: chi gestisce il sito può riconoscerlo e autorizzarlo.
# Se il sito vuole anche una chiave, si mette nella variabile d'ambiente LEZIONI_X_CHIAVE (su GitHub: Settings → Secrets) e viaggia nell'intestazione «X-Lezioni-Chiave».
UA = {"User-Agent": os.environ.get("LEZIONI_X_AGENTE", "lezioni-x/1.0")}
if os.environ.get("LEZIONI_X_CHIAVE"): UA["X-Lezioni-Chiave"] = os.environ["LEZIONI_X_CHIAVE"]

def scarica(url, binario=False, limite=60 * 1024 * 1024):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
            dati = r.read(limite + 1)
    except urllib.error.HTTPError as e:
        sys.exit(f"Il sito ha risposto {e.code} a {url}.\n" + ("Il sito rifiuta le richieste automatiche: serve che chi lo gestisce autorizzi «" + UA["User-Agent"] + "» (vedi LEGGIMI.md)." if e.code in (401, 403) else "Controlla l'indirizzo."))
    if len(dati) > limite: raise ValueError(f"file troppo grande: {url}")
    return dati if binario else dati.decode("utf-8", "replace")

def indirizzi_sitemap(url, profondita=0):
    radice = ET.fromstring(scarica(url, binario=True))
    voci = [e.text.strip() for e in radice.iter() if e.tag.endswith("}loc") and e.text]
    if radice.tag.endswith("sitemapindex") and profondita < 2:      # una sitemap di sitemap: si scende
        return [u for v in voci for u in indirizzi_sitemap(v, profondita + 1)]
    return voci

def sitemap_urls(cfg):
    return [u for u in indirizzi_sitemap(cfg["sitemap_url"]) if cfg["filtro_lezioni"] in u] if cfg.get("sitemap_url") else []

def meta(pagina, nome):
    for m in re.finditer(r"<meta\b[^>]*>", pagina, re.I):
        t = m.group(0)
        if re.search(r'(?:property|name)\s*=\s*["\']%s["\']' % re.escape(nome), t, re.I):
            c = re.search(r'content\s*=\s*["\']([^"\']*)["\']', t, re.I)
            if c: return html.unescape(c.group(1)).strip()
    return ""

def leggi_pagina(url):
    p = scarica(url)
    titolo = meta(p, "og:title") or (re.search(r"<h1[^>]*>(.*?)</h1>", p, re.I | re.S) or re.search(r"<title>(.*?)</title>", p, re.I | re.S)).group(1)
    titolo = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", titolo))).strip()
    gif = next((urljoin(url, g) for g in re.findall(r'["\(\s]([^"\'()\s]+\.gif)(?:\?[^"\'()\s]*)?', p, re.I)), "")
    gif = gif or meta(p, "og:image")
    return {"url": url, "titolo": titolo, "descrizione": meta(p, "og:description") or meta(p, "description"), "gif": urljoin(url, gif) if gif else ""}

def leggi_feed(url):
    """Feed JSON del sito (più recenti per primi) → lista di lezioni nello stesso formato di leggi_pagina()."""
    return [{"url": x["update_link"], "titolo": re.sub(r"\s+", " ", html.unescape(x["update_name"])).strip(),
             "descrizione": x.get("update_description", ""), "gif": x.get("update_previewimage", "")} for x in json.loads(scarica(url))]

def componi_testo(l, cfg):
    tag = " ".join(cfg.get("hashtag", []))
    fisso = f"\n\n{cfg.get('frase_finale', '').strip()} {l['url']}\n\n{tag}".strip()
    spazio = 280 - (len(fisso) - len(l["url"]) + 23)             # su X ogni indirizzo conta 23 caratteri
    t = l["titolo"]
    if len(t) > spazio: t = t[: max(spazio - 1, 0)].rstrip() + "…"
    return f"{t}\n\n{cfg.get('frase_finale', '').strip()} {l['url']}\n\n{tag}".strip()

def converti(gif_bytes, destinazione, tetto_mb, ingrandisci=False):
    tmp = destinazione.with_suffix(".gif"); tmp.write_bytes(gif_bytes)
    try:
        # qualità più alta che sta nel tetto: prova dal CRF più basso (migliore) e si ferma al primo MP4 abbastanza leggero
        for crf in (10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 33, 36):
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp), "-movflags", "+faststart", "-pix_fmt", "yuv420p",
                            "-vf", "scale=iw*2:ih*2:flags=lanczos" if ingrandisci else "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-preset", "slow", "-crf", str(crf), "-an", str(destinazione)], check=True)
            if destinazione.stat().st_size / 1024 / 1024 <= tetto_mb: break
        print(f"  CRF {crf}")
    finally: tmp.unlink(missing_ok=True)
    mb = destinazione.stat().st_size / 1024 / 1024
    if mb > tetto_mb: print(f"  attenzione: l'MP4 pesa {mb:.1f} MB, oltre il tetto di {tetto_mb} MB", file=sys.stderr)
    return mb

def fermo(dati):
    """True se l'anteprima è un'immagine fissa (JPG, PNG o GIF di un solo fotogramma): va pubblicata come immagine, non come video."""
    r = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", "-"], input=dati, capture_output=True, check=True)
    return r.stdout.strip() == b"1"

def salva_immagine(dati, destinazione, ingrandisci=False):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", "-", "-frames:v", "1", "-vf", "scale=iw*2:ih*2:flags=lanczos" if ingrandisci else "null", "-q:v", "2", str(destinazione)], input=dati, check=True)

def nome_sicuro(url):
    # l'ultimo pezzo dell'indirizzo (lo «slug») è unico per ogni video; si tiene l'inizio, non la fine
    pezzi = [x for x in urlparse(url).path.split("/") if x]
    return re.sub(r"[^a-z0-9]+", "-", (pezzi[-1] if pezzi else "").lower()).strip("-")[:100] or "lezione"

def link_video(file):
    repo = os.environ.get("GITHUB_REPOSITORY")                    # su GitHub Actions: «utente/repository»
    if repo: return f"https://github.com/{repo}/raw/main/video/{file}"   # scarica il file direttamente
    return f"`video/{file}`"

def buffer_api(token, query, variabili=None):
    req = urllib.request.Request("https://api.buffer.com", json.dumps({"query": query, "variables": variabili or {}}).encode(),
                                 {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try: return json.load(urllib.request.urlopen(req, timeout=60))
    except urllib.error.HTTPError as e: return {"errors": e.read().decode()[:500]}

def post_in_coda(token):
    """Quanti post programmati ci sono in Buffer in tutta l'organizzazione (il limite del piano gratuito è condiviso dai due canali). None se non riesce a contarli."""
    try:
        org = buffer_api(token, "{ account { organizations { id } } }")["data"]["account"]["organizations"]
        totale = 0
        for o in org:
            r = buffer_api(token, "query($i: PostsInput!) { posts(input: $i, first: 100) { edges { node { id } } } }",
                           {"i": {"organizationId": o["id"], "filter": {"status": ["scheduled"]}}})
            totale += len(r["data"]["posts"]["edges"])
        return totale
    except Exception as e:
        print(f"  conteggio coda non riuscito: {e}", file=sys.stderr); return None

def diagnosi_buffer():
    """Stampa i campi dell'API di Buffer e il conteggio dei post in coda: serve a correggere post_in_coda() se lo schema è diverso."""
    token = os.environ.get("BUFFER_TOKEN") or sys.exit("Serve BUFFER_TOKEN.")
    print(json.dumps(buffer_api(token, "{ __schema { queryType { fields { name args { name type { name kind } } } } } }"), indent=1)[:6000])
    print("Post in coda:", post_in_coda(token))

def manda_a_buffer():
    """Crea in Buffer un post in coda (negli slot dello schedule, non bozza; per le bozze: saveToDraft True) per ogni uscita/*.json. Serve BUFFER_TOKEN e BUFFER_CHANNEL_ID; il video deve avere un indirizzo pubblico (VIDEO_URL_BASE)."""
    token, canale = os.environ.get("BUFFER_TOKEN"), os.environ.get("BUFFER_CHANNEL_ID")
    if not (token and canale): print("Buffer non configurato (BUFFER_TOKEN, BUFFER_CHANNEL_ID): salto."); return
    q = """mutation($i: CreatePostInput!) { createPost(input: $i) { ... on PostActionSuccess { post { id } } ... on MutationError { message } } }"""
    for f in sorted((RADICE / "uscita").glob("*.json")):
        d = json.loads(f.read_text())
        i = {"text": d["testo"], "channelId": canale, "schedulingType": "automatic", "mode": "addToQueue", "saveToDraft": False}
        if d["media"]: i["assets"] = [{d["tipo"]: {"url": d["media"]}}]
        req = urllib.request.Request("https://api.buffer.com", json.dumps({"query": q, "variables": {"i": i}}).encode(),
                                     {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try: r = json.load(urllib.request.urlopen(req, timeout=60))
        except urllib.error.HTTPError as e: r = {"errors": e.read().decode()[:300]}
        print(f.stem, "→", r)

def prepara(u, l, cfg):
    testo = componi_testo(l, cfg); nome = nome_sicuro(u); avviso = ""; tipo = "video"; file = f"{nome}.mp4"
    if l["gif"]:
        tetto = cfg.get("peso_massimo_mb_mp4", 15); ingrandisci = cfg.get("raddoppia_risoluzione", False)
        dati = scarica(l["gif"], binario=True, limite=60 * 1024 * 1024)
        if fermo(dati):
            tipo = "image"; file = f"{nome}.jpg"
            salva_immagine(dati, RADICE / "video" / file, ingrandisci); print("  immagine fissa → JPG")
        else:
            mb = converti(dati, RADICE / "video" / file, tetto, ingrandisci); print(f"  MP4 {mb:.1f} MB")
            if mb > tetto: avviso = f"\n\n⚠️ L'MP4 pesa {mb:.1f} MB, oltre il limite di {tetto} MB di Buffer: va ridotto prima di caricarlo."
    else: avviso = "\n\n⚠️ Non ho trovato la GIF di anteprima in questa pagina: il video va aggiunto a mano."
    (RADICE / "uscita" / f"{nome}.titolo.txt").write_text(f"Nuova lezione: {l['titolo']}"[:200])
    (RADICE / "uscita" / f"{nome}.md").write_text(
        f"Testo del post (copialo in Buffer):\n\n```\n{testo}\n```\n\n{'Immagine' if tipo == 'image' else 'Video'}: {link_video(file)}{avviso}\n\nPagina: {u}\n")
    (RADICE / "uscita" / f"{nome}.json").write_text(json.dumps({"testo": testo, "tipo": tipo, "media": f"{os.environ.get('VIDEO_URL_BASE', '').rstrip('/')}/{file}" if os.environ.get("VIDEO_URL_BASE") and l["gif"] else ""}))
    print("  testo:", testo.replace("\n", " | "))

def archivio(cfg, tutte, feed_urls, preparati, prova):
    """Riempie i posti liberi della coda con video vecchi (mai ripubblicati), lasciando `riserva` posti ai nuovi. Non fa nulla se non riesce a contare la coda."""
    ar = cfg.get("archivio", {})
    if not ar.get("attivo"): return
    token = os.environ.get("BUFFER_TOKEN")
    if not token: print("Archivio: serve BUFFER_TOKEN per contare la coda, salto."); return
    in_coda = post_in_coda(token)
    if in_coda is None: print("Archivio: non riesco a contare la coda, salto."); return
    liberi = ar.get("max_coda", 10) - ar.get("riserva", 2) - in_coda - preparati
    print(f"Archivio: {in_coda} post in coda, {preparati} nuovi appena preparati, {max(liberi, 0)} posti per i vecchi.")
    if liberi <= 0: return
    usati_f = RADICE / "stato" / "archivio.json"
    usati = set(json.loads(usati_f.read_text())) if usati_f.exists() else set()
    candidati = [u for u in tutte if u not in usati and u not in feed_urls]
    random.shuffle(candidati)
    for u in candidati[: min(liberi, ar.get("max_per_giro", 2))]:
        print("→ (archivio)", u)
        try: prepara(u, leggi_pagina(u), cfg); usati.add(u)
        except Exception as e: print(f"  ERRORE su {u}: {e}", file=sys.stderr)
    if not prova: usati_f.write_text(json.dumps(sorted(usati), indent=1))

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--prova", action="store_true"); ap.add_argument("--ultime", type=int, default=0, help="tratta come nuove le ultime N lezioni della sitemap, anche se già viste"); ap.add_argument("--diagnosi", action="store_true", help="stampa lo schema dell'API di Buffer e il conteggio della coda"); ap.add_argument("--buffer", action="store_true", help="manda a Buffer (bozza) le lezioni preparate in uscita/"); ap.add_argument("--config", default=str(RADICE / "config.json"))
    a = ap.parse_args(); cfg = json.loads(Path(a.config).read_text())
    if a.diagnosi: return diagnosi_buffer()
    if a.buffer: return manda_a_buffer()
    feed = leggi_feed(cfg["feed_url"]) if cfg.get("feed_url") else None   # con il feed non serve né la sitemap né la lettura delle pagine
    if feed is None and ("INSERISCI" in cfg["sitemap_url"] or "INSERISCI" in cfg["filtro_lezioni"]):
        sys.exit("Compila prima config.json: indirizzo della sitemap e filtro delle lezioni.")
    tutte = [l["url"] for l in feed] if feed is not None else [u for u in indirizzi_sitemap(cfg["sitemap_url"]) if cfg["filtro_lezioni"] in u]
    if not tutte: sys.exit("Nessuna lezione trovata: controlla feed_url (o sitemap_url e filtro_lezioni).")
    visti = set(json.loads(STATO.read_text())) if STATO.exists() else None
    if visti is None:
        print(f"Prima esecuzione: {len(tutte)} lezioni segnate come già viste, nessun post preparato.")
        if not a.prova: STATO.write_text(json.dumps(sorted(tutte), indent=1));
        return
    if feed is not None:   # il feed ha le più recenti per prime: si pubblica dalla più vecchia alla più nuova
        per_url = {l["url"]: l for l in feed}
        nuove = list(reversed(tutte[:a.ultime])) if a.ultime else [u for u in reversed(tutte) if u not in visti][: cfg.get("max_nuove_per_giro", 5)]
    else:
        per_url = {}
        nuove = tutte[-a.ultime:] if a.ultime else [u for u in tutte if u not in visti][: cfg.get("max_nuove_per_giro", 5)]
    print(f"{len(tutte)} lezioni in sitemap, {len(nuove)} nuove.")
    (RADICE / "uscita").mkdir(exist_ok=True)
    for u in nuove:
        print("→", u)
        try: prepara(u, per_url.get(u) or leggi_pagina(u), cfg); visti.add(u)
        except Exception as e: print(f"  ERRORE su {u}: {e}", file=sys.stderr)     # resta non vista: si riprova al giro dopo
    if not a.prova: STATO.write_text(json.dumps(sorted(visti), indent=1))
    if not a.ultime: archivio(cfg, tutte if feed is None else sitemap_urls(cfg), {l['url'] for l in feed} if feed else set(), len(nuove), a.prova)

if __name__ == "__main__": main()
