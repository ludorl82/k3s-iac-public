#!/usr/bin/env python3
"""Le script du banc : toujours le même, pour toutes les mesures.

Roule dans le conteneur « banc » d'un Job jetable créé par veille.py, à côté
du serveur sous test (Ollama ou llama.cpp, conteneur « serveur », un sidecar
natif). Bibliothèque standard seulement : l'image est python:3.13-slim.

Deux modes (BANC_MODE) :
  prefetch  télécharge le modèle dans le cache de bob (/cache), SANS GPU,
            pendant que l'Ollama de l'hôte sert encore le chat du site ;
  mesure    jetons par seconde, délai avant le premier jeton, mémoire vidéo,
            puis les suites de qualité (/banc/test-*.json).

Le résultat sort sur UNE ligne « BANC-RESULTAT {json} », que veille.py lit
dans le journal du pod. Ce script n'a aucun identifiant AWS.
"""
import glob
import json
import os
import re
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request

MOTEUR = os.environ["BANC_MOTEUR"]            # ollama | llamacpp
SOURCE = os.environ["BANC_SOURCE"]            # qwen3:8b | unsloth/X-GGUF:Q4_K_M | X-GGUF:Q4_K_M|Q8_0
URL = os.environ.get("BANC_URL", "")
CACHE = "/cache"
PARAMS = json.loads(os.environ.get("BANC_PARAMS", "{}"))
CONTEXTE = int(PARAMS.get("contexte", 8192))
REPETITIONS = int(PARAMS.get("repetitions", 3))
JETONS = int(PARAMS.get("jetons_generes", 256))
TAILLE_MAX_GO = float(PARAMS.get("taille_max_go", 32))
DEBUT = time.time()


def journal(msg):
    print(f"[banc {time.time() - DEBUT:7.1f}s] {msg}", flush=True)


def resultat(**champs):
    print("BANC-RESULTAT " + json.dumps(champs, ensure_ascii=False), flush=True)


def http(methode, url, corps=None, delai=60, entetes=None):
    data = json.dumps(corps).encode() if corps is not None else None
    req = urllib.request.Request(url, data=data, method=methode,
                                 headers={"Content-Type": "application/json", **(entetes or {})})
    with urllib.request.urlopen(req, timeout=delai) as r:
        return json.loads(r.read() or b"{}")


# --------------------------------------------------------------------------
# Téléchargement (mode prefetch)
# --------------------------------------------------------------------------

def fichiers_gguf(depot, quant):
    """Les fichiers du dépôt Hugging Face qui portent la quantification
    demandée (un seul fichier, ou toutes les parties d'un GGUF découpé). Le
    nom le plus court gagne : « Q4_K_M » préfère X-Q4_K_M à X-UD-Q4_K_M."""
    arbre = http("GET", f"https://huggingface.co/api/models/{depot}/tree/main?recursive=true")
    motif = re.compile(rf"[-_.]{re.escape(quant)}(-\d{{5}}-of-\d{{5}})?\.gguf$", re.I)
    trouves = [f for f in arbre if f.get("type") == "file" and motif.search(f["path"])
               and "mmproj" not in f["path"].lower()]
    if not trouves:
        return []
    groupes = {}
    for f in trouves:
        cle = re.sub(r"-\d{5}-of-\d{5}", "", f["path"])
        groupes.setdefault(cle, []).append(f)
    meilleur = min(groupes, key=len)
    return sorted(groupes[meilleur], key=lambda f: f["path"])


def telecharger(depot, chemin, taille, dest):
    if os.path.exists(dest) and os.path.getsize(dest) == taille:
        journal(f"déjà en cache : {chemin}")
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    partiel = dest + ".part"
    deja = os.path.getsize(partiel) if os.path.exists(partiel) else 0
    req = urllib.request.Request(f"https://huggingface.co/{depot}/resolve/main/{chemin}",
                                 headers={"Range": f"bytes={deja}-"} if deja else {})
    journal(f"téléchargement {chemin} ({taille / 1e9:.1f} Go, reprise à {deja / 1e9:.1f})")
    with urllib.request.urlopen(req, timeout=120) as r, open(partiel, "ab" if deja else "wb") as f:
        if deja and r.status != 206:      # pas de reprise : on recommence
            f.seek(0)
            f.truncate()
        while bloc := r.read(8 << 20):
            f.write(bloc)
    if os.path.getsize(partiel) != taille:
        raise RuntimeError(f"taille inattendue pour {chemin}")
    os.replace(partiel, dest)


def prefetch():
    if MOTEUR == "llamacpp":
        # « Q4_K_M|Q8_0 » : la première quantification présente gagne. Certains
        # dépôts (ggml-org) ne publient que Q8_0 et BF16 pour les petits modèles.
        depot, quants = SOURCE.rsplit(":", 1)
        for quant in quants.split("|"):
            if fichiers := fichiers_gguf(depot, quant):
                break
        else:
            return resultat(statut="introuvable", detail=f"aucun GGUF {quants} dans {depot}")
        taille = sum(f.get("size", 0) for f in fichiers)
        if taille / 1e9 > TAILLE_MAX_GO:
            return resultat(statut="trop_gros", quant=quant, taille_go=round(taille / 1e9, 1))
        for f in fichiers:
            telecharger(depot, f["path"], f["size"], f"{CACHE}/gguf/{depot}/{f['path']}")
        return resultat(statut="ok", quant=quant, taille_go=round(taille / 1e9, 1),
                        fichier=f"gguf/{depot}/{fichiers[0]['path']}")
    attendre_serveur(600)
    journal(f"ollama pull {SOURCE}")
    http("POST", f"{URL}/api/pull", {"model": SOURCE, "stream": False}, delai=3 * 3600)
    tailles = {m["name"]: m["size"] for m in http("GET", f"{URL}/api/tags").get("models", [])}
    taille = tailles.get(SOURCE) or tailles.get(SOURCE + ":latest") or 0
    if taille / 1e9 > TAILLE_MAX_GO:
        return resultat(statut="trop_gros", taille_go=round(taille / 1e9, 1))
    resultat(statut="ok", taille_go=round(taille / 1e9, 1))


# --------------------------------------------------------------------------
# Serveur et mémoire vidéo
# --------------------------------------------------------------------------

class NeRentrePas(RuntimeError):
    pass


def attendre_serveur(delai):
    """Prêt = /api/version (Ollama) ou /health 200 (llama.cpp, qui charge le
    modèle AVANT de répondre 200 : ce délai est donc le chargement).

    Un llama.cpp qui manque de mémoire meurt en 1 à 2 s et Kubernetes le
    relance avec un délai qui double (10, 20, 40, 80 s…). Chaque relance
    répond 503 un instant : remettre l'attente à zéro à chaque 503 a coûté
    près de 5 min au 27B sur une carte (2026-10-31). On compte donc les
    morts en chargement : deux morts, ou 90 s depuis la première sans jamais
    répondre 200, et c'est un échec. Un modèle qui rentre ne meurt jamais."""
    chemin = "/api/version" if MOTEUR == "ollama" else "/health"
    vu_en_chargement, en_chargement = False, False
    morts, premiere_mort = 0, None
    fin = time.time() + delai
    while time.time() < fin:
        # Jamais joignable : llama.cpp peut aussi mourir AVANT d'ouvrir son
        # port (premier passage, 2026-10-29 : 7 min perdues). veille.py lit le
        # journal du serveur et dit si c'était la mémoire (ne_rentre_pas) ou
        # une vraie panne.
        if not vu_en_chargement and time.time() - DEBUT > 120:
            raise RuntimeError("serveur jamais joignable en 120 s")
        try:
            with urllib.request.urlopen(URL + chemin, timeout=5) as r:
                if r.status == 200:
                    return time.time() - DEBUT
        except urllib.error.HTTPError:          # 503 « Loading model »
            vu_en_chargement = en_chargement = True
        except OSError:
            if en_chargement:                   # il chargeait, il ne répond plus : mort
                en_chargement = False
                morts += 1
                premiere_mort = premiere_mort or time.time()
                journal(f"serveur mort pendant le chargement ({morts})")
            if morts >= 2 or (premiere_mort and time.time() - premiere_mort > 90):
                raise NeRentrePas(f"le serveur est mort {morts} fois pendant le chargement (mémoire vidéo ?)")
        time.sleep(0.5)                         # une relance ne répond 503 qu'un instant
    raise RuntimeError(f"serveur pas prêt après {delai} s")


def vram():
    sortie = subprocess.run(["nvidia-smi", "--query-gpu=index,memory.used,memory.total",
                             "--format=csv,noheader,nounits"],
                            capture_output=True, text=True, timeout=20).stdout
    cartes = {}
    for ligne in sortie.strip().splitlines():
        i, utilise, total = (x.strip() for x in ligne.split(","))
        cartes[i] = (int(utilise), int(total))
    return cartes


class Echantillonneur(threading.Thread):
    """Le pic de mémoire vidéo par carte, relevé chaque seconde."""

    def __init__(self):
        super().__init__(daemon=True)
        self.pic, self.total, self.actif = {}, {}, True

    def run(self):
        while self.actif:
            try:
                for i, (utilise, total) in vram().items():
                    self.pic[i] = max(self.pic.get(i, 0), utilise)
                    self.total[i] = total
            except Exception:
                pass
            time.sleep(1)


# --------------------------------------------------------------------------
# Requêtes au modèle (API compatible OpenAI, la même pour les deux moteurs)
# --------------------------------------------------------------------------

def nom_modele():
    return SOURCE if MOTEUR == "ollama" else "banc"


def flux(messages, max_tokens):
    """Une requête en flux. Rend (délai avant le premier jeton, durée totale,
    jetons du prompt, jetons générés). Le premier jeton compte aussi le
    raisonnement (reasoning_content) : c'est le moment où le modèle répond."""
    corps = {"model": nom_modele(), "messages": messages, "max_tokens": max_tokens,
             "temperature": 0, "stream": True, "stream_options": {"include_usage": True}}
    req = urllib.request.Request(f"{URL}/v1/chat/completions", data=json.dumps(corps).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    premier, morceaux, usage = None, 0, {}
    with urllib.request.urlopen(req, timeout=600) as r:
        for brut in r:
            ligne = brut.decode("utf-8", "replace").strip()
            if not ligne.startswith("data:") or ligne == "data: [DONE]":
                continue
            evt = json.loads(ligne[5:])
            usage = evt.get("usage") or usage
            for choix in evt.get("choices") or []:
                d = choix.get("delta") or {}
                if d.get("content") or d.get("reasoning_content") or d.get("reasoning"):
                    premier = premier or time.time()
                    morceaux += 1
    fin = time.time()
    return (premier or fin) - t0, fin - t0, usage.get("prompt_tokens", 0), \
        usage.get("completion_tokens", morceaux), (fin - (premier or fin))


TEXTE_LONG = (
    "Le labo de Ludo est un petit centre de données maison : un routeur pfSense, "
    "un commutateur, une grappe Kubernetes k3s sur une dizaine de machines, un NAS "
    "QNAP, un onduleur, et bob, la machine aux trois cartes graphiques qui fait "
    "tourner les modèles de langage du site. Chaque changement passe par un dépôt "
    "git et une revue avant d'être déployé, et chaque panne finit en article. ")


def performance():
    courtes, longues = [], []
    for n in range(REPETITIONS):
        ttft, total, _, jetons, decode = flux(
            [{"role": "user", "content": "Raconte l'histoire du hockey au Québec en environ 200 mots."}],
            JETONS)
        courtes.append({"ttft_s": round(ttft, 3), "jetons": jetons,
                        "decode_jps": round((jetons - 1) / decode, 1) if decode > 0 and jetons > 1 else None})
        # Un préfixe différent à chaque fois : sinon le cache de prompt du
        # serveur rend la deuxième passe gratuite et le chiffre ne veut rien dire.
        long = f"Passe {n} du {time.time()}.\n" + TEXTE_LONG * 40 + "\nRésume ce texte en une phrase."
        ttft, total, prompt, _, _ = flux([{"role": "user", "content": long}], 16)
        longues.append({"ttft_s": round(ttft, 3), "jetons_prompt": prompt,
                        "prefill_jps": round(prompt / ttft, 1) if ttft > 0 and prompt else None})
        journal(f"passe {n} : {courtes[-1]} {longues[-1]}")

    def med(liste, cle):
        v = [x[cle] for x in liste if x[cle] is not None]
        return round(statistics.median(v), 3) if v else None

    return {"ttft_court_s": med(courtes, "ttft_s"), "decode_jps": med(courtes, "decode_jps"),
            "ttft_long_s": med(longues, "ttft_s"), "prefill_jps": med(longues, "prefill_jps"),
            "jetons_prompt_long": med(longues, "jetons_prompt"),
            "passes": {"courtes": courtes, "longues": longues}}


def demander(messages, outils=None):
    corps = {"model": nom_modele(), "messages": messages, "temperature": 0, "max_tokens": 2048}
    if outils:
        corps["tools"] = outils
    rep = http("POST", f"{URL}/v1/chat/completions", corps, delai=300)
    return rep["choices"][0]["message"]


def sans_reflexion(texte):
    return re.sub(r"<think>.*?</think>", "", texte or "", flags=re.S).strip()


# --------------------------------------------------------------------------
# Suites de qualité. Un type = une fonction ; une suite = un test-*.json.
# Prévus : « paires » (paires minimales QFrBLiMP, par vraisemblance),
# « diagramme » (le diagramme d'architecture du labo).
# --------------------------------------------------------------------------

def verifier_qa(attendu, reponse):
    r = reponse.casefold()
    if "nombre" in attendu:
        nombres = [float(x.replace(",", ".")) for x in re.findall(r"-?\d+(?:[.,]\d+)?", reponse.replace(" ", "").replace(" ", ""))]
        return float(attendu["nombre"]) in nombres
    if "contient_un" in attendu:
        return any(m.casefold() in r for m in attendu["contient_un"])
    if "contient_tous" in attendu:
        return all(m.casefold() in r for m in attendu["contient_tous"])
    if "regex" in attendu:
        return re.search(attendu["regex"], reponse, re.I) is not None
    if "json_egal" in attendu:
        m = re.search(r"\{.*\}", reponse, re.S)
        try:
            return m is not None and json.loads(m.group(0)) == attendu["json_egal"]
        except ValueError:
            return False
    raise ValueError(f"vérification inconnue : {attendu}")


def suite_qa(suite):
    cas = []
    for c in suite["cas"]:
        messages = [{"role": "system", "content": suite["consigne"]}] if suite.get("consigne") else []
        t = time.time()
        try:
            reponse = sans_reflexion(demander(messages + [{"role": "user", "content": c["question"]}]).get("content"))
            ok = verifier_qa(c["attendu"], reponse)
        except Exception as e:
            reponse, ok = f"ERREUR {e}", False
        cas.append({"id": c["id"], "ok": ok, "duree_s": round(time.time() - t, 2), "reponse": reponse[:300]})
    return cas


def suite_outils(suite):
    cas = []
    for c in suite["cas"]:
        messages = [{"role": "system", "content": suite.get("consigne", "")},
                    {"role": "user", "content": c["question"]}]
        t, att = time.time(), c["attendu"]
        try:
            msg = demander(messages, suite["outils"])
            appels = msg.get("tool_calls") or []
            if att.get("aucun_appel"):
                ok = not appels
            else:
                noms = [a["function"]["name"] for a in appels]
                args = " ".join(str(a["function"].get("arguments", "")) for a in appels)
                ok = att["appel"] in noms and all(re.search(m, args, re.I) for m in att.get("arguments_contiennent", []))
            reponse = json.dumps([a["function"] for a in appels], ensure_ascii=False) if appels \
                else sans_reflexion(msg.get("content"))
        except urllib.error.HTTPError as e:
            # Un modèle sans outils (gemma3 dans Ollama) répond 400 : c'est un
            # résultat (« pas d'outils »), pas une panne du banc.
            reponse, ok = f"HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}", False
        except Exception as e:
            reponse, ok = f"ERREUR {e}", False
        cas.append({"id": c["id"], "ok": ok, "duree_s": round(time.time() - t, 2), "reponse": reponse[:300]})
    return cas


TYPES = {"qa": suite_qa, "outils": suite_outils}


# --------------------------------------------------------------------------
# La démonstration : une vraie réponse, avec l'instant de chaque morceau.
# Le site la rejoue telle quelle dans le cast « Bob l'a essayé » du modèle
# (labodeludo.dev scripts/mkcast-essai.py) : le texte ET la cadence sont ceux
# de cette nuit, pas une vitesse moyenne redessinée.
# --------------------------------------------------------------------------

DEMO = {
    "fr": "En trois phrases, c'est quoi un homelab, pis pourquoi quelqu'un en voudrait un dans son sous-sol?",
    "en": "In three sentences, what is a homelab, and why would anyone want one in their basement?",
}
DEMO_JETONS = 1024       # de la marge pour un modèle qui réfléchit quand même
DEMO_MORCEAUX_MAX = 1500


def flux_horodate(question):
    """Une réponse en flux, gardée morceau par morceau : [[secondes depuis
    l'envoi, texte], ...]. Seul le contenu est gardé ; le raisonnement
    (reasoning_content) ne laisse que sa durée.

    La réponse est demandée SANS raisonnement (Ludo, 2026-12-17) : laissé à
    lui-même, chaque modèle raisonne ou non, et l'attente avant le premier mot
    ne se compare plus d'un modèle à l'autre. gpt-oss ne sait pas le couper :
    Ollama le met à son niveau le plus bas, et `reflexion_s` le dit. Seulement
    ici : la vitesse et les suites de qualité gardent le réglage par défaut,
    pour rester comparables aux nuits d'avant."""
    corps = {"model": nom_modele(), "messages": [{"role": "user", "content": question}],
             "max_tokens": DEMO_JETONS, "temperature": 0, "stream": True,
             "stream_options": {"include_usage": True}, "reasoning_effort": "none"}

    def envoyer():
        req = urllib.request.Request(f"{URL}/v1/chat/completions", data=json.dumps(corps).encode(),
                                     headers={"Content-Type": "application/json"})
        return time.time(), urllib.request.urlopen(req, timeout=600)

    try:
        t0, reponse = envoyer()
    except urllib.error.HTTPError as e:
        # Un modèle qui ne raisonne pas peut refuser le réglage : sans lui.
        if e.code != 400:
            raise
        journal("reasoning_effort refusé, demande refaite sans ce réglage")
        del corps["reasoning_effort"]
        t0, reponse = envoyer()
    morceaux, usage, reflexion, fin_motif = [], {}, None, None
    with reponse as r:
        for brut in r:
            ligne = brut.decode("utf-8", "replace").strip()
            if not ligne.startswith("data:") or ligne == "data: [DONE]":
                continue
            evt = json.loads(ligne[5:])
            usage = evt.get("usage") or usage
            for choix in evt.get("choices") or []:
                d = choix.get("delta") or {}
                fin_motif = choix.get("finish_reason") or fin_motif
                if d.get("reasoning_content") or d.get("reasoning"):
                    reflexion = time.time() - t0
                if d.get("content") and len(morceaux) < DEMO_MORCEAUX_MAX:
                    morceaux.append([round(time.time() - t0, 4), d["content"]])
    texte = "".join(m[1] for m in morceaux)
    duree = morceaux[-1][0] - morceaux[0][0] if len(morceaux) > 1 else 0
    return {"question": question, "events": morceaux,
            # Les morceaux du contenu, donc ce que le cast montre ; le total du
            # serveur compte aussi le raisonnement.
            "jetons": len(morceaux), "jetons_serveur": usage.get("completion_tokens"),
            "jps": round((len(morceaux) - 1) / duree, 1) if duree > 0 else None,
            "reflexion_s": round(reflexion, 2) if reflexion else None,
            # Absent avant le 2026-12-17 : le site ne publie un nouvel essai que
            # d'une réponse demandée sans raisonnement.
            "sans_raisonnement_demande": True,
            # Un modèle qui écrit son raisonnement dans le texte (<think>) ou qui
            # est coupé au plafond ne donne pas une réponse à montrer : dit ici,
            # tranché par celui qui fabrique le cast.
            "complet": fin_motif == "stop" and "<think>" not in texte and bool(texte.strip())}


def demonstration():
    """Deux passes par langue, la deuxième gardée : la première paie le cache
    de prompt à froid. Jamais une panne : un raté se dit et le banc continue."""
    sortie = {}
    for langue, question in DEMO.items():
        try:
            flux_horodate(question)
            sortie[langue] = flux_horodate(question)
            journal(f"démonstration {langue} : {sortie[langue]['jetons']} jetons, "
                    f"{sortie[langue]['jps']} j/s, complet={sortie[langue]['complet']}")
        except Exception as e:
            sortie[langue] = {"question": question, "erreur": str(e)[:300]}
            journal(f"démonstration {langue} ratée : {e}")
    return sortie


def qualite():
    resultats = {}
    for chemin in sorted(glob.glob("/banc/test-*.json")):
        with open(chemin) as f:
            suite = json.load(f)
        fonction = TYPES.get(suite["type"])
        if fonction is None:
            resultats[suite["id"]] = {"statut": f"type inconnu : {suite['type']}"}
            continue
        cas = fonction(suite)
        resultats[suite["id"]] = {"titre": suite["titre"], "score": sum(c["ok"] for c in cas),
                                  "sur": len(cas), "cas": cas}
        journal(f"qualité {suite['id']} : {resultats[suite['id']]['score']}/{len(cas)}")
    return resultats


def mesure():
    echantillons = Echantillonneur()
    echantillons.start()
    sortie = {"statut": "ok", "erreurs": []}
    try:
        pret = attendre_serveur(900)
        sortie["pret_s"] = round(pret, 1)
        if MOTEUR == "ollama":
            t = time.time()
            http("POST", f"{URL}/api/generate", {"model": SOURCE, "prompt": "", "keep_alive": -1,
                                                  "options": {"num_ctx": CONTEXTE}}, delai=900)
            sortie["chargement_s"] = round(time.time() - t, 1)
            for m in http("GET", f"{URL}/api/ps").get("models", []):
                if m["name"] in (SOURCE, SOURCE + ":latest") and m["size"]:
                    sortie["taille_go"] = round(m["size"] / 1e9, 2)
                    sortie["part_gpu"] = round(m["size_vram"] / m["size"], 3)
        else:
            # llama.cpp a chargé le modèle avant de répondre 200 sur /health.
            sortie["chargement_s"] = sortie["pret_s"]
            sortie["part_gpu"] = 1.0
        sortie["perf"] = performance()
        sortie["qualite"] = qualite()
        sortie["demo"] = demonstration()
    except NeRentrePas as e:
        # Un résultat, pas une panne : le modèle ne tient pas sur ces cartes.
        sortie["statut"] = "ne_rentre_pas"
        sortie["erreurs"].append(str(e))
    except Exception as e:
        sortie["statut"] = "echec"
        sortie["erreurs"].append(str(e)[:500])
        journal(f"ÉCHEC : {e}")
    finally:
        echantillons.actif = False
        time.sleep(1.2)
        sortie["vram"] = {"pic_mio": echantillons.pic, "total_mio": echantillons.total,
                          "pic_total_mio": sum(echantillons.pic.values())}
        sortie["duree_s"] = round(time.time() - DEBUT, 1)
        resultat(**sortie)


if __name__ == "__main__":
    if os.environ.get("BANC_MODE") == "prefetch":
        try:
            prefetch()
        except Exception as e:
            resultat(statut="echec", erreurs=[str(e)[:500]])
    else:
        mesure()
