"""Kernlogik ohne Netz und GPU: python -I tests/test_kern.py"""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import lc_base as B
import lc_signale as S
from lc_aufnahme import Ungueltig, kanal_aus_url, lies_chatzeile, lies_playlist, waehle_format
from lc_schnitt import duplikat, saetze, schneide


def rede(text, start=0.0, wort=0.3, pause=1.0):
    """Baut Woerter mit Zeiten; nach Satzzeichen folgt eine Pause."""
    out, t = [], start
    for w in text.split():
        out.append((round(t, 2), round(t + wort, 2), w))
        t += wort + (pause if w[-1] in ".!?" else 0.0)
    return out


class Highlights(unittest.TestCase):
    def strom(self, n=600, pegel=-30, chat=5, seed=1):
        r = np.random.default_rng(seed)
        return pegel + r.normal(0, 2, n), r.poisson(chat, n).astype(float), r.poisson(chat * .1, n).astype(float)

    def spitzen(self, l, c, r, worte=(), e=1.0):
        p = S.punkte(l, c, r, list(worte), 0, "de")
        return S.spitzen(p["score"], S.schwelle(p["score"], e))

    def test_findet_moment_trotz_chat_verzug(self):
        l, c, r = self.strom()
        l[300:304] += 20
        c[309:320] += 40
        r[309:320] += 25
        sp = self.spitzen(l, c, r)
        self.assertTrue(any(abs(s - 301) <= 6 for s in sp), sp)

    def test_ruhiger_stream_loest_nicht_aus(self):
        self.assertEqual(self.spitzen(*self.strom()), [])

    def test_lauter_streamer_und_grosser_chat_loesen_nicht_aus(self):
        self.assertEqual(self.spitzen(*self.strom(pegel=-8, chat=120)), [])

    def test_ohne_chat_und_mit_luecke(self):
        l, c, r = self.strom(chat=0)
        l[200:260] = np.nan      # Werbung
        l[400:404] += 25
        w = [(400.0, 400.4, "Alter!"), (400.5, 401, "Was"), (401, 401.3, "zum"), (401.4, 402, "Digga!")]
        sp = self.spitzen(l, c, r, w)
        self.assertEqual(len(sp), 1)
        self.assertLess(abs(sp[0] - 401), 6)
        self.assertTrue((S.punkte(l, c, r, w, 0, "de")["score"][200:260] == 0).all())

    def test_mindestabstand(self):
        s = np.zeros(300)
        s[[100, 110, 200]] = 80, 90, 70
        self.assertEqual(S.spitzen(s, 50), [110, 200])

    def test_paket(self):
        k = [(1, 50, 0), (2, 90, 10), (3, 70, 20)]
        self.assertEqual(S.paket(k[:2], 9, 3, 480, 100), [])                 # noch sammeln
        self.assertEqual(S.paket(k, 9, 3, 480, 100), [1, 2, 3])              # voll
        self.assertEqual(S.paket(k[:1], 9, 3, 480, 481), [1])                # Wartezeit um
        self.assertEqual(S.paket(k, 1, 3, 480, 100), [2])                    # Limit: nur der beste
        self.assertEqual(S.paket(k, 0, 3, 480, 9999, True), [])              # Limit erschoepft
        self.assertEqual(S.paket(k[:1], 9, 3, 480, 1, True), [1])            # Streamende


class Schnitt(unittest.TestCase):
    T = "Ja also okay. " + "Das hier ist ein ganzer Satz mit neun Wörtern. " * 12

    def test_kein_abbruch_im_satz(self):
        ws = rede(self.T)
        a, b = schneide(ws, 9.5, 31.0, (0, 100))
        letztes = [w for w in ws if w[1] <= b][-1]
        self.assertTrue(letztes[2].endswith("."), letztes)
        erstes = [w for w in ws if w[0] >= a][0]
        self.assertEqual(erstes[2], "Das")
        self.assertFalse(any(w[0] < b < w[1] or w[0] < a < w[1] for w in ws))

    def test_fuellwoerter_weg(self):
        ws = rede(self.T)
        a, _ = schneide(ws, 0, 25, (0, 100))
        self.assertEqual([w for w in ws if w[0] >= a][0][2], "Das")

    def test_reaktion_nach_pointe_bleibt(self):
        ws = rede("So was habe ich echt noch nie gesehen in meinem ganzen Leben ehrlich nicht.", 10, .5)
        _, b = schneide(ws, 10, ws[-1][1] + 3.5, (0, 60), min_l=8)
        self.assertAlmostEqual(b, ws[-1][1] + 3.5, places=2)

    def test_zu_kurz_wird_verlaengert_zu_lang_abgelehnt(self):
        ws = rede(self.T)
        a, b = schneide(ws, 10, 16, (0, 100), 15, 60)
        self.assertGreaterEqual(b - a, 15)
        ohne = [(i * .3, i * .3 + .3, "wort") for i in range(400)]
        with self.assertRaises(ValueError):
            schneide(ohne, 0, 100, (0, 120), 15, 60)
        a, b = schneide(ws, 3, 36, (0, 100), 15, 34)
        self.assertLessEqual(b - a, 34)

    def test_bleibt_im_lueckenlosen_bereich(self):
        ws = rede(self.T)
        a, b = schneide(ws, 0, 60, (12.0, 40.0))
        self.assertTrue(12 <= a < b <= 40)
        with self.assertRaises(ValueError):
            schneide(ws, 70, 90, (0, 40))
        with self.assertRaises(ValueError):
            schneide([], 0, 30, (0, 40))

    def test_zufall_haelt_grenzen(self):
        r = np.random.default_rng(3)
        for _ in range(400):
            t, ws = 0.0, []
            while t < 120:
                d = r.uniform(.1, .6)
                ws.append((t, t + d, "wort" + r.choice(["", "", "", ".", ","])))
                t += d + r.choice([0, 0, .1, 1.2])
            von = r.uniform(0, 80)
            try:
                a, b = schneide(ws, von, von + r.uniform(5, 70), (5, 110))
            except ValueError:
                continue
            self.assertTrue(5 <= a < b <= 110 and 14.99 <= b - a <= 60.01, (a, b))

    def test_duplikate(self):
        self.assertTrue(duplikat(10, 40, [(20, 50)]))
        self.assertTrue(duplikat(10, 70, [(20, 40)]))
        self.assertFalse(duplikat(10, 40, [(38, 70), (100, 130)]))

    def test_saetze(self):
        z = saetze(rede("Hallo Welt. Wie geht es dir?", 5), min_s=0.5)
        self.assertEqual([x[1] for x in z], ["Hallo Welt.", "Wie geht es dir?"])
        self.assertEqual(z[0][0], 5)


PL = """#EXTM3U
#EXT-X-DATERANGE:ID="stitched-ad-1",CLASS="twitch-stitched-ad",START-DATE="2026-01-01T10:00:04.000Z",DURATION=4.000
#EXT-X-PROGRAM-DATE-TIME:2026-01-01T10:00:00.000Z
#EXTINF:2.000,live
a.ts
#EXTINF:2.000,live
b.ts
#EXT-X-DISCONTINUITY
#EXT-X-PROGRAM-DATE-TIME:2026-01-01T10:00:04.000Z
#EXTINF:2.000,Amazon|123
ad1.ts
#EXT-X-PROGRAM-DATE-TIME:2026-01-01T10:00:06.000Z
#EXTINF:2.000,
ad2.ts
#EXT-X-DISCONTINUITY
#EXT-X-PROGRAM-DATE-TIME:2026-01-01T10:00:08.000Z
#EXTINF:2.000,live
c.ts
"""


class Aufnahme(unittest.TestCase):
    def test_werbung_erkannt_und_zeiten_stimmen(self):
        segs, schluss = lies_playlist(PL, "http://x/y/p.m3u8")
        self.assertEqual([s["werbung"] for s in segs], [False, False, True, True, False])
        self.assertEqual([s["t"] - segs[0]["t"] for s in segs], [0, 2, 4, 6, 8])
        self.assertEqual(segs[0]["url"], "http://x/y/a.ts")
        self.assertFalse(schluss)
        self.assertTrue(lies_playlist(PL + "#EXT-X-ENDLIST\n")[1])
        with self.assertRaises(ValueError):
            lies_playlist("<html>")

    def test_url(self):
        for u in ("https://www.twitch.tv/xQc", "twitch.tv/xqc/", "https://m.twitch.tv/xqc?tt=1"):
            self.assertEqual(kanal_aus_url(u), "xqc")
        for u in ("", "https://youtube.com/xqc", "https://twitch.tv/videos/12", "https://twitch.tv/directory", "https://twitch.tv/a;rm",
                  "https://twitch.tv.evil.com/xqc"):
            with self.assertRaises(Ungueltig):
                kanal_aus_url(u)

    def test_chat(self):
        z = "@tmi-sent-ts=1700000000123 :a!a@a PRIVMSG #x :"
        self.assertEqual(lies_chatzeile(z + "KEKW was"), (1700000000, True))
        self.assertEqual(lies_chatzeile(z + "hallo zusammen"), (1700000000, False))
        self.assertIsNone(lies_chatzeile(z + "!drop"))
        self.assertIsNone(lies_chatzeile("PING :tmi"))

    def test_format(self):
        f = [{"height": 1440, "vcodec": "hvc1"}, {"height": 1440, "vcodec": "avc1"}, {"height": 1080, "vcodec": "avc1", "fps": 60},
             {"height": 1080, "vcodec": "hvc1"}, {"height": None, "vcodec": "none"}]
        self.assertEqual(waehle_format(f, 1080)["height"], 1080)
        self.assertEqual(waehle_format(f, 1080)["vcodec"], "avc1")

    def test_fremdtext(self):
        self.assertEqual(B.dateiname('../../Größe "$(rm -rf)" & <Übel>: \u202e'), "groesse-rm-rf-uebel")
        self.assertEqual(B.dateiname("🔥🔥"), "clip")
        self.assertEqual(B.sauber("a\nb\u202ec\x00"), "a b c")


class Einstellungen(unittest.TestCase):
    def test_werte(self):
        self.assertEqual(B.einstellungen(["max_laenge=45", "zensur=nein"])["max_laenge"], 45)
        for x in ("max_laenge=abc", "gibtsnicht=1", "min_laenge=70", "empfindlichkeit=0", "zensur=vielleicht"):
            with self.assertRaises(ValueError):
                B.einstellungen([x])


class Layout(unittest.TestCase):
    """Kuenstliche Bilder: Zuschnitte bleiben im Bild und werden nicht verzerrt."""
    def bilder(self, n=12):
        """Ruhiges Spielbild mit Webcam-Kasten unten rechts, in dem sich etwas bewegt."""
        r, out = np.random.default_rng(0), []
        for _ in range(n):
            f = np.full((720, 1280, 3), 60, np.uint8)
            f[460:720, 920:1280] = 200
            f[560:650, 1100:1170] = r.integers(90, 160, (90, 70, 3))
            f[150:530, 500:800] = r.integers(90, 160, (380, 300, 3))
            out.append(f)
        return out

    def passt(self, box, seiten):
        x, y, w, h = box
        self.assertTrue(x >= 0 and y >= 0 and x + w <= 1920 and y + h <= 1080, box)
        self.assertAlmostEqual(w / h, seiten, delta=0.02)

    def test_ohne_facecam(self):
        from cl_layout import plan_frames
        lay = plan_frames(self.bilder(), [], 1920, 1080)
        self.assertEqual(lay["mode"], "gameplay")
        from lc_render import breiter_ausschnitt
        self.passt(breiter_ausschnitt(lay["full"], 1920), 4 / 3)

    def test_facecam_im_bild_gesicht_ganz(self):
        from cl_layout import plan_frames
        fr = self.bilder()
        faces = [(i, 1100.0 + i % 2 * 3, 560.0, 70.0, 90.0, .9) for i in range(12)]
        lay = plan_frames(fr, faces, 1920, 1080)
        self.assertEqual(lay["mode"], "facecam")
        self.passt(lay["cam"], 1080 / 720)
        self.passt(lay["game"], 1080 / 1200)
        x, y, w, h = lay["cam"]
        self.assertTrue(x <= 1650 and x + w >= 1759 and y <= 840 and y + h >= 975, lay["cam"])

    def test_vollbild_kamera(self):
        from cl_layout import plan_frames
        faces = [(i, 500.0, 150.0, 300.0, 380.0, .9) for i in range(12)]
        lay = plan_frames(self.bilder(), faces, 1920, 1080)
        self.assertEqual(lay["mode"], "fullcam")
        self.passt(lay["full"], 9 / 16)


class Kamerafahrt(unittest.TestCase):
    B, G, W = 608, 200, 1920

    def lauf(self, xs):
        from lc_render import kamerafahrt
        p = [(i / 4, x) for i, x in enumerate(xs)]
        start, f = kamerafahrt(p, self.B, self.G, self.W)

        def x(t):
            s = start
            for ab, d in f:
                q = min(1, max(0, (t - ab) / 1.0))
                s += d * q * q * (3 - 2 * q)
            return s
        return p, f, x

    def test_steht_still_bei_zittern_und_fehlerkennung(self):
        r = np.random.default_rng(1)
        xs = list(900 + r.normal(0, 12, 120))
        xs[50] = 1700
        self.assertEqual(self.lauf(xs)[1], [])

    def test_folgt_und_schneidet_gesicht_nicht_an(self):
        xs = [600] * 20 + list(np.linspace(600, 1300, 8)) + [1300] * 40
        p, f, x = self.lauf(xs)
        self.assertTrue(1 <= len(f) <= 3, f)
        for t, m in p:
            if not 4.5 < t < 7.5:       # waehrend der schnellen Bewegung darf es kurz hinterherhaengen
                self.assertTrue(x(t) <= m - 100 and x(t) + 608 >= m + 100, (t, m, x(t)))
        schritte = [abs(x((i + 1) / 60) - x(i / 60)) for i in range(17 * 60)]
        self.assertLess(max(schritte), 25)      # gleitet, springt nicht

    def test_bleibt_im_bild(self):
        _, _, x = self.lauf([50] * 20 + [1900] * 20)
        self.assertTrue(all(0 <= x(i / 10) <= 1920 - 608 for i in range(100)))


class Untertitel(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)

    def ass(self, worte, a, b, segs, hook=""):
        from cl_captions import build_ass
        from lc_render import verschiebe_untertitel
        p = Path(self.d.name) / "x.ass"
        build_ass([{"s": s, "e": e, "w": w} for s, e, w in worte], a, b, hook, p, segs)
        return [l for l in verschiebe_untertitel(p.read_text("utf-8"), segs).split("\n") if l.startswith("Dialogue: 1,")]

    def zeiten(self, l):
        t = lambda s: sum(float(x) * f for x, f in zip(s.split(":"), (3600, 60, 1)))
        p = l.split(",")
        return t(p[1]), t(p[2])

    def test_wortgenau_ohne_ueberlappung_mit_umlauten(self):
        cam = [{"mode": "facecam", "cam": [0, 0, 600, 400], "game": [0, 0, 972, 1080], "t0": 0, "t1": 20}]
        ws = [(100.0, 100.4, "Größe"), (100.4, 100.9, "zählt,"), (101.0, 101.5, "Übermut"), (104.0, 104.6, "heißt")]
        ls = self.ass(ws, 99.0, 119.0, cam)
        z = [self.zeiten(l) for l in ls]
        self.assertEqual([x[0] for x in z], [1.0, 1.4, 2.0, 5.0])
        self.assertTrue(all(a[1] <= b[0] + 1e-6 for a, b in zip(z, z[1:])))
        t = "".join(ls)
        for w in ("GRÖSSE", "ZÄHLT", "ÜBERMUT"):
            self.assertIn(w, t)
        self.assertTrue(all("E6FF" in l for l in ls))      # aktuelles Wort hervorgehoben

    def test_verdeckt_gesicht_nicht(self):
        from lc_render import CAP_Y, CAP_Y_MAX, CAP_SIZE, untertitel_y
        self.assertEqual(untertitel_y({"mode": "facecam"}), CAP_Y)
        self.assertEqual(untertitel_y({"mode": "gameplay", "full": [0, 0, 608, 1080]}), 1400)      # unter dem Bild
        for fy, fh in ((100, 300), (400, 320), (300, 480), (560, 300), (50, 800)):
            y = untertitel_y({"mode": "fullcam", "full": [600, 0, 608, 1080], "face": [700, fy, 250, fh]})
            self.assertLessEqual(y, CAP_Y_MAX)
            if fh < 500:
                o, u = fy / 1080 * 1920, (fy + fh) / 1080 * 1920
                self.assertTrue(y - CAP_SIZE >= u or y <= o, (fy, fh, y))

    def test_layoutwechsel_im_clip(self):
        segs = [{"mode": "gameplay", "full": [0, 0, 608, 1080], "t0": 0, "t1": 5},
                {"mode": "fullcam", "full": [600, 0, 608, 1080], "face": [700, 400, 250, 320], "t0": 5, "t1": 20}]
        ls = self.ass([(1.0, 1.5, "eins."), (8.0, 8.5, "zwei.")], 0, 20, segs)
        self.assertIn("pos(540,1400)", ls[0])
        self.assertNotIn("pos(540,1400)", ls[1])

    def test_bildrate(self):
        from lc_render import bildrate
        self.assertEqual([bildrate(x) for x in ("60000/1001", "2997/50", "30/1", "0/0", "")], ["60000/1001", "60000/1001", "30", "30", "30"])


if __name__ == "__main__":
    unittest.main()
