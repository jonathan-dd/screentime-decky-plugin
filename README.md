## This plugin was vibe-coded for my personal use. Use at your own risk!

# ScreenTime v2 — Decky-Plugin für Steam Deck

Spielzeit-Begrenzung für die Steam Deck, durchgesetzt mit `systemctl suspend`:

- **20 Minuten am Stück** spielen (einstellbar), danach **20 Minuten Pause** (einstellbar).
- **2 Stunden pro Tag** (einstellbar), danach ist das Gerät bis Mitternacht gesperrt.
- Vorwarnung per Steam-Toast (Standard: 60 s vorher), auch während ein Spiel läuft.

Die Logik läuft komplett im Python-Backend (Decky Loader, als root). Das Frontend ist nur Anzeige und Einstellungen — es muss nicht offen sein, und ein Neustart der Steam-UI setzt keine Timer zurück.

## Verhalten

### Was zählt als Spielzeit?

Nur die Zeit, in der ein **über Steam gestartetes Spiel** läuft (Game Mode oder Desktop Mode). Die Erkennung liest den Kernel:

1. systemd-Scope `app-steam-app<AppID>-<pid>.scope` in `/proc/<pid>/cgroup` (Game Mode),
2. Fallback: der Steam-`reaper`-Prozess mit `AppId=<n>` in `/proc/<pid>/cmdline` (Desktop Mode).

Steam-Menü, Store, YouTube, Desktop-Anwendungen und Nicht-Steam-Programme (Emulatoren, Heroic usw., solange sie nicht über Steam gestartet werden) zählen nicht. Steam selbst wird nicht gefragt — ein Steam-UI-Neustart ändert nichts an den Timern.

### Am Stück / Pause

- Die Session summiert Spielzeit über kurze Unterbrechungen hinweg (Spielwechsel, Menü). Erst wenn **mindestens die Pausenlänge** (Standard 20 Min) am Stück kein Spiel läuft, beginnt die Session wieder bei null. Ein Spiel neu zu starten setzt die Session also nicht zurück.
- Ist die Session voll: Toast, dann wird das Gerät nach 4 Sekunden suspendiert. Es gibt **keinen RTC-Weckalarm** – die Deck wacht nicht von selbst auf. Du schaltest sie selbst wieder ein:
  - Läuft die Pause noch, erscheint ein Toast mit der Restzeit und das Gerät wird nach 4 Sekunden erneut suspendiert. Das wiederholt sich, bis die Pausenzeit (Wanduhr) abgelaufen ist.
  - Ist die Pause abgelaufen, läuft das Spiel direkt weiter. Lässt du die Deck aus, bleibt sie einfach aus – die Pause läuft in Wanduhrzeit weiter und ist beim nächsten Einschalten vorbei.
- Die Pause gilt für das ganze Gerät und für die volle Pausenzeit: Wird die Deck während der Pause eingeschaltet, wird sie nach 4 Sekunden erneut suspendiert — auch wenn das Spiel inzwischen beendet wurde. Die Pause lässt sich also nicht durch Schließen des Spiels abbrechen.
- Pausenzeit und Tageslimit laufen in Wanduhrzeit (Schlafzeit zählt mit), Spielzeit in Wachzeit (`CLOCK_MONOTONIC`, Suspend zählt nicht).

### Tageslimit

Bei Erreichen des Tageslimits (Standard 120 Min) wird das Gerät suspendiert und bleibt bis Mitternacht gesperrt: Jedes Aufwachen zeigt einen Toast und suspendiert nach 4 Sekunden erneut. Um Mitternacht (lokale Zeit) wird der Tageszähler zurückgesetzt und die Sperre endet beim nächsten Aufwachen.

### PIN-Schutz (optional)

Ein 4–6-stelliger PIN schützt Einstellungen und den Aktiv-Schalter. Nach dem Entsperren bleibt das Panel 10 Minuten offen; 5 Fehlversuche sperren die Eingabe 60 Sekunden. Der PIN wird als PBKDF2-Hash in `pin.json` im Plugin-Settings-Ordner gespeichert (`$DECKY_PLUGIN_SETTINGS_DIR`, üblicherweise `/home/deck/homebrew/settings/ScreenTime/`). PIN vergessen: `pin.json` löschen, danach ist der Schutz aus.

Der PIN ist eine Hürde gegen schnelles Austricksen im QAM, kein Schutz gegen Root-Zugriff.

## Grenzen / Voraussetzungen

- Backend läuft wegen `systemctl suspend` als **root** (`"flags": ["root"]` in `plugin.json`).
- Falls ein Prozess den Suspend blockiert (z. B. Steam-Download), wird der Aufruf mit `systemctl suspend -i` wiederholt.
- Es gibt keinen automatischen Wake: Nach einer Pause musst du die Deck selbst einschalten. Ist die Pause dann noch nicht um, wird nach kurzer Anzeige erneut suspendiert; ist sie um (Wanduhr), geht es direkt weiter.
- Suspend und Game-Erkennung sind in Unit-Tests mit simulierten Daten abgedeckt, aber nicht auf einer echten Steam Deck getestet. Einmal auf dem Gerät prüfen: Spiel starten, Session-Ende abwarten, Einschalten während und nach der Pause kontrollieren.
- Nach einem Plugin-Update lädt die Steam-UI die alte Frontend-Version aus dem Speicher: Decky-Plugin einmal neu laden/deaktivieren-aktivieren oder Steam neu starten.

## Installation

1. ZIP bauen oder aus den GitHub Actions Artefakten herunterladen (`ScreenTime.zip`).
2. Auf der Deck im Game Mode: **Decky → Einstellungen → Entwickler → Plugin aus ZIP installieren**.
3. QAM → ScreenTime: Status prüfen, optional PIN setzen.

## Entwicklung

```sh
pnpm install
pnpm run build          # Frontend -> dist/index.js
python3 -m unittest discover -s tests -v   # Backend-Tests (48 Tests)
```

Dateien:

- `main.py` — Backend: `GameDetector` (`/proc`), `Tracker` (Zustandsmaschine), `PinManager`, `Plugin` (Decky-Bridge, Suspend/Persistenz).
- `src/index.tsx`, `src/api.ts`, `src/types.ts` — QAM-Panel, Toasts, IPC.
- `tests/test_main.py` — Unit-Tests mit Stub-`decky`, simulierter Uhr und Fake-`/proc`.
- `plugin.json` — Name, Version, `root`-Flag, `api_version: 1`.

[MIT](LICENSE) — Copyright (c) 2026 Jonathan Dechow
