"""Highlight-Vorauswahl aus Lautstaerke, Chat und Transkript. Reine Rechenlogik, kein I/O.

Alles laeuft auf 1-Sekunden-Rastern. Jeder Wert wird am Normalniveau des Streams gemessen (Median und
Streuung der letzten Minuten), damit laute Streamer und grosse Chats nicht dauernd ausloesen."""
from __future__ import annotations

import re

import numpy as np

CHAT_VERZUG = (3, 20)     # der Chat reagiert so viele Sekunden nach dem Geschehen (Stream-Verzoegerung + Tippen)
AUFWAERMEN = 180          # erst ab so viel Verlauf gibt es ein Normalniveau
ABSTAND = 45              # Mindestabstand zweier Spitzen
FENSTER_MAX = 170         # bis zu dieser Laenge werden ueberlappende Fenster zusammengelegt
VORLAUF, NACHLAUF = 55, 30  # Fenster um die Spitze, das Claude zu sehen bekommt

WOERTER = {
    "de": "alter|digga|digger|junge|bruder|krass|heftig|geil|was zum|oh mein gott|mein gott|nein nein|auf keinen fall|"
          "niemals|ernsthaft|dein ernst|kein scherz|ich schwöre|unfassbar|wahnsinn|verarsch\\w*|scheiße|fuck|boah|"
          "ach du|kann nicht sein|was ist das|guck mal|schau mal|warte mal|haha\\w*|ich kann nicht mehr|geschafft|let'?s go",
    "en": "no way|what the|oh my god|omg|holy|wtf|insane|crazy|are you kidding|you gotta be|let'?s go|bro|dude|wait|haha\\w*|"
          "lmao|unbelievable|fuck\\w*|shit|wow|what is that|i can'?t|are you serious|clip (?:it|that)|never|worst|best",
}
WOERTER["?"] = WOERTER["de"] + "|" + WOERTER["en"]


def robust_z(x, boden):
    med = np.median(x)
    return (x - med) / (1.4826 * np.median(np.abs(x - med)) + boden)


def _fenstermax(x, von, bis):
    """max(x[i+von .. i+bis]); ausserhalb zaehlt nicht."""
    n = len(x)
    out = np.full(n, -np.inf)
    for d in range(von, bis + 1):
        a, b = max(0, -d), min(n, n - d)
        if a < b:
            out[a:b] = np.maximum(out[a:b], x[a + d:b + d])
    return out


def punkte(laut, chat_n, chat_r, worte, t0, sprache="?"):
    """laut: dB je Sekunde (nan = Luecke). worte: [(s, e, w)]. -> dict mit Arrays; score liegt bei 0..100."""
    n = len(laut)
    laut = np.asarray(laut, float)
    da = ~np.isnan(laut)
    lz = np.zeros(n)
    if da.any():
        lz[da] = robust_z(laut[da], 2.0)
    lz = _fenstermax(lz, -2, 2)
    c = np.asarray(chat_n, float) + np.asarray(chat_r, float)      # Reaktionen zaehlen doppelt
    c5 = np.convolve(c, np.ones(5), "full")[:n]
    boden = 1.0 + 0.5 * np.sqrt(np.median(c5[da])) if da.any() else 1.0
    cz_roh = robust_z(c5, boden) if n else c5
    cz = _fenstermax(cz_roh, *CHAT_VERZUG)
    cz[~np.isfinite(cz)] = 0
    tr = np.zeros(n)
    muster = re.compile(r"\b(?:" + WOERTER.get(sprache, WOERTER["en"]) + r")\b", re.I)
    text, stelle = "", []
    for s, _e, w in worte:
        stelle += [s] * (len(w) + 1)
        text += w + " "
    for m in muster.finditer(text):
        k = int(stelle[m.start()] - t0)
        if 0 <= k < n:
            tr[k] += 1
    for s, _e, w in worte:
        k = int(s - t0)
        if 0 <= k < n and w.rstrip().endswith("!"):
            tr[k] += 0.7
    wz = np.convolve(tr, np.ones(9), "same")[:n] if n >= 9 else tr
    # manche Streamer sagen staendig "Alter": auch das wird am eigenen Normalniveau gemessen
    wz = np.maximum(0, wz - (np.median(wz) if n else 0))
    # Chat ab 2: das Maximum ueber 18 s liegt auch bei reinem Rauschen schon bei 1 bis 2
    L, C, W = np.clip(lz / 5, 0, 1), np.clip((cz - 2) / 4, 0, 1), np.clip(wz / 3, 0, 1)
    mehrere = ((L > 0.5).astype(int) + (C > 0.5) + (W > 0.5)) >= 2
    score = 100 * (0.30 * L + 0.45 * C + 0.25 * W) * np.where(mehrere, 1.15, 1.0)
    score[~da] = 0
    return {"score": score, "laut": lz, "chat": cz, "wort": wz, "c5": c5}


def schwelle(score, empfindlichkeit=1.0):
    """Mindestwert plus relative Grenze: nur was im eigenen Stream herausragt."""
    aktiv = score[score > 0]
    if not len(aktiv):
        return np.inf
    # 20 und 95 sind an 77 h VOD-Material gemessen: 28 von 36 redaktionell gewaehlten Momenten, etwa 14 Kandidaten/h
    return max(20.0, float(np.percentile(aktiv, 95))) / empfindlichkeit


def spitzen(score, grenze, abstand=ABSTAND):
    """Lokale Maxima ueber der Grenze, staerkste zuerst, mit Mindestabstand."""
    out = []
    for i in np.argsort(-score, kind="stable"):
        if score[i] < grenze:
            break
        if all(abs(i - j) >= abstand for j in out):
            out.append(int(i))
    return sorted(out)


def paket(kandidaten, erlaubt, groesse, wartezeit, jetzt, ende=False):
    """Welche Kandidaten jetzt vorlegen? kandidaten: [(id, score, neu_um)]. Beste zuerst, leer = noch warten."""
    if not kandidaten or erlaubt <= 0:
        return []
    voll = len(kandidaten) >= groesse
    alt = jetzt - min(k[2] for k in kandidaten) >= wartezeit
    if not (voll or alt or ende):
        return []
    beste = sorted(kandidaten, key=lambda k: -k[1])[:min(groesse, erlaubt)]
    return sorted(k[0] for k in beste)
