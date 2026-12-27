"""Hintergrundprozess: Segmente -> Ton -> Transkript und Lautstaerke -> Kandidaten. Beendet sich, wenn der Elternprozess weg ist."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lc_base import Zustand, material
import lc_signale as S
from cl_common import ffmpeg

SR = 16000
STUECK = 24.0        # so viel neuer Ton pro Transkriptionslauf
VERLAUF = 900        # Sekunden, aus denen das Normalniveau bestimmt wird


def ton(job: Path, segs) -> np.ndarray:
    """Dekodiert aneinanderhaengende Segmente zu 16 kHz mono; Sample 0 liegt auf segs[0].t."""
    r = subprocess.run([ffmpeg(), "-v", "error", "-i", "pipe:0", "-vn", "-ac", "1", "-ar", str(SR), "-af",
                        "aresample=async=1:first_pts=0", "-f", "s16le", "pipe:1"], input=material(job, segs), capture_output=True)
    return np.frombuffer(r.stdout[:len(r.stdout) // 2 * 2], np.int16).astype(np.float32) / 32768


def pegel(x, t0):
    """RMS in dB je 0.5 s."""
    h = SR // 2
    n = len(x) // h
    if not n:
        return []
    db = 10 * np.log10((x[:n * h].reshape(n, h) ** 2).mean(axis=1) + 1e-9)
    return [(round(t0 + k * 0.5, 2), round(float(v), 1)) for k, v in enumerate(db)]


class Analyse:
    def __init__(self, job: Path):
        self.job, self.z = job, Zustand(job)
        self.cfg = self.z.get("cfg")
        from cl_transcribe import load_model, pick_device
        dev = pick_device()
        self.modell = load_model(*dev)
        self.beam = 5 if dev[0] == "cuda" else 1
        self.sprache = self.z.get("sprache") or (None if self.cfg["sprache"] == "auto" else self.cfg["sprache"])
        self.stimmen = {}
        self.gewarnt = 0
        self.z.set(modell=f"{dev[2]} ({dev[0]})", analyse_bereit=time.time())

    def schritt(self) -> bool:
        """Verarbeitet das naechste Stueck. True = es gab etwas zu tun."""
        z = self.z
        pos = z.get("pos", 0.0)
        segs = z.q("SELECT * FROM seg WHERE t+dur > ? ORDER BY t LIMIT 40", pos + 0.05)
        if not segs:
            return False
        lauf = segs[0]["lauf"]
        gleich = [s for s in segs if s["lauf"] == lauf]
        zu = len(gleich) < len(segs) or bool(z.get("aufnahme_ende"))   # dieser Lauf waechst nicht mehr
        # Werbepause oder Abriss: Rest einmal ganz auswerten, sonst wuerde er endlos wiederholt
        zu = zu or time.time() - (gleich[-1]["t"] + gleich[-1]["dur"]) >= 60
        neu = gleich[-1]["t"] + gleich[-1]["dur"] - max(pos, gleich[0]["t"])
        if neu < STUECK and not zu:
            return False
        t0 = time.time()
        # nur so viel wie noetig, damit ein Rueckstand in gleichmaessigen Stuecken aufgeholt wird
        nimm = []
        for s in gleich:
            nimm.append(s)
            if s["t"] + s["dur"] - max(pos, gleich[0]["t"]) >= STUECK:
                break
        zu = zu and nimm[-1]["t"] == gleich[-1]["t"]
        basis, ende = nimm[0]["t"], nimm[-1]["t"] + nimm[-1]["dur"]
        x = ton(self.job, nimm)
        ab = max(pos, basis)
        x = x[int((ab - basis) * SR):]
        worte = self.transkribiere(x, ab) if len(x) > SR // 2 else []
        # das Ende des Stuecks kann mitten im Wort liegen: letzte Woerter erst im naechsten Durchgang uebernehmen
        if zu or not worte:
            bis = ende if zu else max(ab, ende - 1.0)
        else:
            sicher = [w for w in worte if w[1] < ende - 1.5]
            bis = sicher[-1][1] + 0.02 if sicher and ende - sicher[-1][1] < 10 else ende - 1.5
            worte = [w for w in worte if w[1] <= bis]
        z.q("BEGIN")
        z.db.executemany("INSERT OR REPLACE INTO wort VALUES(?,?,?)", worte)
        z.db.executemany("INSERT OR REPLACE INTO laut VALUES(?,?)", [p for p in pegel(x, ab) if p[0] < bis])
        z.set(pos=bis, rechenzeit=z.get("rechenzeit", 0) + time.time() - t0, tonzeit=z.get("tonzeit", 0) + bis - ab)
        z.q("COMMIT")
        self.rueckstand()
        self.kandidaten()
        return True

    def transkribiere(self, x, t0):
        from cl_transcribe import is_hallucination
        segs, info = self.modell.transcribe(x, language=self.sprache, beam_size=self.beam, word_timestamps=True,
                                            vad_filter=True, condition_on_previous_text=False)
        worte = []
        for s in segs:
            if s.no_speech_prob > 0.8 or (is_hallucination(s.text, info.language) and len(s.text) < 60):
                continue
            for w in s.words or []:
                if worte and w.word[:1] in "-'’" and w.word.strip():      # "20" + "-ish" ist ein Wort
                    worte[-1] = (worte[-1][0], round(t0 + w.end, 3), worte[-1][2] + w.word.strip())
                elif w.word.strip():
                    worte.append((round(t0 + w.start, 3), round(t0 + w.end, 3), w.word.strip()))
        if not self.sprache and worte:
            self.stimmen[info.language] = self.stimmen.get(info.language, 0) + info.language_probability
            if sum(self.stimmen.values()) >= 3:      # nach etwa 1.5 min Sprache festlegen
                self.sprache = max(self.stimmen, key=self.stimmen.get)
                self.z.set(sprache=self.sprache)
        return worte

    def rueckstand(self):
        r = self.z.q("SELECT coalesce(sum(dur),0) AS r FROM seg WHERE t>=?", self.z.get("pos"))[0]["r"]   # Werbeluecken zaehlen nicht
        self.z.set(rueckstand=round(r, 1))
        if r > 120 and time.time() - self.gewarnt > 900:
            self.gewarnt = time.time()
            self.z.melde(f"Auswertung hängt {r:.0f} s hinter dem Livestream, die Aufnahme läuft vollständig weiter", True)

    def kandidaten(self):
        """Prueft den Bereich, fuer den auch die verzoegerte Chat-Reaktion schon da ist."""
        z, cfg = self.z, self.cfg
        pos = z.get("pos")
        zu_ende = bool(z.get("aufnahme_ende")) and pos >= z.q("SELECT max(t+dur) AS e FROM seg")[0]["e"] - 0.1
        reif = pos - (0 if zu_ende else max(S.CHAT_VERZUG[1] + 5, S.NACHLAUF))
        geprueft = z.get("geprueft", 0.0)
        a = int(max(pos - VERLAUF, z.q("SELECT min(t) AS a FROM laut")[0]["a"] or pos))
        n = int(pos) - a
        if n < S.AUFWAERMEN or reif <= geprueft:
            return
        laut = np.full(n, np.nan)
        for r in z.q("SELECT CAST(t AS INT) AS s, max(db) AS d FROM laut WHERE t>=? GROUP BY s", a):
            if 0 <= r["s"] - a < n:
                laut[r["s"] - a] = r["d"]
        cn, cr = np.zeros(n), np.zeros(n)
        for r in z.q("SELECT * FROM chat WHERE t>=? AND t<?", a, a + n):
            cn[r["t"] - a], cr[r["t"] - a] = r["n"], r["r"]
        worte = [tuple(w) for w in z.q("SELECT s,e,w FROM wort WHERE e>? ORDER BY s", a)]
        p = S.punkte(laut, cn, cr, worte, a, self.sprache or "?")
        grenze = S.schwelle(p["score"], cfg["empfindlichkeit"])
        bekannt = [r["peak"] for r in z.q("SELECT peak FROM kand WHERE peak>?", a - 60)]
        for i in S.spitzen(p["score"], grenze):
            t = a + i
            if not geprueft < t <= reif or any(abs(t - b) < S.ABSTAND for b in bekannt):
                continue
            seg = z.q("SELECT lauf FROM seg WHERE t<=? ORDER BY t DESC LIMIT 1", t + 1)
            if not seg:
                continue
            lauf = seg[0]["lauf"]
            g = z.q("SELECT min(t) AS a, max(t+dur) AS b FROM seg WHERE lauf=?", lauf)[0]
            va, vb = max(g["a"], t - S.VORLAUF), min(g["b"], pos, t + S.NACHLAUF)
            if vb - va < cfg["min_laenge"]:
                continue
            med = float(np.median(p["c5"])) or 0.5
            c = p["c5"][i + S.CHAT_VERZUG[0]:i + S.CHAT_VERZUG[1] + 1]
            r_anteil = cr[i:i + 25].sum() / max(1, cn[i:i + 25].sum())
            sig = {"laut": round(float(p["laut"][i]), 1), "chat": round(float(c.max()) / med, 1) if len(c) and cn.any() else 0,
                   "reakt": round(100 * r_anteil), "wort": round(float(p["wort"][i]), 1)}
            # ueberlappende Fenster zusammenlegen, sonst liest Claude denselben Text zweimal
            vor = z.q("SELECT * FROM kand WHERE status='neu' AND lauf=? AND b>? ORDER BY id DESC LIMIT 1", lauf, va)
            if vor and vb - vor[0]["a"] <= S.FENSTER_MAX:
                v = vor[0]
                besser = p["score"][i] > v["score"]
                z.q("UPDATE kand SET b=?, score=?, peak=?, sig=? WHERE id=? AND status='neu'", vb, max(v["score"], round(float(p["score"][i]), 1)),
                    t if besser else v["peak"], json.dumps(sig) if besser else v["sig"], v["id"])
                bekannt.append(t)
                continue
            z.q("INSERT INTO kand(a,b,peak,score,sig,lauf,status,neu_um) VALUES(?,?,?,?,?,?,'neu',?)",
                va, vb, t, round(float(p["score"][i]), 1), json.dumps(sig), lauf, time.time())
            bekannt.append(t)
        z.set(geprueft=reif, schwelle=round(float(grenze), 1))


def main(job):
    eltern_weg = threading.Event()
    threading.Thread(target=lambda: (sys.stdin.read(), eltern_weg.set()), daemon=True).start()
    a = Analyse(Path(job))
    while not eltern_weg.is_set():
        if not a.schritt():
            ende = a.z.q("SELECT max(t+dur) AS e FROM seg")[0]["e"]
            if a.z.get("aufnahme_ende") and (ende is None or a.z.get("pos", 0) >= ende - 0.1):
                if ende:
                    a.kandidaten()
                a.z.set(analyse_fertig=time.time())
                return
            eltern_weg.wait(1.5)


if __name__ == "__main__":
    main(sys.argv[1])
