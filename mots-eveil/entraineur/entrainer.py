"""L'entraîneur des mots d'éveil : n'importe quel mot, à partir de voix Google
fr-CA, de nos vraies prises (eveil.pub.example.com) et des négatifs de la maison.
Sortie : un modèle microWakeWord (le moteur des Voice PE et d'aria), son
manifeste, le bout de YAML ESPHome et un rapport qui dit, chiffres à l'appui,
s'il fait mieux que le modèle actuel.

Le déroulement, pour chaque mot demandé (mots/<mot>/demande.json, posé par le
bouton « Entraîner » de la page, ou EVEIL_MOT) :

  1. préchargement, une fois pour toutes, dans le cache de bob (/cache) :
     échos de pièce (MIT), bruits de fond (AudioSet, FMA), les négatifs
     officiels de microWakeWord, de la parole française lue (MLS) ;
  2. synthèse Google fr-CA : toutes les voix, plusieurs graphies, vitesses et
     hauteurs ; mise en cache, un mot n'est jamais refacturé ;
  3. inventaire des vraies prises (NAS) : 70 % entraînement, 10 % validation,
     20 % gardées pour l'évaluation finale, par une empreinte stable du
     fichier (une prise ne change jamais de côté d'un entraînement à l'autre) ;
  4. caractéristiques : spectrogrammes microWakeWord, avec bruit, écho et
     l'ambiance de la maison comme fond ;
  5. entraînement sur UNE carte de bob, quand Ollama est au repos depuis
     5 minutes (décision de Ludo : file d'attente, jamais de pause forcée) ;
  6. évaluation par pymicro-wakeword sur le son brut, comme sur l'appareil :
     les « Ok Bob » ratés par personne, les fausses détections par heure sur
     l'ambiance de la maison et sur de la parole française, pour le nouveau
     modèle ET le modèle actuel ; le seuil et les trois sensibilités du Voice
     PE sont choisis par la cible de fausses détections par heure ;
  7. livraison sur le NAS, modeles/<mot>/<version>/. Le modèle actuel n'est
     jamais remplacé ici : l'installer reste un geste à part.

Lancé par Cronicle (« Entraîner les mots d'éveil ») : kubectl create job
--from=cronjob/mots-eveil-entrainer. Rien à faire = sortie en quelques secondes.
"""

import argparse
import datetime as dt
import hashlib
import io
import json
import logging
import math
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import numpy as np

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("entraineur")

DONNEES = Path(os.environ.get("EVEIL_DONNEES", "/donnees"))
CACHE = Path(os.environ.get("EVEIL_CACHE", "/cache"))
GOOGLE_CLE = os.environ.get("EVEIL_GOOGLE_CLE", "").strip()
KUMA_PUSH = os.environ.get("EVEIL_KUMA_PUSH", "").strip()
TAUX = 16000
FENETRE_ARRET_S = 1.0  # après une détection, l'appareil se tait (réfractaire)

HF = "https://huggingface.co/datasets"
SOURCES = {
    # nom : (url, licence, rôle)
    "rir": (f"{HF}/davidscripka/MIT_environmental_impulse_responses", "CC BY 4.0", "échos de pièce"),
    "audioset": (f"{HF}/agkphysics/AudioSet/resolve/main/data/bal_train/09.parquet", "CC BY 4.0 (étiquettes) ; audio YouTube", "bruits de fond"),
    "fma": (f"{HF}/mchl914/fma_xsmall/resolve/main/fma_xs.zip", "CC variées, dont NC", "musique de fond"),
    "negatifs_officiels": (f"{HF}/kahrendt/microwakeword/resolve/main/", "voir le dépôt de kahrendt", "négatifs officiels de microWakeWord"),
    "mls_fr": (f"{HF}/facebook/multilingual_librispeech/resolve/main/french/", "CC BY 4.0", "parole française lue"),
}
NEGATIFS_OFFICIELS = ["speech", "dinner_party", "dinner_party_eval", "no_speech"]


# --- Petits outils ----------------------------------------------------------------


def empreinte(texte, n=12):
    return hashlib.sha256(texte.encode()).hexdigest()[:n]


def cote(chemin):
    """entrainement | validation | test, stable pour un même fichier."""
    h = int(hashlib.sha256(Path(chemin).name.encode()).hexdigest()[:8], 16) % 100
    return "test" if h < 20 else "validation" if h < 30 else "entrainement"


def lire_json(p, defaut=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return defaut


def ecrire_json(p, valeur):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(valeur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def telecharger(url, cible):
    cible = Path(cible)
    if cible.exists():
        return cible
    cible.parent.mkdir(parents=True, exist_ok=True)
    part = cible.with_suffix(cible.suffix + ".part")
    log.info("téléchargement %s", url)
    for essai in range(4):
        try:
            with urllib.request.urlopen(url, timeout=60) as r, open(part, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            os.replace(part, cible)
            return cible
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            log.warning("échec (%s), nouvel essai", e)
            time.sleep(10 * (essai + 1))
    raise RuntimeError(f"téléchargement impossible : {url}")


def lire_audio(source):
    """float32 mono à 16 kHz, depuis un chemin ou des octets (wav, flac, mp3…)."""
    import soundfile as sf
    from scipy.signal import resample_poly

    donnees, taux = sf.read(io.BytesIO(source) if isinstance(source, bytes) else str(source),
                            dtype="float32", always_2d=True)
    son = donnees.mean(axis=1)
    if taux != TAUX:
        g = math.gcd(int(taux), TAUX)
        son = resample_poly(son, TAUX // g, int(taux) // g).astype(np.float32)
    return son


def ecrire_wav(chemin, son):
    from scipy.io import wavfile

    Path(chemin).parent.mkdir(parents=True, exist_ok=True)
    wavfile.write(str(chemin), TAUX, (np.clip(son, -1, 1) * 32767).astype(np.int16))


def fait(dossier):
    return (Path(dossier) / ".fait").exists()


def marquer(dossier):
    Path(dossier).mkdir(parents=True, exist_ok=True)
    (Path(dossier) / ".fait").write_text(dt.datetime.now().isoformat())


# --- 1. Préchargement -------------------------------------------------------------


def precharger(leger=False):
    """Tout ce qui ne dépend pas du mot, dans /cache. Idempotent."""
    rir = CACHE / "rir"
    if not fait(rir):
        api = "https://huggingface.co/api/datasets/davidscripka/MIT_environmental_impulse_responses/tree/main/16khz"
        with urllib.request.urlopen(api, timeout=60) as r:
            fichiers = [x["path"] for x in json.load(r) if x["path"].endswith(".wav")]
        for f in fichiers:
            telecharger(f"{SOURCES['rir'][0]}/resolve/main/{f}", rir / Path(f).name)
        marquer(rir)

    fma = CACHE / "fond" / "fma"
    if not fait(fma):
        z = telecharger(SOURCES["fma"][0], CACHE / "brut" / "fma_xs.zip")
        with zipfile.ZipFile(z) as zf:
            for nom in zf.namelist():
                if nom.endswith(".mp3"):
                    try:
                        ecrire_wav(fma / (Path(nom).stem + ".wav"), lire_audio(zf.read(nom)))
                    except Exception as e:  # un mp3 abîmé ne bloque rien
                        log.warning("fma %s ignoré : %s", nom, e)
        marquer(fma)

    if not leger:
        audioset = CACHE / "fond" / "audioset"
        if not fait(audioset):
            # Un dixième de « balanced » (~490 extraits de 10 s). Le jeu est en
            # Parquet depuis l'automne 2026 (les .tar ont disparu : 404 le
            # 2026-11-04). Fond seulement : sans lui, la musique (FMA) et
            # l'ambiance de la maison suffisent, donc un échec ne bloque pas.
            try:
                import pyarrow.parquet as pq

                p = telecharger(SOURCES["audioset"][0], CACHE / "brut" / "audioset_bal_train_09.parquet")
                n = 0
                for lot in pq.ParquetFile(p).iter_batches(columns=["video_id", "audio"], batch_size=32):
                    for vid, a in zip(lot.column("video_id").to_pylist(), lot.column("audio").to_pylist()):
                        try:
                            ecrire_wav(audioset / f"{vid}.wav", lire_audio(a["bytes"]))
                            n += 1
                        except Exception as e:
                            log.warning("audioset %s ignoré : %s", vid, e)
                if n == 0:
                    raise RuntimeError("aucun extrait lisible")
                marquer(audioset)
                log.info("audioset : %d extraits", n)
            except Exception as e:
                log.warning("AudioSet indisponible, fond sans lui : %s", e)

        for nom in NEGATIFS_OFFICIELS:
            d = CACHE / "negatifs" / nom
            if not fait(d):
                z = telecharger(SOURCES["negatifs_officiels"][0] + f"{nom}.zip", CACHE / "brut" / f"{nom}.zip")
                with zipfile.ZipFile(z) as zf:
                    zf.extractall(CACHE / "negatifs")
                marquer(d)

    # Parole française lue (MLS, locuteurs différents d'une partie à l'autre) :
    #   entrainement + entrainement_plus (~40 h) pour apprendre à ne pas réagir ;
    #   selection (6 h d'un autre morceau) pour choisir entre les variantes ;
    #   eval + test (dev et test, ~20 h) pour mesurer et fixer le seuil.
    # 8,5 h ne laissaient droit qu'à une fausse détection pour prouver 0,5/h
    # (2026-11-04) ; 20 h en laissent 7. En léger : « 1_hours » seulement.
    parties = [("entrainement", "1_hours" if leger else "9_hours", None), ("eval", "1_hours" if leger else "dev", None)]
    if not leger:
        parties += [("entrainement_plus", "train-00000-of-00034", None), ("selection", "train-00033-of-00034", 6.0),
                    ("test", "test-00000-of-00001", None)]
    for partie, fichier, heures_max in parties:
        d = CACHE / "parole_fr" / partie
        if not fait(d):
            import pyarrow.parquet as pq

            if "-of-" not in fichier:
                fichier += "-00000-of-00001"
            p = telecharger(SOURCES["mls_fr"][0] + f"{fichier}.parquet", CACHE / "brut" / f"mls_fr_{fichier}.parquet")
            secondes = 0.0
            for i, a in enumerate(x for lot in pq.ParquetFile(p).iter_batches(columns=["audio"], batch_size=64)
                                  for x in lot.column("audio").to_pylist()):
                if heures_max and secondes >= heures_max * 3600:
                    break
                if leger and partie == "eval" and i % 2 == 0:
                    continue
                if leger and partie == "entrainement" and i % 2 == 1:
                    continue
                try:
                    son = lire_audio(a["bytes"])
                    ecrire_wav(d / f"{i:06d}.wav", son)
                    secondes += len(son) / TAUX
                except Exception as e:
                    log.warning("mls %d ignoré : %s", i, e)
            marquer(d)
            if "train-" in fichier:
                p.unlink(missing_ok=True)  # 500 Mo de parquet, déjà convertis


# --- 2. Synthèse Google fr-CA -----------------------------------------------------

GOOGLE = "https://texttospeech.googleapis.com/v1"


def google(methode, chemin, corps=None):
    url = f"{GOOGLE}/{chemin}{'&' if '?' in chemin else '?'}key={urllib.parse.quote(GOOGLE_CLE)}"
    req = urllib.request.Request(url, method=methode, data=json.dumps(corps).encode() if corps else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def voix_fr_ca():
    cache = CACHE / "synthese" / "voix-fr-CA.json"
    voix = lire_json(cache)
    if not voix or time.time() - cache.stat().st_mtime > 7 * 86400:
        voix = sorted(v["name"] for v in google("GET", "voices?languageCode=fr-CA").get("voices", [])
                      if "fr-CA" in v.get("languageCodes", []))
        ecrire_json(cache, voix)
    return voix


def formes(phrase, variantes):
    """La phrase et ses graphies, avec la ponctuation qui change l'intonation."""
    sortie = []
    for base in [phrase, *variantes]:
        mots_ = base.split()
        sortie += [base, base + ".", base + " !", base + " ?"]
        if len(mots_) > 1:
            sortie.append(mots_[0] + ", " + " ".join(mots_[1:]))
    return list(dict.fromkeys(sortie))


def synthetiser(texte, voix, vitesse, hauteur):
    """Le WAV d'une synthèse, depuis le cache si on l'a déjà payée."""
    cible = CACHE / "synthese" / "clips" / f"{empreinte(f'{voix}|{texte}|{vitesse}|{hauteur}', 20)}.wav"
    if cible.exists():
        return cible
    config = {"audioEncoding": "LINEAR16", "sampleRateHertz": TAUX, "speakingRate": vitesse}
    if hauteur:
        config["pitch"] = hauteur
    corps = {"input": {"text": texte}, "voice": {"languageCode": "fr-CA", "name": voix}, "audioConfig": config}
    try:
        r = google("POST", "text:synthesize", corps)
    except urllib.error.HTTPError as e:
        if e.code == 400 and hauteur:  # certaines voix (Chirp) refusent la hauteur
            return synthetiser(texte, voix, vitesse, 0)
        if e.code == 429:
            time.sleep(30)
            return synthetiser(texte, voix, vitesse, hauteur)
        log.warning("synthèse refusée (%s) : %s %r", e.code, voix, texte)
        return None
    import base64

    cible.parent.mkdir(parents=True, exist_ok=True)
    tmp = cible.with_suffix(".tmp")
    tmp.write_bytes(base64.b64decode(r["audioContent"]))
    os.replace(tmp, cible)
    return cible


def synthese(fiche, essai=False):
    """{"positif": [chemins], "negatif": [chemins], "voix": n, "caracteres": n}"""
    if not GOOGLE_CLE:
        log.warning("pas de clé Google : aucune voix de synthèse (vraies prises seulement)")
        return {"positif": [], "negatif": [], "voix": 0, "caracteres": 0}
    voix = voix_fr_ca()
    if essai:
        voix = voix[:4]
    pos, neg, caracteres = [], [], 0
    for v in voix:
        chirp = "Chirp" in v
        for texte in formes(fiche["phrase"], fiche.get("variantes", [])):
            for vitesse in (0.9, 1.0, 1.15):
                for hauteur in ((0,) if chirp else (-2.0, 0, 2.0)):
                    c = synthetiser(texte, v, vitesse, hauteur)
                    caracteres += len(texte)
                    if c:
                        pos.append(c)
        for texte in fiche.get("negatifs_proches", []):
            c = synthetiser(texte, v, 1.0, 0)
            caracteres += len(texte)
            if c:
                neg.append(c)
    log.info("synthèse : %d voix, %d positifs, %d négatifs proches", len(voix), len(pos), len(neg))
    return {"positif": sorted(set(pos)), "negatif": sorted(set(neg)), "voix": len(voix), "caracteres": caracteres}


# --- 3. Inventaire des vraies prises ----------------------------------------------


def inventaire(mot):
    def wavs(motif):
        return sorted(DONNEES.glob(motif))

    reel_pos = wavs(f"prises/{mot}/*/positif/*.wav")
    reel_neg = wavs(f"prises/{mot}/*/negatif/*.wav")
    ambiance = wavs("ambiance/*/*/*.wav")
    autres = [p for p in wavs("prises/*/*/positif/*.wav") if p.parts[-4] != mot]
    par = {}
    for p in reel_pos:
        par.setdefault(p.parts[-3], []).append(p)
    return {"reel_pos": reel_pos, "reel_neg": reel_neg, "ambiance": ambiance, "autres_mots": autres,
            "par_locuteur": par}


def separer(chemins):
    s = {"entrainement": [], "validation": [], "test": []}
    for p in chemins:
        s[cote(p)].append(p)
    return s


# --- 4. Caractéristiques (spectrogrammes microWakeWord) --------------------------


class MesClips:
    """Ce que SpectrogramGeneration attend d'un objet Clips : un générateur
    audio_generator(split, repeat). On évite microwakeword.audio.clips, qui
    tire la bibliothèque datasets et son piège torchcodec (juillet 2026)."""

    def __init__(self, parties, duree_min_s=None):
        self.parties = parties  # {"train": [...], "validation": [...], "test": [...]}
        self.duree_min_s = duree_min_s

    def audio_generator(self, split=None, repeat=1):
        chemins = self.parties.get(split, []) if split else [p for v in self.parties.values() for p in v]
        for _ in range(repeat):
            for p in chemins:
                try:
                    son = lire_audio(p)
                except Exception as e:
                    log.warning("%s illisible : %s", p, e)
                    continue
                if self.duree_min_s:
                    n = int(self.duree_min_s * TAUX)
                    while len(son) < n:
                        son = np.concatenate([son, son])
                yield son


def sans_clips():
    """microwakeword.audio.spectrograms importe microwakeword.audio.clips, qui
    importe audio_metadata et datasets pour la seule classe Clips, que l'on
    n'utilise pas (MesClips la remplace). Deux modules vides suffisent : on
    n'installe ni datasets ni son piège torchcodec."""
    import types

    for nom in ("audio_metadata", "datasets"):
        if nom not in sys.modules:
            try:
                __import__(nom)
            except ImportError:
                sys.modules[nom] = types.ModuleType(nom)


def augmenteur(fonds, rir):
    sans_clips()
    from microwakeword.audio.augmentation import Augmentation

    return Augmentation(
        augmentation_duration_s=3.2,
        augmentation_probabilities={
            "SevenBandParametricEQ": 0.1, "TanhDistortion": 0.1, "PitchShift": 0.1,
            "BandStopFilter": 0.1, "AddColorNoise": 0.1, "AddBackgroundNoise": 0.75,
            "Gain": 1.0, "RIR": 0.5,
        },
        impulse_paths=[str(rir)],
        background_paths=[str(f) for f in fonds],
        background_min_snr_db=-5,
        background_max_snr_db=10,
        min_jitter_s=0.195,
        max_jitter_s=0.205,
    )


def ecrire_mmap(dossier, generateur):
    from mmap_ninja.ragged import RaggedMmap

    dossier = Path(dossier)
    if dossier.exists():
        shutil.rmtree(dossier)
    dossier.parent.mkdir(parents=True, exist_ok=True)
    n = {"n": 0}

    def compter():
        for x in generateur:
            n["n"] += 1
            yield x

    RaggedMmap.from_generator(out_dir=str(dossier), sample_generator=compter(), batch_size=100, verbose=False)
    return n["n"]


def jeu(racine, nom, parties, aug, repetitions=(2, 1, 1), ambiant=False):
    """Écrit training/validation/testing de ce jeu ; rend le compte par partie.
    ambiant : du son long sans augmentation, découpé pour mesurer les
    fausses détections (validation_ambient / testing_ambient)."""
    sans_clips()
    from microwakeword.audio.spectrograms import SpectrogramGeneration

    comptes = {}
    clips = MesClips(parties)
    for partie, cle, rep in (("training", "train", repetitions[0]), ("validation", "validation", repetitions[1]),
                             ("testing", "test", repetitions[2])):
        if not parties.get(cle):
            continue
        if ambiant and partie != "training":
            gen = SpectrogramGeneration(clips=clips, augmenter=None, step_ms=10, split_spectrogram_duration_s=3.0)
            sortie = Path(racine) / nom / f"{partie}_ambient" / f"{nom}_mmap"
        elif aug is None:
            # Son long, sans augmentation : le spectrogramme entier, que
            # l'entraînement tronque au hasard (truncation_strategy random).
            gen = SpectrogramGeneration(clips=clips, augmenter=None, step_ms=10)
            sortie = Path(racine) / nom / partie / f"{nom}_mmap"
        else:
            glisse = 10 if partie != "testing" else 1
            gen = SpectrogramGeneration(clips=clips, augmenter=aug, step_ms=10, slide_frames=glisse)
            sortie = Path(racine) / nom / partie / f"{nom}_mmap"
        comptes[partie] = ecrire_mmap(sortie, gen.spectrogram_generator(split=cle, repeat=rep))
    log.info("caractéristiques %s : %s", nom, comptes)
    return comptes


def parties_de(chemins):
    s = separer(chemins)
    return {"train": s["entrainement"], "validation": s["validation"], "test": s["test"]}


# --- 5. Le GPU de bob, en file d'attente -----------------------------------------


def cartes():
    """[(index, util %, mémoire utilisée Mio, mémoire libre Mio)]"""
    sortie = subprocess.run(
        ["nvidia-smi", "--query-gpu=index,utilization.gpu,memory.used,memory.free", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=30, check=True).stdout
    return [tuple(int(x) for x in ligne.split(",")) for ligne in sortie.strip().splitlines()]


def hors_fenetre_du_banc(duree_max_h):
    """Le banc d'essai arrête Ollama la nuit (Cronicle 03:30, jusqu'à ~2 h) :
    un entraînement ne doit ni le chevaucher ni prendre le repos qu'il
    provoque pour de l'inactivité. À l'heure de Montréal, comme Cronicle :
    le conteneur est en UTC (la fenêtre tombait à 22:15–01:30, 2026-11-04)."""
    from zoneinfo import ZoneInfo

    maintenant = dt.datetime.now(ZoneInfo("America/Toronto"))
    debut_banc = maintenant.replace(hour=3, minute=15, second=0, microsecond=0)
    fin_banc = maintenant.replace(hour=6, minute=30, second=0, microsecond=0)
    fin_prevue = maintenant + dt.timedelta(hours=duree_max_h)
    if debut_banc <= maintenant <= fin_banc:
        return False
    if maintenant < debut_banc < fin_prevue:
        return False
    return True


def attendre_gpu(memoire_mio, repos_s=300, attente_max_h=8.0, duree_max_h=2.0):
    """L'index de la carte à prendre, quand Ollama est au repos depuis
    repos_s : toutes les cartes à moins de 10 % d'utilisation, et le 27B
    toujours chargé (au moins 15 Go en tout ; sinon c'est que le banc l'a
    arrêté). Puis la carte avec le plus de mémoire libre, si elle a de quoi."""
    debut, calme_depuis = time.monotonic(), None
    while time.monotonic() - debut < attente_max_h * 3600:
        try:
            c = cartes()
        except (subprocess.SubprocessError, OSError, ValueError) as e:
            raise RuntimeError(f"nvidia-smi : {e}")
        occupe = any(u >= 10 for _, u, _, _ in c)
        ollama_charge = sum(m for _, _, m, _ in c) >= 15000
        if occupe or not ollama_charge or not hors_fenetre_du_banc(duree_max_h):
            calme_depuis = None
        elif calme_depuis is None:
            calme_depuis = time.monotonic()
        elif time.monotonic() - calme_depuis >= repos_s:
            index, _, _, libre = max(c, key=lambda x: x[3])
            if libre >= memoire_mio + 512:
                log.info("GPU : carte %d (%d Mio libres), après %d s de repos", index, libre, repos_s)
                return index
            log.info("GPU : pas assez de mémoire libre (%d Mio, il en faut %d)", libre, memoire_mio + 512)
            calme_depuis = None
        time.sleep(15)
    raise RuntimeError(f"GPU jamais libre en {attente_max_h} h")


# --- 6. L'entraînement ------------------------------------------------------------

LANCEUR = """
import os, runpy, sys, types
for nom in ("audio_metadata", "datasets"):  # voir sans_clips() dans entrainer.py
    try:
        __import__(nom)
    except ImportError:
        sys.modules[nom] = types.ModuleType(nom)
import tensorflow as tf
limite = int(os.environ.get("EVEIL_TF_MEMOIRE_MIO", "0"))
for g in tf.config.list_physical_devices("GPU"):
    if limite:
        tf.config.set_logical_device_configuration(g, [tf.config.LogicalDeviceConfiguration(memory_limit=limite)])
# La validation de microWakeWord passe tout un jeu (numpy) à model.evaluate :
# Keras le copie d'un bloc sur la carte, et avec le 27B à côté il n'y a que
# 3 à 4 Go (« Dst tensor is not initialized », 2026-11-04). Même calcul, par
# lots, depuis le processeur : le jeu reste en mémoire vive, seuls les lots
# vont sur la carte. PAS from_generator : TensorFlow garde chaque générateur
# dans un registre global, avec le jeu entier, et une copie de plus restait à
# chaque validation (OOMKilled à 20 Gio au pas 2000, 2026-11-04).
import numpy as np, keras
_evaluer = keras.Model.evaluate
def _evaluer_par_lots(self, x=None, y=None, batch_size=None, **kw):
    if isinstance(x, np.ndarray):
        with tf.device("/CPU:0"):
            lots = tf.data.Dataset.from_tensor_slices((x, y)).batch(batch_size or 32)
        return _evaluer(self, lots, **kw)
    return _evaluer(self, x, y, batch_size=batch_size, **kw)
keras.Model.evaluate = _evaluer_par_lots
sys.argv = ["model_train_eval"] + sys.argv[1:]
runpy.run_module("microwakeword.model_train_eval", run_name="__main__")
"""


# Les variantes essayées à chaque entraînement ; la meilleure sur la sélection
# (jamais sur le test) est livrée. Les spectrogrammes sont faits une fois.
#   base        : la recette ;
#   prudent     : les négatifs comptent deux fois plus (moins de fausses détections) ;
#   vraies_voix : nos vraies prises tirées deux fois plus souvent.
VARIANTES = [
    {"nom": "base", "poids_negatif": 20, "poids_reels": 3.0},
    {"nom": "prudent", "poids_negatif": 40, "poids_reels": 3.0},
    {"nom": "vraies_voix", "poids_negatif": 20, "poids_reels": 6.0},
]
PAS_DEFAUT = 50000
HEURES_PAR_VARIANTE = 0.8  # 10 000 pas = 0,15 h sur bob (2026-11-04), avec les validations


def phases(pas):
    """Trois paliers : apprendre (60 %), affiner (30 %), polir sans masquage
    (10 %). 10 000 pas à taux constant oscillaient de 3 à 300 fausses
    détections par heure d'une validation à l'autre (2026-11-04)."""
    a, b = int(pas * 0.6), int(pas * 0.3)
    return [a, b, pas - a - b]


def entrainer_modele(travail, jeux, pas, carte, memoire_mio, variante):
    jeux = [dict(j, sampling_weight=variante["poids_reels"]) if Path(j["features_dir"]).name == "positifs_reels" else j
            for j in jeux]
    config = {
        "window_step_ms": 10,
        "train_dir": str(travail / f"modele-{variante['nom']}"),
        "features": jeux,
        "training_steps": phases(pas),
        "positive_class_weight": [1],
        "negative_class_weight": [variante["poids_negatif"]],
        "learning_rates": [0.001, 0.0005, 0.0001],
        "batch_size": 128,
        # Masquage du spectrogramme (SpecAugment) : avec une centaine de
        # vraies prises, le modèle les apprend par cœur sans lui.
        "time_mask_max_size": [5, 5, 0], "time_mask_count": [2, 2, 0],
        "freq_mask_max_size": [5, 5, 0], "freq_mask_count": [2, 2, 0],
        "eval_step_interval": max(100, pas // 100),
        "clip_duration_ms": 1500,
        "target_minimization": 0.9,
        "minimization_metric": None,
        "maximization_metric": "average_viable_recall",
    }
    import yaml

    params = travail / f"training_parameters-{variante['nom']}.yaml"
    params.write_text(yaml.safe_dump(config, allow_unicode=True))
    (travail / "lanceur.py").write_text(LANCEUR)
    env = dict(os.environ, EVEIL_TF_MEMOIRE_MIO=str(memoire_mio),
               CUDA_VISIBLE_DEVICES="" if carte is None else str(carte))
    cmd = [sys.executable, str(travail / "lanceur.py"),
           "--training_config", str(params),
           "--train", "1", "--restore_checkpoint", "1",
           "--test_tf_nonstreaming", "0", "--test_tflite_nonstreaming", "0",
           "--test_tflite_nonstreaming_quantized", "0", "--test_tflite_streaming", "0",
           "--test_tflite_streaming_quantized", "1", "--use_weights", "best_weights",
           "mixednet", "--pointwise_filters", "64,64,64,64", "--repeat_in_block", "1, 1, 1, 1",
           "--mixconv_kernel_sizes", "[5], [7,11], [9,15], [23]", "--residual_connection", "0,0,0,0",
           "--first_conv_filters", "32", "--first_conv_kernel_size", "5", "--stride", "3"]
    debut = time.monotonic()
    subprocess.run(cmd, check=True, env=env, cwd=str(travail))
    tflite = Path(config["train_dir"]) / "tflite_stream_state_internal_quant" / "stream_state_internal_quant.tflite"
    if not tflite.exists():
        raise RuntimeError("l'entraînement n'a pas produit de modèle")
    return tflite, (time.monotonic() - debut) / 3600


# --- 7. L'évaluation, sur le son brut, comme l'appareil ---------------------------


# Le seuil EST celui de l'appareil. ESPHome (micro_wake_word, 2026.8) garde les
# N dernières sorties du modèle en octets (0 à 255) et déclenche quand leur
# SOMME dépasse cran × N, cran = int(probability_cutoff × 255) :
#   detected = sum > probability_cutoff_ * sliding_window_size_
# Les crans au-dessus de 0,99 existent donc : 253 (≈ 0,992) et 254 (≈ 0,996) ;
# 255 ne déclencherait jamais. Et la fenêtre N est un second levier : une
# pointe brève sur de la parole ne remplit pas 8 sorties de suite, un vrai
# « Ok Bob » si. On mesure toute la grille (N, cran) et on choisit.
FENETRES = (5, 6, 7, 8, 10)
CRANS = np.arange(128, 255)  # 0,50 à 0,996 ; jamais plus bas
PAS_S = 0.03  # une inférence toutes les 30 ms (stride 3 × 10 ms)


def seuil_du_cran(cran):
    """Ce que l'appareil affiche (probability_cutoff_ / 255)."""
    return round(int(cran) / 255, 3)


def seuil_pour_manifeste(cran):
    """Le flottant dont int(× 255) redonne exactement ce cran."""
    return round((int(cran) + 0.5) / 255, 4)


def manifeste(mot, phrase, cran, fichier, fenetre=5):
    # Pas de « website » vide : ESPHome 2026.8 le lit comme une URL et refuse
    # tout le firmware (« Expected a file scheme or a URL scheme with host »).
    return {
        "type": "micro",
        "wake_word": phrase,
        "author": "labo (mots-eveil : voix Google fr-CA + vraies prises de la maison)",
        "model": fichier,
        "trained_languages": ["fr"],
        "version": 2,
        "micro": {
            "probability_cutoff": seuil_pour_manifeste(cran),
            "feature_step_size": 10,
            "sliding_window_size": int(fenetre),
            "tensor_arena_size": 40000,
            "minimum_esphome_version": "2024.7.0",
        },
    }


def reglage_du_manifeste(json_modele):
    micro = lire_json(json_modele)["micro"]
    return int(micro.get("sliding_window_size", 5)), int(float(micro["probability_cutoff"]) * 255)


class Ecouteur:
    """Les sorties brutes d'un modèle sur un son, en octets comme sur
    l'appareil, par pymicro-wakeword."""

    def __init__(self, json_modele):
        from pymicro_wakeword import MicroWakeWord, MicroWakeWordFeatures

        self.Features = MicroWakeWordFeatures
        self.modele = MicroWakeWord.from_config(Path(json_modele))

    def octets(self, son):
        pcm = (np.clip(son, -1, 1) * 32767).astype(np.int16).tobytes()
        self.modele.reset()
        brut = []
        for f in self.Features().process_streaming(pcm):
            p = self.modele.process_streaming_prob(f)
            if p is None or (p == 0.0 and len(self.modele._features) != 0):
                continue
            brut.append(p)
        echelle = float(getattr(self.modele, "output_scale", 1 / 256)) or 1 / 256
        zero = int(getattr(self.modele, "output_zero_point", 0))
        return np.clip(np.rint(np.asarray(brut, dtype=np.float64) / echelle) + zero, 0, 255).astype(np.int32)


def sommes(octets, fenetre):
    if len(octets) < fenetre:
        return np.zeros(1, dtype=np.int64)
    return np.convolve(octets, np.ones(fenetre, dtype=np.int64), mode="valid")


def compter_par_cran(s, fenetre):
    """Pour chaque cran : les déclenchements, avec la période réfractaire."""
    attente = int(FENETRE_ARRET_S / PAS_S)
    idx = np.flatnonzero(s > CRANS[0] * fenetre)
    vals = s[idx]
    comptes = np.zeros(len(CRANS), dtype=int)
    for k, cran in enumerate(CRANS):
        sel = idx[vals > cran * fenetre]
        if not len(sel):
            break  # plus haut, encore moins
        n, dernier = 0, -10 ** 9
        for i in sel:
            if i - dernier > attente:
                n += 1
                dernier = i
        comptes[k] = n
    return comptes


def mesurer(json_modele, eval_, fenetres=FENETRES):
    """Pour un modèle et chaque fenêtre : la plus haute somme de chaque
    positif, et les déclenchements sur le son long à chaque cran."""
    e = Ecouteur(json_modele)
    f_ = [str(n) for n in fenetres]
    sortie = {"fenetres": [int(n) for n in fenetres], "positifs": {}, "proches": {n: [] for n in f_}, "long": {}}
    for groupe, chemins in eval_["positifs"].items():
        sortie["positifs"][groupe] = {n: [] for n in f_}
        for p in chemins:
            o = e.octets(lire_audio(p))
            for n in fenetres:
                sortie["positifs"][groupe][str(n)].append(int(sommes(o, n).max()))
    for p in eval_["proches"]:
        o = e.octets(lire_audio(p))
        for n in fenetres:
            sortie["proches"][str(n)].append(int(sommes(o, n).max()))
    for groupe, chemins in eval_["long"].items():
        heures, comptes = 0.0, {n: np.zeros(len(CRANS), dtype=int) for n in f_}
        for p in chemins:
            son = lire_audio(p)
            heures += len(son) / TAUX / 3600
            o = e.octets(son)
            for n in fenetres:
                comptes[str(n)] += compter_par_cran(sommes(o, n), n)
        sortie["long"][groupe] = {"heures": heures, "comptes": {n: c.tolist() for n, c in comptes.items()}}
    return sortie


def resumer(m, fenetre, cran):
    f, k = str(fenetre), int(np.flatnonzero(CRANS == cran)[0])
    seuil = cran * int(fenetre)
    rate = {g: (sum(1 for x in v[f] if x <= seuil), len(v[f])) for g, v in m["positifs"].items()}
    longs = {g: (d["comptes"][f][k], d["heures"]) for g, d in m["long"].items()}
    tot_n = sum(n for n, _ in longs.values())
    tot_h = sum(h for _, h in longs.values())
    proches = (sum(1 for x in m["proches"][f] if x > seuil), len(m["proches"][f]))
    return {"fenetre": int(fenetre), "cran": int(cran), "seuil": seuil_du_cran(cran), "rates": rate, "longs": longs,
            "fa_h": (tot_n / tot_h) if tot_h else None, "proches": proches}


def _long(m, fenetre):
    heures = sum(d["heures"] for d in m["long"].values())
    comptes = np.sum([d["comptes"][str(fenetre)] for d in m["long"].values()], axis=0) if m["long"] \
        else np.zeros(len(CRANS), dtype=int)
    return heures, comptes


def choisir_seuils(m, cible, fenetre):
    """Le cran, pour la fenêtre choisie : le plus bas (le plus de « Ok Bob »
    entendus) dont la borne haute des fausses détections tient la cible. La
    borne est prudente : (n + 3) / heures, puisque 0 détection en H heures ne
    prouve qu'environ 3/H par heure (95 %). Sans preuve possible, le cran le
    plus haut (254), et le rapport le dit. Les trois sensibilités du Voice
    PE : la moitié de la cible (peu sensible), la cible, le double (très)."""
    heures, comptes = _long(m, fenetre)

    def plus_bas(fa_max):
        for cran, n in zip(CRANS, comptes):
            if heures and (n + 3) / heures <= fa_max:
                return int(cran), True
        return int(CRANS[-1]), False

    principal, prouve = plus_bas(cible)
    peu, _ = plus_bas(cible / 2)
    tres, _ = plus_bas(2 * cible)
    return {"fenetre": int(fenetre), "principal": principal, "peu": max(peu, principal), "moyen": principal,
            "tres": min(tres, principal), "heures": heures, "prouve": prouve,
            "heures_pour_prouver": 3 / cible if cible else None}


def meilleur_par_fenetre(m, cible):
    """Pour chaque fenêtre : le cran le plus bas dont les fausses détections
    MESURÉES tiennent la cible, et ce qu'il entend. Les vraies prises d'abord,
    moyenne des personnes (chacune compte autant), puis la synthèse, puis
    moins de fausses détections, puis la plus petite fenêtre (plus rapide)."""
    sortie = []
    for fenetre in m["fenetres"]:
        heures, comptes = _long(m, fenetre)
        cran = int(CRANS[-1])
        for c, n in zip(CRANS, comptes):
            if heures and n / heures <= cible:
                cran = int(c)
                break
        r = resumer(m, fenetre, cran)
        reels = [1 - n / t for g, (n, t) in r["rates"].items() if g != "synthèse" and t]
        synth = [1 - n / t for g, (n, t) in r["rates"].items() if g == "synthèse" and t]
        note = (float(np.mean(reels)) if reels else 0.0, float(np.mean(synth)) if synth else 0.0,
                -(r["fa_h"] or 0.0), -int(fenetre))
        sortie.append({"fenetre": int(fenetre), "cran": cran, "seuil": seuil_du_cran(cran), "note": note,
                       "entendus_reels": note[0], "entendus_synthese": note[1], "fa_h": r["fa_h"], "heures": heures,
                       "rates": r["rates"]})
    return sortie


def note_selection(m, cible):
    """Pour choisir une variante et sa fenêtre, sur la sélection : le meilleur
    réglage de la grille (la borne prudente n'y servirait pas : 6 h ne
    suffiraient pas, et toutes les variantes sont jugées pareil)."""
    grille = meilleur_par_fenetre(m, cible)
    meilleur = max(grille, key=lambda x: x["note"])
    return dict(meilleur, grille=[{k: v for k, v in g.items() if k != "rates"} for g in grille])


# --- 8. Le rapport et la livraison ------------------------------------------------


def pct(n, total):
    return f"{100 * n / total:.0f} %" if total else "—"


def ligne_resume(nom, r):
    rates = " · ".join(f"{g} {pct(n, t)} ({n}/{t})" for g, (n, t) in sorted(r["rates"].items()))
    fa = "—" if r["fa_h"] is None else f"{r['fa_h']:.2f}"
    return (f"| {nom} | {r['seuil']:.3f} (cran {r['cran']}, fenêtre {r['fenetre']}) | {rates or '—'} | {fa} | "
            f"{r['proches'][0]}/{r['proches'][1]} |")


def yaml_voice_pe(mot, seuils, url_json):
    s = seuil_du_cran
    return f"""# Le mot d'éveil {mot}, à AJOUTER aux mots officiels (sans !remove : la
# sélection « Wake word » de HA reste valide, voir labo history).
# Crans tels que l'appareil les compare : déclenche si la somme des
# {seuils['fenetre']} dernières sorties (octets) dépasse cran × {seuils['fenetre']}.
micro_wake_word:
  models:
    - model: {url_json}
      id: {mot}
      sliding_window_size: {seuils['fenetre']}

select:
  - id: !extend wake_word_sensitivity   # sa lambda nomme les mots officiels : on ajoute le nôtre
    on_value:
      - lambda: |-
          if (x == "Slightly sensitive") {{ id({mot}).set_probability_cutoff({seuils['peu']}); }}   // {s(seuils['peu']):.3f}
          else if (x == "Moderately sensitive") {{ id({mot}).set_probability_cutoff({seuils['moyen']}); }}   // {s(seuils['moyen']):.3f}
          else if (x == "Very sensitive") {{ id({mot}).set_probability_cutoff({seuils['tres']}); }}   // {s(seuils['tres']):.3f}
"""


def tableau_grille(grille, titre):
    lignes = ["", f"## {titre}", "",
              "Pour chaque fenêtre, le cran le plus bas dont les fausses détections mesurées tiennent la cible.", "",
              "| Fenêtre | Cran | Seuil | Vraies prises entendues | Synthèse entendue | Fausses détections / h |",
              "|---|---|---|---|---|---|"]
    for g in grille:
        fa = "—" if g["fa_h"] is None else f"{g['fa_h']:.2f}"
        lignes.append(f"| {g['fenetre']} | {g['cran']} | {g['seuil']:.3f} | {pct(g['entendus_reels'], 1)} | "
                      f"{pct(g['entendus_synthese'], 1)} | {fa} |")
    return lignes


def rapport_md(mot, fiche, version, inv, synth, comptes, seuils, neuf, actuel, heures_gpu, sources, variantes=()):
    lignes = [
        f"# {fiche['phrase']} — entraînement {version}",
        "",
        f"Cible : **{fiche.get('cible_fausses_detections_h', 0.5)} fausse détection par heure** au plus.",
        "",
        "## Résultat sur des prises jamais entendues à l'entraînement",
        "",
        "| Modèle | Seuil | « Ok Bob » ratés, par personne | Fausses détections / h | Phrases proches qui déclenchent |",
        "|---|---|---|---|---|",
        ligne_resume("nouveau", neuf),
    ]
    if actuel:
        lignes.append(ligne_resume("actuel", actuel))
    lignes += ["", f"Heures de son long mesurées : {seuils['heures']:.2f} h "
               f"({', '.join(f'{g} {h:.2f} h' for g, (_, h) in neuf['longs'].items())})."]
    if not seuils["prouve"]:
        lignes += ["", f"**Attention : pas assez d'heures pour prouver la cible** (il en faut au moins "
                   f"{seuils['heures_pour_prouver']:.0f} sans fausse détection). Le seuil est mis au plus prudent ; "
                   "enregistrer plus d'ambiance, puis réentraîner."]
    if actuel:
        mieux = []
        for g, (n, t) in neuf["rates"].items():
            if g in actuel["rates"] and t:
                na, ta = actuel["rates"][g]
                mieux.append(n / t <= na / ta if ta else True)
        fa_ok = actuel["fa_h"] is None or (neuf["fa_h"] is not None and neuf["fa_h"] <= max(actuel["fa_h"], fiche.get("cible_fausses_detections_h", 0.5)))
        if not seuils["prouve"]:
            verdict = "**non concluant** : trop peu d'heures de son long pour fixer le seuil"
        elif mieux and all(mieux) and fa_ok:
            verdict = "**meilleur ou égal partout**"
        else:
            verdict = "**pas meilleur partout** : lire le tableau avant de l'installer"
        lignes += ["", f"Verdict face au modèle actuel : {verdict}."]
    lignes += [
        "",
        "## Variantes essayées (jugées sur la sélection, pas sur le test)",
        "",
        "| Variante | Poids des négatifs | Poids des vraies prises | Fenêtre | Seuil | Vraies prises entendues | Synthèse entendue | Fausses détections / h | Heures-GPU |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for v in variantes:
        s = v["selection"]
        fa = "—" if s["fa_h"] is None else f"{s['fa_h']:.2f}"
        lignes.append(f"| {v['nom']}{' (livrée)' if v.get('livree') else ''} | {v['poids_negatif']} | {v['poids_reels']} | "
                      f"{s['fenetre']} | {s['seuil']:.3f} | {pct(s['entendus_reels'], 1)} | {pct(s['entendus_synthese'], 1)} | {fa} | {v['heures_gpu']:.2f} |")
    if variantes:
        lignes += ["", f"Sélection : {variantes[0]['selection']['heures']:.2f} h de son long, et les prises de validation."]
        livree = next((v for v in variantes if v.get("livree")), variantes[0])
        lignes += tableau_grille(livree["selection"]["grille"], f"Fenêtre glissante de « {livree['nom']} » (sur la sélection)")
    lignes += [
        "",
        "## Sensibilités pour le Voice PE",
        "",
        f"Fenêtre glissante : {seuils['fenetre']} sorties.",
        "",
        f"- Peu sensible : cran {seuils['peu']} ({seuil_du_cran(seuils['peu']):.3f}, la moitié de la cible)",
        f"- Moyennement sensible : cran {seuils['moyen']} ({seuil_du_cran(seuils['moyen']):.3f}, la cible)",
        f"- Très sensible : cran {seuils['tres']} ({seuil_du_cran(seuils['tres']):.3f}, deux fois la cible)",
        "",
        "## Ce qui a servi",
        "",
        f"- Synthèse Google fr-CA : {synth['voix']} voix, {len(synth['positif'])} prises du mot, "
        f"{len(synth['negatif'])} phrases proches ({synth['caracteres']} caractères facturés, avant cache).",
        f"- Vraies prises du mot : {len(inv['reel_pos'])} "
        f"({', '.join(f'{k} {len(v)}' for k, v in sorted(inv['par_locuteur'].items())) or 'aucune'}).",
        f"- Vraies phrases proches : {len(inv['reel_neg'])} ; ambiance de la maison : {len(inv['ambiance'])} morceaux ; "
        f"prises des autres mots (comme négatifs) : {len(inv['autres_mots'])}.",
        f"- Spectrogrammes : {json.dumps(comptes, ensure_ascii=False)}",
        f"- Heures-GPU : {heures_gpu:.2f}",
        "",
        "## Sources et licences",
        "",
    ]
    lignes += [f"- {s['nom']} : {s['role']} — {s['licence']}" for s in sources]
    lignes += ["", "Usage privé de la maison. Installer ce modèle est un geste à part (README)."]
    return "\n".join(lignes) + "\n"


# --- Le tout ----------------------------------------------------------------------


def jeux_eval(inv, synth, amb, essai=False):
    """La sélection (prises de validation, 6 h de parole, ambiance de
    validation) pour choisir ; le test (prises de test, ~20 h de parole,
    ambiance de test) pour mesurer et fixer le cran."""
    def jeu(partie, long):
        e = {
            "positifs": {**{k: [p for p in v if cote(p) == partie] for k, v in inv["par_locuteur"].items()},
                         "synthèse": [p for p in synth["positif"] if cote(p) == partie][:300]},
            "proches": [p for p in synth["negatif"] + inv["reel_neg"] if cote(p) == partie],
            "long": long,
        }
        e["positifs"] = {k: v for k, v in e["positifs"].items() if v}
        e["long"] = {k: v for k, v in e["long"].items() if v}
        return e

    pf = lambda partie: sorted((CACHE / "parole_fr" / partie).glob("*.wav"))
    selection = jeu("validation", {"maison": amb["validation"],
                                   "parole_fr": pf("eval")[:30] if essai else pf("selection")})
    test = jeu("test", {"maison": amb["test"], "parole_fr": pf("eval")[:60] if essai else pf("eval") + pf("test")})
    return selection, test


def remesurer(mot, version, essai=False):
    """Remesure un modèle déjà livré avec la grille (fenêtre, cran), sans
    réentraîner : fenêtre choisie sur la sélection, cran sur le test. Écrit
    remesure.md, remesure.json, <mot>.remesure.json (manifeste) et
    voice-pe.remesure.yaml à côté du modèle ; ne touche à rien d'autre."""
    fiche = lire_json(DONNEES / "mots" / mot / "fiche.json")
    dossier = DONNEES / "modeles" / mot / version
    j = dossier / f"{mot}.json"
    if not fiche or not j.exists():
        raise RuntimeError(f"pas de fiche ou pas de modèle {dossier}")
    precharger(leger=essai)
    synth = synthese(fiche, essai=essai)
    inv = inventaire(mot)
    amb = separer(inv["ambiance"])
    cible = float(fiche.get("cible_fausses_detections_h", 0.5))
    selection, test = jeux_eval(inv, synth, amb, essai)
    m_sel = mesurer(j, selection)
    note = note_selection(m_sel, cible)
    fenetre = note["fenetre"]
    m_test = mesurer(j, test)
    seuils = choisir_seuils(m_test, cible, fenetre)
    neuf = resumer(m_test, fenetre, seuils["principal"])
    avant_n, avant_cran = reglage_du_manifeste(j)
    avant = resumer(m_test, avant_n, avant_cran) if avant_n in m_test["fenetres"] and avant_cran in CRANS else None
    actuel = None
    j_actuel = DONNEES / "modeles" / mot / "actuel" / f"{mot}.json"
    if j_actuel.exists():
        n_a, c_a = reglage_du_manifeste(j_actuel)
        actuel = resumer(mesurer(j_actuel, test, (n_a,)), n_a, c_a)
    grille_test = meilleur_par_fenetre(m_test, cible)
    lignes = [f"# {fiche['phrase']} — remesure de {version}", "",
              "Le même modèle, mesuré comme l'appareil le compare : somme des N dernières sorties en octets "
              "contre cran × N (ESPHome micro_wake_word).", "",
              "## Sur le test", "",
              "| Modèle | Réglage | « Ok Bob » ratés, par personne | Fausses détections / h | Phrases proches qui déclenchent |",
              "|---|---|---|---|---|", ligne_resume("remesuré", neuf)]
    if avant:
        lignes.append(ligne_resume("tel que livré", avant))
    if actuel:
        lignes.append(ligne_resume("actuel", actuel))
    lignes += ["", f"Heures de son long : {seuils['heures']:.2f} h. Cible "
               f"{'**prouvée**' if seuils['prouve'] else '**pas prouvée**'} ((n + 3) / h ≤ {cible})."]
    lignes += tableau_grille(note["grille"], "Fenêtre glissante, sur la sélection (c'est elle qui choisit)")
    lignes += tableau_grille(grille_test, "Fenêtre glissante, sur le test (à titre indicatif)")
    lignes += ["", "## Sensibilités pour le Voice PE", "",
               f"Fenêtre {fenetre} ; peu sensible cran {seuils['peu']}, moyennement {seuils['moyen']}, très {seuils['tres']}.", ""]
    (dossier / "remesure.md").write_text("\n".join(lignes) + "\n", encoding="utf-8")
    ecrire_json(dossier / "remesure.json", {"version": version, "seuils": seuils, "remesure": neuf, "tel_que_livre": avant,
                                            "actuel": actuel, "selection": note, "grille_test": grille_test,
                                            "mesures_brutes": {"selection": m_sel, "test": m_test}})
    ecrire_json(dossier / f"{mot}.remesure.json",
                manifeste(mot, fiche["phrase"], seuils["principal"], f"{mot}.tflite", fenetre))
    (dossier / "voice-pe.remesure.yaml").write_text(yaml_voice_pe(mot, seuils, f"/config/models/{mot}.json"), encoding="utf-8")
    log.info("remesure de %s :\n%s", dossier, "\n".join(lignes))
    return dossier


def entrainer_mot(mot, essai=False, pas=None, sans_gpu=False):
    fiche = lire_json(DONNEES / "mots" / mot / "fiche.json")
    if not fiche:
        raise RuntimeError(f"pas de fiche pour {mot}")
    version = dt.datetime.now().strftime("%Y%m%d-%H%M")
    travail = CACHE / "travail" / mot / version
    travail.mkdir(parents=True, exist_ok=True)
    log.info("== %s (%s), version %s", mot, fiche["phrase"], version)
    try:
        return _entrainer_mot(mot, fiche, version, travail, essai, pas, sans_gpu)
    finally:
        # Le travail contient une copie de l'ambiance et des spectrogrammes
        # tirés de nos voix : jamais laissé sur le disque de bob, même après un
        # échec (EVEIL_GARDER_TRAVAIL=1 seulement pour déboguer).
        if os.environ.get("EVEIL_GARDER_TRAVAIL") != "1":
            shutil.rmtree(travail.parent, ignore_errors=True)


def _entrainer_mot(mot, fiche, version, travail, essai, pas, sans_gpu):

    precharger(leger=essai)
    synth = synthese(fiche, essai=essai)
    inv = inventaire(mot)
    if not synth["positif"] and not inv["reel_pos"]:
        raise RuntimeError("ni synthèse ni vraies prises : rien à apprendre")

    amb = separer(inv["ambiance"])
    fonds = [CACHE / "fond" / "fma"]
    if (CACHE / "fond" / "audioset").exists():
        fonds.append(CACHE / "fond" / "audioset")
    if amb["entrainement"]:
        # L'ambiance de la maison sert AUSSI de fond aux positifs : le modèle
        # apprend « Ok Bob » par-dessus notre table et notre télé.
        d = travail / "fond_maison"
        d.mkdir(exist_ok=True)
        for p in amb["entrainement"]:
            cible = d / f"{p.parts[-3]}-{p.name}"
            if not cible.exists():
                shutil.copyfile(p, cible)
        fonds.append(d)
    aug = augmenteur(fonds, CACHE / "rir")

    feat = travail / "caracteristiques"
    comptes, jeux = {}, []

    def ajouter(nom, chemins_ou_parties, verite, poids, truncation, aug_=aug, reps=(2, 1, 1), ambiant=False):
        parties = chemins_ou_parties if isinstance(chemins_ou_parties, dict) else parties_de(chemins_ou_parties)
        if not any(parties.values()):
            return
        comptes[nom] = jeu(feat, nom, parties, aug_, reps, ambiant)
        jeux.append({"features_dir": str(feat / nom), "sampling_weight": poids, "penalty_weight": 1.0,
                     "truth": verite, "truncation_strategy": truncation, "type": "mmap"})

    ajouter("positifs_synthese", synth["positif"], True, 2.0, "truncate_start")
    # Les vraies prises pèsent plus : 6 répétitions augmentées, poids 3.
    ajouter("positifs_reels", inv["reel_pos"], True, 3.0, "truncate_start", reps=(6, 1, 1))
    ajouter("proches", synth["negatif"] + inv["reel_neg"], False, 3.0, "truncate_start")
    ajouter("autres_mots", inv["autres_mots"], False, 2.0, "truncate_start")
    ajouter("ambiance_maison", {"train": amb["entrainement"], "validation": amb["validation"]}, False, 8.0,
            "random", aug_=None, reps=(1, 1, 1), ambiant=True)
    parole = sorted((CACHE / "parole_fr" / "entrainement").glob("*.wav")) + \
        sorted((CACHE / "parole_fr" / "entrainement_plus").glob("*.wav"))
    ajouter("parole_fr", {"train": parole}, False, 5.0, "random", aug_=None, reps=(1, 1, 1))
    for nom in NEGATIFS_OFFICIELS:
        d = CACHE / "negatifs" / nom
        if d.exists():
            jeux.append({"features_dir": str(d), "sampling_weight": 0.0 if nom == "dinner_party_eval" else (5.0 if nom == "no_speech" else 10.0),
                         "penalty_weight": 1.0, "truth": False,
                         "truncation_strategy": "split" if nom == "dinner_party_eval" else "random", "type": "mmap"})

    cible = float(fiche.get("cible_fausses_detections_h", 0.5))
    selection, eval_ = jeux_eval(inv, synth, amb, essai)

    # Les variantes, sur la même carte, l'une après l'autre. Chacune vérifie
    # d'abord qu'elle finira avant le banc ; sinon on garde celles déjà faites.
    variantes = VARIANTES[:1] if essai else VARIANTES
    pas = pas or (300 if essai else PAS_DEFAUT)
    memoire = int(os.environ.get("EVEIL_TF_MEMOIRE_MIO", "3000"))
    carte = None if sans_gpu else attendre_gpu(memoire, duree_max_h=HEURES_PAR_VARIANTE * len(variantes) + 0.3)
    faites, heures_gpu = [], 0.0
    for v in variantes:
        if faites and not sans_gpu and not hors_fenetre_du_banc(HEURES_PAR_VARIANTE):
            log.info("variante %s sautée : elle chevaucherait le banc d'essai", v["nom"])
            continue
        tfl, h = entrainer_modele(travail, jeux, pas, carte, memoire, v)
        heures_gpu += h
        j = travail / f"candidat-{v['nom']}.json"
        shutil.copyfile(tfl, travail / f"candidat-{v['nom']}.tflite")
        ecrire_json(j, manifeste(mot, fiche["phrase"], CRANS[0], f"candidat-{v['nom']}.tflite"))
        faites.append(dict(v, heures_gpu=h, tflite=travail / f"candidat-{v['nom']}.tflite",
                           selection=note_selection(mesurer(j, selection), cible)))
        log.info("variante %s : %s", v["nom"], faites[-1]["selection"])
    choisie = max(faites, key=lambda v: v["selection"]["note"])
    choisie["livree"] = True
    fenetre = choisie["selection"]["fenetre"]
    log.info("variante livrée : %s, fenêtre %d", choisie["nom"], fenetre)

    # Évaluation : le nouveau modèle et l'actuel, sur les mêmes sons (eval_).

    sortie = DONNEES / "modeles" / mot / version
    sortie.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(choisie["tflite"], sortie / f"{mot}.tflite")
    ecrire_json(sortie / f"{mot}.json", manifeste(mot, fiche["phrase"], CRANS[0], f"{mot}.tflite"))
    m_neuf = mesurer(sortie / f"{mot}.json", eval_, (fenetre,))
    seuils = choisir_seuils(m_neuf, cible, fenetre)
    ecrire_json(sortie / f"{mot}.json", manifeste(mot, fiche["phrase"], seuils["principal"], f"{mot}.tflite", fenetre))
    neuf = resumer(m_neuf, fenetre, seuils["principal"])

    actuel = None
    j_actuel = DONNEES / "modeles" / mot / "actuel" / f"{mot}.json"
    if j_actuel.exists():
        n_actuel, cran_actuel = reglage_du_manifeste(j_actuel)
        actuel = resumer(mesurer(j_actuel, eval_, (n_actuel,)), n_actuel, cran_actuel)

    sources = [{"nom": "Google Cloud Text-to-Speech fr-CA", "role": "voix de synthèse", "licence": "conditions de Google Cloud (sortie = données du client)"},
               {"nom": "vraies prises de la maison", "role": "positifs, phrases proches, ambiance", "licence": "privé, la maison"}]
    sources += [{"nom": k, "role": v[2], "licence": v[1]} for k, v in SOURCES.items()
                if k != "audioset" or (CACHE / "fond" / "audioset").exists()]
    resume_variantes = [{k: v for k, v in x.items() if k != "tflite"} for x in faites]
    rapport = rapport_md(mot, fiche, version, inv, synth, comptes, seuils, neuf, actuel, heures_gpu, sources,
                         resume_variantes)
    (sortie / "rapport.md").write_text(rapport, encoding="utf-8")
    ecrire_json(sortie / "rapport.json", {"version": version, "seuils": seuils, "nouveau": neuf, "actuel": actuel,
                                          "mesures_brutes": m_neuf, "heures_gpu": heures_gpu, "sources": sources,
                                          "comptes": comptes, "fiche": fiche, "variantes": resume_variantes})
    (sortie / "voice-pe.yaml").write_text(yaml_voice_pe(mot, seuils, f"/config/models/{mot}.json"), encoding="utf-8")
    ecrire_json(DONNEES / "mots" / mot / "dernier.json", {"version": version, "quand": dt.datetime.now().isoformat(),
                                                         "seuil": seuil_du_cran(seuils["principal"]),
                                                         "cran": seuils["principal"], "fenetre": fenetre,
                                                         "fa_h": neuf["fa_h"]})
    (DONNEES / "mots" / mot / "demande.json").unlink(missing_ok=True)
    log.info("livré : %s\n%s", sortie, rapport)
    return sortie


def demandes():
    if os.environ.get("EVEIL_MOT"):
        return [os.environ["EVEIL_MOT"]]
    return sorted(p.parent.name for p in DONNEES.glob("mots/*/demande.json"))


def kuma(statut, message):
    if not KUMA_PUSH:
        return
    try:
        q = urllib.parse.urlencode({"status": statut, "msg": message[:200]})
        urllib.request.urlopen(f"{KUMA_PUSH}?{q}", timeout=10).read()
    except Exception as e:
        log.warning("Kuma : %s", e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--essai", action="store_true", help="petit et rapide : 4 voix, 300 pas, préchargement léger")
    ap.add_argument("--pas", type=int, help="nombre de pas d'entraînement")
    ap.add_argument("--sans-gpu", action="store_true", help="processeur seulement, sans attendre de carte")
    ap.add_argument("--precharger", action="store_true", help="seulement le préchargement")
    ap.add_argument("--remesurer", metavar="VERSION", help="remesurer modeles/<mot>/VERSION avec la grille (EVEIL_MOT)")
    args = ap.parse_args()
    random.seed(0)
    if args.remesurer:
        remesurer(os.environ.get("EVEIL_MOT", "ok_bob"), args.remesurer, essai=args.essai)
        return
    if args.precharger:
        precharger(leger=args.essai)
        return
    liste = demandes()
    if not liste:
        log.info("aucune demande d'entraînement")
        kuma("up", "aucune demande")
        return
    echecs = []
    for mot in liste:
        try:
            entrainer_mot(mot, essai=args.essai, pas=args.pas, sans_gpu=args.sans_gpu)
        except Exception as e:
            log.exception("échec pour %s", mot)
            echecs.append(f"{mot}: {e}")
            ecrire_json(DONNEES / "mots" / mot / "dernier.json", {"echec": str(e), "quand": dt.datetime.now().isoformat()})
    kuma("down" if echecs else "up", "; ".join(echecs) or f"livré : {', '.join(liste)}")
    sys.exit(1 if echecs else 0)


if __name__ == "__main__":
    main()
