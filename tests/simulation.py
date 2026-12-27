"""Ende-zu-Ende ohne Twitch: eigener HLS-Server spielt eine Videodatei als Livestream ab.

  python -I tests/simulation.py <video.mp4> [fall ...]      Faelle: werbung abriss absturz abbruch
Braucht ein Video mit Sprache, mindestens 5 Minuten. Laeuft beschleunigt: der "Livestream" beginnt mit Vorsprung."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil

SKRIPT = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SKRIPT))
from lc_base import Zustand
from cl_common import ffmpeg, probe

SEG = 2.0


class Sender:
    """Liefert die Playlist passend zur Uhrzeit. Werbung ersetzt Segmente, ausfall schaltet auf Fehler."""
    def __init__(self, ordner: Path, vorsprung, werbung=()):
        self.o, self.start, self.werbung = ordner, time.time() - vorsprung, werbung
        self.segs = sorted(ordner.glob("s*.ts"))
        self.ausfall = None      # None, "netz" (503) oder "offline" (404)
        self.fenster = 400       # gross, damit der Vorsprung komplett geladen wird
        sender = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if time.time() - sender.start > len(sender.segs) * SEG + 6:
                    sender.ausfall = "offline"          # wie Twitch kurz nach dem Streamende
                if sender.ausfall:
                    return self.send_error(404 if sender.ausfall == "offline" else 503)
                d = sender.playlist().encode() if self.path.endswith("m3u8") else (sender.o / self.path.strip("/")).read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(d)))
                self.end_headers()
                self.wfile.write(d)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/live.m3u8"

    def playlist(self):
        n = min(len(self.segs), int((time.time() - self.start) / SEG))
        out = ["#EXTM3U", "#EXT-X-TARGETDURATION:2"]
        for k in range(max(0, n - self.fenster), n):
            t = datetime.fromtimestamp(self.start + k * SEG, timezone.utc).isoformat(timespec="milliseconds")
            ad = any(a <= k * SEG < b for a, b in self.werbung)
            out += [f"#EXT-X-PROGRAM-DATE-TIME:{t}", f"#EXTINF:{SEG:.3f},{'Amazon|1' if ad else 'live'}", self.segs[k].name]
        return "\n".join(out) + ("\n#EXT-X-ENDLIST" if n >= len(self.segs) else "") + "\n"


def live(*a, eingabe=None, env=None, bg=False):
    cmd = [sys.executable, "-I", str(SKRIPT / "live.py"), *map(str, a)]
    e = dict(os.environ, **(env or {}))
    if bg:
        return subprocess.Popen(cmd, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    r = subprocess.run(cmd, env=e, input=eingabe, capture_output=True, text=True, encoding="utf-8", timeout=400)
    return r.stdout + r.stderr


def warte_bis(f, sek, was):
    t = time.time()
    while time.time() - t < sek:
        if f():
            return
        time.sleep(0.3)
    raise AssertionError(f"Zeit abgelaufen: {was}")


def prozesse(job):
    out = []
    for p in psutil.process_iter(["cmdline", "cwd", "name"]):
        i = p.info
        if str(job).lower() in " ".join(i["cmdline"] or []).lower() or (i["cwd"] and str(job).lower() in i["cwd"].lower()):
            out.append((p.pid, i["name"]))
    return out


def pruefe_dateien(job, z):
    """Nur vollstaendige Clips, keine Reste."""
    clips = [r["datei"] for r in z.q("SELECT datei FROM kand WHERE status='fertig'")]
    assert sorted(clips) == sorted(p.name for p in job.glob("*.mp4")), "Dateien und Zustand passen nicht zusammen"
    for c in clips:
        v = next(s for s in probe(job / c)["streams"] if s["codec_type"] == "video")
        assert (v["width"], v["height"]) == (1080, 1920)
        assert (job / c).with_suffix(".txt").exists()
    return clips


def erzwinge_kandidat(z, a, b):
    lauf = z.q("SELECT lauf FROM seg WHERE t<=? ORDER BY t DESC LIMIT 1", a + 1)[0]["lauf"]
    z.q("INSERT INTO kand(a,b,peak,score,sig,lauf,status,neu_um,gezeigt_um) VALUES(?,?,?,99,?,?,'gezeigt',?,?)", a, b, (a + b) / 2,
        json.dumps({"laut": 9, "chat": 9, "reakt": 0, "wort": 0}), lauf, time.time(), time.time())
    return z.q("SELECT max(id) i FROM kand")[0]["i"]


def urteil(kid, von=2, bis=32, warte=100, job=None):
    return live("urteil", job, "--warte", warte, eingabe=json.dumps(
        [{"id": kid, "ok": 1, "von": von, "bis": bis, "titel": f"Größter Test #{kid}: \"$(whoami)\" & ../x", "hook": "Schöner Hook", "warum": "Test"}]))


def fall(name, quelle, basis):
    arbeit = basis / name
    ordner = arbeit / "hls"
    ordner.mkdir(parents=True)
    for f in quelle.glob("s*.ts"):
        os.link(f, ordner / f.name)
    vorsprung = 150
    # Streams enden nach ENDLIST von selbst; fuer 'werbung' bis zum Ende laufen lassen
    s = Sender(ordner, vorsprung if name != "werbung" else len(list(ordner.glob("s*.ts"))) * SEG - 40, werbung=[(60, 90)] if name == "werbung" else [])
    env = {"LIVECLIP_TEST_M3U8": s.url, "LIVECLIP_TEST_START": str(s.start), "LIVECLIP_TEST_GEDULD": "5"}
    aus = live("start", "https://www.twitch.tv/testkanal", f"ausgabeordner={arbeit}", "min_frei_gb=1", "sprache=de", env=env)
    job = Path(aus.split("JOB=")[1].splitlines()[0])
    motor = live("laufen", job, env=env, bg=True)
    z = Zustand(job)
    try:
        warte_bis(lambda: z.get("pos", 0) > s.start + 130, 90, "Auswertung holt auf")
        if name == "werbung":
            laeufe = z.q("SELECT lauf, min(t)-? AS a, max(t+dur)-? AS b FROM seg GROUP BY lauf ORDER BY lauf", s.start, s.start)
            assert [(round(r["a"]), round(r["b"])) for r in laeufe][0] == (0, 60) and round(laeufe[1]["a"]) == 90, [tuple(r) for r in laeufe]
            assert not z.q("SELECT 1 FROM wort WHERE s>? AND e<?", s.start + 60.3, s.start + 89.7), "Woerter aus der Werbung"
            # Fenster ragt in die Werbung: der Clip muss davor enden
            k = erzwinge_kandidat(z, s.start + 25, s.start + 59)
            print("  ", urteil(k, 2, 60, job=job).strip().replace("\n", " | "))
            r = z.q("SELECT * FROM kand WHERE id=?", k)[0]
            assert r["status"] == "fertig" and r["bis"] <= s.start + 60.01, dict(r)
            k = erzwinge_kandidat(z, s.start + 26, s.start + 59)
            assert "überlappt" in urteil(k, job=job)
            def alles_verworfen():      # am Streamende echte Kandidaten wie Claude ablehnen
                z.q("UPDATE kand SET status='verworfen' WHERE status='neu'")
                return motor.poll() is not None
            warte_bis(alles_verworfen, 150, "Streamende")
            assert "Stream beendet" in z.get("grund"), z.get("grund")
        elif name == "abriss":
            s.ausfall = "netz"
            time.sleep(16)
            s.fenster = 4          # Twitch haelt nur ein kurzes Fenster vor: es entsteht eine echte Luecke
            s.ausfall = None
            warte_bis(lambda: z.q("SELECT 1 FROM meldung WHERE text LIKE 'Verbindung wieder da%'"), 60, "Wiederverbindung")
            warte_bis(lambda: z.q("SELECT max(lauf) m FROM seg")[0]["m"] == 2, 20, "neuer Lauf nach Luecke")
            g = z.q("SELECT max(t+dur) b FROM seg WHERE lauf=1")[0]["b"], z.q("SELECT min(t) a FROM seg WHERE lauf=2")[0]["a"]
            assert g[1] - g[0] > 2, g
            assert abs((g[1] - s.start) % SEG) < 0.01 or abs((g[1] - s.start) % SEG - SEG) < 0.01
            print(f"   Luecke {g[1] - g[0]:.0f} s erkannt")
            s.ausfall = "offline"
            motor.wait(60)
            assert z.get("grund") == "Stream beendet"
        elif name == "absturz":
            k = erzwinge_kandidat(z, s.start + 20, s.start + 100)
            print("  ", urteil(k, warte=0, job=job).strip().replace("\n", " | "))
            warte_bis(lambda: z.q("SELECT 1 FROM kand WHERE status='rendert'"), 20, "Rendering beginnt")
            time.sleep(3)
            motor.kill()                       # harter Absturz mitten im Rendering
            motor.wait()
            warte_bis(lambda: not [p for p in prozesse(job)], 60, "Kindprozesse beenden sich selbst")
            assert "MOTOR TOT" in live("status", job)
            aus = live("start", "https://www.twitch.tv/testkanal", f"ausgabeordner={arbeit}", "min_frei_gb=1", "sprache=de", env=env)
            assert "setzt den vorigen Lauf fort" in aus, aus
            motor = live("laufen", job, env=env, bg=True)
            warte_bis(lambda: z.q("SELECT 1 FROM kand WHERE status='fertig'"), 60, "Clip nach Neustart")
            live("stopp", job)
            motor.wait(60)
        elif name == "abbruch":
            k = erzwinge_kandidat(z, s.start + 20, s.start + 100)
            urteil(k, warte=0, job=job)
            warte_bis(lambda: z.q("SELECT 1 FROM kand WHERE status='rendert'"), 20, "Rendering beginnt")
            aus = live("stopp", job)
            motor.wait(60)
            assert "Gestoppt" in aus and z.q("SELECT 1 FROM kand WHERE status='fertig'"), aus
        clips = pruefe_dateien(job, z)
        assert not (job / "buffer").exists() and not (job / "tmp").exists(), "Reste im Job-Ordner"
        warte_bis(lambda: not prozesse(job), 10, "keine verwaisten Prozesse")
        print(f"OK {name}: Clips {clips}", flush=True)
        return True
    except Exception as e:
        print(f"FEHLER {name}: {type(e).__name__}: {e}")
        print((job / "fehler.log").read_text("utf-8", "replace")[-1500:])
        return False
    finally:
        z.close()
        s.srv.shutdown()
        if motor.poll() is None:
            motor.kill()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    video, faelle = sys.argv[1], sys.argv[2:] or ["werbung", "abriss", "absturz", "abbruch"]
    basis = Path(tempfile.mkdtemp(prefix="live-clip-test-"))
    q = basis / "quelle"
    q.mkdir()
    # 2-s-Segmente mit Schluesselbild am Anfang, wie bei Twitch
    subprocess.run([ffmpeg(), "-v", "error", "-i", video, "-t", "420", "-c:v", "libx264", "-preset", "ultrafast", "-r", "30", "-g", "60", "-sc_threshold",
                    "0", "-c:a", "aac", "-f", "segment", "-segment_time", "2", str(q / "s%04d.ts")], check=True)
    erg = {f: fall(f, q, basis) for f in faelle}
    if all(erg.values()):
        shutil.rmtree(basis, ignore_errors=True)
    else:
        print("Testordner bleibt zur Ansicht:", basis)
    raise SystemExit(0 if all(erg.values()) else 1)
