#!/bin/sh
# Smemo-Installer (headless): Projekt klonen, .env einrichten, Image bauen, starten.
#
# Läuft IM Container und spricht den Docker-Daemon des Hosts über den
# eingebundenen Socket an. Auf dem Zielrechner wird nur Docker benötigt.
#
#   docker run --rm -it \
#     -v /var/run/docker.sock:/var/run/docker.sock \
#     -v smemo-install:/install smemo/installer
#
# Steuerung über Umgebungsvariablen (-e NAME=WERT):
#   SMEMO_REPO, SMEMO_REF (Branch/Tag), SMEMO_SRC (/install/smemo)
#   SMEMO_YES=1 (keine Fragen), SMEMO_UPDATE=1 (bestehende Installation aktualisieren)
#   SMEMO_SETUP_CONFIG=/install/setup.json (Werte aus Datei)
#   SMEMO_PORT, SMEMO_WHISPER_MODEL, SMEMO_LLM_MODEL, SMEMO_DB_ENGINE,
#   SMEMO_ADMIN_PASSWORD, SMEMO_LAN=1, SMEMO_HOSTNAME, SMEMO_TLS_PORT
#   SMEMO_SKIP_MODELS=1 (keine Modell-Downloads; später nachholbar)

set -eu

REPO="${SMEMO_REPO:-https://github.com/smemo-app/smemo-server.git}"
REF="${SMEMO_REF:-main}"
SRC="${SMEMO_SRC:-/install/smemo}"
COMPOSE="docker-compose.yml"
IMAGE="${SMEMO_API_IMAGE:-smemo/api:headless}"

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s ==\n' "$*"; }
warn() { printf '[!!] %s\n' "$*" >&2; }
die() { printf '[xx] %s\n' "$*" >&2; exit 1; }

# Wert aus der .env lesen (letzte Zuweisung gewinnt).
env_value() {
  [ -f "$2" ] || return 0
  sed -n "s/^$1=//p" "$2" | tail -n 1
}

step "Docker prüfen"
if ! docker info >/dev/null 2>&1; then
  die "Kein Zugriff auf den Docker-Daemon. Aufruf mit -v /var/run/docker.sock:/var/run/docker.sock (Windows: -v //var/run/docker.sock:/var/run/docker.sock)."
fi
say "[ok] $(docker version --format 'Docker {{.Server.Version}}' 2>/dev/null || echo Docker)"
docker compose version >/dev/null 2>&1 || die "Docker Compose (Plugin) fehlt im Installer-Image."

# Privates Projekt-Repo: optionalen GitHub-Token für den Clone verwenden.
# (SMEMO_GIT_TOKEN = Personal Access Token mit Lese-Recht; ohne Token muss das
#  Repo öffentlich sein oder SMEMO_REPO bereits Zugangsdaten enthalten.)
clone_url() {
  if [ -n "${SMEMO_GIT_TOKEN:-}" ]; then
    case "$REPO" in
      https://github.com/*)
        printf 'https://x-access-token:%s@github.com/%s' "$SMEMO_GIT_TOKEN" "${REPO#https://github.com/}"
        return 0
        ;;
    esac
  fi
  printf '%s' "$REPO"
}

step "Quellcode"
URL="$(clone_url)"
mkdir -p "$(dirname "$SRC")"
if [ -d "$SRC/.git" ]; then
  say "Aktualisiere $SRC auf $REF"
  git -C "$SRC" remote set-url origin "$URL" >/dev/null 2>&1 || true
  git -C "$SRC" fetch --depth 1 origin "$REF" \
    || die "git fetch fehlgeschlagen. Privates Repo? Dann -e SMEMO_GIT_TOKEN=<GitHub-PAT> setzen (Internet/Proxy prüfen)."
  git -C "$SRC" reset --hard FETCH_HEAD >/dev/null || die "git reset fehlgeschlagen."
else
  say "Klonen: $REPO ($REF)"
  git clone --depth 1 --branch "$REF" "$URL" "$SRC" \
    || die "git clone fehlgeschlagen. Privates Repo? Dann -e SMEMO_GIT_TOKEN=<GitHub-PAT> setzen (Internet/Proxy prüfen)."
fi
cd "$SRC"
say "[ok] Stand: $(git log -1 --format='%h %s')"

step "Installer-Dateien"
cp /opt/smemo/docker-compose.yml "$SRC/$COMPOSE" \
  || die "Compose-Datei konnte nicht nach $SRC kopiert werden."
cp /opt/smemo/control.py "$SRC/control.py" \
  || die "Steuerungsskript konnte nicht nach $SRC kopiert werden."
[ -f "$SRC/$COMPOSE" ] || die "$COMPOSE fehlt in $SRC."
say "[ok] $SRC/$COMPOSE"
say "[ok] $SRC/control.py (start/stop/restart/status/logs/down)"

step "Einrichten (headless)"
set -- --root "$SRC"
if [ -n "${SMEMO_SETUP_CONFIG:-}" ]; then
  [ -f "$SMEMO_SETUP_CONFIG" ] || die "SMEMO_SETUP_CONFIG nicht gefunden: $SMEMO_SETUP_CONFIG"
  set -- "$@" --config "$SMEMO_SETUP_CONFIG"
elif [ -f "$SRC/setup.json" ]; then
  say "Werte aus $SRC/setup.json"
  set -- "$@" --config "$SRC/setup.json"
fi
if [ "${SMEMO_YES:-0}" = "1" ] || [ "${SMEMO_UPDATE:-0}" = "1" ]; then
  set -- "$@" --yes
fi
[ -n "${SMEMO_PORT:-}" ] && set -- "$@" --port "$SMEMO_PORT"
[ -n "${SMEMO_WHISPER_MODEL:-}" ] && set -- "$@" --whisper "$SMEMO_WHISPER_MODEL"
[ -n "${SMEMO_LLM_MODEL:-}" ] && set -- "$@" --llm-model "$SMEMO_LLM_MODEL"
[ -n "${SMEMO_DB_ENGINE:-}" ] && set -- "$@" --db "$SMEMO_DB_ENGINE"
[ -n "${SMEMO_ADMIN_PASSWORD:-}" ] && set -- "$@" --admin-password "$SMEMO_ADMIN_PASSWORD"
[ "${SMEMO_LAN:-0}" = "1" ] && set -- "$@" --lan
[ -n "${SMEMO_HOSTNAME:-}" ] && set -- "$@" --hostname "$SMEMO_HOSTNAME"
[ -n "${SMEMO_TLS_PORT:-}" ] && set -- "$@" --tls-port "$SMEMO_TLS_PORT"
# Der Build-Context ist das geklonte backend/ – der Compose-Standard ../smemo
# gilt hier nicht, deshalb wird der Projektpfad nicht gesetzt.
python -m smemo_setup "$@"

PORT="$(env_value SMEMO_PORT "$SRC/.env")"
PORT="${PORT:-8080}"
TOKEN="$(env_value SMEMO_API_TOKEN "$SRC/.env")"
LLM_BACKEND="$(env_value SMEMO_LLM_BACKEND "$SRC/.env")"
LLM_BACKEND="${LLM_BACKEND:-ollama}"

step "Image bauen (api)"
# Kontext ist das geklonte backend/ – die Compose-CLI sendet ihn als Tar an den
# Host-Daemon (keine Pfadprobleme mit Docker-out-of-Docker).
docker build -t "$IMAGE" "$SRC/backend" \
  || die "Image-Build fehlgeschlagen (Internet/Proxy prüfen, danach erneut starten)."
if [ "${SMEMO_SKIP_MODELS:-0}" != "1" ]; then
  step "Modelle vorbereiten"
  docker compose up -d ollama || die "Ollama konnte nicht gestartet werden."
  say "Sprecher-Modelle (sherpa, ~35 MB)"
  # Wichtig: /app ist im Modell-Container schreibgeschützt (read_only). Der
  # Zielordner muss deshalb im beschreibbaren Volume /models liegen.
  docker compose --profile setup run --rm models \
    python -m app.tools.fetch_models --dir /models/sherpa \
    || die "Sprecher-Modelle konnten nicht geladen werden (Internet/Volume-Rechte prüfen)."
  say "Whisper small (~500 MB, geprüft)"
  docker compose --profile setup run --rm models \
    python -m app.tools.fetch_whisper --dir /models/whisper/small \
    || die "Whisper-Modell konnte nicht geladen werden (Internet/Volume-Rechte prüfen)."
  if [ "$LLM_BACKEND" = "ollama" ]; then
    MODEL="$(env_value SMEMO_OLLAMA_MODEL "$SRC/.env")"
    MODEL="${MODEL:-llama3.1:8b}"
    say "LLM nach Ollama laden: $MODEL (mehrere GB)"
    docker compose exec -T ollama ollama pull "$MODEL" \
      || warn "$MODEL konnte nicht geladen werden - die KI-Auswertung laeuft bis dahin ohne Modell."
  else
    say "[ok] Keine lokale KI-Auswertung gewaehlt - kein LLM-Download."
  fi
else
  warn "SMEMO_SKIP_MODELS=1 - Modelle werden nicht geladen (Nachholen siehe README)."
fi

step "Start"
if [ "${SMEMO_LAN:-0}" = "1" ]; then
  warn "LAN/TLS: Zertifikate muessen im Volume liegen - siehe docs/HEADLESS.md."
fi
docker compose up -d --wait \
  || die "Start fehlgeschlagen: docker compose logs api"

step "Fertig"
if [ -n "$TOKEN" ]; then
  say "Oberflaeche:    http://127.0.0.1:$PORT"
  say "Benutzer:       admin"
  say "Zugangs-Token:  $TOKEN"
  if [ -n "$(env_value SMEMO_ADMIN_INITIAL_PASSWORD "$SRC/.env")" ]; then
    say "Startpasswort:  aus dem Setup (SMEMO_ADMIN_INITIAL_PASSWORD)"
  else
    say "Startpasswort:  zufaellig erzeugt - initial-admin-password.txt im Daten-Volume"
  fi
else
  warn "Kein Zugangs-Token in der .env gefunden - bitte pruefen: $SRC/.env"
fi
say "Logs:           docker compose logs -f api"
say "Steuerung:      python control.py status|stop|restart"
say "Stoppen:        python control.py stop   (Daten bleiben)"
say "Aktualisieren:  docker run ... -e SMEMO_UPDATE=1 smemo/installer"
say ""
say "Wichtig: <data>/keys/master.key getrennt sichern - ohne sie sind"
say "         verschluesselte Aufnahmen spaeter nicht mehr lesbar."
say "         Ablage: docker volume inspect smemo-headless_data"

