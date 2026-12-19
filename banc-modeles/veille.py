#!/usr/bin/env python3
"""L'orchestrateur du banc d'essai des modèles (CronJob banc-veille).

Chaque nuit, lancé par Cronicle :
  1. cherche du neuf : une version d'Ollama, un build de llama.cpp (au plus un
     par `intervalle_jours`), un modèle ajouté au catalogue, un modèle GGUF
     récent publié sur Hugging Face par un auteur suivi ;
  2. rien de neuf : sort en quelques secondes, sans toucher à bob ;
  3. sinon, télécharge les modèles dans le cache de bob par des Jobs SANS GPU,
     pendant que l'Ollama de l'hôte sert encore le chat du site ;
  4. met l'Ollama de bob en pause (SSH, commande forcée banc-ctl), crée un Job
     jetable par mesure (moteur × version × modèle × config de cartes), lit le
     résultat dans le journal du pod et l'écrit dans S3 ;
  5. relance l'Ollama de bob, quoi qu'il arrive (finally ; et côté bob, un
     minuteur de 2 h le relance même si ce pod meurt).

Pendant la fenêtre, la sonde Kuma « Ollama (bob) » est en pause : le banc
arrête Ollama exprès, ce n'est pas une panne (uptime-kuma-api, installé par
pip au démarrage du pod).

Après une nuit de mesures, deux sorties de plus :
  - un résumé par ntfy (sujet BANC_NTFY_URL, jeton du Secret banc-ntfy,
    facultatif) : une ligne par modèle mesuré ;
  - le fichier public BANC_PUBLIC_S3, à côté du site (labodeludo.dev/banc/),
    que la page /banc/ lit dans le navigateur. Seuls des champs permis, des
    valeurs vérifiées, rien des réponses des modèles. Relu comme un visiteur
    après l'envoi ; un échec rougit la sonde 87.

`python3 veille.py --plan` dit ce qui serait mesuré, sans rien écrire ni
lancer. `python3 veille.py --publier` republie seulement le fichier public à
partir de index.json. Bibliothèque standard + aws CLI + ssh (alpine).
"""
import base64
import datetime as dt
import hashlib
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ICI = os.path.dirname(os.path.abspath(__file__))
NS = "banc-modeles"
BUCKET = os.environ.get("BANC_BUCKET", "")
SSH_CIBLE = os.environ.get("BANC_SSH", "ludorl82@bob.lab.example")
PLAN_SEUL = "--plan" in sys.argv
PUBLIER_SEUL = "--publier" in sys.argv
BILAN = ["rien de neuf"]
RETARDS = []               # un moteur que le banc n'arrive plus à suivre
SONDE_MUETTE = [False]     # la reprise de la sonde Kuma a raté
MAINTENANT = dt.datetime.now(dt.timezone.utc)
DEBUT = time.time()

with open(os.path.join(ICI, "catalogue.json")) as f:
    CATALOGUE = json.load(f)
LIMITES = CATALOGUE["limites"]


def journal(msg):
    print(f"[veille {time.time() - DEBUT:7.1f}s] {msg}", flush=True)


def get_json(url, entetes=None, delai=30):
    req = urllib.request.Request(url, headers={"User-Agent": "banc-modeles", **(entetes or {})})
    with urllib.request.urlopen(req, timeout=delai) as r:
        return json.loads(r.read())


# --------------------------------------------------------------------------
# S3 (par l'aws CLI : pas de boto3 dans alpine)
# --------------------------------------------------------------------------

def s3_lire(cle, defaut):
    if not BUCKET:
        return defaut
    p = subprocess.run(["aws", "s3", "cp", f"s3://{BUCKET}/{cle}", "-"], capture_output=True, text=True)
    if p.returncode != 0:
        if "Not Found" in p.stderr or "NoSuchKey" in p.stderr or "404" in p.stderr:
            return defaut
        raise RuntimeError(f"lecture s3://{BUCKET}/{cle} : {p.stderr.strip()}")
    return json.loads(p.stdout)


def s3_ecrire(cle, objet):
    if PLAN_SEUL or not BUCKET:
        return
    subprocess.run(["aws", "s3", "cp", "-", f"s3://{BUCKET}/{cle}", "--content-type", "application/json"],
                   input=json.dumps(objet, ensure_ascii=False, indent=1), text=True, check=True)


# --------------------------------------------------------------------------
# Veille : versions des moteurs, images, modèles récents
# --------------------------------------------------------------------------

def image_existe(image):
    """HEAD du manifeste, jeton anonyme. Un build de llama.cpp sans image CUDA
    (elle sort quelques minutes après la release, parfois jamais) est sauté."""
    depot, etiquette = image.rsplit(":", 1)
    registre, chemin = depot.split("/", 1)
    if registre == "docker.io":
        jeton = get_json(f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{chemin}:pull")["token"]
        registre = "registry-1.docker.io"
    else:
        jeton = get_json(f"https://{registre}/token?scope=repository:{chemin}:pull")["token"]
    req = urllib.request.Request(f"https://{registre}/v2/{chemin}/manifests/{etiquette}", method="HEAD", headers={
        "Authorization": f"Bearer {jeton}",
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
                  "application/vnd.docker.distribution.manifest.v2+json"})
    try:
        with urllib.request.urlopen(req, timeout=30):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def version_a_mesurer(moteur, etat):
    """La version sous test : la dernière publiée qui a une image, ou celle
    déjà mesurée tant que l'intervalle du moteur n'est pas écoulé."""
    conf = CATALOGUE["moteurs"][moteur]
    deja = etat.get("moteurs", {}).get(moteur)
    if deja and conf.get("intervalle_jours"):
        age = MAINTENANT - dt.datetime.fromisoformat(deja["date"])
        if age < dt.timedelta(days=conf["intervalle_jours"]):
            return deja["version"]
    if moteur == "ollama":
        candidats = [get_json(f"https://api.github.com/repos/{conf['depot']}/releases/latest")["tag_name"].lstrip("v")]
    else:
        # llama.cpp publie ses builds bNNNNN en préversion, des dizaines par
        # jour, et n'en met qu'un de temps en temps en image : à 15 versions
        # regardées, le banc n'en trouvait plus aucune (2026-12-14 au 17) et
        # gardait l'ancienne. 100 est le maximum d'une page de l'API.
        candidats = [r["tag_name"] for r in get_json(f"https://api.github.com/repos/{conf['depot']}/releases?per_page=100")
                     if r["tag_name"].startswith("b")]
    for v in candidats:
        if image_existe(conf["image"].format(version=v)):
            return v
    journal(f"{moteur} : aucune image pour {candidats[:3]}…, on garde {deja and deja['version']}")
    # Garder l'ancienne une nuit ou deux est normal ; plus d'une semaine de
    # retard ne l'est pas, et personne ne lit le journal d'une nuit verte.
    if deja and conf.get("intervalle_jours") and age > dt.timedelta(days=2 * conf["intervalle_jours"]):
        RETARDS.append(f"{moteur} pas mesuré depuis {age.days} jours, aucune image trouvée")
    return deja and deja["version"]


def decouvertes(etat):
    """Modèles GGUF récents des auteurs suivis, sous la taille maximale."""
    d = CATALOGUE["decouverte"]
    vus = etat.get("decouverts", {})
    exclus = [re.compile(x) for x in d.get("exclure", [])]
    trouves = []
    for auteur in d["auteurs"]:
        q = urllib.parse.urlencode([("author", auteur), ("sort", "createdAt"), ("direction", "-1"), ("limit", "30"),
                                    ("filter", "gguf"), ("expand[]", "gguf"), ("expand[]", "createdAt"),
                                    ("expand[]", "downloads"), ("expand[]", "pipeline_tag")])
        for m in get_json(f"https://huggingface.co/api/models?{q}"):
            cree = dt.datetime.fromisoformat(m["createdAt"].replace("Z", "+00:00"))
            params = (m.get("gguf") or {}).get("total") or 0
            if (m["id"] in vus or any(x.search(m["id"]) for x in exclus)
                    or MAINTENANT - cree > dt.timedelta(days=d["age_max_jours"])
                    or not 0 < params <= d["params_max_milliards"] * 1e9
                    or m.get("downloads", 0) < d["telechargements_min"]
                    # Le banc mesure des modèles de clavardage : un GGUF
                    # texte→image (MOSS-Image, 2026-11-04), de reconnaissance
                    # vocale ou de plongements n'a rien à répondre. Sans
                    # étiquette, on essaie : le Qwen3.8-27B de prod n'en a pas.
                    or (m.get("pipeline_tag") or None) not in TACHES_CLAVARDAGE):
                continue
            trouves.append({"id": "hf-" + m["id"].split("/")[-1].lower().removesuffix("-gguf"),
                            "llamacpp": f"{m['id']}:{'|'.join(d['quants'])}", "decouvert": m["id"],
                            "note": f"découvert sur Hugging Face, {params / 1e9:.1f} G paramètres, "
                                    f"{(m.get('gguf') or {}).get('architecture', '?')}"})
    trouves.sort(key=lambda m: m["decouvert"])
    return trouves[:d["par_nuit"]]


TACHES_CLAVARDAGE = {None, "text-generation", "image-text-to-text", "any-to-any"}


def planifier(etat):
    versions = {m: version_a_mesurer(m, etat) for m in CATALOGUE["moteurs"]}
    nouveaux = decouvertes(etat)
    mesures = etat.get("mesures", {})
    plan = []
    for modele in nouveaux + CATALOGUE["modeles"]:
        for moteur, version in versions.items():
            if not version or moteur not in modele:
                continue
            for config in CATALOGUE["configs"]:
                # « configs » d'un modèle : celles où il peut tenir (qwen4,
                # 24,7 Go de poids, n'a rien à faire sur une seule 3060).
                if "configs" in modele and config["id"] not in modele["configs"]:
                    continue
                cle = f"{moteur}|{version}|{modele['id']}|{config['id']}"
                if cle in mesures:
                    continue
                # Un modèle hors référence est mesuré une fois par moteur, pas
                # à chaque nouvelle version : ce sont les références qui
                # racontent l'évolution des moteurs.
                if not modele.get("reference") and any(
                        k.startswith(f"{moteur}|") and k.endswith(f"|{modele['id']}|{config['id']}") for k in mesures):
                    continue
                plan.append({"cle": cle, "moteur": moteur, "version": version, "modele": modele, "config": config,
                             "image": CATALOGUE["moteurs"][moteur]["image"].format(version=version)})
    return versions, plan[:LIMITES["mesures_par_nuit"]]


# --------------------------------------------------------------------------
# Kubernetes (API REST, jeton du ServiceAccount banc-veille)
# --------------------------------------------------------------------------

SA = "/var/run/secrets/kubernetes.io/serviceaccount"
MANQUE_MEMOIRE = re.compile(r"failed to allocate|unable to allocate|out of memory|cudaMalloc failed", re.I)
# Le moteur ne connaît pas ce modèle : rien à mesurer, sur aucune config, avec
# cette version. « unknown model architecture: 'moss_image' » (llama.cpp
# b11977, 2026-11-04 : il meurt en 0,2 s, avant d'ouvrir son port).
NON_SUPPORTE = re.compile(r"unknown model architecture|unknown architecture|unsupported model architecture", re.I)


def k8s(methode, chemin, corps=None, brut=False):
    with open(f"{SA}/token") as f:
        jeton = f.read()
    req = urllib.request.Request(f"https://kubernetes.default.svc{chemin}", method=methode,
                                 data=json.dumps(corps).encode() if corps is not None else None,
                                 headers={"Authorization": f"Bearer {jeton}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60, context=ssl.create_default_context(cafile=f"{SA}/ca.crt")) as r:
        donnees = r.read()
    return donnees.decode("utf-8", "replace") if brut else json.loads(donnees)


def manifeste(nom, item, mode, fichier=None):
    moteur, config = item["moteur"], item["config"]
    params = dict(CATALOGUE["mesure"],
                  taille_max_go=item["modele"].get("taille_max_go", LIMITES["taille_max_go"]))
    gpu = mode == "mesure"
    cartes = config["cartes"] if gpu else "void"
    url = "http://127.0.0.1:11434" if moteur == "ollama" else "http://127.0.0.1:8080"
    if moteur == "ollama":
        serveur = {"env": [{"name": "OLLAMA_HOST", "value": "127.0.0.1:11434"},
                           {"name": "OLLAMA_MODELS", "value": "/cache/ollama"},
                           {"name": "OLLAMA_KEEP_ALIVE", "value": "-1"},
                           {"name": "OLLAMA_CONTEXT_LENGTH", "value": str(params["contexte"])}]}
    else:
        serveur = {"args": ["-m", f"/cache/{fichier}", "-ngl", "999", "-c", str(params["contexte"]),
                            "--host", "127.0.0.1", "--port", "8080", "--jinja",
                            *item["modele"].get("args_llamacpp", [])], "env": []}
    serveur.update(name="serveur", image=item["image"], restartPolicy="Always",
                   volumeMounts=[{"name": "cache", "mountPath": "/cache"}],
                   resources={"requests": {"cpu": "1", "memory": "4Gi"}})
    serveur["env"].append({"name": "NVIDIA_VISIBLE_DEVICES", "value": cartes})
    banc = {"name": "banc", "image": "python:3.13-slim", "command": ["python3", "-u", "/banc/banc.py"],
            "env": [{"name": k, "value": v} for k, v in {
                "BANC_MODE": mode, "BANC_MOTEUR": moteur, "BANC_URL": url,
                "BANC_SOURCE": item["modele"][moteur], "BANC_PARAMS": json.dumps(params),
                # Toutes les cartes pour nvidia-smi : le banc lit la mémoire
                # vidéo de chacune, il n'en alloue aucune.
                "NVIDIA_VISIBLE_DEVICES": "all" if gpu else "void"}.items()],
            "volumeMounts": [{"name": "cache", "mountPath": "/cache"},
                             {"name": "scripts", "mountPath": "/banc", "readOnly": True}],
            "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}}}
    spec = {"nodeSelector": {"kubernetes.io/hostname": "bob"}, "restartPolicy": "Never",
            # llama.cpp n'a rien à télécharger lui-même : le banc s'en charge.
            "initContainers": [] if (mode == "prefetch" and moteur == "llamacpp") else [serveur],
            "containers": [banc],
            "volumes": [{"name": "cache", "hostPath": {"path": "/var/lib/banc-modeles", "type": "DirectoryOrCreate"}},
                        {"name": "scripts", "configMap": {"name": "banc-scripts"}}]}
    if gpu:
        spec["runtimeClassName"] = "nvidia-cdi"
    delai = LIMITES["minutes_par_mesure"] * 60 if gpu else 3 * 3600
    return {"apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": nom, "namespace": NS, "labels": {"app": "banc-modeles", "banc/mode": mode}},
            "spec": {"backoffLimit": 0, "activeDeadlineSeconds": delai, "ttlSecondsAfterFinished": 172800,
                     "template": {"metadata": {"labels": {"app": "banc-modeles"}}, "spec": spec}}}


def lancer(item, mode, fichier=None):
    """Crée le Job, attend sa fin, rend le dict BANC-RESULTAT (ou un échec)."""
    empreinte = hashlib.sha1(f"{item['cle']}|{mode}|{time.time()}".encode()).hexdigest()[:8]
    nom = f"banc-{mode[:4]}-{MAINTENANT:%m%d}-{empreinte}"
    k8s("POST", f"/apis/batch/v1/namespaces/{NS}/jobs", manifeste(nom, item, mode, fichier))
    journal(f"{nom} : {mode} {item['cle']}")
    while True:
        time.sleep(10)
        st = k8s("GET", f"/apis/batch/v1/namespaces/{NS}/jobs/{nom}").get("status", {})
        if st.get("succeeded") or st.get("failed"):
            break
    pods = k8s("GET", f"/api/v1/namespaces/{NS}/pods?labelSelector=job-name%3D{nom}")["items"]
    sortie = None
    for pod in pods:
        try:
            log = k8s("GET", f"/api/v1/namespaces/{NS}/pods/{pod['metadata']['name']}/log?container=banc", brut=True)
        except urllib.error.HTTPError:
            continue
        for ligne in log.splitlines():
            if ligne.startswith("BANC-RESULTAT "):
                sortie = json.loads(ligne[len("BANC-RESULTAT "):])
        # Le serveur qui redémarre en boucle se lit ici. Manque de mémoire
        # dans son journal = le modèle ne tient pas sur ces cartes : un
        # résultat, pas une panne du banc.
        for c in pod.get("status", {}).get("initContainerStatuses", []):
            if sortie is not None and c["name"] == "serveur":
                sortie["redemarrages_serveur"] = c.get("restartCount", 0)
                if sortie.get("statut") == "echec" and c.get("restartCount"):
                    try:
                        precedent = k8s("GET", f"/api/v1/namespaces/{NS}/pods/{pod['metadata']['name']}"
                                               "/log?container=serveur&previous=true", brut=True)
                    except urllib.error.HTTPError:
                        precedent = ""
                    memoire = [l for l in precedent.splitlines() if MANQUE_MEMOIRE.search(l)]
                    inconnu = [l for l in precedent.splitlines() if NON_SUPPORTE.search(l)]
                    if inconnu:
                        sortie["statut"] = "non_supporte"
                        sortie["erreurs"] = sortie.get("erreurs", []) + [inconnu[-1].strip()[:300]]
                    elif memoire:
                        sortie["statut"] = "ne_rentre_pas"
                        sortie["erreurs"] = sortie.get("erreurs", []) + [memoire[-1].strip()[:300]]
    return sortie or {"statut": "echec", "erreurs": [f"pas de BANC-RESULTAT dans {nom} ({st})"]}


def ssh_bob(action):
    p = subprocess.run(["ssh", "-i", "/etc/banc-ssh/id_ed25519", "-o", "BatchMode=yes",
                        "-o", "UserKnownHostsFile=/etc/banc-hotes/known_hosts", "-o", "StrictHostKeyChecking=yes",
                        "-o", "ConnectTimeout=15", SSH_CIBLE, action],
                       capture_output=True, text=True, timeout=900)
    journal(f"bob {action} (code {p.returncode}) : {p.stdout.strip()} {p.stderr.strip()}")
    if p.returncode != 0:
        raise RuntimeError(f"ssh bob {action} : code {p.returncode}")
    return p.stdout.strip()


# LE BAIL DE LA NUIT (2026-12-09). La session de nuit (nixos-iac
# scripts/night/bob-lease.sh) pose un bail sur bob pendant qu'elle se sert de son
# Ollama ; `banc-ctl pause` refuse alors de le couper (code 3). On attend que le
# bail tombe AVANT de mettre la sonde Kuma en pause : pendant l'attente, Ollama
# sert la nuit et reste surveillé. Au-delà de BANC_ATTENTE_BAIL_MIN, la fenêtre
# est abandonnée : le job rougit en le disant, rien n'est coupé.
def attendre_bail(minutes=None, pas=300):
    minutes = int(os.environ.get("BANC_ATTENTE_BAIL_MIN", "60")) if minutes is None else minutes
    fin = time.time() + minutes * 60
    while True:
        etat = ssh_bob("etat")
        bail = next((l.split(":", 1)[1].strip() for l in etat.splitlines() if l.startswith("bail:")), "libre")
        if bail == "libre":
            return
        if time.time() >= fin:
            raise RuntimeError(f"bob occupé par la nuit ({bail}) depuis {minutes} min : fenêtre abandonnée")
        journal(f"bob occupé par la nuit ({bail}) : nouvel essai dans {pas // 60} min")
        time.sleep(pas)


# --------------------------------------------------------------------------

def resume(cle_s3, item, r):
    perf = r.get("perf") or {}
    return {"cle": item["cle"], "fichier": cle_s3, "date": MAINTENANT.isoformat(timespec="seconds"),
            "moteur": item["moteur"], "version": item["version"], "modele": item["modele"]["id"],
            "config": item["config"]["id"], "statut": r.get("statut"), "quant": r.get("quant"),
            "taille_go": r.get("taille_go"),
            "part_gpu": r.get("part_gpu"), "decode_jps": perf.get("decode_jps"),
            "prefill_jps": perf.get("prefill_jps"), "ttft_court_s": perf.get("ttft_court_s"),
            "chargement_s": r.get("chargement_s"), "vram_pic_total_mio": (r.get("vram") or {}).get("pic_total_mio"),
            "qualite": {k: f"{v['score']}/{v['sur']}" for k, v in (r.get("qualite") or {}).items() if "score" in v}}


def enregistrer(etat, index, item, r, vram_depart=None):
    cle_s3 = f"resultats/{MAINTENANT:%Y/%m/%d}/{item['cle'].replace('|', '_').replace('/', '-')}.json"
    complet = {"schema": 1, "date": MAINTENANT.isoformat(timespec="seconds"), "moteur": item["moteur"],
               "version": item["version"], "image": item["image"], "modele": item["modele"],
               "config": item["config"], "vram_depart": vram_depart, **r}
    s3_ecrire(cle_s3, complet)
    etat.setdefault("mesures", {})[item["cle"]] = cle_s3
    index.append(resume(cle_s3, item, r))
    s3_ecrire("etat.json", etat)
    s3_ecrire("index.json", index)


def main():
    if PUBLIER_SEUL:
        return 0 if publier(s3_lire("index.json", [])) else 1
    etat = s3_lire("etat.json", {})
    versions, plan = planifier(etat)
    journal(f"versions sous test : {versions}")
    if not plan:
        journal("rien de neuf : bob n'est pas touché")
        return 0
    for item in plan:
        journal(f"au plan : {item['cle']}")
    if PLAN_SEUL:
        return 0
    index = s3_lire("index.json", [])
    for moteur, version in versions.items():
        if version:
            ancien = etat.get("moteurs", {}).get(moteur, {})
            if ancien.get("version") != version:
                etat.setdefault("moteurs", {})[moteur] = {"version": version, "date": MAINTENANT.isoformat()}

    # 1. Téléchargements, sans GPU, une fois par (moteur, source).
    fichiers, prets = {}, []
    for item in plan:
        source = (item["moteur"], item["modele"][item["moteur"]])
        if source not in fichiers:
            fichiers[source] = lancer(item, "prefetch")
        pre = fichiers[source]
        if pre.get("statut") == "ok":
            prets.append((item, pre.get("fichier"), pre.get("taille_go"), pre.get("quant")))
        elif pre.get("statut") in ("trop_gros", "introuvable"):
            enregistrer(etat, index, item, pre)          # réponse définitive, pas de nouvel essai
        else:
            journal(f"téléchargement raté, réessai la nuit prochaine : {item['cle']} {pre}")
    for item in plan:
        if item["modele"].get("decouvert"):
            etat.setdefault("decouverts", {})[item["modele"]["decouvert"]] = MAINTENANT.isoformat()
    s3_ecrire("etat.json", etat)
    if not prets:
        BILAN[0] = "aucun téléchargement réussi"
        return 1

    # 2. La fenêtre : l'Ollama de bob en pause, les mesures, la reprise.
    echecs = 0
    refuses = {}        # (moteur, version, modèle) → résultat non_supporte
    attendre_bail()
    sonde_kuma(pause=True)
    try:
        vram_depart = ssh_bob("pause")
        pause = time.time()
        try:
            for item, fichier, taille, quant in prets:
                # La fenêtre compte à partir de la pause : les téléchargements
                # n'enlèvent rien au chat, ils ne mangent pas la fenêtre.
                if time.time() - pause > LIMITES["fenetre_minutes"] * 60:
                    journal(f"fenêtre écoulée, reporté : {item['cle']}")
                    continue
                refus = refuses.get((item["moteur"], item["version"], item["modele"]["id"]))
                if refus:
                    # Même fichier, même moteur : les autres cartes n'y
                    # changent rien. Pas de GPU pour rien.
                    journal(f"{item['cle']} : non pris en charge (vu sur {refus['config_vue']}), sauté")
                    enregistrer(etat, index, item, {k: v for k, v in refus.items() if k != "vram"}, vram_depart)
                    continue
                r = lancer(item, "mesure", fichier)
                r.setdefault("taille_go", taille)
                r.setdefault("quant", quant)
                echecs += r.get("statut") == "echec"
                if r.get("statut") == "non_supporte":
                    refuses[(item["moteur"], item["version"], item["modele"]["id"])] = dict(
                        r, config_vue=item["config"]["id"])
                journal(f"{item['cle']} : {json.dumps(resume('', item, r), ensure_ascii=False)}")
                enregistrer(etat, index, item, r, vram_depart)
        finally:
            ssh_bob("reprise")
    finally:
        # Après « reprise », qui rend la main une fois le 27B chargé : la
        # sonde repart sur un Ollama qui répond.
        SONDE_MUETTE[0] = not sonde_kuma(pause=False)
    BILAN[0] = f"{len(prets)} mesures, {echecs} en échec"
    if refuses:
        BILAN[0] += f", {len(refuses)} modèle(s) non pris en charge"
    nuit = [r for r in index if r.get("date") == MAINTENANT.isoformat(timespec="seconds")]
    ntfy_resume(nuit)
    if not publier(index):
        BILAN[0] += " ; fichier public NON publié"
        return 1
    return 1 if echecs else 0


# --------------------------------------------------------------------------
# Les sorties : le résumé ntfy et le fichier public
# --------------------------------------------------------------------------

# « non_supporte » reste hors du fichier public : un modèle que le moteur ne
# sait pas lire ne dit rien du moteur ni des cartes (la page /banc/ ne le
# connaît pas non plus). Il reste dans index.json et dans le résumé ntfy.
STATUTS = {"ok", "ne_rentre_pas", "trop_gros", "echec", "introuvable"}
NOM_PERMIS = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
VERSION_PERMISE = re.compile(r"^[0-9a-z][0-9a-z.]{0,30}$")
QUANT_PERMIS = re.compile(r"^[A-Za-z0-9_]{1,20}$")
SCORE_PERMIS = re.compile(r"^\d{1,3}/\d{1,3}$")
NOMBRES = ("taille_go", "part_gpu", "decode_jps", "prefill_jps", "ttft_court_s", "chargement_s",
           "vram_pic_total_mio")
MOTEURS_LISIBLES = {"llamacpp": "llama.cpp", "ollama": "Ollama"}
SUITES_LISIBLES = {"base": "base", "outils-ha": "outils", "quebecois": "québécois"}
STATUTS_LISIBLES = {"ne_rentre_pas": "n'entre pas", "trop_gros": "trop gros", "echec": "échec",
                    "introuvable": "introuvable", "non_supporte": "non pris en charge par le moteur"}


def exclu(modele_id):
    """Un modèle de test (ggml-org « spec-for-testing ») n'est pas un résultat."""
    return any(re.search(x, modele_id) for x in CATALOGUE["decouverte"].get("exclure", []))


def ligne_publique(r):
    """Une ligne de index.json → une ligne publique, ou None. Liste blanche de
    champs, chaque valeur vérifiée : une valeur inattendue fait tomber la
    ligne, jamais passer tel quel (le nom d'un modèle vient de Hugging Face)."""
    modele = str(r.get("modele", "")).removeprefix("hf-")
    if (r.get("moteur") not in MOTEURS_LISIBLES or r.get("statut") not in STATUTS
            or r.get("config") not in {c["id"] for c in CATALOGUE["configs"]}
            or not NOM_PERMIS.match(modele) or exclu(r.get("modele", ""))
            or not VERSION_PERMISE.match(str(r.get("version", "")))
            or not re.match(r"^\d{4}-\d{2}-\d{2}T", str(r.get("date", "")))):
        return None
    sortie = {"date": r["date"][:10], "moteur": r["moteur"], "version": r["version"], "modele": modele,
              "config": r["config"], "statut": r["statut"]}
    if r.get("quant") and QUANT_PERMIS.match(str(r["quant"])):
        sortie["quant"] = r["quant"]
    for k in NOMBRES:
        v = r.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e7:
            sortie[k] = v
    sortie["qualite"] = {k: v for k, v in (r.get("qualite") or {}).items()
                         if k in ("base", "outils-ha", "quebecois") and SCORE_PERMIS.match(str(v))}
    return sortie


def envoyer_r2(corps):
    """Dépose le même fichier dans le bucket R2 que sert le Worker
    labodeludo-live (cloudflare-iac), pour le passage de la prod du site de S3
    à Cloudflare Pages : Pages ne prend pas de fichier déposé à côté. Dès que
    R2 porte le fichier, c'est lui que le site sert, et la relecture de
    publier() le vérifie.

    Sans BANC_PUBLIC_R2 ou sans la clé R2 (Secret banc-modeles-r2 absent), ne
    fait rien et rend True : S3 reste la seule cible, comme avant."""
    cible = os.environ.get("BANC_PUBLIC_R2")
    cle, secret, point = (os.environ.get(k) for k in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT"))
    if not (cible and cle and secret and point):
        return True
    # La clé R2 remplace la clé AWS pour cet appel seulement. Les deux réglages
    # de somme de contrôle : l'aws CLI récent en ajoute une par défaut, que R2
    # n'accepte pas toujours.
    env = dict(os.environ, AWS_ACCESS_KEY_ID=cle, AWS_SECRET_ACCESS_KEY=secret,
               AWS_REGION="auto", AWS_DEFAULT_REGION="auto",
               AWS_REQUEST_CHECKSUM_CALCULATION="when_required",
               AWS_RESPONSE_CHECKSUM_VALIDATION="when_required")
    p = subprocess.run(["aws", "s3", "cp", "-", cible, "--endpoint-url", point,
                        "--content-type", "application/json", "--only-show-errors"],
                       input=corps, text=True, capture_output=True, env=env)
    if p.returncode != 0:
        journal(f"fichier public : envoi vers R2 raté : {p.stderr.strip()}")
        return False
    return True


def publier(index):
    """Écrit le fichier public à côté du site, puis le relit comme un visiteur.
    Rend False si l'un ou l'autre rate (la sonde 87 rougit). Sans
    BANC_PUBLIC_S3, ne fait rien et rend True."""
    cible, url = os.environ.get("BANC_PUBLIC_S3"), os.environ.get("BANC_PUBLIC_URL")
    if not cible or PLAN_SEUL:
        return True
    lignes = [x for x in (ligne_publique(r) for r in index) if x]
    genere = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    public = {"schema": 1, "genere": genere,
              "configs": {c["id"]: c["libelle"] for c in CATALOGUE["configs"]},
              "tests": {"base": "test-base.json", "outils-ha": "test-outils-ha.json",
                        "quebecois": "test-quebecois.json"},
              "mesures": lignes}
    corps = json.dumps(public, ensure_ascii=False)
    p = subprocess.run(["aws", "s3", "cp", "-", cible, "--content-type", "application/json",
                        "--cache-control", "public, max-age=300", "--only-show-errors"],
                       input=corps, text=True, capture_output=True)
    if p.returncode != 0:
        journal(f"fichier public : envoi raté : {p.stderr.strip()}")
        return False
    if not envoyer_r2(corps):
        return False
    if url:
        try:
            servi = get_json(f"{url}?v={int(time.time())}").get("genere")
        except (OSError, ValueError) as e:
            servi = f"illisible ({e})"
        if servi != genere:
            journal(f"fichier public : envoyé {genere}, le site sert {servi}")
            return False
    journal(f"fichier public : {len(lignes)} lignes sur {len(index)}, {genere}")
    return True


def ntfy_resume(nuit):
    """Le résumé de la nuit sur le téléphone de Ludo : une ligne par modèle.
    Seulement les nuits où il y a eu des mesures ; un envoi raté n'est pas une
    panne du banc (c'est Kuma qui dit si le banc a roulé)."""
    url, jeton = os.environ.get("BANC_NTFY_URL"), os.environ.get("BANC_NTFY_TOKEN")
    if not nuit or PLAN_SEUL:
        return
    groupes = {}
    for r in nuit:
        if exclu(r.get("modele", "")):
            continue
        cle = (r["modele"].removeprefix("hf-"), MOTEURS_LISIBLES.get(r["moteur"], r["moteur"]), r["version"])
        groupes.setdefault(cle, []).append(r)
    lignes = []
    for (modele, moteur, version), rs in groupes.items():
        parts = []
        for r in sorted(rs, key=lambda r: r["config"]):
            cartes = "1 carte" if r["config"].startswith("1x") else "3 cartes"
            if r.get("statut") == "ok":
                q = r.get("qualite") or {}
                parts.append(f"{cartes} {str(r.get('decode_jps')).replace('.', ',')} j/s" + "".join(
                    f", {nom} {q[k]}" for k, nom in SUITES_LISIBLES.items() if k in q))
            else:
                parts.append(f"{cartes} : {STATUTS_LISIBLES.get(r.get('statut'), r.get('statut'))}")
        lignes.append(f"{modele} ({moteur} {version}) : " + " ; ".join(parts))
    if not lignes:
        return
    titre = f"Banc d'essai : {len(lignes)} modèle{'s' if len(lignes) > 1 else ''} cette nuit"
    corps = "\n".join(lignes)
    if not url or not jeton:
        journal(f"ntfy (pas de jeton) : {titre} | {corps}")
        return
    req = urllib.request.Request(url, data=corps.encode(), method="POST", headers={
        "Authorization": f"Bearer {jeton}", # Un en-tête HTTP est en latin-1 : ntfy décode le RFC 2047.
        "X-Title": "=?UTF-8?B?" + base64.b64encode(titre.encode()).decode() + "?=",
        "X-Tags": "test_tube", "X-Priority": "low", "X-Click": "https://labodeludo.dev/banc/"})
    try:
        urllib.request.urlopen(req, timeout=15).read()
        journal(f"ntfy : {titre}")
    except OSError as e:
        journal(f"ntfy raté (sans effet sur le code) : {e}")


def sonde_kuma(pause):
    """Met en pause (ou relance) la sonde Kuma d'Ollama sur bob (BANC_KUMA_SONDE).
    Une pause ratée ne bloque pas le banc : au pire, une fausse alerte. Une
    relance ratée laisserait la sonde muette sans que personne le voie : elle
    rougit la nuit sur la sonde 87 (SONDE_MUETTE). Rend True si tout va bien."""
    sonde = os.environ.get("BANC_KUMA_SONDE")
    if not sonde or PLAN_SEUL:
        return True
    geste = "pause" if pause else "relance"
    try:
        from uptime_kuma_api import UptimeKumaApi
    except ImportError:
        journal(f"uptime-kuma-api absent : pas de {geste} de la sonde Kuma {sonde}")
        return True        # même processus : sans bibliothèque, rien n'a été mis en pause
    if not os.environ.get("KUMA_PASS"):
        journal(f"Secret banc-kuma absent : pas de {geste} de la sonde Kuma {sonde}")
        return True
    url = os.environ.get("BANC_KUMA_URL", "http://uptime-kuma.kuma.svc")
    for essai in range(1, 7):
        try:
            api = UptimeKumaApi(url, timeout=30)    # poignée de main socket.io lente par moments
            try:
                api.login(os.environ["KUMA_USER"], os.environ["KUMA_PASS"])
                (api.pause_monitor if pause else api.resume_monitor)(int(sonde))
            finally:
                api.disconnect()
            journal(f"sonde Kuma {sonde} : {geste} faite")
            return True
        except Exception as e:      # noqa: BLE001 — socket.io lève de tout
            journal(f"sonde Kuma {sonde}, {geste}, essai {essai} : {e}")
            time.sleep(5)
    return False


def pousser_kuma(code, message):
    """Un battement par nuit vers Kuma (sonde 87 « banc-modeles », 26 h) :
    vert même sans rien de neuf, rouge sur un échec ; et l'absence de
    battement (Cronicle arrêté, événement désactivé) rougit toute seule."""
    url = os.environ.get("BANC_KUMA_PUSH")
    if not url or PLAN_SEUL:
        return
    q = urllib.parse.urlencode({"status": "up" if code == 0 else "down", "msg": message[:200]})
    try:
        urllib.request.urlopen(f"{url}?{q}", timeout=10).read()
    except OSError as e:
        journal(f"push Kuma raté (sans effet sur le code) : {e}")


if __name__ == "__main__":
    # activeDeadlineSeconds ou un « delete job » envoient SIGTERM : on le change
    # en sortie normale pour que les finally (reprise de bob, sonde Kuma) passent.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        code = main()
        if SONDE_MUETTE[0]:
            code, BILAN[0] = 1, BILAN[0] + " ; sonde Kuma Ollama (bob) restée EN PAUSE"
        if RETARDS:
            code, BILAN[0] = 1, BILAN[0] + " ; " + " ; ".join(RETARDS)
        pousser_kuma(code, BILAN[0])
    except BaseException as e:
        pousser_kuma(1, f"plantage : {e!r}" + (" ; sonde Kuma restée EN PAUSE" if SONDE_MUETTE[0] else ""))
        raise
    sys.exit(code)
