# mots-eveil — nos mots d'éveil, enregistrés et entraînés à la maison

Le modèle « Ok Bob » des Voice PE (juillet 2026) n'a été entraîné que sur des
voix de synthèse Google fr-CA. Il rate souvent certaines voix de la maison
et se réveille parfois pendant une conversation à table. Ce dossier ajoute ce
qui manquait : de **vraies prises**, des **négatifs de la maison**, et une
recette d'entraînement **reproductible et réutilisable pour n'importe quel mot**.

Usage privé, pour les personnes de la maison seulement (décisions de Ludo,
2026-11-02, tâche t20261102-154313-jy0e). Ce n'est pas un service : le volet
public est en pause (labo backlog.md).

## 1. La page d'enregistrement : https://eveil.pub.example.com

Derrière Cloudflare Access (les deux comptes Google). Dans la page :

- **Le mot** : la phrase en gros, une consigne qui change (de près, à 2 m, dos
  tourné, chuchoté, fort, vite, fatigué, télé allumée, pièce d'à côté), un
  délai avant la prise, et une **série de 5 mains libres** (un bip avant chaque
  prise) pour les distances. On réécoute, on garde ou on recommence. Une barre
  montre la progression (50 prises visées par personne).
- **Les phrases proches** : « OK bonne nuit », « au bout », « Bobby »… qui ne
  doivent pas réveiller l'appareil (3 prises par phrase).
  Depuis 2026-11-12, « OK, ben », « ok ben », « OK ben là », « OK bon »… en
  font partie (faux réveil à la salle à manger, avec les deux modèles). La
  fiche d'`ok_bob` les reçoit une seule fois (`negatifs_v`) ; un négatif retiré
  ensuite ne revient pas.
- **L'ambiance** : l'appareil posé sur la table pendant un repas ou près de la
  télé envoie un morceau toutes les 30 s. Elle sert à tous les mots.
- **Le verdict immédiat** : si le mot a déjà un modèle, il écoute chaque prise
  et la page dit « entendu » ou « PAS entendu », avec la probabilité et le
  seuil. Dans l'ambiance, une fausse détection est signalée.
- **Mes prises** : écouter, effacer une prise, ou tout effacer (on tape
  EFFACER). Chacun ne voit que ses propres prises.
- **Nouveau mot** (Ludo seulement) : la phrase, d'autres graphies pour la
  synthèse vocale, et la liste des phrases proches.

Le son est demandé **brut** au navigateur (sans annulation d'écho, sans
réduction de bruit, sans gain automatique), ramené à 16 kHz mono 16 bits dans
la page, et vérifié sur place (trop bas, saturé, silence, fin coupée) puis par
le serveur (format, durée).

- **Réveils** (Ludo seulement) : les 2,5 s d'avant chaque réveil d'aria,
  rien après. On les écoute, puis on les marque « faux réveil » (ils
  deviennent des négatifs du mot, dans `prises/<mot>/aria/negatif/`) ou on
  les efface. Pas triés en 14 jours : effacés.

- **Les repas** (avec l'accord des personnes enregistrées) : le Voice PE de la
  salle à manger envoie son micro à bob dans des créneaux fixés, sur une période
  limitée (`repas.yaml`, `repas/recepteur.py`). Le son est écrit en morceaux de
  30 s dans `ambiance/salle-a-manger/`, puis effacé 60 jours après la fin. Un réveil (le Voice PE se tait) jette le morceau en
  cours et les 3 s d'avant.

### Où vont les voix

Seulement sur le NAS, PVC `mots-eveil` (nfs-client), jusqu'à ce que Ludo les
efface. Ni S3, ni git, ni le disque de bob.

```
mots/<mot>/fiche.json                       phrase, variantes, phrases proches
prises/<mot>/<locuteur>/positif|negatif/    <id>.wav + <id>.json (consigne, niveaux, verdict)
ambiance/<locuteur>/<jour>/                 <id>.wav + <id>.json (lieu, verdicts de chaque mot)
modeles/<mot>/actuel/<mot>.json + .tflite   le modèle qui donne le verdict
reveils/<appareil>/<jour>/                  <id>.wav + <id>.json (score, seuil), effacés après 14 jours
```

Les personnes y sont des pseudonymes (`locuteur-1`, `locuteur-2`), attribués
par le courriel Access dans le Secret, jamais un prénom.

### Mise en service (gestes de Ludo, hors git)

1. **Application Access** `eveil` sur `eveil.pub.example.com` : une règle par
   courriel avec les comptes Google autorisés (déjà utilisateurs test Google
   pour Frigate : il suffit d'ajouter leurs courriels à la règle).
   Noter l'audience (AUD) de l'application.
2. **Tunnel** `k3s` (11111111) : ajouter la règle
   `eveil.pub.example.com → https://traefik.kube-system.svc.cluster.local:443`
   (`noTLSVerify`, `originServerName: eveil.pub.example.com`). Le PUT remplace tout
   le tableau d'ingress : GET d'abord, et renvoyer toutes les règles.
   Ajouter aussi le CNAME `eveil` → `11111111-….cfargotunnel.com`.
3. **Secret** (jamais affiché, jamais dans un fichier) :
   ```sh
   kubectl -n mots-eveil create secret generic mots-eveil-acces \
     --from-literal=aud="$AUD" \
     --from-literal=admin="$COURRIEL_LUDO" \
     --from-literal=locuteurs="{\"$COURRIEL_LUDO\":\"locuteur-1\",\"$COURRIEL_2\":\"locuteur-2\"}"
   ```
4. **Le modèle actuel « Ok Bob »**, pour le verdict (celui des Voice PE,
   `bob:~/voice-pe-build/models/`) :
   ```sh
   P=$(kubectl -n mots-eveil get pod -l app=captation -o name | head -1)
   kubectl -n mots-eveil exec "$P" -- mkdir -p /donnees/modeles/ok_bob/actuel
   ssh bob 'tar -C ~/voice-pe-build/models -c ok_bob.json ok_bob.tflite' \
     | kubectl -n mots-eveil exec -i "$P" -- tar -C /donnees/modeles/ok_bob/actuel -x
   ```
   L'audit Access horaire (access-audit/) vérifiera tout seul que le nom est
   bien protégé.

Sans le Secret, la page démarre et refuse tout (403). Sans pymicro-wakeword
(PyPI injoignable au démarrage), elle marche, sans verdict.

### Essai local

```sh
EVEIL_ESSAI_COURRIEL=moi@essai EVEIL_ECOUTE=127.0.0.1 \
EVEIL_LOCUTEURS='{"moi@essai":"locuteur-1"}' EVEIL_ADMIN=moi@essai \
EVEIL_DONNEES=/tmp/eveil EVEIL_STATIQUE=mots-eveil/captation PORT=18080 \
python3 -I mots-eveil/captation/server.py
```

Le mode essai saute Access et refuse de démarrer ailleurs que sur 127.0.0.1.
Le micro exige https, sauf sur `localhost` : ouvrir `http://localhost:18080`.

## 2. L'entraîneur (entraineur/entrainer.py, entraineur.yaml)

Pour n'importe quel mot qui a une fiche. On le lance en deux gestes :

1. dans la page, **« Entraîner ce mot »** (Ludo seulement) pose
   `mots/<mot>/demande.json` ;
2. l'événement Cronicle **« Entraîner les mots d'éveil »** (tous les soirs à
   23 h, ou tout de suite par « lancer » dans Cronicle ou `cronicle_lancer`
   depuis l'appli) crée le Job :
   `kubectl create job -n mots-eveil --from=cronjob/mots-eveil-entrainer mots-eveil-entrainer-$(date +%Y%m%d%H%M)`.
   Sans demande, le Job sort en quelques secondes.

Ce que fait un entraînement :

| Étape | Quoi | Où |
|---|---|---|
| préchargement | échos de pièce (MIT), bruits (AudioSet, FMA), négatifs officiels de microWakeWord, parole française lue (MLS : ~40 h pour apprendre, 6 h pour choisir, ~20 h pour mesurer, locuteurs différents) | cache de bob, une fois |
| synthèse | toutes les voix Google fr-CA × graphies et ponctuation × 3 vitesses × 3 hauteurs (sauf Chirp), et les phrases proches | cache de bob, jamais refacturée |
| vraies prises | 70 % entraînement, 10 % validation, 20 % évaluation, par empreinte stable du fichier ; 6 répétitions augmentées, poids 3 | NAS, lues sur place |
| caractéristiques | spectrogrammes microWakeWord ; l'ambiance de la maison sert de fond aux positifs ET de négatif ; les prises des autres mots sont des négatifs | travail, effacé à la fin |
| GPU | attend que les 3 cartes soient au repos 5 min, le 27B chargé, hors de la fenêtre du banc (03:15–06:30), puis UNE carte, TensorFlow plafonné à 3 Go | bob |
| entraînement | `mixednet` de microWakeWord, 50 000 pas en trois paliers (taux 0,001 → 0,0005 → 0,0001, masquage du spectrogramme sauf au dernier), **trois variantes** (base, négatifs ×2, vraies prises ×2), ~0,8 h-GPU chacune ; une variante qui chevaucherait le banc est sautée | bob |
| choix | chaque variante est écoutée sur la sélection (prises de validation, 6 h de parole, l'ambiance de validation) ; on livre celle qui entend le plus de vraies prises, chaque personne comptant autant, au seuil où ses fausses détections tiennent la cible. Jamais sur le test | — |
| évaluation | pymicro-wakeword sur le son brut, comme l'appareil : ratés par personne, fausses détections par heure (ambiance de la maison, parole française), pour le nouveau modèle ET l'actuel | — |
| livraison | `modeles/<mot>/<version>/` : `.tflite`, `.json` (seuil choisi), `rapport.md`, `rapport.json`, `voice-pe.yaml` | NAS |

**Le seuil se mesure comme l'appareil le compare.** ESPHome (micro_wake_word)
garde les N dernières sorties du modèle en octets et se réveille quand leur
somme dépasse cran × N, cran = int(seuil × 255). L'entraîneur mesure toute la
grille : fenêtres N de 5, 6, 7, 8 et 10, crans de 128 à 254 (au-dessus de
0,99, il reste 253 ≈ 0,992 et 254 ≈ 0,996 ; 255 ne déclenche jamais). La
fenêtre est choisie sur la sélection, le cran sur le test.

`--remesurer <version>` remesure un modèle déjà livré avec cette grille, sans
réentraîner. Il écrit `remesure.md`, `remesure.json`, `<mot>.remesure.json` et
`voice-pe.remesure.yaml` à côté du modèle.

Le cran est le plus bas qui tient la cible de la fiche
(`cible_fausses_detections_h`, 0,5 par défaut) sur tout le son long mesuré.
Les trois sensibilités du Voice PE : aucune fausse détection mesurée, la cible,
deux fois la cible. Le rapport dit si le nouveau modèle fait au moins aussi
bien que l'actuel, personne par personne.

**Rien n'est installé ici.** Pour que la page donne son verdict avec la
nouvelle version : copier `modeles/<mot>/<version>/` vers
`modeles/<mot>/actuel/`. Pour les Voice PE et aria : un geste à part (ha-iac
`/config/models` et la compilation ; nixos-iac pour aria), avec l'accord de Ludo.

### Mise en service (gestes de Ludo, hors git)

- Secret `mots-eveil-google`, clé `cle` = la clé « Google Cloud Ok Bob » de
  KeePass (limitée à texttospeech) :
  ```sh
  ssh worker2 'kp-get "Google Cloud Ok Bob"' \
    | kubectl -n mots-eveil create secret generic mots-eveil-google --from-file=cle=/dev/stdin
  ```
- Événement Cronicle « Entraîner les mots d'éveil » (catégorie Maintenance,
  23:00, catch_up 0) avec la commande `kubectl create job` ci-dessus.
- Le premier passage remplit le cache (~10 Go, une heure environ) avant même
  d'attendre le GPU.

### Essai sans GPU

```sh
EVEIL_MOT=ok_bob EVEIL_DONNEES=/tmp/eveil EVEIL_CACHE=/tmp/eveil-cache \
python3 mots-eveil/entraineur/entrainer.py --essai --sans-gpu --pas 200
```

`--essai` : préchargement léger (sans AudioSet ni les 6 Go de négatifs
officiels), 4 voix, 300 pas par défaut. Ça valide la chaîne, pas la qualité.

## 3. L'entraîneur public vit dans son propre dépôt

La version PUBLIQUE de l'entraîneur (voix Piper libres, données libres, garde
qui refuse tout dossier privé, tests, rapports d'essai) est le dépôt
public `ludorl82/mots-eveil` (licence MIT). Ici ne reste que le Job d'essai à la main, `public/essai-job.yaml`, qui
télécharge ce dépôt à un commit épinglé, installe l'environnement avec son
`installer.sh` et lance l'entraînement dans un namespace jetable, sans le PVC
privé. L'entraîneur PRIVÉ (`entraineur/entrainer.py`, vraies prises, ambiance
de la maison) ne change pas.
