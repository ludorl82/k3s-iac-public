#!/usr/bin/env python3
"""Le son des repas, du Voice PE de la salle à manger vers le NAS.

Avec l'accord des personnes enregistrées : dans des créneaux fixés (l'horaire
est dans HA), sur une période limitée ; gardé 60 jours après la fin, puis
effacé. Ce son sert de négatif (et de mesure des fausses détections) à
l'entraîneur, qui lit déjà ambiance/*/*/*.wav.

Le Voice PE (ha-iac config/esphome/home-assistant-voice-000001.yaml, bloc
« Enregistrement des repas ») envoie en UDP, quand son interrupteur
« Diffusion repas » est allumé et que Bob n'écoute pas, des paquets :
    2 octets : numéro (petit-boutiste, +1 à chaque paquet)
    le reste : PCM 16 bits mono à 16 kHz (le canal du mot d'éveil, gain ×4)

Ici :
  - seulement depuis EVEIL_REPAS_SOURCE, et seulement pendant les créneaux et
    les jours prévus : le reste est jeté, même si l'appareil envoie ;
  - des morceaux de 30 s dans ambiance/salle-a-manger/<jour>/ (wav + json) ;
  - un trou (un paquet perdu, ou plus rien pendant TROU_S) jette le morceau en
    cours ET les RESERVE_S secondes d'avant : quand Bob se réveille, le
    Voice PE se tait, et le « Ok Bob » qui l'a réveillé ne doit pas être
    appris comme un « non » ;
  - le jour fin + EVEIL_REPAS_GARDE_JOURS, tout le dossier est effacé.
Rien n'est écrit ailleurs ; aucune écoute en dehors de ça.
"""
import datetime as dt
import json
import logging
import os
import secrets
import shutil
import socket
import struct
import time
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("repas")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DONNEES = Path(os.environ.get("EVEIL_DONNEES", "/donnees"))
DOSSIER = DONNEES / "ambiance" / os.environ.get("EVEIL_REPAS_LIEU", "salle-a-manger")
PORT = int(os.environ.get("EVEIL_REPAS_PORT", "7051"))
SOURCE = os.environ.get("EVEIL_REPAS_SOURCE", "203.0.113.100")
ZONE = ZoneInfo("America/Toronto")
DEBUT = dt.date.fromisoformat(os.environ.get("EVEIL_REPAS_DEBUT", "2026-11-05"))
JOURS = int(os.environ.get("EVEIL_REPAS_JOURS", "14"))
FIN = DEBUT + dt.timedelta(days=JOURS)  # premier jour SANS enregistrement
GARDE_JOURS = int(os.environ.get("EVEIL_REPAS_GARDE_JOURS", "60"))
CRENEAUX = [tuple(dt.time.fromisoformat(h) for h in c.split("-"))
            for c in os.environ.get("EVEIL_REPAS_CRENEAUX", "HH:00-HH:00,HH:00-HH:00").split(",")]
TAUX = 16000
MORCEAU_S = 30
RESERVE_S = 3.0
TROU_S = 0.5


def dans_un_creneau(t):
    return DEBUT <= t.date() < FIN and any(a <= t.time() < b for a, b in CRENEAUX)


def wav(pcm):
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, TAUX, 2 * TAUX, 2, 16) + b"data" + struct.pack("<I", len(pcm)) + pcm)


def ecrire(pcm, debut):
    jour = DOSSIER / debut.strftime("%Y%m%d")
    jour.mkdir(parents=True, exist_ok=True)
    ident = debut.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
    (jour / f"{ident}.wav").write_bytes(wav(pcm))
    meta = {"id": ident, "duree": round(len(pcm) / 2 / TAUX, 2), "lieu": "repas",
            "appareil": "voice-pe salle à manger (diffusion repas)", "quand": debut.isoformat(timespec="seconds")}
    (jour / f"{ident}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return ident


def purger(maintenant):
    if maintenant.date() >= FIN + dt.timedelta(days=GARDE_JOURS) and DOSSIER.exists():
        n = sum(1 for _ in DOSSIER.rglob("*.wav"))
        shutil.rmtree(DOSSIER)
        log.info("conservation finie (%s + %d jours) : %d morceau(x) effacé(s)", FIN, GARDE_JOURS, n)


def main():
    log.info("repas : %s → %s, du %s au %s (exclu), créneaux %s, gardé %d jours après la fin, port %d",
             SOURCE, DOSSIER, DEBUT, FIN, ", ".join(f"{a:%H:%M}-{b:%H:%M}" for a, b in CRENEAUX), GARDE_JOURS, PORT)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", PORT))
    s.settimeout(1.0)
    tampon, debut, dernier_num, dernier_t = bytearray(), None, None, 0.0
    jetes, ecrits, prochaine_purge = 0, 0, 0.0
    while True:
        maintenant = dt.datetime.now(ZONE)
        if time.monotonic() >= prochaine_purge:
            purger(maintenant)
            prochaine_purge = time.monotonic() + 3600
        try:
            paquet, (ip, _) = s.recvfrom(65535)
        except socket.timeout:
            paquet, ip = None, None
        t = time.monotonic()
        trou = tampon and (t - dernier_t > TROU_S)
        if paquet is not None and ip == SOURCE and len(paquet) > 2 and dans_un_creneau(maintenant):
            num = paquet[0] | (paquet[1] << 8)
            if dernier_num is not None and num != (dernier_num + 1) & 0xFFFF:
                trou = True
            if trou:
                jetes += 1
                log.info("trou (réveil ou perte) : %.1f s jetées", len(tampon) / 2 / TAUX)
                tampon, debut = bytearray(), None
            if debut is None:
                debut = maintenant
            tampon += paquet[2:]
            dernier_num, dernier_t = num, t
            if len(tampon) >= 2 * TAUX * (MORCEAU_S + RESERVE_S):
                n = 2 * TAUX * MORCEAU_S
                ident = ecrire(bytes(tampon[:n]), debut)
                ecrits += 1
                tampon = tampon[n:]
                debut = debut + dt.timedelta(seconds=MORCEAU_S)
                log.info("morceau %s écrit (%d écrits, %d jetés depuis le démarrage)", ident, ecrits, jetes)
        elif trou:
            jetes += 1
            log.info("fin du flux : %.1f s jetées", len(tampon) / 2 / TAUX)
            tampon, debut, dernier_num = bytearray(), None, None


if __name__ == "__main__":
    main()
