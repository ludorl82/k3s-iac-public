// La page d'enregistrement des mots d'éveil. Pas de bibliothèque : le micro
// passe par un AudioWorklet (capteur.js), le son est ramené à 16 kHz par un
// OfflineAudioContext et envoyé en WAV PCM 16 bits, le format qu'attend
// l'entraînement. Le micro est demandé BRUT (sans annulation d'écho, sans
// réduction de bruit, sans gain automatique) : le traitement du navigateur
// fausserait ce que le modèle apprend.
"use strict";

const TAUX = 16000;
const FENETRE_POS_S = 2.5;   // une prise du mot
const FENETRE_NEG_S = 3.5;   // une phrase proche
const MORCEAU_AMB_S = 30;    // un morceau d'ambiance
const SERIE = 5;

const $ = (id) => document.getElementById(id);
let etat = null;
let mot = new URLSearchParams(location.search).get("mot") || "";
let negCourante = "";

// --- Le micro --------------------------------------------------------------

const micro = { ctx: null, flux: null, noeud: null, cible: null, vu: null };

async function ouvrirMicro() {
  if (micro.ctx) {
    if (micro.ctx.state === "suspended") await micro.ctx.resume();
    return;
  }
  micro.flux = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: false, noiseSuppression: false, autoGainControl: false },
  });
  micro.ctx = new AudioContext();
  await micro.ctx.audioWorklet.addModule("/capteur.js");
  const source = micro.ctx.createMediaStreamSource(micro.flux);
  micro.noeud = new AudioWorkletNode(micro.ctx, "capteur");
  const muet = micro.ctx.createGain();
  muet.gain.value = 0;
  source.connect(micro.noeud);
  micro.noeud.connect(muet).connect(micro.ctx.destination);
  micro.noeud.port.onmessage = (e) => {
    const bloc = e.data;
    if (micro.cible) micro.cible.push(bloc);
    if (micro.vu) {
      let c = 0;
      for (let i = 0; i < bloc.length; i++) c = Math.max(c, Math.abs(bloc[i]));
      micro.vu.style.width = Math.min(100, Math.round(Math.sqrt(c) * 100)) + "%";
    }
  };
}

function capter(vu) {
  // Commence à garder les blocs ; rend une fonction qui arrête et rend le son.
  const blocs = [];
  micro.cible = blocs;
  micro.vu = vu;
  return () => {
    micro.cible = null;
    if (micro.vu) micro.vu.style.width = "0";
    micro.vu = null;
    return concat(blocs);
  };
}

function concat(blocs) {
  const n = blocs.reduce((s, b) => s + b.length, 0);
  const sortie = new Float32Array(n);
  let p = 0;
  for (const b of blocs) { sortie.set(b, p); p += b.length; }
  return sortie;
}

async function a16k(son, taux) {
  if (taux === TAUX) return son;
  const n = Math.ceil(son.length * TAUX / taux);
  const octx = new OfflineAudioContext(1, n, TAUX);
  const tampon = octx.createBuffer(1, son.length, taux);
  tampon.copyToChannel(son, 0);
  const src = octx.createBufferSource();
  src.buffer = tampon;
  src.connect(octx.destination);
  src.start();
  const rendu = await octx.startRendering();
  return rendu.getChannelData(0).slice(0);
}

function wav(son) {
  const n = son.length;
  const vue = new DataView(new ArrayBuffer(44 + n * 2));
  const ecrire = (p, s) => { for (let i = 0; i < s.length; i++) vue.setUint8(p + i, s.charCodeAt(i)); };
  ecrire(0, "RIFF"); vue.setUint32(4, 36 + n * 2, true); ecrire(8, "WAVE");
  ecrire(12, "fmt "); vue.setUint32(16, 16, true); vue.setUint16(20, 1, true); vue.setUint16(22, 1, true);
  vue.setUint32(24, TAUX, true); vue.setUint32(28, TAUX * 2, true); vue.setUint16(32, 2, true); vue.setUint16(34, 16, true);
  ecrire(36, "data"); vue.setUint32(40, n * 2, true);
  for (let i = 0; i < n; i++) {
    const x = Math.max(-1, Math.min(1, son[i]));
    vue.setInt16(44 + i * 2, x < 0 ? x * 32768 : x * 32767, true);
  }
  return new Blob([vue.buffer], { type: "audio/wav" });
}

function bip() {
  const o = micro.ctx.createOscillator();
  const g = micro.ctx.createGain();
  o.frequency.value = 880;
  g.gain.value = 0.15;
  o.connect(g).connect(micro.ctx.destination);
  o.start();
  o.stop(micro.ctx.currentTime + 0.15);
}

const dormir = (ms) => new Promise((r) => setTimeout(r, ms));

// --- Contrôle de qualité, sur place -----------------------------------------

function qualite(son) {
  // Trames de 20 ms : crête, saturation, et où se trouve la voix.
  const t = Math.round(TAUX * 0.02);
  const rms = [];
  let crete = 0, sature = 0;
  for (let i = 0; i < son.length; i++) {
    const a = Math.abs(son[i]);
    crete = Math.max(crete, a);
    if (a >= 0.999) sature++;
  }
  for (let i = 0; i + t <= son.length; i += t) {
    let s = 0;
    for (let j = i; j < i + t; j++) s += son[j] * son[j];
    rms.push(Math.sqrt(s / t));
  }
  const trie = [...rms].sort((a, b) => a - b);
  const plancher = trie[Math.floor(trie.length * 0.1)] || 0;
  const seuil = Math.max(0.006, plancher * 4);
  const voix = rms.map((r) => r > seuil);
  const debut = voix.indexOf(true), fin = voix.lastIndexOf(true);
  const problemes = [];
  if (crete < 0.02) problemes.push("trop bas : rapprochez-vous ou parlez plus fort");
  if (sature / son.length > 0.001) problemes.push("saturé : un peu moins fort ou plus loin");
  if (debut < 0) problemes.push("rien entendu");
  else if (fin >= voix.length - 2) problemes.push("la fin semble coupée : parlez un peu plus tôt");
  return { ok: problemes.length === 0, problemes, crete };
}

// --- Le serveur ------------------------------------------------------------

async function api(chemin, options = {}) {
  const r = await fetch(chemin, { credentials: "same-origin", ...options });
  const corps = r.headers.get("Content-Type")?.includes("json") ? await r.json() : null;
  if (!r.ok) throw new Error(corps?.erreur || `erreur ${r.status}`);
  return corps;
}

async function charger() {
  etat = await api("/api/etat" + (mot ? `?mot=${encodeURIComponent(mot)}` : ""));
  mot = etat.fiche.id;
  afficher();
}

function erreur(message) {
  const e = $("erreur");
  e.textContent = message || "";
  e.classList.toggle("cache", !message);
}

async function envoyer(son16, type, params) {
  const q = new URLSearchParams({ type, mot, ...params });
  return api("/api/prises?" + q, { method: "POST", headers: { "Content-Type": "audio/wav" }, body: wav(son16) });
}

function texteVerdict(v) {
  if (!v) return "";
  const pct = Math.round(v.prob * 100), s = Math.round(v.seuil * 100);
  return v.entendu ? `modèle actuel : entendu (${pct} %, seuil ${s} %)` : `modèle actuel : PAS entendu (${pct} %, seuil ${s} %)`;
}

// --- L'affichage -----------------------------------------------------------

function afficher() {
  const f = etat.fiche, c = etat.compte;
  $("qui").textContent = `${etat.moi.locuteur}${etat.moi.admin ? " · administrateur" : ""}`;
  $("onglet-nouveau").classList.toggle("cache", !etat.moi.admin);
  $("onglet-reveils").classList.toggle("cache", !etat.moi.admin);
  const sel = $("mot");
  sel.innerHTML = "";
  for (const m of etat.mots) {
    const o = document.createElement("option");
    o.value = m.id; o.textContent = m.phrase; o.selected = m.id === mot;
    sel.append(o);
  }
  $("phrase-pos").textContent = f.phrase;
  // La consigne la moins faite par cette personne (à égalité, dans l'ordre).
  const pc = c.par_consigne || {};
  $("consigne").textContent = etat.consignes.reduce((m, x) => ((pc[x] || 0) < (pc[m] || 0) ? x : m), etat.consignes[0]);
  $("barre-pos").style.width = Math.min(100, (100 * c.positif) / f.positifs_vises) + "%";
  $("progres-pos").textContent = `${c.positif} / ${f.positifs_vises} prises` +
    (etat.verdict && !etat.modele ? " · pas encore de modèle pour ce mot : pas de verdict" : "");

  const negs = f.negatifs_proches || [];
  const vise = negs.length * f.negatifs_par_phrase;
  const fait = negs.reduce((s, p) => s + Math.min(c.negatif[p] || 0, f.negatifs_par_phrase), 0);
  if (!negs.includes(negCourante) || (c.negatif[negCourante] || 0) >= f.negatifs_par_phrase) {
    negCourante = negs.find((p) => (c.negatif[p] || 0) < f.negatifs_par_phrase) || negs[0] || "";
  }
  $("phrase-neg").textContent = negCourante ? `« ${negCourante} »` : "aucune phrase proche";
  $("barre-neg").style.width = vise ? Math.min(100, (100 * fait) / vise) + "%" : "0";
  $("progres-neg").textContent = `${fait} / ${vise} prises (${f.negatifs_par_phrase} par phrase)`;

  $("bloc-entrainer").classList.toggle("cache", !etat.moi.admin);
  const d = etat.dernier;
  $("etat-entrainement").textContent = etat.demande
    ? `Entraînement demandé le ${etat.demande.quand.slice(0, 16).replace("T", " ")} : il partira au prochain passage, quand une carte de bob sera libre.`
    : d?.echec ? `Dernier entraînement : ÉCHEC (${d.echec}).`
    : d?.version ? `Dernier entraînement : ${d.version}, seuil ${d.seuil}, ${d.fa_h == null ? "?" : d.fa_h.toFixed(2)} fausse(s) détection(s) par heure. Rapport sur le NAS.`
    : "";
  $("note-amb").textContent = `Votre ambiance enregistrée : ${Math.round(c.ambiance_s / 60)} min.`;
  afficherListe();
}

function afficherListe() {
  const ul = $("liste");
  ul.innerHTML = "";
  if (!etat.prises.length) {
    ul.innerHTML = "<li class='note'>Aucune prise pour ce mot.</li>";
    return;
  }
  for (const p of etat.prises) ul.append(lignePrise(p));
}

function lignePrise(p) {
  const li = document.createElement("li");
  const quoi = document.createElement("span");
  quoi.className = "quoi";
  const genre = { positif: "le mot", negatif: "phrase proche", ambiance: "ambiance" }[p.type];
  const detail = p.type === "positif" ? p.consigne : p.type === "negatif" ? `« ${p.phrase} »` : p.lieu;
  quoi.textContent = `${genre} · ${detail || ""} · ${(p.quand || "").slice(0, 16).replace("T", " ")} · ${p.duree} s`;
  li.append(quoi);
  const v = p.verdict || null;
  if (v) {
    const s = document.createElement("span");
    s.className = (p.type === "positif") === v.entendu ? "bon" : "alerte";
    s.textContent = texteVerdict(v);
    li.append(s);
  }
  if (p.type === "ambiance" && p.verdicts) {
    const faux = Object.entries(p.verdicts).filter(([, x]) => x.entendu).map(([m]) => m);
    if (faux.length) {
      const s = document.createElement("span");
      s.className = "alerte";
      s.textContent = `fausse détection : ${faux.join(", ")}`;
      li.append(s);
    }
  }
  const ecouter = document.createElement("button");
  ecouter.className = "second"; ecouter.textContent = "Écouter";
  ecouter.onclick = async () => {
    const r = await fetch("/api/son?chemin=" + encodeURIComponent(p.chemin), { credentials: "same-origin" });
    if (!r.ok) return erreur("prise introuvable");
    new Audio(URL.createObjectURL(await r.blob())).play();
  };
  const effacer = document.createElement("button");
  effacer.className = "second"; effacer.textContent = "Effacer";
  effacer.onclick = async () => {
    try {
      await api("/api/effacer", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ chemin: p.chemin }) });
      await charger();
    } catch (e) { erreur(e.message); }
  };
  li.append(ecouter, effacer);
  return li;
}

// Une revue : chaque prise avec son lecteur, ses problèmes, et une case
// « garder » cochée si elle est bonne. Rend une promesse des prises gardées.
function revue(conteneur, prises) {
  return new Promise((resoudre) => {
    conteneur.innerHTML = "";
    const ul = document.createElement("ul");
    ul.className = "prises revue";
    const cases = prises.map((p, i) => {
      const li = document.createElement("li");
      const lecteur = document.createElement("audio");
      lecteur.controls = true;
      lecteur.src = URL.createObjectURL(wav(p.son));
      const etiq = document.createElement("label");
      etiq.style.fontWeight = "400"; etiq.style.margin = "0";
      const c = document.createElement("input");
      c.type = "checkbox"; c.checked = p.q.ok;
      etiq.append(c, ` garder${prises.length > 1 ? " la prise " + (i + 1) : ""}`);
      const n = document.createElement("span");
      n.className = p.q.ok ? "bon" : "alerte";
      n.textContent = p.q.ok ? "bon niveau" : p.q.problemes.join(" · ");
      li.append(lecteur, etiq, n);
      ul.append(li);
      return c;
    });
    const rangee = document.createElement("div");
    rangee.className = "rangee";
    const garder = document.createElement("button");
    garder.textContent = prises.length > 1 ? "Envoyer les prises cochées" : "Garder";
    const refaire = document.createElement("button");
    refaire.className = "second"; refaire.textContent = "Recommencer";
    garder.onclick = () => { conteneur.innerHTML = ""; resoudre(prises.filter((_, i) => cases[i].checked)); };
    refaire.onclick = () => { conteneur.innerHTML = ""; resoudre([]); };
    rangee.append(garder, refaire);
    conteneur.append(ul, rangee);
  });
}

// --- Les prises du mot et des phrases proches -------------------------------

async function compteARebours(element, secondes) {
  for (let s = secondes; s > 0; s--) {
    element.textContent = `${s}…`;
    await dormir(1000);
  }
}

async function unePrise(element, vu, fenetre) {
  element.classList.add("enreg");
  element.textContent = "Parle !";
  const arreter = capter(vu);
  await dormir(fenetre * 1000);
  const brut = arreter();
  element.classList.remove("enreg");
  element.textContent = "";
  const son = await a16k(brut, micro.ctx.sampleRate);
  return { son, q: qualite(son) };
}

async function enregistrer(type) {
  erreur("");
  const pos = type === "positif";
  const bouton = $(pos ? "go-pos" : "go-neg");
  const element = $(pos ? "etat-pos" : "etat-neg");
  const vu = $(pos ? "vu-pos" : "vu-neg");
  const revueEl = $(pos ? "revue-pos" : "revue-neg");
  bouton.disabled = true;
  try {
    await ouvrirMicro();
    const consigne = $("consigne").textContent;
    const phrase = negCourante;
    await compteARebours(element, Number($("delai").value));
    const prises = [];
    const n = pos && $("serie").checked ? SERIE : 1;
    for (let i = 0; i < n; i++) {
      if (n > 1) {
        element.textContent = `prise ${i + 1} / ${n}`;
        bip();
        await dormir(400);
      }
      prises.push(await unePrise(element, vu, pos ? FENETRE_POS_S : FENETRE_NEG_S));
      if (n > 1 && i < n - 1) await dormir(1500);
    }
    const gardees = await revue(revueEl, prises);
    for (const p of gardees) {
      const r = await envoyer(p.son, type, pos ? { consigne } : { phrase });
      element.textContent = texteVerdict(r.verdict) || "envoyé";
    }
    await charger();
  } catch (e) {
    erreur(e.name === "NotAllowedError" ? "Le navigateur refuse le micro : autorisez-le pour cette page." : e.message);
  } finally {
    bouton.disabled = false;
  }
}

// --- L'ambiance ------------------------------------------------------------

const ambiance = { active: false, verrou: null, morceaux: 0, duree: 0 };

async function basculerAmbiance() {
  erreur("");
  if (ambiance.active) {
    ambiance.active = false;
    return;
  }
  try {
    await ouvrirMicro();
  } catch (e) {
    return erreur(e.message);
  }
  ambiance.active = true;
  $("go-amb").textContent = "Arrêter";
  try { ambiance.verrou = await navigator.wakeLock?.request("screen"); } catch { ambiance.verrou = null; }
  const element = $("etat-amb");
  const taux = micro.ctx.sampleRate;
  try {
    while (ambiance.active) {
      const arreter = capter($("vu-amb"));
      const debut = Date.now();
      while (ambiance.active && Date.now() - debut < MORCEAU_AMB_S * 1000) {
        element.textContent = `en cours · ${ambiance.morceaux} morceau(x) envoyé(s) · ${Math.round(ambiance.duree / 60)} min`;
        await dormir(500);
      }
      const brut = arreter();
      if (brut.length / taux < 5) break;
      const son = await a16k(brut, taux);
      try {
        const r = await envoyer(son, "ambiance", { lieu: $("lieu").value });
        ambiance.morceaux++;
        ambiance.duree += r.duree;
        const faux = Object.entries(r.verdicts || {}).filter(([, x]) => x.entendu);
        if (faux.length) {
          r.type = "ambiance";
          $("detections-amb").prepend(lignePrise(r));
        }
      } catch (e) {
        erreur("morceau non envoyé : " + e.message);
      }
    }
  } finally {
    ambiance.active = false;
    $("go-amb").textContent = "Démarrer";
    element.textContent = `arrêté · ${ambiance.morceaux} morceau(x) envoyé(s)`;
    try { await ambiance.verrou?.release(); } catch { /* déjà relâché */ }
    await charger();
  }
}

// --- Nouveau mot (administrateur) ------------------------------------------

async function suggerer() {
  const r = await api("/api/suggestions?phrase=" + encodeURIComponent($("n-phrase").value));
  $("n-negatifs").value = r.negatifs_proches.join("\n");
}

async function creerMot() {
  erreur("");
  try {
    const f = await api("/api/mots", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        phrase: $("n-phrase").value,
        variantes: $("n-variantes").value.split(","),
        negatifs_proches: $("n-negatifs").value.split("\n"),
      }),
    });
    mot = f.id;
    await charger();
    montrer("positifs");
  } catch (e) { erreur(e.message); }
}

// --- Les réveils (administrateur) --------------------------------------------

async function chargerReveils() {
  const ul = $("liste-reveils");
  try {
    const r = await api("/api/reveils");
    $("note-reveils").textContent = `Pas triés : effacés après ${r.jours} jours. ${r.reveils.length} à trier.`;
    ul.innerHTML = "";
    if (!r.reveils.length) ul.innerHTML = "<li class='note'>Aucun réveil à trier.</li>";
    for (const x of r.reveils) ul.append(ligneReveil(x));
  } catch (e) { erreur(e.message); }
}

function ligneReveil(x) {
  const li = document.createElement("li");
  const quoi = document.createElement("span");
  quoi.className = "quoi";
  const score = x.score == null ? "?" : Math.round(x.score * 1000) / 1000;
  quoi.textContent = `${x.appareil} · ${(x.quand || "").slice(0, 16).replace("T", " ")} · score ${score}` +
    (x.seuil == null ? "" : ` (seuil ${x.seuil})`) + (x.tele ? ` · télé ${x.tele}` : "");
  li.append(quoi);
  if (x.verdict) {
    const s = document.createElement("span");
    s.className = "note";
    s.textContent = texteVerdict(x.verdict);
    li.append(s);
  }
  const ecouter = document.createElement("button");
  ecouter.className = "second"; ecouter.textContent = "Écouter";
  ecouter.onclick = async () => {
    const r = await fetch("/api/son?chemin=" + encodeURIComponent(x.chemin), { credentials: "same-origin" });
    if (!r.ok) return erreur("réveil introuvable");
    new Audio(URL.createObjectURL(await r.blob())).play();
  };
  const trier = (comme) => async () => {
    try {
      await api("/api/reveils/trier", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ chemin: x.chemin, comme }) });
      await chargerReveils();
    } catch (e) { erreur(e.message); }
  };
  const faux = document.createElement("button");
  faux.textContent = "Faux réveil → négatif"; faux.onclick = trier("faux");
  const effacer = document.createElement("button");
  effacer.className = "second"; effacer.textContent = "Effacer"; effacer.onclick = trier("effacer");
  li.append(ecouter, faux, effacer);
  return li;
}

// --- Branchements ----------------------------------------------------------

function montrer(onglet) {
  for (const b of document.querySelectorAll("#onglets button")) b.setAttribute("aria-pressed", String(b.dataset.onglet === onglet));
  for (const id of ["positifs", "negatifs", "ambiance", "mes", "nouveau", "reveils"]) $(id).classList.toggle("cache", id !== onglet);
  if (onglet === "reveils") chargerReveils();
}

for (const b of document.querySelectorAll("#onglets button")) b.onclick = () => montrer(b.dataset.onglet);
$("mot").onchange = async (e) => { mot = e.target.value; history.replaceState(null, "", "?mot=" + mot); await charger(); };
$("go-pos").onclick = () => enregistrer("positif");
$("go-neg").onclick = () => enregistrer("negatif");
$("autre-neg").onclick = () => {
  const negs = etat.fiche.negatifs_proches || [];
  negCourante = negs[(negs.indexOf(negCourante) + 1) % negs.length] || "";
  $("phrase-neg").textContent = negCourante ? `« ${negCourante} »` : "";
};
$("go-amb").onclick = basculerAmbiance;
$("entrainer").onclick = async () => {
  try {
    await api("/api/entrainer", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ mot }) });
    await charger();
  } catch (e) { erreur(e.message); }
};
$("n-suggerer").onclick = suggerer;
$("n-creer").onclick = creerMot;
$("tout-effacer").onclick = async () => {
  if ($("confirmer").value.trim() !== "EFFACER") return erreur("Tapez EFFACER pour confirmer.");
  try {
    const r = await api("/api/effacer", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ tout: true, confirmation: "EFFACER" }) });
    $("confirmer").value = "";
    await charger();
    erreur(`${r.efface} prise(s) effacée(s).`);
  } catch (e) { erreur(e.message); }
};
window.addEventListener("beforeunload", (e) => { if (ambiance.active) e.preventDefault(); });

if (!window.isSecureContext || !navigator.mediaDevices) {
  erreur("Le micro exige une connexion sécurisée (https://eveil.pub.example.com).");
}
charger().catch((e) => erreur(e.message));
