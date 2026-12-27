# live-clip: Anleitung

Schaut einen Twitch-Stream live mit und legt währenddessen fertige Hochkant-Clips ab.

## Installation

Voraussetzungen: Windows, macOS oder Linux, Python 3.10+, ffmpeg. Getestet auf Windows 11 mit NVIDIA RTX 5060.

1. Den Skill [ai-stream-clipper](https://github.com/arcticloud/ai-stream-clipper) nach `~/.claude/skills/ai-stream-clipper` legen und einrichten. Von dort kommen
   Layout-Erkennung, Untertitel, Schriften und das Whisper-Setup:
   `python -I ~/.claude/skills/ai-stream-clipper/scripts/clipper.py setup`
2. Diesen Ordner nach `~/.claude/skills/live-clip` legen.
3. Prüfen: `python -I ~/.claude/skills/live-clip/scripts/live.py pruefen` muss „Alles da“ melden.

Keine API-Keys, keine Bezahldienste, kein Twitch-Login.

## Nutzung

```
/live-clip https://www.twitch.tv/kanal
/live-clip https://www.twitch.tv/kanal max_laenge=45 empfindlichkeit=0.8
```

- Am besten in einer **frischen Sitzung** starten: jedes Wecken liest den bisherigen Kontext mit.
- Die Sitzung muss offen bleiben und der PC wach. „Stopp“ genügt zum Abbrechen.
- Nach einem Absturz denselben Befehl noch einmal eingeben, es geht im selben Ordner weiter.

Ergebnis in `~/LiveClips/<kanal>_<datum>_<id>/`: je Clip `NN_titel.mp4` und `NN_titel.txt` (Titel, Zeit im Stream, Begründung).

## Einstellungen

Dauerhaft in `einstellungen.json` im Skill-Ordner (nur was abweicht), z. B. `{"max_laenge": 45}`, oder einmalig beim Aufruf.

| Name | Standard | Bedeutung |
|---|---|---|
| `ausgabeordner` | `~/LiveClips` | Zielordner |
| `min_laenge`, `max_laenge` | 15, 60 | Cliplänge in Sekunden |
| `empfindlichkeit` | 1.0 | höher = mehr Kandidaten (0.5 bis 2) |
| `bewertungen_pro_stunde` | 12 | so viele Kandidaten sieht Claude höchstens, nur die besten |
| `paketgroesse` | 3 | Kandidaten pro Wecken |
| `max_wartezeit_min` | 8 | spätestens dann wird auch ein kleines Paket vorgelegt |
| `max_clips` | 0 | nach so vielen Clips aufhören, 0 = unbegrenzt |
| `buffer_min` | 20 | Rolling Buffer in Minuten (1080p60: etwa 1 GB) |
| `sprache` | auto | z. B. `de` oder `en` erzwingen |
| `max_hoehe` | 1080 | höchste Aufnahmequalität |
| `hook_einblenden` | true | Titelzeile in den ersten 2,6 s |
| `zensur` | true | grobe englische Schimpfwörter in Untertiteln maskieren |
| `min_frei_gb` | 10 | unter diesem freien Speicher wird nicht gestartet |

## Wie es arbeitet

- **Aufnahme:** lädt die 2-Sekunden-Segmente von Twitch einzeln. Jedes trägt seine Uhrzeit, darauf beziehen sich auch Chat und Untertitel. Werbung ist
  markiert und wird nicht gespeichert. Nach jeder Lücke beginnt ein neuer „Lauf“, Clips überspringen nie eine Lücke.
- **Vorauswahl:** Lautstärke, Chat (3 bis 20 s verzögert) und Reaktionswörter, jeweils am Normalniveau der letzten 15 Minuten gemessen. Die ersten
  3 Minuten dienen nur zum Einmessen.
- **Bewertung:** Claude bekommt pro Kandidat etwa 85 s Transkript und eine Zeile Signalwerte. Dazwischen schläft die Sitzung.
- **Layout:** Facecam oben, Bild darunter. Füllt die Kamera das Bild, folgt der Ausschnitt dem Gesicht weich. Ohne echtes Gesicht (auch VTuber): breiter
  4:3-Ausschnitt auf unscharfem Hintergrund.
- **Rendering:** eigener Prozess mit niedriger Priorität, immer nur einer. Hängt der Grafikkarten-Encoder, übernimmt die CPU. Erst nach der Prüfung landet die Datei im Ordner.
- Vom Chat wird nur gezählt, Texte werden nicht gespeichert.

## Entscheidungen

- Eigener Segment-Lader statt streamlink: exakte Zeitachse und Werbeerkennung, keine weitere Abhängigkeit.
- Claude wird in der Sitzung geweckt, nicht über `claude -p`: das könnte je nach Anmeldung kostenpflichtig über einen API-Key laufen.
- SQLite für den Zustand: übersteht Abstürze, mehrere Prozesse können gleichzeitig zugreifen.

## Tests

```
python -I tests/test_kern.py                    # Kernlogik, wenige Sekunden
python -I tests/test_sync.py                    # Bild, Ton und Untertitel synchron nach echtem Rendern, etwa 25 s
python -I tests/simulation.py video.mp4         # Werbung, Verbindungsabriss, Absturz, Abbruch gegen einen lokalen HLS-Server
```

## Rechte

Nur Streams clippen, deren Streamer das erlauben, und jeden Clip vor dem Hochladen ansehen.
