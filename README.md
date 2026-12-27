# live-clip

Ein Skill für [Claude Code](https://claude.com/claude-code), der einen laufenden Twitch-Stream mitschaut und **während des Streams** fertige
Hochkant-Clips (1080x1920) für TikTok, Shorts und Reels schneidet: Facecam oben, Bild darunter, wortgenaue Untertitel, normalisierter Ton.

```
/live-clip https://www.twitch.tv/kanal
```

- Aufnahme, Transkript, Vorauswahl, Layout und Rendering laufen lokal. Claude wird nur geweckt, um vorgefilterte Momente zu bewerten.
- Überspringt Werbung, verbindet sich nach Abrissen neu und macht nach einem Absturz im selben Ordner weiter.
- Keine API-Keys für Twitch oder Transkription, kein Twitch-Login. Die Bewertung läuft über deine normale Claude-Code-Sitzung.

Braucht Python 3.10+, ffmpeg und den Skill [ai-stream-clipper](https://github.com/arcticloud/ai-stream-clipper) (MIT). Getestet nur auf Windows 11 mit
NVIDIA-Grafikkarte.

**Installation, Einstellungen, Funktionsweise und Tests: [ANLEITUNG.md](ANLEITUNG.md)**

Nur Streams clippen, deren Streamer das erlauben, und jeden Clip vor dem Hochladen ansehen.
