# banc-modeles — le banc d'essai des modèles sur les GPU de bob

Une question, mesurée la nuit plutôt que lue ailleurs : **est-ce que ce modèle
roule sur une carte de gamer ?** bob a trois RTX 3060 de 12 Go. Chaque modèle est
mesuré deux fois : sur **une** carte (`1x3060`, la carte de gamer) et sur les
**trois** (`3x3060`, 36 Go).

## Le déroulement d'une nuit

```
Cronicle 03:30 ──► Job banc-veille (veille.py)
                     │  du neuf ? GitHub (Ollama, llama.cpp), catalogue.json,
                     │  Hugging Face (GGUF récents des auteurs suivis)
                     │  rien ──► fin, bob pas touché
                     ▼
                   Jobs « prefetch » sur bob, SANS GPU (cache /var/lib/banc-modeles)
                     │  pendant que l'Ollama de l'hôte sert encore le chat
                     ▼
                   ssh bob pause    (banc-ctl : arrête ollama, minuteur de 2 h)
                   Jobs « mesure », un par moteur × version × modèle × config
                     │  conteneur « serveur » (l'image sous test, sidecar)
                     │  conteneur « banc »    (banc.py, toujours le même)
                     ▼
                   ssh bob reprise  (relance llama-qwen4), dans un finally
                   S3 banc-modeles-example-com : resultats/, index.json, etat.json
```

Avant `pause`, le banc attend que le **bail de la nuit** soit tombé (`banc-ctl etat`,
ligne `bail:`) : la session de nuit le pose sur bob pendant qu'elle se sert d'Ollama
(nixos-iac `scripts/night/bob-lease.sh`, depuis le 2026-12-09), et `pause` refuse
(code 3) tant qu'il tient. Au bout de `BANC_ATTENTE_BAIL_MIN` (60 min), la fenêtre
est abandonnée et le job rougit avec « bob occupé par la nuit ».

Le chat du site et le repli d'Ollama de HA sont coupés pendant la fenêtre : de
20 à 80 minutes, seulement les nuits où il y a du neuf. Si l'orchestrateur meurt
entre `pause` et `reprise`, le minuteur posé par `banc-ctl` sur bob relance Ollama
au bout de 2 h.

La sonde Kuma 5 « Ollama (bob) » est mise en pause juste avant `pause` et
relancée juste après `reprise` (Secret `banc-kuma`, le compte admin de Kuma).
Une relance ratée rougit la sonde 87 « banc-modeles » avec « sonde Kuma Ollama
(bob) restée EN PAUSE » : il faut alors la relancer à la main dans Kuma. Sans le
Secret, ou si `pip` échoue, le banc roule quand même et la sonde 5 sonne comme
avant.

## Ce qui est mesuré (banc.py)

| Champ | Ce que c'est |
|---|---|
| `chargement_s` | temps de chargement du modèle en mémoire vidéo |
| `perf.ttft_court_s` | délai avant le premier jeton, question courte (médiane) |
| `perf.decode_jps` | jetons générés par seconde (médiane de `repetitions`) |
| `perf.prefill_jps`, `ttft_long_s` | lecture d'un prompt d'environ 3 800 jetons |
| `vram.pic_mio` | pic de mémoire vidéo par carte (nvidia-smi, chaque seconde) |
| `part_gpu` | Ollama : part du modèle en VRAM (< 1 = une partie tourne sur le CPU) |
| `statut` | `ok`, `ne_rentre_pas` (llama.cpp meurt au chargement), `trop_gros`, `non_supporte` (le moteur ne connaît pas l'architecture : réponse définitive, les autres configs sont sautées, hors du fichier public), `echec` |
| `qualite.<suite>` | score par suite de tests, réponses gardées (300 caractères) |
| `demo.<langue>` | une vraie réponse à une question fixe, en français et en anglais, gardée morceau par morceau avec l'instant de chacun (`events`), sa vitesse et `complet` (réponse finie, sans raisonnement dans le texte). Demandée sans raisonnement depuis le 2026-12-17 (`sans_raisonnement_demande`) ; `reflexion_s` dit la durée pour un modèle qui ne sait pas le couper (gpt-oss). Le cast « Bob l'a essayé » du site la rejoue telle quelle. Reste dans le bucket privé ; jamais dans le fichier public. Un raté n'arrête pas le banc. |

Même API pour les deux moteurs (`/v1/chat/completions`, en flux), température 0,
contexte fixe (`mesure.contexte`) pour que les chiffres se comparent.

## Ajouter un test

Une suite = un fichier `test-<nom>.json` + une ligne dans `kustomization.yaml`.
Le champ `type` choisit la fonction de `banc.py` (`TYPES`) :

- `qa` : une question, une vérification (`nombre`, `contient_un`, `contient_tous`,
  `regex`, `json_egal`) ;
- `outils` : appels d'outils façon Home Assistant (`appel`, `arguments_contiennent`,
  `aucun_appel`).

Un nouveau genre de test (les paires minimales de QFrBLiMP, notées par
vraisemblance, ou le diagramme d'architecture du labo) = une fonction de plus
dans `TYPES`. Un type inconnu est noté et sauté, pas une panne.

## Ajouter un modèle

Une entrée dans `catalogue.json` → `modeles` (`ollama` : une étiquette de la
bibliothèque Ollama ; `llamacpp` : `dépôt-HF:QUANT`). `reference: true` = remesuré à
chaque nouvelle version d'un moteur ; sinon mesuré une fois par moteur.

Facultatifs, par modèle : `configs` (les seules configurations où il peut
tenir, ex. `["3x3060"]`), `taille_max_go` (remplace la limite globale) et
`args_llamacpp` (ajoutés à la ligne de llama-server, ex. `-ot
per_layer_token_embd=CPU` pour garder la table n-gram de qwen4 en RAM comme en
prod). L'ordre de `modeles` compte : le plan s'arrête à `mesures_par_nuit`.

## Mise en route (une fois)

1. aws-iac : bucket `banc-modeles-example-com` et utilisateur IAM `banc-modeles`.
2. Secret `banc-modeles-s3` (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
   `AWS_REGION`) : la clé de cet utilisateur, à ranger dans KeePass.
3. Secret `banc-ssh` (`id_ed25519`), dont la moitié publique est dans nixos-iac
   `hosts/bob` (commande forcée `banc-ctl`).
   Secret `banc-kuma` (`KUMA_USER`, `KUMA_PASS`, l'entrée KeePass « Kuma »),
   facultatif : il sert à mettre la sonde 5 en pause pendant la fenêtre.
   Secret `banc-ntfy` (`token`), facultatif : le jeton de l'utilisateur ntfy
   `banc-modeles`, en écriture seule sur le sujet `banc`.
4. Essai à blanc : `kubectl -n banc-modeles create job essai --from=cronjob/banc-veille`
   puis, dans le pod, `python3 /banc/veille.py --plan` dit ce qui serait mesuré.
5. Événement Cronicle « Banc d'essai des modèles », 03:30, après les sauvegardes
   (01:05 à 02:55) : `kubectl -n banc-modeles create job banc-$(date +%s)
   --from=cronjob/banc-veille`, puis attendre la fin du Job et rendre son code.

## Ce qui sort du banc

Après une nuit avec des mesures (une nuit sans rien de neuf ne dit rien) :

- **Un résumé par ntfy**, sujet `banc`, priorité basse : une ligne par modèle,
  par exemple « qwen3-coder-30b-a3b-instruct (llama.cpp b11977) : 1 carte :
  n'entre pas ; 3 cartes 85,0 j/s, base 7/7, outils 4/4, québécois 6/8 ». Le
  toucher ouvre la page publique. Sans le Secret `banc-ntfy`, il reste dans le
  journal du Job.
- **Le fichier public** `s3://labodeludo.dev/banc/resultats.json`, lu par la
  page https://labodeludo.dev/banc/ dans le navigateur. Les déploiements du
  site ne l'effacent pas (`--exclude`). Liste blanche de champs (moteur,
  version, modèle, config, statut, chiffres, scores) ; chaque valeur est
  vérifiée, une ligne douteuse tombe. Rien des réponses des modèles. Relu par
  son adresse publique après l'envoi : un envoi raté rougit la sonde 87.
  `python3 /banc/veille.py --publier` le refait à partir de `index.json`.

`decouverte.exclure` dans `catalogue.json` écarte les modèles de test (ggml-org
publie `spec-for-testing` pour sa CI) : jamais découverts, jamais publiés.

La découverte ne garde que les dépôts dont l'étiquette Hugging Face
(`pipeline_tag`) est un modèle de clavardage : `text-generation`,
`image-text-to-text`, `any-to-any`, ou aucune étiquette (le Qwen3.8-27B de prod
n'en a pas). Un GGUF texte→image (MOSS-Image, 2026-11-04 : `unknown model
architecture: 'moss_image'`), de voix ou de plongements n'est jamais téléchargé.

## Lire l'historique

`index.json` : une ligne par mesure (moteur, version, modèle, config, débit,
VRAM, scores). C'est la seule source de l'article de Bob (Le fil de Bob) :
**des chiffres mesurés ici, rien d'autre.**
