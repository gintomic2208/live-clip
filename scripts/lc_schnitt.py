"""Schnittgrenzen: an Woertern einrasten, Fuellwoerter weg, Saetze ausreden lassen, Duplikate erkennen. Kein I/O."""
from __future__ import annotations

import re

FUELL = {
    "de": "äh ähm öh hm hmm ja so also und okay ok naja na genau gut halt aber dann ne".split(),
    "en": "uh um umm uhh so yeah like okay ok anyway anyways well alright and but right".split(),
}
SATZENDE = (".", "!", "?", "…")
PAUSE = 0.7          # so lange Stille gilt auch ohne Satzzeichen als Satzende
AUSREDEN = 7.0       # hoechstens so viel verlaengern, um den Satz zu beenden


def _satzende(worte, i):
    return worte[i][2].rstrip().endswith(SATZENDE) or i + 1 >= len(worte) or worte[i + 1][0] - worte[i][1] >= PAUSE


def _rein(w):
    return re.sub(r"[^\w]", "", w).lower()


def schneide(worte, von, bis, grenze, min_l=15, max_l=60, sprache="de"):
    """worte: [(s, e, w)] sortiert. grenze: (a, b) lueckenlos aufgenommener Bereich.
    -> (start, ende). Wirft ValueError mit verstaendlichem Grund."""
    a, b = grenze
    von, bis = max(von, a), min(bis, b)
    if bis - von < 3:
        raise ValueError("Bereich liegt außerhalb des aufgenommenen Materials")
    ws = [w for w in worte if w[1] > a and w[0] < b]
    drin = [i for i, w in enumerate(ws) if w[1] > von + 0.05 and w[0] < bis - 0.05]
    if not drin:
        raise ValueError("keine Sprache im gewählten Bereich")
    i, j = drin[0], drin[-1]
    # mitten im Satz begonnen, der Satzanfang ist nah: dorthin zurueck
    k = i
    while k > 0 and not _satzende(ws, k - 1) and ws[i][0] - ws[k - 1][0] <= 2.5:
        k -= 1
    if k > 0 and _satzende(ws, k - 1):
        i = k
    fuell = set(FUELL.get(sprache, FUELL["en"]))
    n = 0
    while i < j and n < 4 and _rein(ws[i][2]) in fuell:
        i, n = i + 1, n + 1
    # Ende: Satz ausreden lassen
    k = j
    while not _satzende(ws, k) and ws[k + 1][1] - ws[j][1] <= AUSREDEN:
        k += 1
    if _satzende(ws, k):
        j = k
    start = ws[i][0] - 0.12
    if i > 0:
        start = max(start, min(ws[i - 1][1] + 0.02, ws[i][0]))
    start = max(a, start)

    def nachklang(j):   # Reaktion nach der Pointe stehen lassen, aber nicht ins naechste Wort laufen
        e = max(ws[j][1] + 0.9, bis if bis - ws[j][1] <= 4 else 0)
        if j + 1 < len(ws):
            e = min(e, ws[j + 1][0] - 0.04)
        return min(b, max(ws[j][1] + 0.02, e))
    ende = nachklang(j)
    # zu lang (auch durch das Ausreden moeglich): letztes Satzende, das passt und hoechstens 12 s Material kostet
    if ende - start > max_l:
        passt = [k for k in range(i + 1, j) if _satzende(ws, k) and nachklang(k) - start <= max_l]
        if not passt or nachklang(passt[-1]) < min(bis, start + max_l) - 12:
            raise ValueError(f"{ende - start:.0f} s, erlaubt sind {max_l} s: engere Grenzen wählen")
        j, ende = passt[-1], nachklang(passt[-1])
    # zu kurz: hinten, dann vorne satzweise verlaengern
    while ende - start < min_l and j + 1 < len(ws):
        k = j + 1
        while not _satzende(ws, k):
            k += 1
        if nachklang(k) - start > max_l:
            break
        j, ende = k, nachklang(k)
    if ende - start < min_l:
        ende = min(b, max(ende, start + min_l) if j + 1 >= len(ws) else ende)
    if ende - start < min_l:
        raise ValueError(f"nur {ende - start:.0f} s, mindestens {min_l} s nötig")
    return round(start, 3), round(min(b, ende), 3)


def duplikat(von, bis, andere, anteil=0.3):
    """Ueberlappt der Clip einen vorhandenen um mehr als `anteil` der kuerzeren Laenge?"""
    for x, y in andere:
        if min(bis, y) - max(von, x) > anteil * min(bis - von, y - x):
            return True
    return False


def saetze(worte, max_s=9.0, min_s=4.0):
    """Woerter zu kurzen Zeilen (Startzeit, Text) buendeln, so bekommt Claude sie zu sehen."""
    out, cur = [], []
    for i, w in enumerate(worte):
        cur.append(w)
        if i + 1 == len(worte) or w[1] - cur[0][0] >= (min_s if _satzende(worte, i) else max_s):
            out.append((cur[0][0], " ".join(x[2] for x in cur)))
            cur = []
    return out
