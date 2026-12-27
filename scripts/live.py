"""live-clip: Steuerung. Befehle: start, laufen, warte, urteil, status, stopp, bericht, pruefen."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lc_base as B
from lc_base import OFFEN, Zustand, hms, sauber

NIEDRIG = subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
for s in (sys.stdin, sys.stdout, sys.stderr):
    s.reconfigure(encoding="utf-8", errors="replace")


def ende(text, code=1):
    print(text, flush=True)
    raise SystemExit(code)


def pruefen(cfg) -> list:
    """Fehlende Voraussetzungen als Klartext."""
    if not B.CLIPPER.is_dir():
        return [f"Der Skill ai-stream-clipper fehlt (erwartet unter {B.CLIPPER.parent}), siehe ANLEITUNG.md"]
    import importlib.util as u
    from cl_common import FONTS, YUNET, which
    f = [f"{n} fehlt" for n in ("ffmpeg", "ffprobe") if not which(n)]
    f += [f"Python-Paket {p} fehlt" for m, p in (("faster_whisper", "faster-whisper"), ("cv2", "opencv-python"), ("numpy", "numpy"),
                                                 ("yt_dlp", "yt-dlp"), ("psutil", "psutil"), ("fontTools", "fonttools")) if not u.find_spec(m)]
    if not YUNET.exists() or not list(FONTS.glob("*.ttf")):
        f.append("Schriften oder Gesichtsmodell im ai-stream-clipper fehlen")
    ziel = Path(cfg["ausgabeordner"]).expanduser()
    ziel.mkdir(parents=True, exist_ok=True)
    frei = shutil.disk_usage(ziel).free / 1e9
    if frei < cfg["min_frei_gb"]:
        f.append(f"Nur {frei:.0f} GB frei auf {ziel}, nötig sind {cfg['min_frei_gb']} GB")
    return f


def start(a):
    from lc_aufnahme import Offline, Ungueltig, aufloesen, kanal_aus_url
    try:
        cfg = B.einstellungen(a.option)
        kanal = kanal_aus_url(a.url)
    except (ValueError, Ungueltig) as e:
        ende(f"FEHLER: {e}")
    fehlt = pruefen(cfg)
    if fehlt:
        ende("FEHLER: " + "; ".join(fehlt) + "\nInstallation: python -I " + str(B.CLIPPER / "clipper.py") + " setup")
    try:
        info = aufloesen(kanal, cfg["max_hoehe"])
    except (Offline, Ungueltig) as e:
        ende(f"FEHLER: {e}")
    except Exception as e:
        ende(f"FEHLER: Twitch ist nicht erreichbar: {sauber(e)}")
    tag = time.strftime("%Y-%m-%d", time.localtime(info["start"]))
    job = Path(cfg["ausgabeordner"]).expanduser() / f"{kanal}_{tag}_{info['id'][-6:]}"
    (job / "buffer").mkdir(parents=True, exist_ok=True)
    z = Zustand(job)
    if B.lebt(*(z.get("pid") or (0, 0))):
        ende(f"FEHLER: Für diesen Stream läuft live-clip schon.\nJOB={job.as_posix()}")
    weiter = z.get("gestartet")
    z.set(cfg=cfg, kanal=kanal, info=info, stream_start=info["start"], titel=info["titel"], name=info["name"],
          gestartet=weiter or time.time(), stopp=0, aufnahme_ende=0, ende=0)
    print(f"JOB={job.as_posix()}")
    print(f"{info['name']} ist live seit {hms(time.time() - info['start'])}, Format {info['format']}"
          + (", setzt den vorigen Lauf fort" if weiter else ""))


# ---------- Motor ----------

class Motor:
    def __init__(self, job):
        self.job, self.z = Path(job), Zustand(job)
        self.cfg = self.z.get("cfg")
        self.stop = threading.Event()
        self.render, self.render_id, self.render_seit = None, None, 0
        self.analyse, self.analyse_starts = None, 0

    def kind(self, skript, *args, **kw):
        log = open(self.job / "fehler.log", "a", encoding="utf-8")
        try:
            return subprocess.Popen([sys.executable, "-I", "-X", "utf8", str(B.SCRIPTS / skript), str(self.job), *args], stdout=log, stderr=log,
                                    creationflags=NIEDRIG, **kw)
        finally:
            log.close()

    def laufen(self):
        from lc_aufnahme import Chat, Rekorder
        z = self.z
        if B.lebt(*(z.get("pid") or (0, 0))):
            ende("Läuft schon.")
        z.set(pid=B.ich(), puls=time.time())
        # nach einem Absturz: verwaistes Rendering auslaufen lassen, dann neu einreihen
        alt = z.get("render_pid") or (0, 0)
        for _ in range(90):
            if not B.lebt(*alt):
                break
            time.sleep(1)
        z.q("UPDATE kand SET status='angenommen' WHERE status='rendert'")
        shutil.rmtree(self.job / "tmp", ignore_errors=True)
        for s in (signal.SIGINT, signal.SIGTERM):
            signal.signal(s, lambda *_: z.set(stopp=1))
        rek = Rekorder(self.job, z.get("kanal"), z.get("info"), self.cfg, self.stop)
        chat = Chat(self.job, z.get("kanal"), self.stop)
        rek.start(), chat.start()
        z.melde("Aufnahme gestartet")
        abbruch = False
        while rek.is_alive() and not abbruch:
            self.takt()
            abbruch = bool(z.get("stopp"))
            if self.cfg["max_clips"] and z.q("SELECT count(*) n FROM kand WHERE status='fertig'")[0]["n"] >= self.cfg["max_clips"]:
                z.melde("Gewünschte Clipzahl erreicht")
                abbruch = True
            time.sleep(1)
        self.stop.set()
        rek.join(20)
        z.set(aufnahme_ende=time.time())
        if abbruch:
            z.q("UPDATE kand SET status='verfallen' WHERE status IN ('neu','gezeigt')")
            self.beende_analyse()
        else:
            z.melde((rek.grund or "Aufnahme beendet") + ", letzte Kandidaten werden ausgewertet")
            frist = time.time() + 1800
            while time.time() < frist and not z.get("stopp"):
                self.takt()
                if self.analyse is None and not self.offene(("neu", "gezeigt")):
                    break
                time.sleep(1)
            self.beende_analyse()
            z.q("UPDATE kand SET status='verfallen' WHERE status IN ('neu','gezeigt')")
        while self.offene(("angenommen", "rendert")):   # angefangene und angenommene Clips sauber fertig machen
            self.takt(analyse=False)
            time.sleep(0.5)
        chat.join(5)
        z.q("DELETE FROM seg")
        shutil.rmtree(self.job / "buffer", ignore_errors=True)
        shutil.rmtree(self.job / "tmp", ignore_errors=True)
        shutil.rmtree(self.job / "fonts", ignore_errors=True)
        z.set(ende=time.time(), grund="Abgebrochen" if abbruch else rek.grund or "Stream beendet", pid=None)
        print("Fertig", flush=True)

    def offene(self, st):
        return self.z.q(f"SELECT count(*) n FROM kand WHERE status IN ({','.join('?' * len(st))})", *st)[0]["n"]

    def beende_analyse(self):
        if self.analyse and self.analyse.poll() is None:
            self.analyse.stdin.close()
            try:
                self.analyse.wait(15)
            except subprocess.TimeoutExpired:
                self.analyse.kill()
                self.analyse.wait()
        self.analyse = None

    def takt(self, analyse=True):
        z, jetzt = self.z, time.time()
        z.set(puls=jetzt)
        # Auswertung am Leben halten
        if analyse:
            if self.analyse and self.analyse.poll() is not None:
                code, self.analyse = self.analyse.returncode, None
                if not (code == 0 and z.get("analyse_fertig", 0) > (z.get("aufnahme_ende") or 9e18)):
                    z.melde(f"Auswertung abgestürzt (Code {code}), Neustart", self.analyse_starts == 3)
                    self.analyse_ab = jetzt + min(60, 5 * self.analyse_starts)
            fertig = z.get("aufnahme_ende") and z.get("analyse_fertig", 0) > z.get("aufnahme_ende")
            if self.analyse is None and not fertig and jetzt >= getattr(self, "analyse_ab", 0):
                self.analyse_starts += 1
                self.analyse = self.kind("lc_analyse.py", stdin=subprocess.PIPE)
        # Rendering: immer nur eins, damit Aufnahme und Transkription Luft haben
        if self.render and self.render.poll() is None and jetzt - self.render_seit > 1500:
            B.beende_baum(self.render.pid)
        if self.render and self.render.poll() is not None:
            r = z.q("SELECT * FROM kand WHERE id=?", self.render_id)[0]
            if r["status"] == "rendert":
                v = r["versuche"] + 1
                z.q("UPDATE kand SET status=?, versuche=? WHERE id=?", "angenommen" if v < 2 else "fehler", v, r["id"])
                if v >= 2:
                    z.melde(f"Clip #{r['id']} ließ sich nicht rendern, Details in fehler.log", True)
            self.render = None
        if self.render is None:
            r = z.q("SELECT id FROM kand WHERE status='angenommen' ORDER BY gezeigt_um, id LIMIT 1")
            if r:
                self.render_id, self.render_seit = r[0]["id"], jetzt
                z.q("UPDATE kand SET status='rendert' WHERE id=?", self.render_id)
                self.render = self.kind("lc_render.py", str(self.render_id), stdin=subprocess.DEVNULL)
                import psutil
                try:
                    z.set(render_pid=(self.render.pid, psutil.Process(self.render.pid).create_time()))
                except psutil.Error:
                    pass
        if jetzt - getattr(self, "geputzt", 0) > 20:
            self.geputzt = jetzt
            self.putzen(jetzt)

    def putzen(self, jetzt):
        """Buffer begrenzen. Material offener Kandidaten und noch nicht ausgewertetes bleibt liegen."""
        z = self.z
        halt = self.cfg["buffer_min"] * 60
        z.q("UPDATE kand SET status='verfallen' WHERE status='neu' AND neu_um<?", jetzt - halt)
        z.q("UPDATE kand SET status='verfallen' WHERE status='gezeigt' AND gezeigt_um<?", jetzt - 3 * 3600)
        offen = z.q(f"SELECT a,b FROM kand WHERE status IN ({','.join('?' * len(OFFEN))})", *OFFEN)
        for s in z.q("SELECT * FROM seg WHERE t+dur<? AND t+dur<?", jetzt - halt, z.get("pos", 0)):
            if any(s["t"] < o["b"] + 15 and s["t"] + s["dur"] > o["a"] - 15 for o in offen):
                continue
            (self.job / "buffer" / s["pfad"]).unlink(missing_ok=True)
            z.q("DELETE FROM seg WHERE t=?", s["t"])
        frei = shutil.disk_usage(self.job).free / 1e9
        if frei < 3 and jetzt - getattr(self, "platte", 0) > 1800:
            self.platte = jetzt
            z.melde(f"Nur noch {frei:.1f} GB frei, bitte Platz schaffen", True)


# ---------- Schnittstelle zu Claude ----------

def zeige(z, ids) -> str:
    """Kompakte Vorlage: eine Kopfzeile mit Signalen, dann Transkript mit Sekunden ab Fensterbeginn."""
    from lc_schnitt import saetze
    out, start = [], z.get("stream_start")
    for k in z.q(f"SELECT * FROM kand WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", *ids):
        s = json.loads(k["sig"])
        out.append(f"#{k['id']} @{hms(k['a'] - start)} Spitze {k['peak'] - k['a']:.0f}s Punkte {k['score']:.0f} "
                   f"Laut {s['laut']} Chat x{s['chat']} Reakt {s['reakt']}%")
        ws = [tuple(w) for w in z.q("SELECT s,e,w FROM wort WHERE e>? AND s<? ORDER BY s", k["a"], k["b"])]
        out += [f"{max(0, t - k['a']):.0f} {sauber(x, 300)}" for t, x in saetze(ws)] or ["(keine Sprache)"]
    return "\n".join(out)


def warte(a):
    """Schlaeft ohne Tokenverbrauch, bis es etwas zu entscheiden oder zu melden gibt."""
    from lc_signale import paket
    z, t0 = Zustand(a.job), time.time()
    cfg = z.get("cfg")
    while True:
        jetzt = time.time()
        text = []
        if jetzt - t0 > 5:     # dem Urteil im selben Schritt den Vortritt lassen
            ids = [r["id"] for r in z.q("SELECT id FROM kand WHERE status='gezeigt' AND gezeigt_um<? LIMIT ?", jetzt - 600, cfg["paketgroesse"])]
            if not ids and not z.q("SELECT 1 FROM kand WHERE status='gezeigt' LIMIT 1"):
                neu = [(r["id"], r["score"], r["neu_um"]) for r in z.q("SELECT * FROM kand WHERE status='neu'")]
                frei = cfg["bewertungen_pro_stunde"] - z.q("SELECT count(*) n FROM kand WHERE gezeigt_um>?", jetzt - 3600)[0]["n"]
                ids = paket(neu, frei, cfg["paketgroesse"], cfg["max_wartezeit_min"] * 60, jetzt, bool(z.get("aufnahme_ende")))
            if ids:
                z.q(f"UPDATE kand SET status='gezeigt', gezeigt_um=? WHERE id IN ({','.join('?' * len(ids))})", jetzt, *ids)
                text.append(zeige(z, ids))
            wach = z.q("SELECT * FROM meldung WHERE wecken=1 AND gesehen=0 ORDER BY id")
            if wach:
                text.insert(0, "\n".join("MELDUNG " + r["text"] for r in wach))
                z.q("UPDATE meldung SET gesehen=1 WHERE id<=?", wach[-1]["id"])
        if text:
            z.set(weckungen=z.get("weckungen", 0) + 1)
            ende("\n".join(text), 0)
        if z.get("ende"):
            ende(f"ENDE {z.get('grund')}\n" + uebersicht(z), 0)
        if jetzt - t0 > 30 and jetzt - z.get("puls", 0) > 90 and not B.lebt(*(z.get("pid") or (0, 0))):
            ende("MOTOR TOT: 'laufen' für denselben Job neu starten, es geht dort weiter", 0)
        time.sleep(2)


def urteil(a):
    from lc_schnitt import duplikat, schneide
    z = Zustand(a.job)
    cfg = z.get("cfg")
    try:
        liste = json.loads(sys.stdin.read())
        assert isinstance(liste, list) and all(isinstance(u, dict) and "id" in u and "ok" in u for u in liste)
    except (ValueError, AssertionError):
        ende('FEHLER: erwartet wird [{"id":1,"ok":0,"warum":"..."},{"id":2,"ok":1,"von":5,"bis":40,"titel":"...","hook":"...","warum":"..."}]')
    genommen, fehler = [], False
    for u in liste:
        k = z.q("SELECT * FROM kand WHERE id=? AND status='gezeigt'", u["id"])
        if not k:
            print(f"#{u['id']} ist nicht (mehr) offen")
            continue
        k, warum = k[0], sauber(u.get("warum"), 300)
        if not u["ok"]:
            z.q("UPDATE kand SET status='verworfen', warum=? WHERE id=?", warum, k["id"])
            continue
        try:
            titel, hook = sauber(u.get("titel"), 100), sauber(u.get("hook"), 60)
            if not titel:
                raise ValueError("titel fehlt")
            g = z.q("SELECT min(t) a, max(t+dur) b FROM seg WHERE lauf=? AND t+dur>? AND t<?", k["lauf"], k["a"] - 10, k["b"] + 10)[0]
            if g["a"] is None:
                raise ValueError("Material ist nicht mehr im Buffer")
            ws = [tuple(w) for w in z.q("SELECT s,e,w FROM wort WHERE e>? AND s<? ORDER BY s", g["a"], g["b"])]
            von, bis = schneide(ws, k["a"] + float(u["von"]), k["a"] + float(u["bis"]), (g["a"], min(g["b"], z.get("pos"))),
                                cfg["min_laenge"], cfg["max_laenge"], z.get("sprache") or "en")
            da = [(r["von"], r["bis"]) for r in z.q("SELECT von,bis FROM kand WHERE status IN ('angenommen','rendert','fertig')")]
            if duplikat(von, bis, da):
                z.q("UPDATE kand SET status='verworfen', warum='Duplikat' WHERE id=?", k["id"])
                print(f"#{k['id']} verworfen: überlappt mit einem vorhandenen Clip")
                continue
            z.q("UPDATE kand SET status='angenommen',von=?,bis=?,titel=?,hook=?,warum=? WHERE id=?", von, bis, titel, hook, warum, k["id"])
            genommen.append(k["id"])
        except (ValueError, KeyError, TypeError) as e:
            fehler = True
            print(f"#{k['id']} FEHLER: {e if isinstance(e, ValueError) else 'von und bis (Sekunden) angeben'}")
    # auf das Rendering warten: so genuegt ein Schritt fuer Urteil und Fertigmeldung
    frist = time.time() + a.warte
    while genommen and time.time() < frist:
        r = z.q(f"SELECT count(*) n FROM kand WHERE id IN ({','.join('?' * len(genommen))}) AND status IN ('angenommen','rendert')", *genommen)
        if not r[0]["n"] or time.time() - z.get("puls", 0) > 60:
            break
        time.sleep(1)
    for r in z.q("SELECT * FROM meldung WHERE wecken=1 AND gesehen=0 ORDER BY id"):
        print(r["text"])
        z.q("UPDATE meldung SET gesehen=1 WHERE id=?", r["id"])
    noch = [i for i in genommen if z.q("SELECT status FROM kand WHERE id=?", i)[0]["status"] in ("angenommen", "rendert")]
    if noch:
        print("Wird noch gerendert: " + ", ".join(f"#{i}" for i in noch))
    ende("ok" if not fehler else "Fehlerhafte Einträge korrigiert erneut senden oder mit ok 0 verwerfen", 0)


def uebersicht(z) -> str:
    st = {r["status"]: r["n"] for r in z.q("SELECT status, count(*) n FROM kand GROUP BY status")}
    ton = z.get("tonzeit", 0)
    clips = z.q("SELECT datei FROM kand WHERE status='fertig' ORDER BY datei")
    gezeigt = z.q("SELECT count(*) n FROM kand WHERE gezeigt_um IS NOT NULL")[0]["n"]
    return "\n".join([
        f"Ausgewertet {hms(ton)}, Werbung {z.get('werbung_s', 0):.0f} s, Kandidaten {sum(st.values())}, "
        f"bewertet {gezeigt}, Clips {len(clips)}, Weckungen {z.get('weckungen', 0)}, "
        f"Rechenzeit Auswertung {100 * z.get('rechenzeit', 0) / max(ton, 1):.0f} % der Echtzeit"]
        + [f"  {c['datei']}" for c in clips])


def status(a):
    z = Zustand(a.job)
    lebt = B.lebt(*(z.get("pid") or (0, 0)))
    print(("läuft" if lebt else "beendet" if z.get("ende") else "MOTOR TOT") + f", Rückstand {z.get('rueckstand', 0)} s, Sprache {z.get('sprache')}")
    m = z.q("SELECT text FROM meldung ORDER BY id DESC LIMIT 1")
    print("Letzte Meldung: " + (m[0]["text"] if m else "keine"))
    print(uebersicht(z))
    ids = [r["id"] for r in z.q("SELECT id FROM kand WHERE status='gezeigt'")]
    if ids:
        print("Offen für ein Urteil:\n" + zeige(z, ids))


def stopp(a):
    z = Zustand(a.job)
    z.set(stopp=1)
    frist = time.time() + a.warte
    while time.time() < frist and B.lebt(*(z.get("pid") or (0, 0))):
        time.sleep(0.5)
    if B.lebt(*(z.get("pid") or (0, 0))):
        ende("Stoppt noch (Rendering läuft zu Ende)", 0)
    print("Gestoppt\n" + uebersicht(z))


def verbrauch(z):
    """Echte Token-Zahlen dieser Sitzung seit dem Start, aus dem Claude-Code-Protokoll."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    dateien = list((Path.home() / ".claude" / "projects").glob(f"*/{sid}.jsonl")) if sid else []
    if not dateien:
        return None
    from datetime import datetime
    ab, bis, je = z.get("gestartet"), z.get("ende") or time.time(), {}
    for l in open(dateien[0], encoding="utf-8", errors="replace"):
        if '"usage"' not in l:
            continue
        try:
            d = json.loads(l)
            u, t = d["message"]["usage"], datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if ab <= t <= bis + 120:
            je[d["message"].get("id")] = u
    f = lambda k: sum(u.get(k) or 0 for u in je.values())
    return {"aufrufe": len(je), "neu": f("input_tokens") + f("cache_creation_input_tokens"), "cache": f("cache_read_input_tokens"),
            "ausgabe": f("output_tokens")}


def bericht(a):
    z = Zustand(a.job)
    print(uebersicht(z))
    v, std = verbrauch(z), max((z.get("ende") or time.time()) - z.get("gestartet"), 1) / 3600
    if v:
        print(f"Tokens laut Sitzungsprotokoll in {std:.2f} h: {v['aufrufe']} Modellaufrufe, neu {v['neu']}, Ausgabe {v['ausgabe']}, "
              f"aus dem Cache gelesen {v['cache']}. Pro Stunde: neu {v['neu'] / std:.0f}, Ausgabe {v['ausgabe'] / std:.0f}, "
              f"Cache {v['cache'] / std:.0f}")
    else:
        print("Token-Zahlen: Sitzungsprotokoll nicht gefunden")


def main():
    p = argparse.ArgumentParser(prog="live.py")
    s = p.add_subparsers(dest="cmd", required=True)
    x = s.add_parser("start"); x.add_argument("url"); x.add_argument("option", nargs="*", help="einstellung=wert")
    for n in ("laufen", "warte", "status", "bericht"):
        s.add_parser(n).add_argument("job")
    for n, w in (("urteil", 100), ("stopp", 100)):
        x = s.add_parser(n); x.add_argument("job"); x.add_argument("--warte", type=float, default=w)
    s.add_parser("pruefen")
    a = p.parse_args()
    if a.cmd not in ("start", "pruefen") and not (Path(a.job) / "zustand.db").exists():
        ende(f"FEHLER: kein live-clip-Job: {a.job}")
    if a.cmd == "pruefen":
        f = pruefen(B.einstellungen())
        ende("FEHLT: " + "; ".join(f) if f else "Alles da", int(bool(f)))
    if a.cmd == "laufen":
        return Motor(a.job).laufen()
    {"start": start, "warte": warte, "urteil": urteil, "status": status, "stopp": stopp, "bericht": bericht}[a.cmd](a)


if __name__ == "__main__":
    main()
