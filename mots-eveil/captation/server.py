"""Page d'enregistrement des mots d'éveil (eveil.pub.example.com), pour les personnes
autorisées seulement.

Ce que la page fait, et pourquoi :
  - elle guide les prises d'un mot d'éveil (« Ok Bob », puis d'autres) : la
    phrase, une consigne (distance, ton, télé), enregistrer, réécouter, garder
    ou recommencer, et la progression jusqu'au nombre visé ;
  - elle fait aussi enregistrer les négatifs proches (des phrases qui
    ressemblent au mot et ne doivent pas le déclencher) et l'ambiance de la
    maison (table, télé), qui sert à tous les mots ;
  - après chaque prise, le modèle actuel du mot l'écoute : on voit tout de
    suite les « Ok Bob » qu'il rate, et les fausses détections dans
    l'ambiance. C'est ce qui manquait pour comprendre pourquoi il entend mal
    une voix et pas l'autre.

Accès : Cloudflare Access devant l'adresse, et ce serveur vérifie lui-même le
jeton signé (Cf-Access-Jwt-Assertion : signature RS256, audience, émetteur,
expiration), comme labo-mcp. Sans jeton valide, ou pour un courriel absent de
EVEIL_LOCUTEURS, tout est refusé : un détour par Traefik sans passer par
Access ne donne rien. Pas de comptes ici : c'est le courriel d'Access qui
range les prises sous un pseudonyme (locuteur-1, locuteur-2), jamais un
prénom, et chacun ne voit, n'écoute et n'efface que ses propres prises.

Stockage : le PVC mots-eveil (NAS, nfs-client), rien ailleurs. Les voix y
restent jusqu'à ce que Ludo les efface (sa décision du 2026-11-02, usage privé).
  mots/<mot>/fiche.json                      la phrase, ses variantes, ses négatifs
  prises/<mot>/<locuteur>/<type>/<id>.wav    positif | negatif, 16 kHz mono 16 bits
  prises/<mot>/<locuteur>/<type>/<id>.json   consigne, phrase, niveaux, verdict
  ambiance/<locuteur>/<jour>/<id>.wav|.json  table, télé : sert à tous les mots
  modeles/<mot>/actuel/<mot>.json + .tflite  le modèle qui donne le verdict

Python sans dépendance sauf pymicro-wakeword (le moteur des Voice PE et
d'aria), installé au démarrage dans /deps ; s'il manque, la page marche et
dit simplement qu'elle n'a pas de verdict.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import struct
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DEPS = os.environ.get("EVEIL_DEPS", "/deps")
if os.path.isdir(DEPS):
    sys.path.insert(0, DEPS)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("captation")

PORT = int(os.environ.get("PORT", "8080"))
DONNEES = Path(os.environ.get("EVEIL_DONNEES", "/donnees"))
STATIQUE = Path(os.environ.get("EVEIL_STATIQUE", "/app"))
EQUIPE = os.environ.get("EVEIL_ACCESS_EQUIPE", "").strip().rstrip("/")
AUD = os.environ.get("EVEIL_ACCESS_AUD", "").strip()
# {"courriel": "locuteur-1", ...} : dans un Secret, jamais dans git (le dépôt
# a un instantané public, et ces courriels sont ceux de la maison).
LOCUTEURS = {k.strip().lower(): v for k, v in json.loads(os.environ.get("EVEIL_LOCUTEURS", "{}") or "{}").items()}
ADMIN = os.environ.get("EVEIL_ADMIN", "").strip().lower()  # crée les mots
# Essai local seulement : sans Access, un courriel fixe. Refusé si le serveur
# écoute ailleurs que sur 127.0.0.1, pour qu'il ne puisse jamais servir en vrai.
ESSAI = os.environ.get("EVEIL_ESSAI_COURRIEL", "").strip().lower()
ECOUTE = os.environ.get("EVEIL_ECOUTE", "0.0.0.0")

TAUX = 16000
LIMITES_S = {"positif": (0.5, 5.0), "negatif": (0.5, 7.0), "ambiance": (5.0, 35.0)}
# Les réveils d'un appareil (aria, 2026-11-04, accord de Ludo) : 2,5 s de son
# AVANT chaque réveil, rien après (la demande à Bob n'est pas gardée),
# déposés par l'appareil lui-même sur eveil-depot.lab.example avec un jeton
# (Secret mots-eveil-depot), sans Access. Pas trié en REVEILS_JOURS jours :
# effacé. Marqué « faux réveil » : devient un négatif du mot, gardé comme
# les autres prises.
DEPOT_JETON = os.environ.get("EVEIL_DEPOT_JETON", "").strip()
DEPOT_HOTE = os.environ.get("EVEIL_DEPOT_HOTE", "eveil-depot.lab.example").strip().lower()
REVEILS_JOURS = float(os.environ.get("EVEIL_REVEILS_JOURS", "14"))
LIMITES_REVEIL_S = (0.5, 4.0)
RE_APPAREIL = re.compile(r"^(?!locuteur)[a-z0-9-]{2,30}$")
CORPS_MAX = 2 * 1024 * 1024
RE_MOT = re.compile(r"^[a-z0-9_]{2,40}$")
RE_LOCUTEUR = re.compile(r"^[a-z0-9-]{2,30}$")

CONSIGNES = [
    "De près, voix normale",
    "À 2 mètres, voix normale",
    "De l'autre bout de la pièce",
    "Dos tourné à l'appareil",
    "Chuchoté",
    "Fort, comme pour appeler",
    "Vite, en passant",
    "Lentement, fatigué",
    "Avec la télé ou de la musique",
    "Depuis la pièce d'à côté",
]

# 2026-11-12 : « OK, ben » (comme dans « OK, ben fusionne la PR ») a réveillé
# Bob à la salle à manger, avec les DEUX modèles, le récent au cran 254 compris.
# Des négatifs durs, à synthétiser (fr-CA) et à faire enregistrer.
NEGATIFS_OK_BEN = [
    "OK, ben", "ok ben", "OK ben là", "OK, ben oui", "OK, ben non",
    "OK, bin", "OK bon", "OK, ben fusionne la PR",
]
NEGATIFS_VERSION = 2  # fiche d'ok_bob : les négatifs ci-dessus ajoutés une fois

OK_BOB = {
    "id": "ok_bob",
    "phrase": "Ok Bob",
    "variantes": ["Oké Bob", "O.K. Bob"],
    "negatifs_proches": [
        "OK bonne nuit", "au bout", "hockey, Bob ?", "Bobby", "OK, beau",
        "O.K. Rob", "OK, bon", "le bob", "OK boomer", "au bord",
    ] + NEGATIFS_OK_BEN,
    "positifs_vises": 50,
    "negatifs_par_phrase": 3,
    "cible_fausses_detections_h": 0.5,
}


# --- Cloudflare Access (repris de labo-mcp) ------------------------------------------

_certs = {"cles": {}, "a": 0.0}
_certs_lock = threading.Lock()
SHA256_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def deb64(s):
    s = str(s)
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def cles_access(force=False):
    with _certs_lock:
        if force or not _certs["cles"] or time.monotonic() - _certs["a"] > 3600:
            with urllib.request.urlopen(EQUIPE + "/cdn-cgi/access/certs", timeout=10) as r:
                jwks = json.load(r)
            _certs["cles"] = {k["kid"]: (int.from_bytes(deb64(k["n"]), "big"), int.from_bytes(deb64(k["e"]), "big"))
                              for k in jwks.get("keys", ()) if k.get("kty") == "RSA"}
            _certs["a"] = time.monotonic()
        return _certs["cles"]


def rs256_ok(n, e, message, signature):
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(k, "big")
    t = SHA256_INFO + hashlib.sha256(message).digest()
    attendu = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, attendu)


def courriel_access(entetes):
    """Le courriel du jeton Access s'il est valide, sinon None."""
    if ESSAI:
        return ESSAI
    jwt = entetes.get("Cf-Access-Jwt-Assertion", "")
    if not (jwt and EQUIPE and AUD):
        return None
    try:
        h64, p64, s64 = jwt.split(".")
        tete, corps = json.loads(deb64(h64)), json.loads(deb64(p64))
        if tete.get("alg") != "RS256":
            return None
        cles = cles_access()
        if tete.get("kid") not in cles:
            cles = cles_access(force=True)
        n, e = cles[tete["kid"]]
        if not rs256_ok(n, e, f"{h64}.{p64}".encode(), deb64(s64)):
            return None
    except (ValueError, KeyError, TypeError, urllib.error.URLError, TimeoutError):
        return None
    aud = corps.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if AUD not in auds or corps.get("iss") != EQUIPE or corps.get("exp", 0) < time.time():
        return None
    return str(corps.get("email", "")).lower() or None


# --- Les mots et leurs fiches --------------------------------------------------------


def identifiant(phrase):
    s = unicodedata.normalize("NFKD", phrase).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")[:40]


def lire_json(p, defaut=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return defaut


def ecrire_json(p, valeur):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(valeur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def migrer_negatifs(chemin):
    """Une fois par fiche : ajoute les négatifs « OK, ben ». Un négatif que
    Ludo retire ensuite ne revient pas (le marqueur `negatifs_v` fait foi)."""
    f = lire_json(chemin)
    if not f or f.get("negatifs_v", 1) >= NEGATIFS_VERSION:
        return
    f["negatifs_proches"] = list(dict.fromkeys(f.get("negatifs_proches", []) + NEGATIFS_OK_BEN))
    f["negatifs_v"] = NEGATIFS_VERSION
    ecrire_json(chemin, f)
    log.info("fiche ok_bob : négatifs « OK, ben » ajoutés (%d phrases proches)", len(f["negatifs_proches"]))


def mots():
    racine = DONNEES / "mots"
    if not (racine / "ok_bob" / "fiche.json").exists():
        ecrire_json(racine / "ok_bob" / "fiche.json", dict(OK_BOB, cree=time.strftime("%Y-%m-%d")))
    migrer_negatifs(racine / "ok_bob" / "fiche.json")
    return sorted((f for f in (lire_json(p) for p in racine.glob("*/fiche.json")) if f), key=lambda f: f["id"])


def fiche(mot):
    if not RE_MOT.match(mot or ""):
        return None
    return lire_json(DONNEES / "mots" / mot / "fiche.json")


def suggestions_negatifs(phrase):
    """Un point de départ que Ludo corrige : chaque mot seul, et des
    tournures courantes qui commencent pareil."""
    mots_phrase = [m for m in re.split(r"\s+", phrase.strip()) if m]
    s = list(dict.fromkeys(mots_phrase))
    if mots_phrase and mots_phrase[0].lower().strip(".,") in ("ok", "o.k.", "oké", "okay"):
        s += ["OK bonne nuit", "OK, bon", "OK, c'est beau"]
    if len(mots_phrase) > 1:
        s.append(" ".join(mots_phrase[1:]) + " ?")
    return s


# --- Le son --------------------------------------------------------------------------


def lire_wav(corps):
    """(échantillons int16 en bytes, durée s) si c'est du WAV PCM 16 kHz mono
    16 bits ; sinon ValueError avec la raison, que la page affiche."""
    if len(corps) < 44 or corps[:4] != b"RIFF" or corps[8:12] != b"WAVE":
        raise ValueError("pas un fichier WAV")
    pos, fmt, donnees = 12, None, None
    while pos + 8 <= len(corps):
        nom, taille = corps[pos:pos + 4], struct.unpack("<I", corps[pos + 4:pos + 8])[0]
        bloc = corps[pos + 8:pos + 8 + taille]
        if nom == b"fmt ":
            fmt = struct.unpack("<HHIIHH", bloc[:16])
        elif nom == b"data":
            donnees = bloc
        pos += 8 + taille + (taille & 1)
    if not fmt or donnees is None:
        raise ValueError("WAV incomplet")
    codage, canaux, taux, _, _, bits = fmt
    if (codage, canaux, taux, bits) != (1, 1, TAUX, 16):
        raise ValueError(f"format {codage}/{canaux} canal/{taux} Hz/{bits} bits, attendu PCM mono 16 kHz 16 bits")
    return donnees, len(donnees) / 2 / TAUX


def niveaux(pcm):
    import array
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if not a:
        return {"crete": 0.0, "rms": 0.0, "sature": 0.0}
    crete = max(abs(x) for x in a) / 32768
    rms = (sum(x * x for x in a) / len(a)) ** 0.5 / 32768
    sature = sum(1 for x in a if abs(x) >= 32700) / len(a)
    return {"crete": round(crete, 4), "rms": round(rms, 5), "sature": round(sature, 5)}


# --- Le verdict du modèle actuel -----------------------------------------------------

_modeles = {}  # mot -> (mtime, MicroWakeWord, config)
_modeles_lock = threading.Lock()
_moteur = {"ok": None, "raison": ""}


def moteur():
    if _moteur["ok"] is None:
        try:
            global MicroWakeWord, MicroWakeWordFeatures
            from pymicro_wakeword import MicroWakeWord, MicroWakeWordFeatures  # noqa: F401
            _moteur["ok"] = True
        except Exception as e:  # pas de dépendance au démarrage : pas de verdict
            _moteur["ok"], _moteur["raison"] = False, f"{type(e).__name__}: {e}"
            log.warning("pas de verdict : pymicro-wakeword absent (%s)", _moteur["raison"])
    return _moteur["ok"]


def chemin_modele(mot):
    return DONNEES / "modeles" / mot / "actuel" / f"{mot}.json"


def verdict(mot, pcm):
    """{"prob", "seuil", "entendu"} du modèle actuel du mot, ou None s'il
    n'y en a pas. La probabilité est la moyenne glissante sur
    sliding_window_size, comme sur le Voice PE ; on garde son maximum."""
    p = chemin_modele(mot)
    if not p.exists() or not moteur():
        return None
    with _modeles_lock:
        mt = p.stat().st_mtime
        if mot not in _modeles or _modeles[mot][0] != mt:
            config = lire_json(p, {})
            _modeles[mot] = (mt, MicroWakeWord.from_config(p), config)
        _, modele, config = _modeles[mot]
        micro = config.get("micro", {})
        fenetre = int(micro.get("sliding_window_size", 5))
        seuil = float(micro.get("probability_cutoff", 0.9))
        modele.reset()
        features = MicroWakeWordFeatures()
        probs, pic = [], 0.0
        for f in features.process_streaming(pcm):
            pr = modele.process_streaming_prob(f)
            if pr is None:
                continue
            # process_streaming_prob rend 0.0 entre deux pas (stride) : on ne
            # garde que les vraies inférences, une toutes les 30 ms.
            if pr == 0.0 and len(modele._features) != 0:
                continue
            probs.append(pr)
            if len(probs) >= fenetre:
                pic = max(pic, sum(probs[-fenetre:]) / fenetre)
    return {"prob": round(pic, 3), "seuil": seuil, "entendu": pic >= seuil}


def verdicts_ambiance(pcm):
    """Pour l'ambiance : chaque mot qui a un modèle, et s'il s'est déclenché."""
    sortie = {}
    for f in mots():
        v = verdict(f["id"], pcm)
        if v:
            sortie[f["id"]] = v
    return sortie


# --- Les prises ----------------------------------------------------------------------


def nouvel_id():
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def dossier_prises(mot, locuteur, type_):
    return DONNEES / "prises" / mot / locuteur / type_


def compter(mot, locuteur):
    pos = len(list(dossier_prises(mot, locuteur, "positif").glob("*.wav")))
    # Par consigne : la page propose celle qu'on a le moins faite. Avec le
    # compte total modulo la liste, une série de 5 sautait de 5 en 5 et ne
    # montrait que deux consignes en alternance.
    par_consigne = {c: 0 for c in CONSIGNES}
    for j in dossier_prises(mot, locuteur, "positif").glob("*.json"):
        c = lire_json(j, {}).get("consigne", "")
        if c in par_consigne:
            par_consigne[c] += 1
    neg = {}
    for j in dossier_prises(mot, locuteur, "negatif").glob("*.json"):
        m = lire_json(j, {})
        neg[m.get("phrase", "")] = neg.get(m.get("phrase", ""), 0) + 1
    amb = 0.0
    for j in (DONNEES / "ambiance" / locuteur).glob("*/*.json"):
        amb += float(lire_json(j, {}).get("duree", 0))
    return {"positif": pos, "par_consigne": par_consigne, "negatif": neg, "ambiance_s": round(amb)}


def lister(mot, locuteur):
    sortie = []
    for type_ in ("positif", "negatif"):
        for j in sorted(dossier_prises(mot, locuteur, type_).glob("*.json"), reverse=True):
            m = lire_json(j, {})
            m["chemin"] = str(j.with_suffix(".wav").relative_to(DONNEES))
            m["type"] = type_
            sortie.append(m)
    for j in sorted((DONNEES / "ambiance" / locuteur).glob("*/*.json"), reverse=True)[:200]:
        m = lire_json(j, {})
        m["chemin"] = str(j.with_suffix(".wav").relative_to(DONNEES))
        m["type"] = "ambiance"
        sortie.append(m)
    return sortie


def a_moi(chemin, locuteur):
    """Le fichier WAV visé, s'il appartient bien à ce locuteur, sinon None."""
    try:
        p = (DONNEES / chemin).resolve()
        p.relative_to(DONNEES.resolve())
    except (ValueError, OSError):
        return None
    parties = p.relative_to(DONNEES.resolve()).parts
    if p.suffix != ".wav":
        return None
    if len(parties) == 5 and parties[0] == "prises" and parties[2] == locuteur:
        return p
    if len(parties) == 4 and parties[0] == "ambiance" and parties[1] == locuteur:
        return p
    return None


def un_reveil(chemin):
    """Le WAV d'un réveil à trier (reveils/<appareil>/<jour>/<id>.wav), sinon None."""
    try:
        p = (DONNEES / chemin).resolve()
        parties = p.relative_to(DONNEES.resolve()).parts
    except (ValueError, OSError):
        return None
    if p.suffix == ".wav" and len(parties) == 4 and parties[0] == "reveils" and RE_APPAREIL.match(parties[1]):
        return p
    return None


def purger_reveils():
    """Efface les réveils pas triés depuis REVEILS_JOURS jours."""
    limite = time.time() - REVEILS_JOURS * 86400
    n = 0
    for w in (DONNEES / "reveils").glob("*/*/*.wav"):
        try:
            if w.stat().st_mtime < limite:
                w.unlink()
                w.with_suffix(".json").unlink(missing_ok=True)
                n += 1
        except OSError:
            pass
    for d in sorted((DONNEES / "reveils").glob("*/*"), reverse=True):
        try:
            d.rmdir()  # seulement s'il est vide
        except OSError:
            pass
    if n:
        log.info("réveils : %d extrait(s) de plus de %g jours effacé(s)", n, REVEILS_JOURS)
    return n


def lister_reveils():
    sortie = []
    for j in sorted((DONNEES / "reveils").glob("*/*/*.json"), key=lambda x: x.name, reverse=True)[:300]:
        m = lire_json(j, {})
        if j.with_suffix(".wav").exists():
            m["chemin"] = str(j.with_suffix(".wav").relative_to(DONNEES))
            sortie.append(m)
    return sortie


# --- HTTP ----------------------------------------------------------------------------

TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8"}
STATIQUES = {"/": "page.html", "/app.js": "app.js", "/capteur.js": "capteur.js"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "media-src 'self' blob:; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


class Gestionnaire(BaseHTTPRequestHandler):
    server_version = "captation"
    sys_version = ""

    def log_message(self, fmt, *args):  # le journal dit le locuteur, jamais le courriel
        pass

    def envoyer(self, code, corps, type_="application/json; charset=utf-8", entetes=()):
        if isinstance(corps, (dict, list)):
            corps = json.dumps(corps, ensure_ascii=False).encode()
        elif isinstance(corps, str):
            corps = corps.encode()
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(corps)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Permissions-Policy", "microphone=(self), camera=(), geolocation=()")
        for k, v in entetes:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(corps)

    def erreur(self, code, message):
        self.envoyer(code, {"erreur": message})

    def qui(self):
        courriel = courriel_access(self.headers)
        if not courriel:
            self.erreur(403, "accès refusé : passez par eveil.pub.example.com (Cloudflare Access)")
            return None
        locuteur = LOCUTEURS.get(courriel)
        if not locuteur or not RE_LOCUTEUR.match(locuteur):
            self.erreur(403, "ce compte n'a pas accès à la captation")
            return None
        return {"locuteur": locuteur, "admin": bool(ADMIN) and courriel == ADMIN}

    def corps(self, maximum=CORPS_MAX):
        """Le corps de la requête, gardé tel quel (le WAV est écrit octet pour octet)."""
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > maximum:
            raise ValueError(f"taille {n} hors limites")
        self.wav_brut = self.rfile.read(n)
        return self.wav_brut

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/healthz":
            return self.envoyer(200, {"ok": True, "verdict": bool(moteur())})
        if self.par_le_depot():
            return self.erreur(404, "inconnu")
        moi = self.qui()
        if not moi:
            return
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path in STATIQUES:
            p = STATIQUE / STATIQUES[url.path]
            return self.envoyer(200, p.read_bytes(), TYPES[p.suffix])
        if url.path == "/api/etat":
            liste = mots()
            mot = q.get("mot") or (liste[0]["id"] if liste else "")
            f = fiche(mot)
            if not f:
                return self.erreur(404, "mot inconnu")
            return self.envoyer(200, {
                "moi": moi,
                "mots": [{"id": m["id"], "phrase": m["phrase"]} for m in liste],
                "fiche": f,
                "consignes": CONSIGNES,
                "compte": compter(mot, moi["locuteur"]),
                "prises": lister(mot, moi["locuteur"]),
                "modele": chemin_modele(mot).exists(),
                "verdict": bool(moteur()),
                "demande": lire_json(DONNEES / "mots" / mot / "demande.json"),
                "dernier": lire_json(DONNEES / "mots" / mot / "dernier.json"),
            })
        if url.path == "/api/suggestions":
            return self.envoyer(200, {"negatifs_proches": suggestions_negatifs(q.get("phrase", ""))})
        if url.path == "/api/reveils":
            if not moi["admin"]:
                return self.erreur(403, "les réveils sont réservés à l'administrateur")
            purger_reveils()
            return self.envoyer(200, {"reveils": lister_reveils(), "jours": REVEILS_JOURS})
        if url.path == "/api/son":
            p = a_moi(q.get("chemin", ""), moi["locuteur"]) or (moi["admin"] and un_reveil(q.get("chemin", "")))
            if not p or not p.exists():
                return self.erreur(404, "prise introuvable")
            return self.envoyer(200, p.read_bytes(), "audio/wav")
        self.erreur(404, "inconnu")

    def par_le_depot(self):
        return (self.headers.get("Host") or "").split(":")[0].strip().lower() == DEPOT_HOTE

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/depot/reveil":
            try:
                return self.deposer_reveil({k: v[0] for k, v in parse_qs(url.query).items()})
            except ValueError as e:
                return self.erreur(400, str(e))
        if self.par_le_depot():
            return self.erreur(404, "inconnu")
        moi = self.qui()
        if not moi:
            return
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        # Pas de CSRF possible par un autre site (Access exige son témoin, et
        # on refuse une origine étrangère), mais on le dit explicitement.
        origine = self.headers.get("Origin")
        if origine and urlparse(origine).netloc != self.headers.get("Host"):
            return self.erreur(403, "origine refusée")
        try:
            if url.path == "/api/prises":
                return self.recevoir(moi, q)
            if url.path == "/api/mots":
                return self.creer_mot(moi)
            if url.path == "/api/effacer":
                return self.effacer(moi)
            if url.path == "/api/entrainer":
                return self.demander_entrainement(moi)
            if url.path == "/api/reveils/trier":
                return self.trier_reveil(moi)
        except ValueError as e:
            return self.erreur(400, str(e))
        self.erreur(404, "inconnu")

    def recevoir(self, moi, q):
        type_ = q.get("type", "")
        if type_ not in LIMITES_S:
            raise ValueError("type inconnu")
        pcm, duree = lire_wav(self.corps())
        bas, haut = LIMITES_S[type_]
        if not bas <= duree <= haut:
            raise ValueError(f"durée {duree:.1f} s hors de {bas}–{haut} s")
        n = niveaux(pcm)
        ident = nouvel_id()
        meta = {"id": ident, "duree": round(duree, 2), "niveaux": n,
                "appareil": (self.headers.get("User-Agent") or "")[:200],
                "quand": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        if type_ == "ambiance":
            dossier = DONNEES / "ambiance" / moi["locuteur"] / time.strftime("%Y%m%d")
            meta["verdicts"] = verdicts_ambiance(pcm)
            meta["lieu"] = (q.get("lieu") or "")[:60]
        else:
            mot = q.get("mot", "")
            f = fiche(mot)
            if not f:
                raise ValueError("mot inconnu")
            meta["mot"] = mot
            if type_ == "positif":
                meta["phrase"] = f["phrase"]
                meta["consigne"] = (q.get("consigne") or "")[:80]
            else:
                phrase = q.get("phrase", "")
                if phrase not in f.get("negatifs_proches", []):
                    raise ValueError("phrase négative inconnue pour ce mot")
                meta["phrase"] = phrase
            meta["verdict"] = verdict(mot, pcm)
            dossier = dossier_prises(mot, moi["locuteur"], type_)
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / f"{ident}.wav").write_bytes(self.wav_brut)
        ecrire_json(dossier / f"{ident}.json", meta)
        log.info("prise %s %s %s %.1f s", moi["locuteur"], type_, meta.get("mot", "-"), duree)
        meta["chemin"] = str((dossier / f"{ident}.wav").relative_to(DONNEES))
        meta["type"] = type_
        self.envoyer(201, meta)

    def deposer_reveil(self, q):
        """Un appareil (aria) dépose les secondes d'avant un réveil. Seul
        chemin sans Access : le jeton du Secret mots-eveil-depot fait foi."""
        donne = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if not DEPOT_JETON or not hmac.compare_digest(donne.encode(), DEPOT_JETON.encode()):
            return self.erreur(403, "jeton refusé")
        appareil, mot = q.get("appareil", ""), q.get("mot", "")
        if not RE_APPAREIL.match(appareil):
            raise ValueError("appareil invalide")
        if not fiche(mot):
            raise ValueError("mot inconnu")
        pcm, duree = lire_wav(self.corps(256 * 1024))
        if not LIMITES_REVEIL_S[0] <= duree <= LIMITES_REVEIL_S[1]:
            raise ValueError(f"durée {duree:.1f} s hors de {LIMITES_REVEIL_S[0]}–{LIMITES_REVEIL_S[1]} s")

        def nombre(cle):
            try:
                return round(float(q.get(cle, "")), 3)
            except ValueError:
                return None

        ident = nouvel_id()
        meta = {"id": ident, "appareil": appareil, "mot": mot, "duree": round(duree, 2), "niveaux": niveaux(pcm),
                "score": nombre("score"), "seuil": nombre("seuil"), "tele": q.get("tele", "")[:20],
                "modele": q.get("modele", "")[:80], "quand": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "verdict": verdict(mot, pcm)}
        dossier = DONNEES / "reveils" / appareil / time.strftime("%Y%m%d")
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / f"{ident}.wav").write_bytes(self.wav_brut)
        ecrire_json(dossier / f"{ident}.json", meta)
        log.info("réveil déposé par %s (%s, score %s)", appareil, mot, meta["score"])
        purger_reveils()
        self.envoyer(201, {"id": ident})

    def trier_reveil(self, moi):
        """« faux » : le réveil devient un négatif du mot (prises/<mot>/<appareil>/negatif) ;
        « effacer » : il disparaît."""
        if not moi["admin"]:
            return self.erreur(403, "les réveils sont réservés à l'administrateur")
        d = json.loads(self.corps(4096) or b"{}")
        p = un_reveil(str(d.get("chemin", "")))
        if not p or not p.exists():
            return self.erreur(404, "réveil introuvable")
        comme = d.get("comme")
        if comme == "effacer":
            p.unlink()
            p.with_suffix(".json").unlink(missing_ok=True)
            log.info("réveil effacé")
            return self.envoyer(200, {"efface": 1})
        if comme != "faux":
            raise ValueError("comme : faux ou effacer")
        meta = lire_json(p.with_suffix(".json"), {})
        mot, appareil = meta.get("mot", ""), p.parts[-3]
        if not fiche(mot):
            raise ValueError("mot inconnu")
        meta.update({"phrase": "faux réveil", "origine": "reveil", "trie": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
        dossier = dossier_prises(mot, appareil, "negatif")
        dossier.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(dossier / p.name))
        ecrire_json(dossier / p.with_suffix(".json").name, meta)
        p.with_suffix(".json").unlink(missing_ok=True)
        log.info("réveil de %s marqué faux : négatif de %s", appareil, mot)
        self.envoyer(200, {"negatif": str((dossier / p.name).relative_to(DONNEES))})

    def creer_mot(self, moi):
        if not moi["admin"]:
            return self.erreur(403, "seul l'administrateur crée un mot")
        d = json.loads(self.corps(64 * 1024) or b"{}")
        phrase = str(d.get("phrase", "")).strip()[:60]
        mot = identifiant(phrase)
        if not RE_MOT.match(mot):
            raise ValueError("phrase trop courte")
        if fiche(mot):
            raise ValueError(f"le mot {mot} existe déjà")
        negs = [str(x).strip()[:60] for x in d.get("negatifs_proches", []) if str(x).strip()][:30]
        variantes = [str(x).strip()[:60] for x in d.get("variantes", []) if str(x).strip()][:10]
        f = dict(OK_BOB, id=mot, phrase=phrase, variantes=variantes, negatifs_proches=negs,
                 cree=time.strftime("%Y-%m-%d"))
        ecrire_json(DONNEES / "mots" / mot / "fiche.json", f)
        log.info("mot créé : %s", mot)
        self.envoyer(201, f)

    def demander_entrainement(self, moi):
        """Pose mots/<mot>/demande.json : le prochain passage de l'entraîneur
        (Cronicle « Entraîner les mots d'éveil ») le prend."""
        if not moi["admin"]:
            return self.erreur(403, "seul l'administrateur lance un entraînement")
        d = json.loads(self.corps(4096) or b"{}")
        mot = str(d.get("mot", ""))
        if not fiche(mot):
            raise ValueError("mot inconnu")
        demande = {"par": moi["locuteur"], "quand": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        ecrire_json(DONNEES / "mots" / mot / "demande.json", demande)
        log.info("entraînement demandé : %s", mot)
        self.envoyer(201, demande)

    def effacer(self, moi):
        d = json.loads(self.corps(4096) or b"{}")
        if d.get("tout"):
            if d.get("confirmation") != "EFFACER":
                raise ValueError("confirmation manquante")
            n = 0
            for racine in [*(DONNEES / "prises").glob(f"*/{moi['locuteur']}"), DONNEES / "ambiance" / moi["locuteur"]]:
                if racine.exists():
                    n += sum(1 for _ in racine.rglob("*.wav"))
                    shutil.rmtree(racine)
            log.info("tout effacé pour %s : %d prises", moi["locuteur"], n)
            return self.envoyer(200, {"efface": n})
        p = a_moi(str(d.get("chemin", "")), moi["locuteur"])
        if not p or not p.exists():
            return self.erreur(404, "prise introuvable")
        p.unlink()
        p.with_suffix(".json").unlink(missing_ok=True)
        log.info("prise effacée par %s", moi["locuteur"])
        self.envoyer(200, {"efface": 1})


def main():
    if ESSAI and ECOUTE != "127.0.0.1":
        sys.exit("EVEIL_ESSAI_COURRIEL n'est permis qu'avec EVEIL_ECOUTE=127.0.0.1")
    if not ESSAI and not (EQUIPE and AUD and LOCUTEURS):
        log.warning("Access ou EVEIL_LOCUTEURS manquant : tout sera refusé (403)")
    DONNEES.mkdir(parents=True, exist_ok=True)
    mots()
    moteur()
    log.info("captation sur %s:%d, %d locuteur(s), verdict %s, dépôt des réveils %s", ECOUTE, PORT, len(LOCUTEURS),
             "oui" if _moteur["ok"] else "non", "ouvert" if DEPOT_JETON else "fermé (pas de jeton)")

    def purges():
        while True:
            try:
                purger_reveils()
            except Exception as e:  # une purge ratée ne tue pas la page
                log.warning("purge des réveils : %s", e)
            time.sleep(3600)

    threading.Thread(target=purges, daemon=True).start()
    ThreadingHTTPServer((ECOUTE, PORT), Gestionnaire).serve_forever()


if __name__ == "__main__":
    main()
