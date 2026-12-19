# Cronicle

Le planificateur du labo (pod `cronicle`, sans état, données dans S3). Ce dossier
déploie le pod **et** décrit ses événements.

## Les événements sous git (depuis le 2026-12-11)

| Fichier | Rôle |
|---|---|
| `evenements/<titre>.yaml` | un événement Cronicle, champ pour champ (sauf les métadonnées que Cronicle réécrit seul) |
| `categories.yaml` | les catégories |
| `cronicle-iac.py` | exporter, comparer, vérifier `kustomization.yaml` |
| `kustomization.yaml` | les manifestes + le ConfigMap `cronicle-iac`, monté dans le pod en `/iac` |

**La source est ici.** Changer un événement : éditer son fichier, PR, puis faire
le même changement dans Cronicle (interface ou API `update_event`). La
vérification quotidienne dit si les deux divergent ; elle n'écrit jamais dans
Cronicle (un mode « appliquer » viendra plus tard, une fois la dérive propre
pendant quelques jours).

**Aucun secret.** La clé d'API qui a créé un événement (`api_key`) n'est pas
exportée. Un jeton de sonde Kuma s'écrit `/api/push/EXAMPLETOKEN-KUMA` : le vrai reste
dans l'événement, et la comparaison masque les deux côtés de la même façon.

Ces fichiers nourrissent aussi le tableau `auto:cronicle` de
`labo/current-state.md` (nixos-iac `scripts/night/tables.py`, chaque nuit).

### Commandes

```sh
# Comparer, depuis le pod (lit le stockage par storage-cli, en lecture seule) :
python3 -I /iac/cronicle-iac.py comparer --dossier /iac

# Comparer ou réexporter depuis un poste, à partir de l'API :
#   get_schedule/v1 → schedule.json, get_categories/v1 → categories.json
python3 cronicle/cronicle-iac.py comparer --dossier cronicle --schedule schedule.json --categories categories.json
python3 cronicle/cronicle-iac.py exporter --dossier cronicle --schedule schedule.json --categories categories.json

# Tout fichier d'evenements/ est-il dans le ConfigMap ?
python3 cronicle/cronicle-iac.py verifier-kustomization --dossier cronicle --kustomization cronicle/kustomization.yaml
```

Ajouter un événement : le créer dans Cronicle, réexporter (ou écrire son
fichier avec l'id rendu par Cronicle), l'ajouter à `kustomization.yaml`.

### L'événement « Cronicle Drift Check »

Catégorie *Diagram pipeline*, chaque jour à 05:55, dans le pod. Sonde Kuma push
(absence 25 h) : vert si identiques, rouge en nommant les écarts. Script :

```sh
#!/bin/sh
# La logique est dans git : k3s-iac cronicle/cronicle-iac.py, monté en /iac.
set -u
PUSH="https://kuma.lab.example/api/push/EXAMPLETOKEN-KUMA"
apk add --no-cache python3 py3-yaml > /dev/null 2>&1 || true
cd /tmp && python3 -I /iac/cronicle-iac.py comparer --dossier /iac --kuma "$PUSH"
```

## Pièges

- `storage-cli.js get` vers un **tube** s'arrête à 64 Kio (Node quitte avant de
  vider le tube) : `cronicle-iac.py` écrit dans un fichier temporaire.
- `timing: {}` = **chaque minute** ; un événement « sur demande » porte
  `timing: false`.
