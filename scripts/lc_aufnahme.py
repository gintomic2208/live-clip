"""Twitch: Kanal pruefen, HLS-Segmente mitschneiden, Chat zaehlen. Nur Netz-I/O, keine Rechenarbeit."""
from __future__ import annotations

import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from lc_base import Zustand, sauber

URL_RE = re.compile(r"^(?:https?://)?(?:www\.|m\.)?twitch\.tv/([A-Za-z0-9_]{2,25})/?(?:\?.*)?$")
KEIN_KANAL = {"videos", "directory", "settings", "downloads", "search", "login", "subscriptions"}
UA = {"User-Agent": "Mozilla/5.0"}


class Offline(Exception):
    pass


class Ungueltig(Exception):
    pass


def kanal_aus_url(url: str) -> str:
    m = URL_RE.match(url.strip())
    if not m or m[1].lower() in KEIN_KANAL:
        raise Ungueltig("Das ist keine Twitch-Kanal-URL. Erwartet: https://www.twitch.tv/<kanal>")
    return m[1].lower()


def waehle_format(formate, max_hoehe):
    f = [x for x in formate if (x.get("vcodec") or "none") != "none" and x.get("height")]
    h264 = [x for x in f if x["vcodec"].startswith("avc")] or f
    passt = [x for x in h264 if x["height"] <= max_hoehe] or h264
    return max(passt, key=lambda x: (x["height"], x.get("fps") or 0, x.get("tbr") or 0))


def aufloesen(kanal: str, max_hoehe=1080) -> dict:
    """Liefert m3u8-Adresse und Stream-Infos. Wirft Offline, Ungueltig oder einen Netzfehler."""
    test = os.environ.get("LIVECLIP_TEST_M3U8")   # nur fuer die Simulation in tests/simulation.py
    if test:
        try:
            urllib.request.urlopen(test, timeout=5).close()
        except urllib.error.HTTPError as e:
            raise Offline(f"{kanal} ist gerade nicht live.") if e.code == 404 else e
        return {"m3u8": test, "id": "test", "start": float(os.environ["LIVECLIP_TEST_START"]), "titel": "Test", "name": kanal,
                "format": "test"}
    import yt_dlp
    from cl_common import QuietLogger
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "logger": QuietLogger(), "socket_timeout": 15}) as y:
            i = y.extract_info(f"https://www.twitch.tv/{kanal}", download=False)
    except yt_dlp.utils.DownloadError as e:
        t = str(e)
        if "not currently live" in t:
            raise Offline(f"{kanal} ist gerade nicht live.") from None
        if "does not exist" in t:
            raise Ungueltig(f"Den Twitch-Kanal '{kanal}' gibt es nicht.") from None
        raise ConnectionError(sauber(t)) from None
    f = waehle_format(i["formats"], max_hoehe)
    return {"m3u8": f["url"], "id": str(i["id"]), "start": float(i.get("timestamp") or time.time()),
            "titel": sauber(i.get("description") or i.get("title")), "name": sauber(i.get("uploader") or kanal, 40),
            "format": f["format_id"]}


def _zeit(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _attr(zeile, name):
    m = re.search(rf'[:,]{name}=(?:"([^"]*)"|([^,]*))', zeile)
    return (m[1] if m[1] is not None else m[2]) if m else None


def lies_playlist(text: str, basis: str = ""):
    """-> (segmente, ende). Segment: t (Unixzeit), dur, url, werbung, init (fMP4-Kopf oder None)."""
    from urllib.parse import urljoin
    if not text.startswith("#EXTM3U"):
        raise ValueError("keine HLS-Playlist")
    werb, segs = [], []
    zeilen = text.splitlines()
    for z in zeilen:
        if z.startswith("#EXT-X-DATERANGE") and "stitched-ad" in z:
            a, d = _attr(z, "START-DATE"), _attr(z, "DURATION")
            if a and d:
                werb.append((_zeit(a), _zeit(a) + float(d)))
    t = dur = None
    titel, init = "", None
    for z in zeilen:
        if z.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            t = _zeit(z.split(":", 1)[1])
        elif z.startswith("#EXT-X-MAP"):
            init = urljoin(basis, _attr(z, "URI"))
        elif z.startswith("#EXTINF:"):
            d, _, titel = z[8:].partition(",")
            dur = float(d)
        elif z and not z.startswith("#") and dur is not None:
            if t is not None:
                tl = titel.strip().lower()
                ad = "amazon" in tl or (tl != "live" and any(a - 0.1 <= t < b - 0.1 for a, b in werb))
                segs.append({"t": round(t, 3), "dur": dur, "url": urljoin(basis, z), "werbung": ad, "init": init})
                t += dur   # falls das naechste Segment keine eigene Zeit hat
            dur = None
    return segs, "#EXT-X-ENDLIST" in text


def hole(url, timeout=10) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


class Rekorder(threading.Thread):
    """Speichert jedes Segment einzeln; ein neuer 'lauf' beginnt nach jeder Luecke (Werbung, Abriss, Neustart)."""
    LUECKE = 0.6
    OFFLINE_GEDULD = 180   # so lange auf ein Wiederkommen des Streamers warten

    def __init__(self, job: Path, kanal, info, cfg, stop: threading.Event):
        super().__init__(daemon=True)
        self.job, self.kanal, self.info, self.cfg, self.stop = job, kanal, info, cfg, stop
        self.grund = None   # gesetzt = Aufnahme beendet

    def run(self):
        self.z = Zustand(self.job)
        try:
            self._laufen()
        except Exception as e:
            self.grund = f"Aufnahme abgestürzt: {type(e).__name__}: {sauber(e)}"
        finally:
            self.z.close()

    def _laufen(self):
        z, buf = self.z, self.job / "buffer"
        r = z.q("SELECT t+dur AS e, lauf FROM seg ORDER BY t DESC LIMIT 1")
        ende, lauf = (r[0]["e"], r[0]["lauf"]) if r else (0.0, 0)
        neu = True             # naechstes Segment beginnt einen neuen Lauf
        in_werbung, fehler, werb_s, letzter_init, kopf = False, 0, 0.0, None, b""
        while not self.stop.is_set():
            runde = time.time()
            try:
                segs, schluss = lies_playlist(hole(self.info["m3u8"]).decode("utf-8", "replace"), self.info["m3u8"])
                for s in segs:
                    if s["t"] < ende - 0.05 or self.stop.is_set():
                        continue
                    if s["werbung"]:
                        if not in_werbung:
                            in_werbung, werb_s = True, 0.0
                            z.melde("Werbepause, Aufnahme pausiert")
                        werb_s += s["dur"]
                        ende, neu = s["t"] + s["dur"], True
                        continue
                    if in_werbung:
                        in_werbung = False
                        z.set(werbung_s=z.get("werbung_s", 0) + werb_s)
                        z.melde(f"Werbung vorbei ({werb_s:.0f} s), Aufnahme läuft weiter")
                    daten = self._lade(s["url"])
                    if s["init"]:
                        if s["init"] != letzter_init:
                            kopf, letzter_init, neu = self._lade(s["init"]), s["init"], True
                    luecke = s["t"] - ende
                    if luecke > self.LUECKE and not neu and ende:
                        neu = True
                        z.melde(f"{luecke:.0f} s Stream fehlen (Verbindung zu langsam oder unterbrochen)", luecke > 30)
                    if neu:
                        lauf, neu = lauf + 1, False
                        if s["init"]:
                            (buf / f"kopf_{lauf}.mp4").write_bytes(kopf)
                    pfad = buf / f"{int(s['t'] * 1000)}.{'m4s' if s['init'] else 'ts'}"
                    tmp = pfad.with_suffix(".teil")
                    tmp.write_bytes(daten)
                    os.replace(tmp, pfad)
                    z.q("INSERT OR REPLACE INTO seg VALUES(?,?,?,?)", s["t"], s["dur"], pfad.name, lauf)
                    ende = s["t"] + s["dur"]
                if fehler >= 3:
                    z.melde("Verbindung wieder da, Aufnahme läuft weiter")
                fehler = 0
                if schluss:
                    if not self._neu_verbinden():
                        return
                    neu = True
            except (OSError, ValueError, urllib.error.URLError) as e:   # HTTPError und Timeout sind OSError
                fehler += 1
                if fehler == 3:
                    z.melde(f"Verbindung unterbrochen ({type(e).__name__}), verbinde neu")
                if fehler >= 3:
                    if not self._neu_verbinden():
                        return
            self.stop.wait(max(0.3, 2.0 - (time.time() - runde)))

    def _lade(self, url):
        for v in range(3):
            try:
                return hole(url)
            except OSError:
                if v == 2:
                    raise
                time.sleep(0.5)

    def _neu_verbinden(self) -> bool:
        """Holt eine frische Playlist. False = Stream ist zu Ende (oder Abbruch)."""
        offline_seit, warte = None, 2
        while not self.stop.is_set():
            try:
                info = aufloesen(self.kanal, self.cfg["max_hoehe"])
                self.info = info
                return True
            except (Offline, Ungueltig):
                if not offline_seit:
                    offline_seit = time.time()
                    self.z.melde("Streamer ist offline, warte kurz auf seine Rückkehr")
                if time.time() - offline_seit > float(os.environ.get("LIVECLIP_TEST_GEDULD", self.OFFLINE_GEDULD)):
                    self.grund = "Stream beendet"
                    return False
                warte = 10
            except Exception:    # Internet weg o. Ae.: unbegrenzt weiter versuchen
                offline_seit, warte = None, min(30, warte * 2)
            self.stop.wait(warte)
        return False


# ---------- Chat: nur zaehlen, Text wird nie gespeichert ----------

REAKTION = re.compile(r"\b(?:lu+l+\w*|lo+l+|lma+o+|rofl|kek\w*|omegalul|icant|xd+|x\)|haha\w*|hahah\w*|jaja(?:ja)+|pog\w*|wtf|omg|no way|"
                      r"insane|holy|clip|clip it|alter|digga|bruh|sadge|aintnoway|w+|gg|ez|hype)\b|[?!]{2,}|[😂🤣💀😭😱🔥]", re.I)


def lies_chatzeile(zeile: str):
    """-> (Sekunde, Reaktion?) oder None. Bot-Befehle zaehlen nicht."""
    if " PRIVMSG #" not in zeile:
        return None
    text = zeile.split(" PRIVMSG #", 1)[1].partition(" :")[2].strip()
    if not text or text.startswith("!"):
        return None
    m = re.search(r"tmi-sent-ts=(\d+)", zeile.split(" ", 1)[0])
    t = int(m[1]) // 1000 if m else int(time.time())
    return t, bool(REAKTION.search(text)) or (len(text) > 5 and text.isupper())


class Chat(threading.Thread):
    def __init__(self, job, kanal, stop):
        super().__init__(daemon=True)
        self.job, self.kanal, self.stop = job, kanal, stop

    def run(self):
        z = Zustand(self.job)
        warte = 2
        while not self.stop.is_set():
            try:
                roh = socket.create_connection(("irc.chat.twitch.tv", 6697), timeout=15)
                with ssl.create_default_context().wrap_socket(roh, server_hostname="irc.chat.twitch.tv") as s:
                    s.sendall(f"CAP REQ :twitch.tv/tags\r\nNICK justinfan{int(time.time()) % 80000 + 1000}\r\nJOIN #{self.kanal}\r\n".encode())
                    s.settimeout(1.0)
                    self._lesen(z, s)
                warte = 2
            except OSError:
                pass
            self.stop.wait(warte)
            warte = min(60, warte * 2)
        z.close()

    def _lesen(self, z, s):
        rest, zaehler, geschrieben, zuletzt = b"", {}, time.time(), time.time()
        while not self.stop.is_set():
            try:
                d = s.recv(65536)
                if not d:
                    return
                zuletzt = time.time()
            except TimeoutError:
                d = b""
                if time.time() - zuletzt > 400:   # Twitch pingt alle ~5 min
                    return
            *zeilen, rest = (rest + d).split(b"\r\n")
            for b in zeilen:
                l = b.decode("utf-8", "replace")
                if l.startswith("PING"):
                    s.sendall(b"PONG :tmi.twitch.tv\r\n")
                x = lies_chatzeile(l)
                if x:
                    c = zaehler.setdefault(x[0], [0, 0])
                    c[0] += 1
                    c[1] += x[1]
            if time.time() - geschrieben >= 2:
                z.q("BEGIN")
                for t, (n, r) in zaehler.items():
                    z.q("INSERT INTO chat VALUES(?,?,?) ON CONFLICT(t) DO UPDATE SET n=n+excluded.n, r=r+excluded.r", t, n, r)
                z.q("COMMIT")
                zaehler, geschrieben = {}, time.time()
                z.set(chat_ok=time.time())
