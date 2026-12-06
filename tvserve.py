#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Serveur TV minimal : une liste de chaînes gratuites testée et publiée.

Une seule source (chaines.source.json) ; trois sorties servies sur le LAN :
  /chaines.m3u   -> VLC / TCL
  /chaines.json  -> appli Samsung « Ambiance Salon »
  /epg.xml       -> guide XMLTV filtré
  /etat.json     -> santé des chaînes (debug)

Toutes les 6 h, chaque flux est sondé avec ffprobe (H.264/HEVC + AAC = OK).
Une chaîne KO deux fois de suite sort des listes ; elle revient au premier OK.

Aucune dépendance : Python 3 stdlib + ffprobe. Configuration par variables
d'environnement (voir README.md). Aucune donnée personnelle n'est envoyée.
"""

import copy
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))


def env(nom, defaut):
    return os.environ.get(nom, defaut)


PORT = int(env("TV_PORT", "8090"))
BIND = env("TV_BIND", "0.0.0.0")
SOURCE = os.path.abspath(env("TV_SOURCE", os.path.join(BASE, "chaines.source.json")))
DATA = os.path.abspath(env("TV_DATA", os.path.join(BASE, "data")))
PROBE_TIMEOUT = float(env("TV_PROBE_TIMEOUT", "25"))
PROBE_WORKERS = int(env("TV_PROBE_WORKERS", "4"))
INTERVAL = int(env("TV_INTERVAL", "21600"))          # 6 h
EPG_INTERVAL = int(env("TV_EPG_INTERVAL", "86400"))  # 24 h
KO_SEUIL = max(1, int(env("TV_KO_SEUIL", "2")))
EPG_TIMEOUT = float(env("TV_EPG_TIMEOUT", "90"))
EPG_SOURCES = [u.strip() for u in env(
    "TV_EPG_SOURCES",
    "https://epg.pw/xmltv/epg_FR.xml,https://broadcastatlas.com/guide.xml",
).split(",") if u.strip()]


def ip_lan():
    """IP du LAN sans envoyer de paquet (connect UDP = juste un choix de route)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


PUBLIC_URL = env("TV_PUBLIC_URL", "").rstrip("/") or "http://%s:%d" % (ip_lan(), PORT)

ARRET = threading.Event()
VERROU = threading.RLock()
ETAT = {
    "mis_a_jour": None,
    "dernier_test": None,
    "en_cours": False,
    "seuil_ko": KO_SEUIL,
    "chaines": {},
}
SERVEUR = None


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


# --------------------------------------------------------------------------- #
# Noms de chaînes
# --------------------------------------------------------------------------- #
def sans_accents(texte):
    return "".join(c for c in unicodedata.normalize("NFKD", texte) if not unicodedata.combining(c))


def normaliser(texte):
    """Forme compacte pour comparer « Science & Vie TV » et « Science et Vie TV »."""
    t = sans_accents(texte or "").lower().replace("&", " et ")
    t = re.sub(r"\([^)]*\)", " ", t)
    t = re.sub(r"[\u2013\u2014]", " ", t)
    t = re.sub(r"\b(hd|uhd|4k|tv|channel|chaine)\b", " ", t)
    return re.sub(r"[^a-z0-9]+", "", t)


def slugifier(texte):
    s = re.sub(r"[^a-z0-9]+", "-", sans_accents(texte).lower()).strip("-")
    return s or "chaine"


# --------------------------------------------------------------------------- #
# Source et état
# --------------------------------------------------------------------------- #
def charger_source():
    with open(SOURCE, encoding="utf-8") as f:
        brut = json.load(f)
    vus = set()
    chaines = []
    for c in brut:
        if not c.get("nom") or not c.get("url"):
            continue
        base = slugifier(c["nom"])
        slug, n = base, 2
        while slug in vus:
            slug = "%s-%d" % (base, n)
            n += 1
        vus.add(slug)
        c["slug"] = slug
        chaines.append(c)
    return chaines


def charger_etat():
    p = os.path.join(DATA, "etat.json")
    if not os.path.exists(p):
        return
    try:
        with open(p, encoding="utf-8") as f:
            ancien = json.load(f)
        if isinstance(ancien.get("chaines"), dict):
            ETAT.update({k: ancien.get(k) for k in ("mis_a_jour", "dernier_test", "chaines")})
    except (ValueError, OSError) as e:
        log("état illisible, on repart à zéro :", e)


def ecrire_atomique(chemin, texte):
    tmp = chemin + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(texte)
    os.replace(tmp, chemin)


def ecrire_etat():
    ecrire_atomique(os.path.join(DATA, "etat.json"),
                    json.dumps(ETAT, ensure_ascii=False, indent=1) + "\n")


def chaine_active(slug):
    e = ETAT["chaines"].get(slug)
    return True if e is None else e.get("echecs", 0) < KO_SEUIL


def ecrire_sorties(chaines):
    # « garder » : flux réservé à certains pays (le testeur ne le voit pas) ; la TV juge elle-même.
    actives = [c for c in chaines if c.get("garder") or chaine_active(c["slug"])]
    with VERROU:
        # JSON au format attendu par l'appli Samsung : nom, groupe, url.
        json_sortie = []
        for c in actives:
            o = {"nom": c["nom"], "groupe": c.get("groupe", ""), "url": c["url"]}
            if c.get("logo"):
                o["logo"] = c["logo"]
            json_sortie.append(o)
        ecrire_atomique(os.path.join(DATA, "chaines.json"),
                        json.dumps(json_sortie, ensure_ascii=False, indent=1) + "\n")
        # M3U pour VLC / TCL.
        lignes = ["#EXTM3U"]
        for c in actives:
            attrs = 'tvg-id="%s" group-title="%s"' % (c["slug"], c.get("groupe", ""))
            if c.get("logo"):
                attrs += ' tvg-logo="%s"' % c["logo"]
            lignes.append("#EXTINF:-1 %s,%s" % (attrs, c["nom"]))
            lignes.append(c["url"])
        ecrire_atomique(os.path.join(DATA, "chaines.m3u"), "\n".join(lignes) + "\n")
    return len(actives)


# --------------------------------------------------------------------------- #
# Test des flux (même logique que ../tv-direct/tester-chaines.sh)
# --------------------------------------------------------------------------- #
def sonder(chaine):
    url = chaine["url"]
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height",
             "-of", "csv=p=0", url],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=PROBE_TIMEOUT, text=True,
        )
        lignes = [l.strip() for l in r.stdout.splitlines() if l.strip()]
    except (subprocess.TimeoutExpired, OSError):
        return {"ok": False, "hauteur": "", "codecs": ""}

    videos, audios, hauteur = set(), set(), 0
    for ligne in lignes:
        parts = ligne.split(",")
        codec = parts[0].strip()
        if codec in ("h264", "hevc"):
            videos.add(codec)
        elif codec == "aac":
            audios.add(codec)
        if len(parts) >= 3 and parts[2].strip().isdigit():
            hauteur = max(hauteur, int(parts[2]))
    return {
        "ok": bool(videos) and bool(audios),
        "hauteur": ("%dp" % hauteur) if hauteur else "",
        "codecs": "/".join(sorted(videos | audios)),
    }


def passe_test(chaines):
    with VERROU:
        ETAT["en_cours"] = True
    resultats = {}
    with ThreadPoolExecutor(max_workers=max(1, PROBE_WORKERS)) as ex:
        for slug, res in ex.map(lambda c: (c["slug"], sonder(c)), chaines):
            resultats[slug] = res

    with VERROU:
        for c in chaines:
            res = resultats.get(c["slug"])
            if res is None:
                continue
            ancien = ETAT["chaines"].get(c["slug"], {})
            if res["ok"]:
                echecs, statut = 0, "ok"
            else:
                echecs = ancien.get("echecs", 0) + 1
                if ancien.get("statut", "inconnu") == "inconnu":
                    echecs = KO_SEUIL  # première mesure : on retire tout de suite
                statut = "ko"
            ETAT["chaines"][c["slug"]] = {
                "nom": c["nom"],
                "groupe": c.get("groupe", ""),
                "url": c["url"],
                "statut": statut,
                "echecs": echecs,
                "actif": echecs < KO_SEUIL,
                "hauteur": res["hauteur"],
                "codecs": res["codecs"],
                "dernier": int(time.time()),
            }
        ETAT["dernier_test"] = int(time.time())
        ETAT["mis_a_jour"] = int(time.time())
        ETAT["en_cours"] = False
        ecrire_etat()
        n = ecrire_sorties(chaines)
    ok = sum(1 for e in ETAT["chaines"].values() if e.get("statut") == "ok")
    log("test terminé : %d OK, %d actives, %d testées" % (ok, n, len(chaines)))


def boucle_test():
    while not ARRET.is_set():
        try:
            passe_test(charger_source())
        except Exception as e:  # noqa: BLE001 - le service ne doit pas mourir
            log("test : erreur", repr(e))
        ARRET.wait(INTERVAL)


# --------------------------------------------------------------------------- #
# EPG : télécharge des XMLTV, garde nos chaînes, réécrit les identifiants
# --------------------------------------------------------------------------- #
def telecharger(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "tvserve/1.0 (+maison)",
        "Accept-Encoding": "identity",
    })
    with urllib.request.urlopen(req, timeout=EPG_TIMEOUT) as r:
        return r.read()


def trouver_source(cible, noms):
    """noms : forme normalisée -> identifiant de chaîne dans le XMLTV source."""
    n = normaliser(cible)
    if not n:
        return None
    if n in noms:
        return noms[n]
    meilleur, score = None, 0.0
    for k, cid in noms.items():
        if not k:
            continue
        court, long = (len(n), len(k)) if len(n) <= len(k) else (len(k), len(n))
        if long == 0 or court / long < 0.75:
            continue
        r = SequenceMatcher(None, n, k).ratio()
        if r > score:
            meilleur, score = cid, r
    return meilleur if score >= 0.88 else None


def canaux_xmltv(donnees):
    noms = {}
    for _, elem in ET.iterparse(io.BytesIO(donnees), events=("end",)):
        if elem.tag == "channel":
            cid = elem.get("id")
            for dn in elem.findall("display-name"):
                n = normaliser(dn.text or "")
                if n:
                    noms.setdefault(n, cid)
            elem.clear()
    return noms


def programmes_xmltv(donnees, par_id):
    sortie = []
    for _, elem in ET.iterparse(io.BytesIO(donnees), events=("end",)):
        if elem.tag == "programme":
            for slug in par_id.get(elem.get("channel"), ()):
                q = copy.deepcopy(elem)
                q.set("channel", slug)
                sortie.append(q)
            elem.clear()
    return sortie


def ecrire_epg(chaines, programmes):
    racine = ET.Element("tv", {
        "generator-info-name": "tvserve",
        "generator-info-url": PUBLIC_URL,
    })
    for c in chaines:
        ch = ET.SubElement(racine, "channel", {"id": c["slug"]})
        ET.SubElement(ch, "display-name", {"lang": c.get("langue", "fr")}).text = c["nom"]
        if c.get("logo"):
            ET.SubElement(ch, "icon", {"src": c["logo"]})
    programmes.sort(key=lambda e: (e.get("channel", ""), e.get("start", "")))
    for p in programmes:
        racine.append(p)
    try:
        ET.indent(racine, space=" ")
    except AttributeError:  # Python < 3.9
        pass
    texte = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(racine, encoding="unicode") + "\n"
    ecrire_atomique(os.path.join(DATA, "epg.xml"), texte)


def dedupliquer(programmes):
    vus, uniques = set(), []
    for p in programmes:
        cle = (p.get("channel"), p.get("start"), p.get("stop"))
        if cle not in vus:
            vus.add(cle)
            uniques.append(p)
    return uniques


def construire_epg(chaines):
    if not EPG_SOURCES:
        ecrire_epg(chaines, [])
        return 0
    cumul, reussis, deja = [], 0, set()
    for url in EPG_SOURCES:
        try:
            donnees = telecharger(url)
            noms = canaux_xmltv(donnees)
        except Exception as e:  # noqa: BLE001
            log("epg : %s injoignable (%r)" % (url, e))
            continue
        # La première source qui connaît une chaîne gagne : pas de doublons
        # ni de guide étranger (ex. Nickelodeon australien) en surimpression.
        affect = {}
        for c in chaines:
            if c["slug"] in deja or c.get("sans_epg"):
                continue
            cid = trouver_source(c.get("epg") or c["nom"], noms)
            if cid:
                affect[c["slug"]] = cid
        # Table propre à cette source : les identifiants de deux XMLTV
        # différents ne doivent jamais se mélanger.
        par_id = {}
        for slug, cid in affect.items():
            par_id.setdefault(cid, []).append(slug)
        try:
            programmes = programmes_xmltv(donnees, par_id)
        except ET.ParseError as e:
            log("epg : XML invalide pour %s (%r)" % (url, e))
            continue
        reussis += 1
        deja.update(affect)
        cumul.extend(programmes)
        log("epg : %s -> %d chaînes, %d programmes" % (url, len(affect), len(programmes)))
        # On publie tout de suite : si la source suivante est lente, le guide
        # déjà téléchargé est disponible.
        ecrire_epg(chaines, dedupliquer(cumul))
    if reussis == 0:
        if not os.path.exists(os.path.join(DATA, "epg.xml")):
            ecrire_epg(chaines, [])
        return 0
    return len(dedupliquer(cumul))


def boucle_epg():
    while not ARRET.is_set():
        try:
            n = construire_epg(charger_source())
            if n:
                log("epg publié : %d programmes" % n)
        except Exception as e:  # noqa: BLE001
            log("epg : erreur", repr(e))
        ARRET.wait(EPG_INTERVAL)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
MIMES = {
    "/chaines.m3u": ("chaines.m3u", "audio/x-mpegurl; charset=utf-8"),
    "/chaines.json": ("chaines.json", "application/json; charset=utf-8"),
    "/epg.xml": ("epg.xml", "application/xml; charset=utf-8"),
    "/etat.json": ("etat.json", "application/json; charset=utf-8"),
}


def page_accueil():
    with VERROU:
        etat = copy.deepcopy(ETAT)
    lignes = []
    for c in sorted(etat["chaines"].values(), key=lambda x: (x.get("groupe", ""), x.get("nom", ""))):
        marque = "✅" if c.get("statut") == "ok" else ("⏳" if c.get("statut") == "inconnu" else "❌")
        lignes.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            marque, c.get("groupe", ""), c.get("nom", ""), c.get("hauteur", ""),
            c.get("codecs", "")))
    ok = sum(1 for c in etat["chaines"].values() if c.get("statut") == "ok")
    return """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<title>Serveur TV</title><style>
body{font:15px system-ui,sans-serif;margin:2rem;max-width:60rem}
table{border-collapse:collapse;width:100%%}td,th{border-bottom:1px solid #ddd;padding:.3rem;text-align:left}
code{background:#f3f3f3;padding:.1rem .3rem}</style></head><body>
<h1>Serveur TV</h1>
<p><b>%d</b> chaînes OK · dernier test : %s</p>
<ul>
<li><a href="/chaines.m3u">chaines.m3u</a> (VLC / TCL)</li>
<li><a href="/chaines.json">chaines.json</a> (appli Samsung)</li>
<li><a href="/epg.xml">epg.xml</a> (guide XMLTV)</li>
<li><a href="/etat.json">etat.json</a> (santé)</li>
</ul>
<table><tr><th></th><th>Groupe</th><th>Nom</th><th>Hauteur</th><th>Codecs</th></tr>
%s</table></body></html>
""" % (ok, time.strftime("%d/%m/%Y %H:%M", time.localtime(etat["dernier_test"] or 0)),
       "\n".join(lignes))


class Handler(BaseHTTPRequestHandler):
    server_version = "tvserve/1.0"

    def do_GET(self):  # noqa: N802
        chemin = urllib.parse.urlparse(self.path).path
        if chemin in MIMES:
            nom, mime = MIMES[chemin]
            p = os.path.join(DATA, nom)
            if not os.path.exists(p):
                self.repondre(404, "text/plain; charset=utf-8", b"pas encore pret\n")
                return
            with open(p, "rb") as f:
                self.repondre(200, mime, f.read())
        elif chemin == "/healthz":
            self.repondre(200, "text/plain; charset=utf-8", b"ok\n")
        elif chemin in ("/", "/index.html"):
            self.repondre(200, "text/html; charset=utf-8", page_accueil().encode("utf-8"))
        else:
            self.repondre(404, "text/plain; charset=utf-8", b"introuvable\n")

    def repondre(self, code, mime, corps):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(corps)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(corps)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *args):
        pass


# --------------------------------------------------------------------------- #
# Démarrage
# --------------------------------------------------------------------------- #
def arreter(sig, frame):
    ARRET.set()
    if SERVEUR is not None:
        threading.Thread(target=SERVEUR.shutdown, daemon=True).start()


# --------------------------------------------------------------------------- #
# Listes plafonnées (petit écran, Wi-Fi faible) : on ne garde que les variantes
# HLS <= hauteur et <= débit max ; le lecteur adapte encore entre celles-là.
# --------------------------------------------------------------------------- #
PLAFOND_HAUTEUR = int(env("TV_PLAFOND_HAUTEUR", "720"))
PLAFOND_DEBIT = int(env("TV_PLAFOND_DEBIT", "3500000"))
UA_LECTEUR = "VLC/3.0.25 LibVLC/3.0.25"


def _absolu(base, uri):
    return urllib.parse.urljoin(base, uri)


def plafonner_hls(url, texte):
    """Renvoie une playlist maître filtrée (URI absolues), ou None si inutile."""
    lignes = texte.splitlines()
    if not any(l.startswith("#EXT-X-STREAM-INF") for l in lignes):
        return None
    if re.search(r"token|expires|exp=|hdnts|sig=", texte, re.I):
        return None  # variantes signées : elles expireraient avant la nuit suivante
    entete, variantes, i = [], [], 0
    while i < len(lignes):
        l = lignes[i].strip()
        if l.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lignes):
            uri = lignes[i + 1].strip()
            h = re.search(r"RESOLUTION=\d+x(\d+)", l)
            bw = re.search(r"[^-]BANDWIDTH=(\d+)", "," + l)
            variantes.append((int(h.group(1)) if h else 0, int(bw.group(1)) if bw else 0, l, _absolu(url, uri)))
            i += 2
            continue
        if l.startswith("#EXT-X-I-FRAME-STREAM-INF"):
            i += 1
            continue
        if 'URI="' in l:
            l = re.sub(r'URI="([^"]+)"', lambda m: 'URI="%s"' % _absolu(url, m.group(1)), l)
        if l:
            entete.append(l)
        i += 1
    gardees = [v for v in variantes if (v[0] or 0) <= PLAFOND_HAUTEUR and (v[1] == 0 or v[1] <= PLAFOND_DEBIT)]
    if not gardees:
        gardees = [min(variantes, key=lambda v: (v[1] or 10 ** 12))]
    if len(gardees) == len(variantes):
        return None  # rien à retirer : la source d'origine suffit
    corps = entete + [x for v in gardees for x in (v[2], v[3])]
    return "\n".join(corps) + "\n"


def ecrire_listes_plafonnees(chaines):
    dossier = os.path.join(DATA, "hls%d" % PLAFOND_HAUTEUR)
    os.makedirs(dossier, exist_ok=True)
    lignes, n = ["#EXTM3U"], 0
    for c in chaines:
        if not (c.get("garder") or chaine_active(c["slug"])):
            continue
        url = c["url"]
        try:
            req = urllib.request.Request(c["url"], headers={"User-Agent": UA_LECTEUR})
            with urllib.request.urlopen(req, timeout=15) as r:
                final = r.geturl()
                texte = r.read(500000).decode("utf-8", "ignore")
            filtre = plafonner_hls(final, texte)
        except Exception:  # noqa: BLE001 - source d'origine en cas de doute
            filtre = None
        if filtre:
            ecrire_atomique(os.path.join(dossier, c["slug"] + ".m3u8"), filtre)
            url = "%s/hls%d/%s.m3u8" % (PUBLIC_URL, PLAFOND_HAUTEUR, c["slug"])
            n += 1
        attrs = 'tvg-id="%s" group-title="%s"' % (c["slug"], c.get("groupe", ""))
        if c.get("logo"):
            attrs += ' tvg-logo="%s"' % c["logo"]
        lignes += ["#EXTINF:-1 %s,%s" % (attrs, c["nom"]), url]
    ecrire_atomique(os.path.join(DATA, "chaines-%d.m3u" % PLAFOND_HAUTEUR), "\n".join(lignes) + "\n")
    log("liste %dp : %d chaînes plafonnées" % (PLAFOND_HAUTEUR, n))
    return n


def une_fois():
    """Une passe complète puis sortie (tâche planifiée, ex. GitHub Actions)."""
    os.makedirs(DATA, exist_ok=True)
    charger_etat()
    chaines = charger_source()
    passe_test(chaines)
    ecrire_listes_plafonnees(chaines)
    n = construire_epg(chaines)
    log("une passe : epg %d programmes" % n)
    return 0


def main():
    global SERVEUR
    if "--une-fois" in sys.argv[1:]:
        return une_fois()
    os.makedirs(DATA, exist_ok=True)
    charger_etat()
    chaines = charger_source()
    ecrire_sorties(chaines)
    if not os.path.exists(os.path.join(DATA, "epg.xml")):
        ecrire_epg(chaines, [])
    try:
        SERVEUR = ThreadingHTTPServer((BIND, PORT), Handler)
    except OSError as e:
        log("impossible d'écouter sur %s:%d : %s" % (BIND, PORT, e))
        return 1
    SERVEUR.daemon_threads = True
    signal.signal(signal.SIGINT, arreter)
    signal.signal(signal.SIGTERM, arreter)
    log("écoute sur http://%s:%d (public : %s)" % (BIND, PORT, PUBLIC_URL))
    log("%d chaînes dans %s" % (len(chaines), SOURCE))
    threading.Thread(target=boucle_test, daemon=True).start()
    threading.Thread(target=boucle_epg, daemon=True).start()
    try:
        SERVEUR.serve_forever()
    finally:
        SERVEUR.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
