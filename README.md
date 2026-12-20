# Smemo – Docker-Betrieb (headless)

Dieses Repository enthält **ausschließlich den Docker-Betrieb** von Smemo:
das api-Image, die Compose-Datei und den Installer-Container. Der Server selbst
(Backend, Web-UI, Launcher, Ollama) liegt im Repository
[`smemo-app/smemo-server`](https://github.com/smemo-app/smemo-server); der
Aufnahme-Client in `smemo-client` und die mobile App in `smemo-mobile`.

> Kurz: **Server = `smemo-server`**, **Container-Betrieb = dieses Repo**. Der
> Image-Build **klont das Server-Repo selbst** – jedes Image ist eigenständig.
> Solange das Repo privat ist, wird `SMEMO_GIT_TOKEN` benötigt; nach dem
> Öffentlich-Machen genügt der Clone ohne Token.

## Was hier liegt

| Datei/Ordner | Zweck |
|---|---|
| `Dockerfile` | api-Image; klont `smemo-server@SMEMO_REF` im Build |
| `docker-compose.yml` | `api` + `ollama` (+ `caddy` im Profil `lan`), benannte Volumes |
| `Dockerfile.installer` | Installer-Container (Python + git + Docker-CLI) |
| `install/entrypoint.sh` | Ablauf des Installers: klonen → `.env` → bauen → starten |
| `setup.sh` / `setup.ps1` | Host-Wrapper: Installer-Image bauen und starten |
| `smemo_setup/` | Einrichtung ohne Fenster (`.env` schreiben, `setup.json`, CLI) |
| `tests/` | Tests für `smemo_setup` (pytest) |
| `.env.example` | Vorlage aller `SMEMO_*`-Werte |
| `docs/HEADLESS.md` | Ausführlicher Ablauf, Volumes, Backup, Grenzen |

## Voraussetzungen

* Docker Engine/Desktop mit Compose-Plugin (Linux-Container) – siehe
  [Docker & Docker Compose installieren](#docker--docker-compose-installieren-linux)
* Internet beim Bauen und Installieren (GitHub, Docker Hub, PyPI, Modelle)
* Architektur passend zur Zielmaschine (`linux/amd64` bzw. `arm64`)

## Docker & Docker Compose installieren (Linux)

Smemo benötigt **Docker Engine** mit dem **Compose-Plugin** (`docker compose`).
Auf einem Linux-Server/PC genügt je nach Distribution:

**Debian / Ubuntu**
```bash
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-v2
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"     # danach einmal neu anmelden (oder: newgrp docker)
```

**Fedora / RHEL**
```bash
sudo dnf install -y docker docker-compose-plugin
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```

**Arch Linux**
```bash
sudo pacman -S --needed docker docker-compose
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```

Fehlt `docker-compose-v2` / `docker-compose-plugin` im Paket-Repository, das
**offizielle Docker-Repository** einrichten: <https://docs.docker.com/engine/install/>
– es bringt `docker compose` als Plugin mit.

Prüfen, ob alles bereit ist:

```bash
docker --version
docker compose version
```

**Windows / macOS:** Docker Desktop installieren –
<https://docs.docker.com/desktop/> (unter Windows „Linux-Container“ verwenden).

## Schnellstart: Setup-Assistent (CLI)

`python setup.py` **ohne Argumente** startet den Dialog und fragt zuerst die
Betriebsart (nur lokal oder LAN/Netz) und danach, ob TLS verwendet wird. Danach
folgen Token, Admin-Passwort, Zertifikat (lokal/Let's Encrypt/eigenes) und die
weiteren Einstellungen. Ohne Konsole bricht das Setup mit einem Hinweis ab –
unbeaufsichtigt ist `--yes` gedacht.

Direkt startbar sind mehrere Varianten (ohne Rückfragen, Werte aus `.env`):

| Aufruf | Betriebsart |
|---|---|
| `python setup.py --mode local` | nur Loopback (`127.0.0.1`) |
| `python setup.py --mode lan-http` / `--lan --no-tls` | LAN **ohne** TLS (HTTP, nur Test/Debug) |
| `python setup.py --mode lan` / `--lan` / `--mode lan-tls` | LAN **mit** TLS (Caddy, Standard) |

`--tls`/`--no-tls` schalten die Verschlüsselung im LAN direkt; `--mode` kennt
zusätzlich die Schreibweisen `lan-tls` und `lan+tls`. Das Setup schreibt zwei
Dateien:

* `.env` – Compose-Werte inkl. Zugangsdaten (nur für den Eigentümer lesbar)
* `config/.env` – App-Einstellungen ohne Secrets (im Container lesbar)

Beide Dateien werden atomar geschrieben; vor Änderungen legt das Setup eine
Sicherung als `<datei>.bak` an, eigene Kommentare in der `.env` bleiben erhalten.
Die Sicherung enthält ebenfalls Zugangsdaten (Modus 0600) und kann nach
erfolgreicher Prüfung gelöscht werden. Zertifikate werden im
`smemo/api:headless`-Image erzeugt. Ein vorhandenes Zertifikat prüft das Setup
(Passung zum Schlüssel, Ablauf, SAN) und kopiert es nach `certs/server.crt` +
`certs/server.key`. Sind in `certs/` bereits Zertifikate vorhanden, fragt das
Setup vor dem Erzeugen bzw. Überschreiben nach (Standard: **nicht** überschreiben).
Ohne Konsole bleiben vorhandene Zertifikate erhalten; `--force-certs` erzwingt
ein Neuausstellen.

Neu: Das Setup fragt zusätzlich **„Autostart beim Hochfahren/Anmelden“** ab
(`--service`/`--no-service`). Damit richtet es einen Dienst ein, der Smemo ohne
Terminal startet – Windows: Aufgabe in der Aufgabenplanung (bei Anmeldung,
startet Docker Desktop bei Bedarf), Linux: systemd-Unit (`smemo.service`,
systemd vorhanden), macOS: LaunchAgent. Die erzeugten Dateien liegen unter
`service/` (gitignored); Details und Log: siehe „Autostart einrichten“ unten.
Im **Installer-Container** ist das nicht möglich (Host-Dienst) – dort auf dem
Host `python control.py service install` ausführen.

```bash
python setup.py                 # Dialog: lokal/LAN, TLS, Autostart
python setup.py --lan           # direkt: LAN mit TLS
python setup.py --lan --service # LAN mit TLS + Autostart beim Hochfahren/Anmelden
python setup.py --lan --no-tls  # direkt: LAN ohne TLS (nur Debug)
python setup.py --check         # Umgebung/Rechte prüfen (schreibt nichts)
python setup.py --dry-run       # geplante Werte anzeigen (Secrets maskiert)
python setup.py --yes --mode local --port 8080
python setup.py --yes --mode lan --host smemo.lan --ip 192.168.1.20 --cert local
python setup.py --mode lan --cert custom \
  --cert-file /etc/ssl/fullchain.pem --key-file /etc/ssl/privkey.pem
# LAN/TLS starten:
python control.py start --lan
# LAN ohne TLS (nur Debug) bzw. nur lokal:
python control.py start --lan-http
python control.py start --local
```

### Hardware: CPU oder GPU

Die Transkription läuft über faster-whisper (CTranslate2). GPU (NVIDIA/CUDA) ist
optional und wird **nur angeboten, wenn `nvidia-smi` auf dem Host eine GPU
meldet**:

```bash
python setup.py --gpu      # GPU nutzen (int8 -> float16)
python setup.py --cpu      # CPU (int8, Standard)
python control.py start --gpu      # Start mit GPU (nur dieser Lauf)
python control.py start --cpu      # Start mit CPU (nur dieser Lauf)
python control.py hardware --gpu   # dauerhaft auf GPU umstellen (.env)
python control.py hardware --cpu   # dauerhaft auf CPU umstellen (.env)
python control.py hardware         # erkannte + gespeicherte Hardware anzeigen
```

`--gpu`/`--cpu` an `start`/`update` gelten nur für den jeweiligen Lauf.
**Dauerhaft** umstellen: `control.py hardware --gpu|--cpu` oder im Menü
**„Hardware umstellen (CPU/GPU)“**. Dabei werden `SMEMO_GPU`,
`SMEMO_WHISPER_DEVICE` und `SMEMO_WHISPER_COMPUTE_TYPE` in der `.env`
aktualisiert (Kommentare bleiben, vorher entsteht `.env.bak`); ein anschließendes
`control.py update --yes` baut das passende Image.

* GPU: `setup.py`/`control.py` binden automatisch `docker-compose.gpu.yml` ein
  (GPU-Reservation für `api` + `ollama`); das api-Image wird mit
  `SMEMO_CUDA=1` gebaut (cuBLAS/cuDNN für CTranslate2, ca. +1 GB).
* Voraussetzungen: NVIDIA-Treiber; Linux: `nvidia-container-toolkit`,
  Windows: Docker Desktop (WSL2) mit GPU-Support. AMD-GPUs werden erkannt,
  aber nicht beschleunigt (offizielle faster-whisper/CTranslate2-Wheels ohne
  ROCm) – Smemo startet dann auf der CPU.
* `start`/`update` prüfen vor dem Start **Treiber und Docker-Runtime**
  (`docker info`, Runtime `nvidia`). Fehlt das Container Toolkit, meldet
  `control.py` die Ursache und startet automatisch auf CPU (int8); der
  GPU-Wunsch bleibt in der `.env` gespeichert. `control.py hardware` und
  `control.py diagnose` zeigen den vollständigen Prüfbericht.
* Typischer Docker-Fehler `could not select device driver "nvidia" with
  capabilities: [[gpu]]` – Treiber ist da, aber die Docker-Runtime fehlt:
  ```bash
  # Debian/Ubuntu (Fedora/RHEL: dnf install nvidia-container-toolkit)
  sudo apt-get install -y nvidia-container-toolkit
  sudo nvidia-ctk runtime configure --runtime=docker
  sudo systemctl restart docker
  docker run --rm --gpus all hello-world   # muss erfolgreich sein
  ```
  Windows: Docker Desktop aktualisieren, WSL2-Backend + WSL-Integration
  aktivieren, `wsl --update`, Docker Desktop neu starten. macOS wird nicht
  unterstützt; AMD läuft ohne GPU-Beschleunigung auf der CPU.
* Die Wahl steht in `.env`/`config/config.json` (`SMEMO_GPU`,
  `SMEMO_WHISPER_DEVICE`, `SMEMO_WHISPER_COMPUTE_TYPE`) und bleibt beim
  Autostart erhalten (`control.py service install` übernimmt sie und schreibt
  sie zusätzlich in die `.env`).
* Ist CUDA zur Laufzeit doch nicht nutzbar, fällt die Engine automatisch auf
  CPU/int8 zurück (Warnung im Log/Logs-Tab). Die Weboberfläche zeigt unter
  **Einstellungen** „Transkription läuft auf: …“ inklusive CUDA-Verfügbarkeit.

Bei Let's Encrypt schreibt das Setup zusätzlich `docker-compose.acme.yml`
(veröffentlicht Port 80 für die HTTP-01-Prüfung); Start dann mit
`-f docker-compose.acme.yml` (siehe Ausgabe am Ende).

Schreibfehler (z. B. `config/.env` gehört `root`) meldet das Setup **vor** dem
Schreiben mit Besitzer/Rechten und dem passenden `chown`-Befehl. Wird das Setup
per `sudo` ausgeführt, gehören die Dateien danach dem aufrufenden Benutzer –
ein späterer Lauf ohne `sudo` funktioniert also weiterhin.

`config/config.json` ist versioniert (Feineinstellungen); `config/.env`,
`.env.bak`, `certs/`/`caddy/` sind **lokal** (gitignored, keine Secrets committen).

## Weg 1 – Image direkt bauen und starten

Voraussetzung: `SMEMO_GIT_TOKEN` in der `.env` – nur solange das Projekt-Repo
privat ist. Nach dem Öffentlich-Machen genügt `cp .env.example .env`.

In der `.env` **muss** mindestens der Zugangs-Token gesetzt sein; optional lässt
sich das Startpasswort des `admin`-Kontos vorgeben:

| Variable | Pflicht | Bedeutung |
|---|---|---|
| `SMEMO_API_TOKEN` | **ja** | Zugangs-Token (Pre-Secret). Ohne Wert startet die API nicht. Erzeugen: `openssl rand -hex 32` |
| `SMEMO_ADMIN_INITIAL_PASSWORD` | optional | Startpasswort für `admin` (nur bei neuer, leerer Datenbank). Leer = zufälliges Passwort im Daten-Volume (`initial-admin-password.txt`, 0600); `SMEMO_ALLOW_DEFAULT_ADMIN=true` erlaubt bewusst `admin`/`admin` |

```bash
cp .env.example .env
# SMEMO_API_TOKEN auf einen Zufallswert setzen (Pflicht), z. B.:
#   SMEMO_API_TOKEN=$(openssl rand -hex 32)
# optional: SMEMO_ADMIN_INITIAL_PASSWORD=<Startpasswort>
docker compose up -d --build --wait
```

Modell-Download (einmalig, Profil `setup`):

```bash
docker compose --profile setup run --rm models
docker compose exec -T ollama ollama pull llama3.1:8b
```

Oberfläche: `http://127.0.0.1:8080` → zuerst **Zugangs-Token** (aus `.env`),
dann `admin` + Startpasswort. Mit demselben Zugangs-Token lässt sich auf der
Anmeldeseite auch ein eigenes **Konto erstellen** (`SMEMO_ALLOW_REGISTRATION`).

Alternativ nur das Image bauen (ohne Compose):

```bash
docker build -t smemo/api:headless .
# privates Repo (bis es öffentlich ist):
docker build -t smemo/api:headless --build-arg SMEMO_GIT_TOKEN=ghp_... .
# neuester Projektstand ohne Cache:
docker build -t smemo/api:headless --no-cache .
```

## Modelle & Hardware (RAM/VRAM)

In der `.env` wählst du zwei Modelle:

* **Spracherkennung (Whisper):** `SMEMO_WHISPER_MODEL=/models/whisper/<größe>`
* **KI-Auswertung (lokales LLM über Ollama):** `SMEMO_OLLAMA_MODEL=<ollama-tag>`

Der Launcher (Repo `smemo-server`) ermittelt CPU/RAM/GPU automatisch und schlägt
passende Modelle vor. Die folgende Übersicht erlaubt dieselbe Entscheidung auch
headless. Alle Werte sind **Richtwerte** (Whisper als `int8` auf CPU bzw.
`float16`/`int8_float16` auf NVIDIA-GPU).

### Spracherkennung – Whisper (faster-whisper)

| Modell | Download | RAM (CPU) | VRAM (GPU) | Tempo / Genauigkeit |
|---|---|---|---|---|
| `tiny` | ~0,1 GB | ~1 GB | ~1 GB | sehr schnell, geringe Genauigkeit |
| `base` | ~0,2 GB | ~1 GB | ~1 GB | schnell, einfach |
| `small` | ~0,5 GB | ~2 GB | ~2 GB | guter Kompromiss (**Standard**) |
| `medium` | ~1,5 GB | ~4–5 GB | ~4–5 GB | genauer, langsamer |
| `large-v3` | ~3 GB | ~8–10 GB | ~6–10 GB | beste Genauigkeit, viel Speicher |

**Empfehlung des Launchers** – GPU (NVIDIA, ≥ 4 GB VRAM): `≥10 GB VRAM → large-v3`,
`≥6 GB → medium`, sonst `small`. Ohne GPU nach RAM: `≥32 GB → medium`,
`≥16 GB → small`, `≥8 GB → base`, sonst `tiny`.

### KI-Auswertung – Ollama (lokales LLM)

| Modell | RAM/VRAM (Q4) | Einsatz |
|---|---|---|
| `llama3.2:1b` | ~2 GB | schwache Hardware (< 8 GB RAM) |
| `llama3.2:3b` | ~4 GB | ~8 GB RAM |
| `llama3.1:8b` | ~6–8 GB | ≥ 16 GB RAM (**Standard**) |
| größere Modelle (z. B. 70B) | ≥ 40 GB | nur starke GPU / Server |

> Für die Auswertung von Transkripten genügt meist `llama3.1:8b`. Modelle werden
> einmalig geladen: `docker compose --profile setup run --rm models` bzw.
> `docker compose exec -T ollama ollama pull <tag>`.
>
> Der Ollama-Container lädt standardmäßig **nur ein Modell und verarbeitet eine
> Anfrage gleichzeitig** (`OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`),
> damit 8B-Modelle auf Hosts mit 16 GB RAM nicht vom OOM-Killer beendet werden.
> Bei Bedarf in `.env` erhöhen. Erscheint `llama-server process has terminated:
> signal: killed`, ist der Speicher knapp: kleineres Modell
> (`SMEMO_OLLAMA_MODEL=llama3.2:3b`) und/oder `ollama_num_ctx` in `config.json`
> reduzieren (z. B. `4096`), mehr RAM/Swap bzw. Docker-Desktop-Speicher geben.
>
> Wird ein Download-Skript einzeln gestartet, immer `--dir /models/...` setzen:
> der Modell-Container hat `/app` schreibgeschützt (`read_only: true`), nur das
> Volume `/models` ist beschreibbar.

### Kurz-Faustregel: welche Hardware reicht?

| Hardware | Whisper | Ollama-LLM | Erfahrung |
|---|---|---|---|
| CPU, 8 GB RAM | `base` | `llama3.2:1b` | nutzbar, langsam |
| CPU, 16 GB RAM | `small` | `llama3.2:3b` | solide |
| CPU, 32 GB RAM | `medium` | `llama3.1:8b` | gut, ohne GPU |
| NVIDIA-GPU ≥ 6–8 GB VRAM | `medium`/`large-v3` | `llama3.1:8b` | schnell |

**Grafikbeschleunigung (optional):** Für Whisper/Ollama auf der GPU muss Docker
Zugriff auf die NVIDIA-GPU haben (NVIDIA Container Toolkit). Ohne GPU läuft alles
auf der CPU – langsamer, aber vollständig funktionsfähig.

## Weg 2 – Installer-Container (ohne Python/git auf dem Ziel)

**Linux/macOS**

```bash
./setup.sh                           # interaktiv (Fragen auf der Konsole)
./setup.sh -e SMEMO_YES=1            # ohne Rückfragen
SMEMO_UPDATE=1 ./setup.sh            # bestehende Installation aktualisieren
```

**Windows (PowerShell, Docker Desktop mit Linux-Containern)**

```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1
```

**Ohne lokale Kopie (nur Docker)**

```bash
docker build -f Dockerfile.installer -t smemo/installer https://github.com/smemo-app/smemo-docker.git#main
docker run --rm -it \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v smemo-install:/install \
  smemo/installer
```

> Windows: Socket als `//var/run/docker.sock:/var/run/docker.sock` schreiben.

Der Installer klont `smemo-server@main` nach `/install/smemo` (Volume `smemo-install`),
kopiert `docker-compose.yml` dorthin, schreibt die `.env`, baut das api-Image aus
dem geklonten `backend/` und startet die Dienste. Alle Daten liegen in benannten
Volumes – das Projekt-Verzeichnis dient nur dem Build.

### Start/Stop/Update mit `control.py`

Ohne Unterbefehl startet das Skript ein **Menü** (Konsole): Starten, Stoppen,
Neustart, Status, Logs, Update, Autostart, Hardware. Direkt geht alles auch per
Parameter:

```bash
python control.py                       # interaktives Menü
python control.py start                 # Betriebsart aus der .env
python control.py start --lan           # LAN + TLS (Caddy, TLS-Override)
python control.py start --lan-http      # LAN ohne TLS (nur Debug)
python control.py start --local         # nur Loopback
python control.py start --lan --build   # vorher Image bauen
python control.py hardware --gpu        # CPU/GPU dauerhaft in .env umstellen
python control.py stop | restart | status | diagnose | logs -f | down
```

Ohne `--mode` fragt `start` interaktiv nach der Betriebsart (1 lokal,
2 LAN ohne TLS, 3 LAN/TLS); der Vorschlag kommt aus der `.env`. `--mode`
kennt zusätzlich `lan-tls`/`lan+tls`, `--tls`/`--no-tls` schalten die
Verschlüsselung. Der Start setzt `SMEMO_BIND_ADDRESS` passend für den Lauf
(Loopback; `0.0.0.0` nur bei `lan-http`). LAN/TLS nutzt automatisch
`docker-compose.tls.yml` (und `docker-compose.acme.yml`, falls vorhanden)
plus Profil `lan`.

Im **Installer-Container** ist das Skript unter `/opt/smemo/control.py` verfügbar:

```bash
docker run --rm -it \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v smemo-install:/install \
  --entrypoint python smemo/installer:local \
  /opt/smemo/control.py status
```

`stop` hält die Container an (Daten bleiben); `down` entfernt sie (Volumes bleiben);
`down --volumes --yes` löscht zusätzlich alle Daten und Modelle. `start` zeigt bei
einem Fehlschlag automatisch die letzten API-Logs; `diagnose` prüft zusätzlich
`.env`/Token und zeigt Compose-Status + Logs. Das Skript läuft **nicht** im
normalen API-Container – der hat absichtlich keinen Docker-Socket.

### Autostart einrichten (Smemo läuft immer)

```bash
python control.py service install            # Betriebsart aus der .env
python control.py service install --mode lan # LAN/TLS beim Start
python control.py service status
python control.py service remove
```

* **Windows:** Aufgabe **„Smemo“** in der Aufgabenplanung (Trigger: bei
  Anmeldung, 20 s Verzögerung, kein Zeitlimit). `service/smemo-start.ps1`
  startet Docker Desktop (falls nötig) und danach Smemo; Ausgabe und Fehler
  stehen in `service/autostart.log`.
* **Linux (systemd):** `smemo.service` – systemweit als root, sonst als
  Benutzer-Unit unter `~/.config/systemd/user`; `enable --now` läuft direkt,
  `loginctl enable-linger` wird versucht (dauerhaft ohne Anmeldung).
* **macOS:** LaunchAgent `local.smemo.autostart` (RunAtLoad) mit
  `service/smemo-start.sh`; Docker Desktop wird bei Bedarf gestartet.
* Ohne Systemd (z. B. manche NAS/Container) oder im **Installer-Container** ist
  der Autostart nicht verfügbar – das Setup bzw. `control.py` meldet das klar.
  Die erzeugten Dateien liegen unter `service/` (gitignored).

> **Privates Projekt-Repo:** dem Installer einen GitHub-Token mit Lesezugriff
> mitgeben: `-e SMEMO_GIT_TOKEN=<PAT>` (oder `SMEMO_REPO` bereits mit
> Zugangsdaten). Ohne Token schlägt der Clone fehl.

## Einrichtungswerte

| Frage/Parameter | Wirkung in der `.env` |
|---|---|
| `--port` | `SMEMO_PORT` (Host-Port der Oberfläche) |
| `--lan` / `--local` | `SMEMO_LAN_BIND`, `SMEMO_PUBLIC_ORIGIN`, `SMEMO_ALLOWED_HOSTS`, `SMEMO_COOKIE_SECURE`, `SMEMO_HSTS_SECONDS` |
| `--whisper` | `SMEMO_WHISPER_MODEL=/models/whisper/<größe>` |
| `--llm-model` / `--without-llm` | `SMEMO_OLLAMA_MODEL`, `SMEMO_LLM_BACKEND` (`ollama` bzw. `mock`) |
| `--db` und `--db-*` | `SMEMO_DB_ENGINE`/`_HOST`/`_PORT`/`_NAME`/`_USER`/`_PASSWORD` |
| `--admin-password` | `SMEMO_ADMIN_INITIAL_PASSWORD` (leer = Backend erzeugt eins und legt es im Daten-Volume ab) |
| `--service` / `--no-service` | Autostart-Dienst (Windows-Aufgabe, systemd, launchd) – Dateien unter `service/` |

Zusätzlich immer: `SMEMO_API_TOKEN` (zufällig, 48 Zeichen),
`SMEMO_OLLAMA_URL=http://ollama:11434`.

Unbeaufsichtigt (Server/CI) – direkt mit Docker:

```bash
docker run --rm -i \
  -v /var/run/docker.sock:/var/run/docker.sock -v smemo-install:/install \
  -e SMEMO_YES=1 -e SMEMO_PORT=8080 -e SMEMO_WHISPER_MODEL=small \
  -e SMEMO_LLM_MODEL=llama3.1:8b -e SMEMO_DB_ENGINE=sqlite \
  smemo/installer
```

Mit Datei: `SMEMO_SETUP_CONFIG=/install/setup.json` (Schema:
`python -m smemo_setup --print-example`).

## LAN/TLS

`certs` und `caddy-conf` müssen im Volume liegen (Launcher-Setup-Assistent des
Projekts oder `python -m app.certificates` im api-Image). Danach:

```bash
docker compose --profile lan up -d --wait
# Oberfläche: https://smemo.lan:8443
```

**Zertifikate & Außenzugriff:** Standardmäßig kein Zugriff von außen (API/Ollama nur
Loopback). Für LAN/TLS `SMEMO_LAN_BIND=0.0.0.0`, `SMEMO_PUBLIC_HOST`,
`SMEMO_PUBLIC_ORIGIN`, `SMEMO_ALLOWED_HOSTS`, `SMEMO_COOKIE_SECURE=always` setzen.
Zertifikate erzeugt `python -m app.certificates --host <name> --ip <ip> --out certs`
(im api-Image) → `smemo-ca.crt/.cer`, `server.crt`/`server.key`, `smemo-server.pfx`
im `certs`-Volume. **Die CA auf den Geräten installieren** (Windows/Linux/macOS/
Android/iOS – Anleitung `certs/INSTALL.txt`). Ein **eigenes Zertifikat** (PEM, Kette)
als `certs/server.crt` + `certs/server.key` ins Volume legen (Name = `SMEMO_PUBLIC_HOST`);
ein öffentliches Zertifikat (z. B. Let's Encrypt) erspart die CA-Installation, braucht
aber eine öffentliche Domain.

**Zugriff per IP (ohne DNS-Namen):** Caddy bedient nur die Site-Adressen aus
`caddy/Caddyfile`, und Browser senden bei IP-Literalen kein SNI – ohne IP-Eintrag
bricht der TLS-Handshake ab („keine Antwort", keine Zertifikatswarnung).
`python setup.py` trägt die im Dialog genannten IPs automatisch als Site-Adressen
ein; das Zertifikat braucht die IP zusätzlich als SAN (`--ip`). Details:
[docs/TLS.md](docs/TLS.md) §3e.

Ausführliche Schritt-für-Schritt-Anleitung inkl. eigenem Zertifikat (openssl),
Compose-Override und CA-Installation je Gerät: **[docs/TLS.md](docs/TLS.md)**.

## Update

`python control.py update` hält die Container zuerst an, aktualisiert das
Compose-Repo und baut das Image neu – damit kommen auch Änderungen aus dem
Projekt-Repo (smemo-server) auf den neuesten Stand. Zusätzlich wird das
**Ollama-Image** auf den neuesten Stand gezogen (siehe unten). Danach werden die
Container standardmäßig wieder gestartet:

```bash
python control.py update                  # fragt vorher nach
python control.py update --yes            # unbeaufsichtigt (Cron/Task)
python control.py update --branch dev     # auf Branch "dev" wechseln (danach neu bauen)
python control.py update --ref v1.2.3     # bestimmte Projekt-Ref (Tag/Branch) bauen
python control.py update --no-pull        # nur neu bauen/starten
python control.py update --no-build       # nur neu starten
python control.py update --no-start       # anhalten + aktualisieren, nicht neu starten
python control.py update --no-ollama-pull # Ollama-Image nicht aktualisieren
```

Ablauf: `docker compose stop` (Container anhalten), dann das Compose-Repo
aktualisieren und – falls vorhanden – `/install/smemo` bzw. `SMEMO_SRC`;
anschließend `docker compose pull ollama` (neueste Ollama-Version) und der
Image-Build (Compose-Build mit `SMEMO_REF=<aktueller Branch>` und frischem
Git-Clone, bzw. lokales `backend/` im Installer), zuletzt `up -d
--force-recreate --wait`. Mit `--no-start` bleiben die Container nach dem Update
angehalten.

> **Ollama mit aktualisieren:** Da das Ollama-Image als `ollama/ollama:latest`
> läuft, würde Compose ein bereits vorhandenes Image beim Start **nicht** erneut
> ziehen – Ollama bliebe auf dem alten Stand. Das Update ruft deshalb explizit
> `docker compose pull ollama` auf (per `--no-ollama-pull` abschaltbar). Ist kein
> Netz verfügbar, ist das nicht fatal: Es wird dann das vorhandene Image
> verwendet. Eine feste Version pinnt man über
> `SMEMO_OLLAMA_IMAGE=ollama/ollama:<version>` in der `.env`.

**Lokale Änderungen brechen das Update nicht mehr ab.** Vor dem Aktualisieren
werden sie automatisch in einem `git stash` gesichert und der Arbeitsbaum
geleert; der Stash bleibt erhalten und lässt sich mit `git stash pop`
zurückholen. Mit `--branch <name>` wechselt das Repo zusätzlich auf diesen
Branch (verwerfend, ohne lokale Commits zu behalten); im Menü gibt es dafür
den Punkt **„Update auf anderen Branch"**. **Ignorierte Dateien
bleiben unangetastet** – dazu gehören `.env`, `config/.env`, `keys/`, `certs/`,
`data/`, `models/`, `service/`, `caddy/` sowie `setup.json` und
`docker-compose.override.yml` (siehe `.gitignore`). Zusätzlich werden die
geschützten Konfigdateien `config/config.json` und `config/.env` nach dem
Update wiederhergestellt, damit eigene Feineinstellungen bestehen bleiben.

> **Branch ⇄ Server-Ref:** Dieses Compose-Repo holt den Server-Code beim
> Image-Build per Git (`SMEMO_REF`). In diesem Branch ist der Standard-Ref auf
> `sst` gesetzt – wer hier auf `sst` steht und `docker compose up -d --build`
> (oder `python control.py update`) ausführt, baut damit automatisch
> `smemo-server@sst`. `control.py` nimmt ohnehin den **aktuellen Branch** dieses
> Repos als Ref. Ein anderer Server-Ref lässt sich per `SMEMO_REF=<branch|tag>`
> in der `.env` überschreiben.

Alternative ohne `control.py`:

```bash
# Variante Compose (Weg 1): Projekt neu bauen und Container neu starten
docker compose build --no-cachedocker compose up -d --wait

# Variante Installer (Weg 2)
SMEMO_UPDATE=1 ./setup.sh
```

## Backup

Alle Daten liegen in benannten Volumes des Compose-Projekts `smemo-headless`:

| Volume | Inhalt |
|---|---|
| `smemo-headless_data` | SQLite, Aufnahmen, Exporte, **`keys/master.key`** |
| `smemo-headless_models` | Whisper + Sprecher-Modelle |
| `smemo-headless_ollama-models` | Ollama-Modellcache |

```bash
docker run --rm -v smemo-headless_data:/data -v "$PWD":/backup alpine \
  tar czf /backup/smemo-data.tgz -C /data .
```

**`keys/master.key` getrennt sichern** – ohne diese Datei sind verschlüsselte
Aufnahmen und versiegelte DB-Texte später nicht mehr lesbar. Ebenso
**`keys/admin-kek.key`** getrennt aufbewahren (separater Krypto-Wrapper, u. a.
für den Altbestand/Offline-Recovery). Hinweis: Die API erlaubt **keinen**
rollenübergreifenden Admin-Zugriff – jedes Konto (auch Admins) sieht nur eigene
Daten. Zugriffe über den Krypto-Pfad werden im Audit-Log (`key_access_log`)
protokolliert. Beide Pfade lassen sich über
`SMEMO_MASTER_KEY_FILE`/`SMEMO_ADMIN_KEY_FILE` (z. B. Docker-Secrets)
überschreiben.

## Tests und Prüfungen

```bash
python -m pytest tests -q                            # smemo_setup (Werte, .env, Dialog)
python -m smemo_setup --print-example                # Beispiel setup.json
python -m smemo_setup --dry-run --yes --root <ordner>  # zeigt nur geplante Werte
docker compose config -q                             # Compose gültig?
```

## Grenzen

* **Socket-Zugriff = Root-Rechte.** Nur auf eigenen Rechnern nutzen. `setup.sh`
  und `setup.ps1` fragen vor dem Start ausdrücklich nach (unbeaufsichtigt:
  `SMEMO_YES=1`).
* **Internet nötig**: GitHub (Projekt-Klon), Docker Hub (Basis-Images),
  PyPI (Image-Build), Modell-Downloads. Das Projekt-Repo ist privat →
  `SMEMO_GIT_TOKEN` setzen, bis es öffentlich ist. Sicherer als Build-Arg:
  `docker build --secret id=git_token,src=.git-token`.
* **Datenbank**: Auswahl wird als `SMEMO_DB_*` gespeichert; aktiv bleibt
  **SQLite** (Server-Datenbanken sind im Projekt vorbereitet).
* **Plattform**: Images sind an die Architektur gebunden (`linux/amd64`/`arm64`).
* Der Launcher-Betrieb (Desktop) ist **nicht** Teil dieses Repositories – dafür
  das Projekt-Repository mit `smemo.pyw` verwenden.


## Lizenz

**Proprietär – alle Rechte vorbehalten.** Dieses Repository darf ohne vorherige
schriftliche Zustimmung des Rechteinhabers weder genutzt noch kopiert,
verändert, verbreitet oder weitergegeben werden. Einzelheiten:
[`LICENSE`](LICENSE).

Anfragen für eine Nutzung oder Lizenzierung richten Sie an den Repository-Eigentümer.

Der Rechteinhaber behält sich vor, **künftige Versionen** unter einer freien
Lizenz (z. B. Apache License 2.0) zu veröffentlichen. Für die vorliegende
Version gilt ausschließlich die proprietäre Lizenz.

