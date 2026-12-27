"""Bild, Ton und Untertitel im fertigen Clip: Blitz und Piepton alle 2,5 s laufen durch die echte Renderkette (TS und fMP4)."""
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import lc_base as B
from cl_common import ffmpeg
from lc_render import rendere

FPS, TAKT = 30, 2.5


class Sync(unittest.TestCase):
    def rendere_test(self, art):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            job = Path(d)
            buf = job / "buffer"
            buf.mkdir()
            ein = [ffmpeg(), "-v", "error", "-f", "lavfi", "-i",
                   f"color=c=0x202020:s=1280x720:r={FPS}:d=40,drawbox=c=white:t=fill:enable='lt(mod(t,{TAKT}),0.1)'",
                   "-f", "lavfi", "-i", f"aevalsrc='0.5*sin(2*PI*1000*t)*lt(mod(t,{TAKT}),0.1)':s=48000:d=40",
                   "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "60", "-sc_threshold", "0", "-c:a", "aac"]
            if art == "ts":
                subprocess.run(ein + ["-f", "segment", "-segment_time", "2", str(buf / "s%03d.ts")], check=True)
            else:
                subprocess.run(ein + ["-f", "hls", "-hls_time", "2", "-hls_list_size", "0", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename",
                                      "kopf_1.mp4", "-hls_segment_filename", "s%03d.m4s", "p.m3u8"], check=True, cwd=buf)
            z = B.Zustand(job)
            t0 = 1_800_000_000.0
            for k, f in enumerate(sorted(buf.glob("s0*"))):
                z.q("INSERT INTO seg VALUES(?,?,?,1)", t0 + 2 * k, 2.0, f.name)
            z.set(cfg=B.einstellungen(), stream_start=t0, name="x", titel="y")
            pieps = [k * TAKT for k in range(16)]
            for p in pieps:
                z.q("INSERT INTO wort VALUES(?,?,?)", t0 + p, t0 + p + 0.8, "Übergröße.")
            von, bis = 6.13, 27.4       # bewusst krumm und mitten in einem Segment
            z.q("INSERT INTO kand(id,lauf,status,von,bis,titel,hook,warum) VALUES(1,1,'rendert',?,?,'t','','')", t0 + von, t0 + bis)
            rendere(job, 1)
            z.close()
            mp4 = str(job / "01_t.mp4")
            roh = subprocess.run([ffmpeg(), "-v", "error", "-i", mp4, "-vf", "scale=108:192", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], capture_output=True).stdout
            v = np.frombuffer(roh, np.uint8).reshape(-1, 192, 108, 3).astype(int)
            a = np.frombuffer(subprocess.run([ffmpeg(), "-v", "error", "-i", mp4, "-ac", "1", "-ar", "8000", "-f", "f32le", "-"], capture_output=True).stdout, np.float32)
            self.assertLess(abs(len(v) / FPS - (bis - von)), 0.1)
            hell = v[:, 60:100].mean(axis=(1, 2, 3)) > 128
            gelb = ((v[:, 129:142, :, 0] > 200) & (v[:, 129:142, :, 1] > 180) & (v[:, 129:142, :, 2] < 90)).sum(axis=(1, 2)) > 15
            rms = np.sqrt((a[:len(a) // 80 * 80].reshape(-1, 80) ** 2).mean(axis=1))
            laut = rms > 0.25 * np.percentile(rms, 99)
            an = lambda x, takt: [i * takt for i in range(1, len(x)) if x[i] and not x[max(0, i - 3):i].any()]
            soll = [p - von for p in pieps if von + 0.2 < p < bis - 0.5]
            for was, ist, tol in (("Blitz", an(hell, 1 / FPS), 0.05), ("Ton", an(laut, 0.01), 0.05), ("Untertitel", an(gelb, 1 / FPS), 0.06)):
                self.assertEqual(len(ist), len(soll), (art, was, ist, soll))
                fehler = max(abs(i - s) for i, s in zip(ist, soll))
                print(f"  {art} {was}: größte Abweichung {fehler * 1000:.0f} ms", flush=True)
                self.assertLess(fehler, tol, (art, was))

    def test_haengender_encoder(self):
        """Der Hardware-Encoder antwortet nie: der Clip muss trotzdem per CPU entstehen."""
        import lc_render
        from unittest import mock
        echt = lc_render.run

        def run(cmd, **kw):
            if "h264_nvenc" in cmd:
                raise subprocess.TimeoutExpired("ffmpeg", 1)
            return echt(cmd, **kw)
        with mock.patch.object(lc_render, "run", run), mock.patch.object(lc_render, "load_config", lambda: {"encoder": "h264_nvenc"}):
            self.rendere_test("ts")

    def test_ts(self):
        self.rendere_test("ts")

    def test_fmp4(self):
        self.rendere_test("fmp4")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    unittest.main()
