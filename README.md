# Timetracker

Zeiterfassung mit NFC-Kartenleser.

- **Server** (`zeiterfassung/main.py`): FastAPI-App mit Admin-Bereich, Handyseiten für Mitarbeiter und Stempel-Schnittstelle. Läuft als systemd-Dienst (`zeiterfassung/zeiterfassung.service`) mit uvicorn auf Port 8000, Daten in SQLite (`data.db`, nicht im Repo).
- **Terminal** (`zeiterfassung/terminal/`): Raspberry Pi mit Kartenleser, schickt Stempelungen an den Server.
- **Installation/Sicherung**: `zeiterfassung/deploy/install.sh`, `zeiterfassung/deploy/backup.sh` (tägliche DB-Sicherung).

Konfiguration über Umgebungsvariablen in `/etc/zeiterfassung.env` (Server) und `/etc/zeiterfassung-terminal.env` (Terminal), u. a. `ZEITERFASSUNG_TERMINAL_TOKEN` und `ZEITERFASSUNG_SERVER`. Diese Dateien gehören nicht ins Repo.
