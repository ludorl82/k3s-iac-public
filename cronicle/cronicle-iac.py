#!/usr/bin/env python3
"""Les événements Cronicle sous git : exporter, comparer.

Ce dépôt (k3s-iac cronicle/evenements/*.yaml, cronicle/categories.yaml) est la
source de vérité des événements. Cronicle garde les siens dans son stockage S3 ;
cet outil dit si les deux divergent. Il n'ÉCRIT jamais dans Cronicle.

    cronicle-iac.py exporter  --dossier D [--schedule S.json --categories C.json]
    cronicle-iac.py comparer  --dossier D [--schedule S.json --categories C.json] [--kuma URL]
    cronicle-iac.py verifier-kustomization --dossier D --kustomization K

Sans --schedule/--categories, l'état en direct est lu dans le stockage de
Cronicle par son propre outil (`node bin/storage-cli.js get`, lecture seule) :
c'est le cas de l'événement « Cronicle Drift Check », qui roule dans le pod et
trouve ce dossier monté en /iac par le ConfigMap `cronicle-iac`.

Ce qui est comparé : tout le champ d'un événement, sauf les métadonnées que
Cronicle réécrit seul (created, modified, username, api_key — cette dernière est
la clé d'API qui a créé l'événement : un secret, jamais exportée). Un champ nul
ou absent compte pour absent. La catégorie est rangée par son titre.

Aucun secret dans le dépôt : un jeton de sonde Kuma (`/api/push/<jeton>`) est
remplacé par `/api/push/EXAMPLETOKEN-KUMA` des deux côtés avant la comparaison. Le vrai
jeton reste dans l'événement, dans Cronicle.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import urllib.request

import yaml

META = ("created", "modified", "username", "api_key")
ORDRE = ("id", "title", "category", "enabled", "timing", "timezone", "target",
         "plugin", "timeout", "chain", "chain_error", "catch_up", "max_children",
         "retries", "notes", "params")
JETON = re.compile(r"(/api/push/)[A-Za-z0-9_-]+")
PLACE = r"\1JETON-KUMA"
STORAGE_CLI = "/opt/cronicle/bin/storage-cli.js"
EN_TETE = ("# Événement Cronicle. LA SOURCE EST ICI : un changement fait dans l'interface\n"
           "# de Cronicle sans passer par ce fichier est une dérive, signalée chaque jour\n"
           "# par « Cronicle Drift Check » (cronicle/cronicle-iac.py). Voir cronicle/README.md.\n")


def masquer(v):
    if isinstance(v, str):
        return JETON.sub(PLACE, v)
    if isinstance(v, list):
        return [masquer(x) for x in v]
    if isinstance(v, dict):
        return {k: masquer(x) for k, x in v.items()}
    return v


def normaliser_evenement(e, cats):
    """Un événement tel que Cronicle le rend → la forme rangée dans le dépôt."""
    out = {}
    for k, v in e.items():
        if k in META or v is None:
            continue
        if k == "category":
            v = cats.get(v, v)
        out[k] = masquer(v)
    clefs = [k for k in ORDRE if k in out] + sorted(k for k in out if k not in ORDRE)
    return {k: out[k] for k in clefs}


def normaliser_categorie(c):
    return {k: masquer(v) for k, v in c.items() if k not in META and v is not None}


def slug(titre):
    s = unicodedata.normalize("NFD", titre.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "evenement"


# --- YAML : les scripts en blocs littéraux, lisibles dans un diff ---------------
class Dumper(yaml.SafeDumper):
    pass


# Forme CANONIQUE, que nixos-iac scripts/night/tables.py lit sans PyYAML (la nuit
# lance python3 -I) : une ligne par scalaire (jamais replié), un texte multiligne
# en bloc littéral |, un mot simple nu, tout autre texte entre guillemets doubles
# (du JSON valide). `comparer` vérifie que chaque fichier a gardé cette forme.
NU = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
MOTS_YAML = {"y", "n", "yes", "no", "on", "off", "true", "false", "null", "~"}


def _str(d, s):
    if "\n" in s and not re.search(r"[ \t]\n|[ \t]$|\r|\t|^\s", s):
        return d.represent_scalar("tag:yaml.org,2002:str", s, style="|")
    if NU.fullmatch(s) and s.lower() not in MOTS_YAML:
        return d.represent_scalar("tag:yaml.org,2002:str", s, style="")
    return d.represent_scalar("tag:yaml.org,2002:str", s, style='"')


Dumper.add_representer(str, _str)


def ecrire_yaml(chemin, obj, en_tete=""):
    with open(chemin, "w", encoding="utf-8") as f:
        f.write(en_tete)
        f.write(texte_yaml(obj))


def texte_yaml(obj):
    return yaml.dump(obj, Dumper=Dumper, sort_keys=False, allow_unicode=True, width=1 << 30)


# --- l'état en direct -------------------------------------------------------------
def lire_liste_stockage(cle):
    def get(k):
        # Vers un FICHIER, pas un tube : storage-cli quitte avant d'avoir vidé
        # un tube, et la sortie s'arrête à 64 Kio (JSON coupé, vu le 2026-12-11).
        with tempfile.TemporaryFile("w+", encoding="utf-8") as out:
            r = subprocess.run(["node", STORAGE_CLI, "get", k], stdout=out,
                               stderr=subprocess.PIPE, text=True, timeout=120,
                               cwd=os.path.dirname(os.path.dirname(STORAGE_CLI)))
            if r.returncode != 0:
                raise RuntimeError(f"storage-cli get {k} : {r.stderr.strip()[:200]}")
            out.seek(0)
            return json.load(out)
    tete = get(cle)
    rows = []
    for p in range(tete["first_page"], tete["last_page"] + 1):
        rows += get(f"{cle}/{p}").get("items") or []
    if len(rows) != tete.get("length", len(rows)):
        raise RuntimeError(f"{cle} : {len(rows)} lus pour {tete.get('length')} annoncés")
    return rows


def lire_direct(args):
    if args.schedule:
        sched = json.load(open(args.schedule))
        cats = json.load(open(args.categories))
        sched = sched.get("rows", sched) if isinstance(sched, dict) else sched
        cats = cats.get("rows", cats) if isinstance(cats, dict) else cats
        return sched, cats
    return lire_liste_stockage("global/schedule"), lire_liste_stockage("global/categories")


def lire_depot(dossier):
    evts, cats = {}, []
    ev_dir = os.path.join(dossier, "evenements")
    fichiers = sorted(os.listdir(ev_dir)) if os.path.isdir(ev_dir) else sorted(
        f for f in os.listdir(dossier) if f.endswith(".yaml") and f != "categories.yaml")
    base = ev_dir if os.path.isdir(ev_dir) else dossier
    for f in fichiers:
        if not f.endswith(".yaml"):
            continue
        texte = open(os.path.join(base, f), encoding="utf-8").read()
        e = yaml.safe_load(texte)
        corps = "".join(l for l in texte.splitlines(True) if not l.startswith("#"))
        if isinstance(e, dict) and corps != texte_yaml(e):
            raise RuntimeError(f"{f} : pas en forme canonique (relancer `exporter`, ou voir README)")
        if not isinstance(e, dict) or "id" not in e:
            raise RuntimeError(f"{f} : pas un événement (champ id absent)")
        if e["id"] in evts:
            raise RuntimeError(f"{f} : id {e['id']} en double")
        e["_fichier"] = f
        evts[e["id"]] = e
    pc = os.path.join(dossier, "categories.yaml")
    if os.path.exists(pc):
        cats = yaml.safe_load(open(pc, encoding="utf-8")) or []
    return evts, cats


# --- commandes ------------------------------------------------------------------
def exporter(args):
    sched, cats = lire_direct(args)
    titres = {c["id"]: c["title"] for c in cats}
    ev_dir = os.path.join(args.dossier, "evenements")
    os.makedirs(ev_dir, exist_ok=True)
    pris = set()
    for e in sorted(sched, key=lambda x: x["title"].lower()):
        n = slug(e["title"])
        while n in pris:
            n += "-" + e["id"][-4:]
        pris.add(n)
        ecrire_yaml(os.path.join(ev_dir, n + ".yaml"), normaliser_evenement(e, titres), EN_TETE)
    ecrire_yaml(os.path.join(args.dossier, "categories.yaml"),
                [normaliser_categorie(c) for c in sorted(cats, key=lambda c: c["id"])],
                "# Catégories Cronicle (source : ce dépôt). Voir cronicle/README.md.\n")
    print(f"exporté : {len(sched)} événements, {len(cats)} catégories")


def differences(depot, direct, cats_depot, cats_direct):
    titres = {c["id"]: c["title"] for c in cats_direct}
    vivants = {e["id"]: normaliser_evenement(e, titres) for e in direct}
    msgs = []
    for i, e in sorted(depot.items()):
        e = {k: v for k, v in e.items() if k != "_fichier"}
        if i not in vivants:
            msgs.append(f"absent de Cronicle : {e.get('title')} ({i})")
            continue
        v = vivants[i]
        for k in sorted(set(e) | set(v)):
            if e.get(k) != v.get(k):
                msgs.append(f"{e.get('title')} ({i}) : champ {k} diffère")
    for i, v in sorted(vivants.items()):
        if i not in depot:
            msgs.append(f"absent du dépôt : {v.get('title')} ({i})")
    cd = {c["id"]: c for c in cats_depot}
    cv = {c["id"]: normaliser_categorie(c) for c in cats_direct}
    for i in sorted(set(cd) | set(cv)):
        if cd.get(i) != cv.get(i):
            msgs.append(f"catégorie {i} diffère ({(cd.get(i) or cv.get(i)).get('title')})")
    return msgs


def kuma(url, ok, msg):
    if not url:
        return
    q = urllib.parse.urlencode({"status": "up" if ok else "down", "msg": msg[:250], "ping": ""})
    try:
        urllib.request.urlopen(url + ("&" if "?" in url else "?") + q, timeout=20).read()
    except Exception as ex:  # la sonde se tait : Kuma passe au rouge seul
        print(f"kuma : envoi impossible ({ex})", file=sys.stderr)


def comparer(args):
    try:
        depot, cats_depot = lire_depot(args.dossier)
        direct, cats_direct = lire_direct(args)
    except Exception as ex:
        print(f"cronicle-iac : lecture impossible : {ex}")
        kuma(args.kuma, False, f"lecture impossible : {ex}")
        return 2
    msgs = differences(depot, direct, cats_depot, cats_direct)
    for m in msgs:
        print(m)
    if msgs:
        kuma(args.kuma, False, f"{len(msgs)} dérive(s) : " + " ; ".join(msgs[:4]))
        return 1
    print(f"identiques : {len(depot)} événements, {len(cats_depot)} catégories")
    kuma(args.kuma, True, f"identiques : {len(depot)} événements")
    return 0


def verifier_kustomization(args):
    k = yaml.safe_load(open(args.kustomization, encoding="utf-8"))
    listes = set()
    for g in k.get("configMapGenerator") or []:
        if g.get("name") == "cronicle-iac":
            listes |= {f.split("=", 1)[-1] for f in g.get("files") or []}
    voulus = {os.path.join("evenements", f) for f in os.listdir(os.path.join(args.dossier, "evenements"))
              if f.endswith(".yaml")} | {"categories.yaml", "cronicle-iac.py"}
    manque, trop = sorted(voulus - listes), sorted(listes - voulus)
    for f in manque:
        print(f"kustomization.yaml : {f} n'est pas dans le ConfigMap cronicle-iac")
    for f in trop:
        print(f"kustomization.yaml : {f} listé mais absent")
    return 1 if manque or trop else 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("commande", choices=("exporter", "comparer", "verifier-kustomization"))
    p.add_argument("--dossier", required=True)
    p.add_argument("--schedule")
    p.add_argument("--categories")
    p.add_argument("--kuma")
    p.add_argument("--kustomization")
    a = p.parse_args()
    if bool(a.schedule) != bool(a.categories):
        p.error("--schedule et --categories vont ensemble")
    return {"exporter": exporter, "comparer": comparer,
            "verifier-kustomization": verifier_kustomization}[a.commande](a) or 0


if __name__ == "__main__":
    sys.exit(main())
