"""Gemeinsames: Einstellungen, Zustand (SQLite), Pfade, Prozesshilfen."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SKILL = SCRIPTS.parent
# Layout, Untertitel-Bausteine, Whisper-Setup und Schriften kommen aus dem vorhandenen ai-stream-clipper
CLIPPER = SKILL.parent / "ai-stream-clipper" / "scripts"
sys.path[:0] = [str(SCRIPTS), str(CLIPPER)]

EINSTELLUNGEN = SKILL / "einstellungen.json"
STANDARD = {
    "ausgabeordner": "~/LiveClips",
    "min_laenge": 15,             # Sekunden
    "max_laenge": 60,
    "empfindlichkeit": 1.0,       # hoeher = mehr Kandidaten (0.5 bis 2)
    "bewertungen_pro_stunde": 12,  # so viele Kandidaten bekommt Claude hoechstens zu sehen
    "paketgroesse": 3,            # Kandidaten pro Wecken
    "max_wartezeit_min": 8,       # spaetestens dann wird auch ein unvollstaendiges Paket vorgelegt
    "max_clips": 0,               # 0 = unbegrenzt
    "buffer_min": 20,             # Rolling Buffer
    "sprache": "auto",            # auto, de, en, ...
    "max_hoehe": 1080,
    "hook_einblenden": True,
    "zensur": True,               # grobe englische Schimpfwoerter im Untertitel mit * maskieren
    "min_frei_gb": 10,
}


def einstellungen(extra=()) -> dict:
    cfg = dict(STANDARD)
    if EINSTELLUNGEN.exists():
        cfg.update(json.loads(EINSTELLUNGEN.read_text("utf-8-sig")))
    for kv in extra:
        k, _, v = kv.partition("=")
        cfg[k] = v
    for k, v in cfg.items():
        if k not in STANDARD:
            raise ValueError(f"Unbekannte Einstellung '{k}'. Erlaubt: {', '.join(STANDARD)}")
        typ = type(STANDARD[k])
        try:
            if typ is bool and isinstance(v, str):
                cfg[k] = {"true": True, "ja": True, "1": True, "false": False, "nein": False, "0": False}[v.lower()]
            else:
                cfg[k] = typ(v)
        except (KeyError, ValueError, TypeError):
            raise ValueError(f"Einstellung {k}: '{v}' passt nicht (erwartet wie {STANDARD[k]!r})") from None
    if not 5 <= cfg["min_laenge"] < cfg["max_laenge"] <= 180:
        raise ValueError("min_laenge/max_laenge: erlaubt ist 5 <= min < max <= 180")
    if cfg["empfindlichkeit"] <= 0 or cfg["bewertungen_pro_stunde"] < 1 or cfg["paketgroesse"] < 1:
        raise ValueError("empfindlichkeit, bewertungen_pro_stunde und paketgroesse muessen groesser 0 sein")
    if cfg["buffer_min"] < 5:
        raise ValueError("buffer_min: mindestens 5")
    return cfg


SCHEMA = """
CREATE TABLE IF NOT EXISTS seg(t REAL PRIMARY KEY, dur REAL, pfad TEXT, lauf INT);
CREATE TABLE IF NOT EXISTS wort(s REAL PRIMARY KEY, e REAL, w TEXT);
CREATE TABLE IF NOT EXISTS laut(t REAL PRIMARY KEY, db REAL);
CREATE TABLE IF NOT EXISTS chat(t INT PRIMARY KEY, n INT, r INT);
CREATE TABLE IF NOT EXISTS kand(id INTEGER PRIMARY KEY, a REAL, b REAL, peak REAL, score REAL, sig TEXT, lauf INT,
  status TEXT, neu_um REAL, gezeigt_um REAL, von REAL, bis REAL, titel TEXT, hook TEXT, warum TEXT, datei TEXT,
  versuche INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS meldung(id INTEGER PRIMARY KEY, um REAL, text TEXT, wecken INT, gesehen INT DEFAULT 0);
"""
# kand.status: neu > gezeigt > verworfen | angenommen > rendert > fertig | fehler ; verfallen (nie vorgelegt)
OFFEN = ("neu", "gezeigt", "angenommen", "rendert")


class Zustand:
    def __init__(self, job: Path):
        self.job = Path(job)
        self.db = sqlite3.connect(self.job / "zustand.db", timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def q(self, sql, *args):
        return self.db.execute(sql, args).fetchall()

    def get(self, k, default=None):
        r = self.q("SELECT v FROM kv WHERE k=?", k)
        return json.loads(r[0]["v"]) if r else default

    def set(self, **kw):
        for k, v in kw.items():
            self.q("INSERT OR REPLACE INTO kv VALUES(?,?)", k, json.dumps(v, ensure_ascii=False))

    def melde(self, text, wecken=False):
        self.q("INSERT INTO meldung(um,text,wecken) VALUES(?,?,?)", time.time(), text, int(wecken))
        print(time.strftime("%H:%M:%S"), text, flush=True)

    def close(self):
        self.db.close()


def material(job: Path, segs) -> bytes:
    """Segmente eines Laufs als ein Stueck. fMP4 braucht davor einmal den Kopf des Laufs."""
    buf = Path(job) / "buffer"
    kopf = buf / f"kopf_{segs[0]['lauf']}.mp4"
    return (kopf.read_bytes() if kopf.exists() else b"") + b"".join((buf / s["pfad"]).read_bytes() for s in segs)


def hms(sek: float) -> str:
    sek = max(0, int(sek))
    return f"{sek // 3600}:{sek // 60 % 60:02d}:{sek % 60:02d}"


def sauber(text, maxlen=200) -> str:
    """Fremdtext entschaerfen: eine Zeile, keine Steuerzeichen, gekuerzt."""
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069]", " ", str(text or ""))).strip()[:maxlen]


def dateiname(text: str, maxlen=48) -> str:
    """Nur a-z, 0-9 und Bindestrich."""
    from cl_common import slug
    t = text.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(a, b)
    return slug(t, maxlen)


def lebt(pid, erstellt) -> bool:
    if not pid:      # PID 0 ist unter Windows der Leerlaufprozess
        return False
    import psutil
    try:
        return abs(psutil.Process(int(pid)).create_time() - float(erstellt)) < 2
    except (psutil.Error, TypeError, ValueError):
        return False


def beende_baum(pid):
    """Beendet einen eigenen Kindprozess samt ffmpeg darunter."""
    import psutil
    try:
        p = psutil.Process(pid)
        for x in p.children(recursive=True) + [p]:
            x.kill()
    except psutil.Error:
        pass


def ich():
    import psutil
    return os.getpid(), psutil.Process().create_time()
