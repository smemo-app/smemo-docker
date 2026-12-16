# Headless-Betrieb: Installation per Docker-Container

Smemo lässt sich ohne Launcher, ohne Fenster und ohne Python auf dem Zielrechner
installieren. Ein kleiner **Installer-Container** klont das Projekt-Repository,
schreibt die Konfiguration und startet die Dienste.

```
Zielrechner                                   Installer-Container
────────────                                   ───────────────────
Docker Engine/Desktop  ◀── docker.sock ────   python:3.12-slim + git + docker CLI
  baut smemo/api                              ├─ git clone (Projekt) → /install/smemo
  startet api + ollama (+ caddy)              ├─ python -m smemo_setup → .env
  Volumes: data, models, ollama-models        └─ docker compose up -d --wait
```

Das Server-Repository (`smemo-app/smemo-server`) ist **privat** und bleibt
unabhängig: es läuft dort weiterhin eigenständig mit dem Launcher (`smemo.pyw`).
Dieses Repository enthält nur den Container-Betrieb.

* **Beide Wege klonen das Projekt-Repo im Build.** Solange das Repo privat
  ist, wird ein GitHub-Token (`SMEMO_GIT_TOKEN`) mit Lesezugriff benötigt;
  nach dem Öffentlich-Machen genügt der Clone ohne Token.

## 1. Warum ein eigener Container?

| Anforderung | Lösung |
|---|---|
| Kein GUI, kein Tk | `smemo_setup` (Fragen auf der Konsole oder `setup.json`) |
| Kein Python/git auf dem Ziel | Installer-Image bringt beides mit (`Dockerfile.installer`) |
| Kein `build` auf dem Ziel? | Der Daemon baut das api-Image aus dem geklonten Kontext |
| „Daten wie ein Paket“ | benannte Volumes statt Bind-Mounts (`docker-compose.yml`) |

Der Installer spricht den Docker-Daemon des Hosts über den eingebundenen Socket
an („Docker-out-of-Docker“). Dadurch gibt es **keine Bind-Mount-Pfadprobleme**:
`docker-compose.yml` verwendet ausschließlich benannte Volumes.

## 2. Installation

```bash
./setup.sh                  # Linux/macOS: Image bauen + starten
SMEMO_UPDATE=1 ./setup.sh   # vorhandene Installation aktualisieren
```

```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1
```

> **Voraussetzung – Docker + Compose:** Auf Linux `docker.io` + `docker-compose-v2`
> bzw. `docker-ce` + `docker-compose-plugin` installieren (offizielles Repo:
> <https://docs.docker.com/engine/install/>), dann `sudo systemctl enable --now docker`.
> Windows/macOS: Docker Desktop – <https://docs.docker.com/desktop/>.
> Details: Abschnitt „Docker & Docker Compose installieren (Linux)“ in der README.

> **`.env`:** `SMEMO_API_TOKEN` ist **Pflicht** (Zugangs-Token, z. B.
> `openssl rand -hex 32`); `SMEMO_ADMIN_INITIAL_PASSWORD` ist **optional**. Ist es
> leer, erzeugt das Backend ein zufälliges Startpasswort und legt es im
> Daten-Volume als `initial-admin-password.txt` (0600) ab – der Pfad steht im
> Startlog. Der Standard-Login `admin`/`admin` gilt nur mit
> `SMEMO_ALLOW_DEFAULT_ADMIN=true` (nicht empfohlen).

Direkt mit Docker (ohne Repo-Kopie auf dem Host):

```bash
docker build -f Dockerfile.installer -t smemo/installer \
  https://github.com/smemo-app/smemo-docker.git#main
docker run --rm -it \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v smemo-install:/install \
  smemo/installer
```

> **Privates Projekt-Repo:** `-e SMEMO_GIT_TOKEN=<GitHub-PAT>` ergänzen, sonst
> schlägt der Clone des Projekts im Installer fehl.

Windows: `-v //var/run/docker.sock:/var/run/docker.sock`.

## 3. Einrichtung ohne Fenster

Der Dialog stellt dieselben Fragen wie der Launcher-Assistent (nur Text):

| Frage | Wirkung in der `.env` |
|---|---|
| Port | `SMEMO_PORT` (Host-Port der Oberfläche) |
| Betriebsart 1/2 | `SMEMO_LAN_BIND`, `SMEMO_PUBLIC_ORIGIN`, `SMEMO_ALLOWED_HOSTS`, `SMEMO_COOKIE_SECURE`, `SMEMO_HSTS_SECONDS` |
| Whisper-Modell | `SMEMO_WHISPER_MODEL=/models/whisper/<größe>` |
| KI-Auswertung j/n | `SMEMO_OLLAMA_MODEL`, `SMEMO_LLM_BACKEND` (`ollama` bzw. `mock`) |
| Datenbank | `SMEMO_DB_ENGINE`/`_HOST`/`_PORT`/`_NAME`/`_USER`/`_PASSWORD` |
| Admin-Startpasswort | `SMEMO_ADMIN_INITIAL_PASSWORD` (leer = zufällig, Datei im Daten-Volume) |

Zusätzlich immer: `SMEMO_API_TOKEN` (zufällig, 48 Zeichen),
`SMEMO_OLLAMA_URL=http://ollama:11434`.

Unbeaufsichtigt (Server/CI):

```bash
docker run --rm -i \
  -v /var/run/docker.sock:/var/run/docker.sock -v smemo-install:/install \
  -e SMEMO_YES=1 -e SMEMO_PORT=8080 -e SMEMO_WHISPER_MODEL=small \
  -e SMEMO_LLM_MODEL=llama3.1:8b -e SMEMO_DB_ENGINE=sqlite \
  smemo/installer
```

Mit Datei: `SMEMO_SETUP_CONFIG=/install/setup.json` (Schema:
`python -m smemo_setup --print-example`).

## 4. Was danach läuft

```bash
cd /install/smemo
docker compose ps
docker compose logs -f api
docker compose down            # Daten bleiben
docker compose down -v         # Volumes löschen
```

* Oberfläche `http://127.0.0.1:<Port>` → **Zugangs-Token** (aus `.env`), dann
  `admin` + Startpasswort.
* `SMEMO_BREAK_GLASS` bleibt lokal `true` (Token gilt als Admin-Break-Glass für
  CLI, Aufnahme-Client und App). Im LAN-Modus setzt das Setup `false` – dort
  zählt nur die Benutzeranmeldung.
* Daten: Volumes `smemo-headless_data`, `smemo-headless_models`,
  `smemo-headless_ollama-models` (Details und Backup: `README.md`).

### Steuern ohne Compose-Merken

Im Installer-Container liegt `control.py` unter `/opt/smemo` und im geklonten
Projekt unter `/install/smemo/control.py`:

```bash
python control.py status
python control.py start
python control.py stop
python control.py restart
python control.py diagnose
python control.py logs -f
python control.py down
```

Auf dem Host mit Installer-Image (Docker-Socket nötig):

```bash
docker run --rm -it \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v smemo-install:/install \
  --entrypoint python smemo/installer:local \
  /opt/smemo/control.py status
```

`stop` hält an (Daten bleiben), `down` entfernt Container/Netz (Volumes bleiben),
`down --volumes --yes` löscht auch Daten und Modelle. Das Skript funktioniert
nicht im API-Container (kein Docker-Socket).

### Modelle nachladen (z. B. nach `SMEMO_SKIP_MODELS=1`)

Der Modell-Job läuft mit `read_only: true`; **`/app` ist schreibgeschützt**.
Downloads müssen deshalb ausdrücklich in das beschreibbare Volume `/models`
gehen:

```bash
cd /install/smemo
docker compose --profile setup run --rm models \
  python -m app.tools.fetch_models --dir /models/sherpa
docker compose --profile setup run --rm models \
  python -m app.tools.fetch_whisper --dir /models/whisper/small
docker compose exec -T ollama ollama pull llama3.1:8b   # falls LLM gewünscht
```

> Fehler `OSError: [Errno 30] Read-only file system: 'models'` bedeutet, dass ein
> Aufruf ohne `--dir` lief. Die Skripte nutzen im Container alternativ
> `SMEMO_DIARIZATION_MODEL_DIR` bzw. `SMEMO_WHISPER_MODEL` aus der Umgebung.

### `PermissionError: /config/.env`

Der API-Container läuft als UID/GID `10001` und muss `config/.env` lesen können.
Ältere Stände haben die Datei per `sudo` als `root` (oder als `10001`) hinterlassen
– dann scheitert entweder der Containerstart oder ein späterer `setup.py`-Lauf
ohne `sudo`.

`python setup.py` prüft die Rechte **vor** dem Schreiben und nennt Besitzer,
Modus und den passenden `chown`-Befehl, z. B.:

```bash
sudo chown -R smsmo: /home/smsmo/smemo-docker/config
```

Aktuelles Verhalten:

* `.env` (mit Secrets): `0600`, Eigentümer = aufrufender Benutzer
* `config/.env` (ohne Secrets): `0644`, damit UID 10001 sie lesen kann
* als root: Dateien gehören dem Eigentümer des Projektordners (unter `sudo`
  `$SUDO_USER`) – ein späterer Lauf ohne `sudo` funktioniert also weiterhin;
  gehört der Ordner selbst root, erhält `config/.env` `10001:10001` mit `0640`

Rechte prüfen und die API neu starten:

```bash
ls -l .env config/.env
docker compose up -d --force-recreate --wait api
```

## 5. Tests und Prüfungen

```bash
python -m pytest tests -q                            # Werte, .env, Dialog
python -m smemo_setup --print-example                # Beispiel setup.json
python -m smemo_setup --dry-run --yes --root <ordner>  # zeigt nur geplante Werte
docker compose config -q                             # Compose gültig?
```

## 6. Grenzen (bewusst offen)

* **Internet** ist beim Installieren nötig: GitHub (Projekt-Klon), Docker Hub
  (Basis-Images), PyPI (Build), Modell-Downloads. Privates Repo →
  `SMEMO_GIT_TOKEN`.
* **LAN/TLS** ist vorbereitet: `certs` und `caddy-conf` müssen im Volume liegen
  (Launcher-Assistent des Projekts oder `python -m app.certificates` im
  api-Image); erst dann `--profile lan` starten.
* **Datenbank**: Auswahl wird gespeichert, aktiv bleibt **SQLite**
  (Server-Datenbanken sind im Projekt vorbereitet).
* **Plattform**: Images sind an die Architektur gebunden (`linux/amd64` bzw.
  `arm64`).
* **Socket = Root-Rechte**: nur auf eigenen Maschinen einsetzen.
* **Projekt getrennt**: Der Launcher-Betrieb ist nicht Teil dieses Repos –
  dafür `smemo-app/smemo-server` mit `smemo.pyw` verwenden.

