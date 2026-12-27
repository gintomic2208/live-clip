"""Rendert genau einen angenommenen Clip: lc_render.py <job> <id>. Eigener Prozess mit niedriger Prioritaet."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lc_base import Zustand, dateiname, hms, material
from cl_captions import CAP_SIZE, build_ass
from cl_common import FONTS, ffmpeg, load_config, probe, run
from cl_layout import plan
import cl_render
from cl_render import encoder_args, filter_graph, video_stream

RAND = 4.0
CAP_Y = 1265            # Unterkante der Untertitel im Standard (cl_captions)
CAP_Y_MAX = 1500        # darunter liegen Titel und Knoepfe von TikTok, Shorts und Reels
BREIT_MITTE = 860       # Bildmitte des Fallbacks ohne Facecam
BILDRATEN = {"24": 24, "25": 25, "30000/1001": 29.97, "30": 30, "50": 50, "60000/1001": 59.94, "60": 60}


_kette = cl_render._chain


def kette(lay, src, dst):
    """Wie im ai-stream-clipper, aber ohne Facecam: breiter 4:3-Ausschnitt auf unscharfem Hintergrund statt schmalem Streifen."""
    if lay["mode"] != "gameplay":
        return _kette(lay, src, dst)
    x, y, b, h = lay["breit"]
    hoehe = round(1080 * h / b / 2) * 2
    return (f"[{src}]crop={b}:{h}:{x}:{y},split=2[{src}v][{src}h];"
            f"[{src}h]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,gblur=sigma=12,eq=brightness=-0.12,scale=1080:1920[{src}u];"
            f"[{src}v]scale=1080:{hoehe}:flags=lanczos[{src}o];[{src}u][{src}o]overlay=0:{BREIT_MITTE - hoehe // 2},setsar=1[{dst}]")


cl_render._chain = kette


def breiter_ausschnitt(full, bild_b):
    """4:3 mittig im Bildinhalt; full ist der 9:16-Ausschnitt ueber die volle Inhaltshoehe."""
    _, y, _, h = full
    b = min(bild_b, round(h * 4 / 3 / 2) * 2)
    return [round((bild_b - b) / 4) * 2, y, b, h]


def bildrate(roh: str) -> str:
    try:
        z, n = roh.split("/")
        f = float(z) / float(n)
    except (ValueError, ZeroDivisionError):
        return "30"
    return min(BILDRATEN, key=lambda k: abs(BILDRATEN[k] - f))


def untertitel_y(seg) -> int:
    """Unterkante der Untertitel, ohne das Gesicht zu verdecken. Nur bei Vollbild-Kamera kann es dort liegen."""
    if seg["mode"] == "gameplay":        # unter dem breiten Ausschnitt
        return 1400
    if seg["mode"] != "fullcam" or "face" not in seg:
        return CAP_Y
    _, fy, _, fh = seg["face"]
    _, y, _, h = seg["full"]
    oben, unten = (fy - y) / h * 1920, (fy + fh * 1.08 - y) / h * 1920      # inkl. Kinn
    if unten < CAP_Y - CAP_SIZE - 20 or oben > CAP_Y + 20:
        return CAP_Y
    if unten + CAP_SIZE + 30 <= CAP_Y_MAX:
        return int(unten + CAP_SIZE + 30)
    return int(max(420, oben - 60)) if oben - 60 - CAP_SIZE > 330 else CAP_Y_MAX


def verschiebe_untertitel(ass: str, segs) -> str:
    """Setzt je Layout-Abschnitt die passende Hoehe ein."""
    def y(zeile):
        h, m, s = re.match(r"Dialogue: 1,(\d+):(\d+):([\d.]+)", zeile).groups()
        t = int(h) * 3600 + int(m) * 60 + float(s)
        seg = next((x for x in segs if x["t0"] - 0.01 <= t < x["t1"]), segs[-1])
        return zeile.replace(f"\\pos(540,{CAP_Y})", f"\\pos(540,{untertitel_y(seg)})")
    return "\n".join(y(l) if l.startswith("Dialogue: 1,") else l for l in ass.split("\n"))


def kamerafahrt(punkte, breite, gesicht, bild_b, dauer_fahrt=1.0):
    """Vollbild-Kamera: der Ausschnitt steht still, solange das Gesicht bequem drin ist, sonst gleitet er weich nach.
    punkte: [(t, x-Mitte des Gesichts)]. -> (x am Anfang, [(Startzeit, Verschiebung), ...])"""
    def klemm(x):
        return min(max(x, 0.0), bild_b - breite)

    def median(a, b):
        w = sorted(x for t, x in punkte if a <= t <= b)
        return w[len(w) // 2] if w else None
    x = start = klemm(median(punkte[0][0], punkte[0][0] + 2.0) - breite / 2)
    zone = max(0.06 * breite, 0.55 * (breite - 1.5 * gesicht) / 2)
    fahrten, frei_ab = [], 0.0
    for t, _ in punkte:
        if t < frei_ab:
            continue
        jetzt = median(t - 0.3, t + 0.3)       # einzelne Fehlerkennungen loesen nichts aus
        if abs(jetzt - (x + breite / 2)) > zone:
            ziel = klemm(median(t, t + 1.5) - breite / 2)
            if abs(ziel - x) > 0.04 * breite:
                ab = max(frei_ab, t - 0.6 * dauer_fahrt)   # etwas vorher losfahren, das Material ist ja schon da
                fahrten.append((round(ab, 2), round(ziel - x, 1)))
                x, frei_ab = ziel, ab + dauer_fahrt
    return start, fahrten


def fahrt_ausdruck(start, fahrten, dauer_fahrt=1.0) -> str:
    """ffmpeg-Ausdruck fuer crop=x mit sanftem Anfahren und Bremsen."""
    s = f"{start:.1f}"
    for ab, d in fahrten:
        p = f"clip((t-{ab})/{dauer_fahrt},0,1)"
        s += f"+({d})*{p}*{p}*(3-2*{p})"
    return f"'{s}'"


def verfolge_gesicht(quelle, ab, lay):
    """Ergaenzt Vollbild-Abschnitte um eine Kamerafahrt, falls sich der Streamer aus dem Ausschnitt bewegt."""
    from cl_layout import detect_faces, grab_frames
    for seg in lay["segments"]:
        if seg["mode"] != "fullcam" or "face" not in seg:
            continue
        bilder, zeiten, bild_b, _ = grab_frames(quelle, ab + seg["t0"], seg["t1"] - seg["t0"], 4.0)
        k = bild_b / bilder[0].shape[1]
        fx, _, fw, _ = seg["face"]
        letzte, punkte = fx + fw / 2, []
        je_bild = {}
        for f in detect_faces(bilder):
            je_bild.setdefault(f[0], []).append(f)
        for i in sorted(je_bild):
            passend = [f for f in je_bild[i] if 0.55 < f[3] * k / fw < 1.8]
            if passend:
                f = min(passend, key=lambda f: abs((f[1] + f[3] / 2) * k - letzte))
                mitte = (f[1] + f[3] / 2) * k
                if abs(mitte - letzte) < 2.5 * fw or not punkte:      # kein Sprung auf eine andere Person
                    punkte.append((zeiten[i], mitte))
                    letzte = mitte
        if len(punkte) < 4:
            continue
        x, y, b, h = seg["full"]
        start, fahrten = kamerafahrt(punkte, b, fw, bild_b)
        seg["full"] = [fahrt_ausdruck(start, fahrten) if fahrten else int(start) // 2 * 2, y, b, h]
        seg["fahrten"] = len(fahrten)


def loudnorm(quelle, ab, dauer) -> str:
    """Zwei Durchgaenge: erst messen, dann mit den Messwerten auf -14 LUFS bringen."""
    ziel = "loudnorm=I=-14:TP=-1.5:LRA=11"
    r = run([ffmpeg(), "-nostdin", "-hide_banner", "-ss", f"{ab:.3f}", "-t", f"{dauer:.3f}", "-i", quelle, "-vn", "-af",
             ziel + ":print_format=json", "-f", "null", "-"])
    m = json.loads(r.stderr[r.stderr.rindex("{"):r.stderr.rindex("}") + 1])
    if "inf" in m["input_i"]:
        return ziel
    return (f"{ziel}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
            f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}")


def pruefe(mp4, dauer):
    p = probe(mp4)
    v = next(s for s in p["streams"] if s["codec_type"] == "video")
    if (v["width"], v["height"]) != (1080, 1920) or not any(s["codec_type"] == "audio" for s in p["streams"]):
        raise RuntimeError("Ausgabe hat falsches Format oder keinen Ton")
    if abs(float(p["format"]["duration"]) - dauer) > 0.5:
        raise RuntimeError(f"Ausgabe ist {p['format']['duration']} s statt {dauer:.1f} s lang")


def rendere(job: Path, kid: int):
    z = Zustand(job)
    k = z.q("SELECT * FROM kand WHERE id=?", kid)[0]
    cfg, a, b = z.get("cfg"), k["von"], k["bis"]
    dauer = b - a
    tmp = job / "tmp" / f"clip_{kid}_{os.getpid()}"
    tmp.mkdir(parents=True)
    try:
        segs = z.q("SELECT * FROM seg WHERE lauf=? AND t+dur>? AND t<? ORDER BY t", k["lauf"], a - RAND, b + RAND)
        if not segs or segs[0]["t"] > a + 0.05 or segs[-1]["t"] + segs[-1]["dur"] < b - 0.1:
            raise RuntimeError("Material fehlt im Buffer")
        roh, quelle = tmp / "roh", tmp / "quelle.mp4"
        roh.write_bytes(material(job, segs))
        run([ffmpeg(), "-nostdin", "-v", "error", "-y", "-i", roh, "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", quelle])
        ab = a - segs[0]["t"]
        lay = plan(quelle, ab, dauer, prior=z.get("cam"))
        verfolge_gesicht(quelle, ab, lay)
        for seg in lay["segments"]:
            if seg["mode"] == "gameplay":
                seg["breit"] = breiter_ausschnitt(seg["full"], lay["src_w"])
        fonts = job / "fonts"
        fonts.mkdir(exist_ok=True)
        for f in FONTS.glob("*.ttf"):
            if not (fonts / f.name).exists():
                shutil.copy2(f, fonts / f.name)
        worte = [{"s": w["s"], "e": w["e"], "w": w["w"]} for w in z.q("SELECT * FROM wort WHERE e>? AND s<? ORDER BY s", a, b)]
        ass = tmp / "text.ass"
        build_ass(worte, a, b, k["hook"] if cfg["hook_einblenden"] else "", ass, lay["segments"], censor_on=cfg["zensur"])
        ass.write_text(verschiebe_untertitel(ass.read_text("utf-8"), lay["segments"]), "utf-8", newline="\n")
        fg = filter_graph(lay, ass.relative_to(job).as_posix())
        af = f"{loudnorm(quelle, ab, dauer)},afade=t=in:d=0.05,afade=t=out:st={max(0, dauer - 0.15):.2f}:d=0.15"
        fertig = tmp / "fertig.mp4"

        def kodiere(enc, grenze):
            run([ffmpeg(), "-nostdin", "-v", "error", "-y", "-ss", f"{ab:.3f}", "-t", f"{dauer:.3f}", "-i", quelle, "-filter_complex", fg,
                 "-map", "[v]", "-map", "0:a:0", "-r", bildrate(video_stream(quelle).get("avg_frame_rate", "")),
                 *encoder_args({"encoder": enc}), "-ac", "2", "-c:a", "aac", "-b:a", "192k",   # Mono mit 192k kann ffmpegs AAC aufhaengen
                 "-ar", "48000", "-af", af,
                 "-movflags", "+faststart", fertig], cwd=str(job), timeout=grenze)
        enc = load_config().get("encoder", "libx264")
        try:
            kodiere(enc, 60 + 3 * dauer)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            if enc == "libx264":
                raise
            print(f"{enc} ausgefallen ({type(e).__name__}), nehme libx264", flush=True)
            kodiere("libx264", 900)
        pruefe(fertig, dauer)
        nr = z.q("SELECT count(*) AS n FROM kand WHERE datei IS NOT NULL AND id<>?", kid)[0]["n"] + 1
        name = f"{nr:02d}_{dateiname(k['titel'])}"
        os.replace(fertig, job / f"{name}.mp4")
        start = z.get("stream_start")
        (job / f"{name}.txt").write_text(
            f"Titel: {k['titel']}\nHook: {k['hook']}\nIm Stream: {hms(a - start)} bis {hms(b - start)} ({dauer:.0f} s)\n"
            f"Warum: {k['warum']}\nStream: {z.get('name')}, {z.get('titel')}\nLayout: {lay['mode']}\n", "utf-8")
        cam = [s["face_center"] for s in lay["segments"] if s["mode"] == "facecam" and "face_center" in s]
        if cam:
            z.set(cam=cam[-1])
        (job / "layout").mkdir(exist_ok=True)
        (job / "layout" / f"{name}.json").write_text(json.dumps(lay, default=float), "utf-8")
        z.q("UPDATE kand SET status='fertig', datei=? WHERE id=?", f"{name}.mp4", kid)
        z.melde(f"Clip fertig: {name}.mp4 ({dauer:.0f} s, bei {hms(a - start)}): {k['titel']}", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        z.close()


if __name__ == "__main__":
    rendere(Path(sys.argv[1]), int(sys.argv[2]))
