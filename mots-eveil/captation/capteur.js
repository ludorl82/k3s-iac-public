// Le capteur du micro : un AudioWorklet qui recopie chaque bloc de 128
// échantillons, au taux natif de la carte (souvent 48 kHz), vers la page.
// La page le ramène à 16 kHz au moment d'envoyer (OfflineAudioContext).
class Capteur extends AudioWorkletProcessor {
  process(entrees) {
    const canal = entrees[0] && entrees[0][0];
    if (canal) this.port.postMessage(canal.slice(0));
    return true;
  }
}
registerProcessor("capteur", Capteur);
