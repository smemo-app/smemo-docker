#!/usr/bin/env python3
"""Smemo Setup-Assistent (CLI) fuer den Docker-Betrieb.

Aufruf:
    python setup.py                      # fragt Betriebsart (lokal/LAN) und TLS
    python setup.py --lan                # direkt: LAN mit TLS (Caddy)
    python setup.py --lan --gpu          # direkt: LAN mit TLS auf NVIDIA-GPU
    python setup.py --lan --no-tls       # direkt: LAN ohne TLS (HTTP, nur Debug)
    python setup.py --lan-http           # wie --lan --no-tls
    python setup.py --check              # Umgebung pruefen, nichts schreiben
    python setup.py --dry-run            # geplante Werte anzeigen, nichts schreiben
    python setup.py --yes --mode local --port 8080
    python setup.py --yes --mode lan --host smemo.lan --ip 192.168.1.20 --cert local
    python setup.py --mode lan --cert custom \
        --cert-file /etc/ssl/fullchain.pem --key-file /etc/ssl/privkey.pem

Ohne Argumente fragt das Setup immer (eine Konsole vorausgesetzt). Direkt
startbar sind mehrere Varianten: ``--mode local`` (nur Loopback),
``--mode lan-http`` (LAN ohne TLS, nur Test/Debug) und ``--mode lan`` bzw.
``--mode lan-tls`` (LAN mit TLS). ``--tls``/``--no-tls`` schalten die
Verschluesselung im LAN direkt.

Das Skript schreibt zwei Dateien:

* ``.env``         - Compose-Werte inklusive Zugangsdaten (Modus 0600)
* ``config/.env``  - App-Einstellungen ohne Secrets (Modus 0644, im Container
  unter ``SMEMO_CONFIG_DIR=/config`` lesbar)

Zertifikate: lokale CA im ``smemo/api:headless``-Image, Let's Encrypt (ACME -
Caddy holt das Zertifikat selbst) oder ein vorhandenes Zertifikat, das geprueft
und nach ``certs/`` uebernommen wird. Details: ``docs/TLS.md``.

Exit-Codes: 0 = fertig, 1 = unvollstaendig, 2 = Konfigurationsfehler,
130 = abgebrochen (Strg+C / Strg+D).
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import os
import re
import secrets
import shlex
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if os.name == "posix":  # pragma: no cover - nur POSIX hat pwd/grp
    import grp
    import pwd

__version__ = "2.0.0"

ROOT = Path(__file__).resolve().parent
CERTS = ROOT / "certs"
CADDY = ROOT / "caddy"
CONFIG = ROOT / "config"

COMPOSE_FILE = "docker-compose.yml"
GPU_COMPOSE_FILE = "docker-compose.gpu.yml"
ACME_COMPOSE_FILE = "docker-compose.acme.yml"
IMAGE = "smemo/api:headless"

DEFAULT_PORT = 8080
DEFAULT_TLS_PORT = 8443
DEFAULT_HOST = "smemo.lan"
MIN_PASSWORD_LENGTH = 10
HSTS_ONE_YEAR = 31_536_000


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


#: UID/GID des API-Containers (config/.env muss fuer ihn lesbar sein).
CONTAINER_UID = _int_env("SMEMO_RUN_UID", 10001)
CONTAINER_GID = _int_env("SMEMO_RUN_GID", 10001)

_TOKEN_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
#: Betriebsarten im Dialog: zuerst LAN ja/nein, danach TLS ja/nein.
LOCAL_LABEL = "nur lokal (Loopback)"
LAN_LABEL = "LAN/Netz (fuer andere Geraete erreichbar)"
MODE_LABELS = (LOCAL_LABEL, LAN_LABEL)

#: Kurznamen der Betriebsarten (``--mode``). ``lan-tls``/``lan+tls`` sind
#: gleichbedeutend mit ``lan`` (LAN mit TLS); ``lan-http`` gibt die API
#: unverschluesselt im LAN frei (nur Test/Debug).
LOCAL_MODE = "local"
LAN_TLS_MODE = "lan"
LAN_HTTP_MODE = "lan-http"
CLI_MODES = (LOCAL_MODE, LAN_HTTP_MODE, LAN_TLS_MODE, "lan-tls", "lan+tls")
CERT_MODES = ("lokale CA (klassisch)", "Let's Encrypt (ACME)", "eigenes Zertifikat")

#: Werte, die Geheimnisse enthalten - nur in der Compose-``.env``, nie in
#: ``config/.env`` (das Backend liest sie aus der Umgebung bzw. Compose).
SECRET_KEYS = frozenset(
    {
        "SMEMO_API_TOKEN",
        "SMEMO_ADMIN_INITIAL_PASSWORD",
        "SMEMO_REMOTE_LLM_API_KEY",
        "SMEMO_GIT_TOKEN",
        "SMEMO_DB_PASSWORD",
    }
)

_COMPOSE_HEADER = """\
# =============================================================================
# Smemo - Docker-Konfiguration (erzeugt von setup.py)
#
# Diese Datei enthaelt Zugangsdaten und gehoert NICHT ins Repository
# (siehe .gitignore). Beim erneuten Setup werden bekannte Werte aktualisiert;
# eigene Kommentare und zusaetzliche Schluessel bleiben erhalten.
# ============================================================================="""

_CONFIG_HEADER = """\
# =============================================================================
# Smemo - App-Einstellungen (aus .env, ohne Zugangsdaten)
#
# Wird im Container aus SMEMO_CONFIG_DIR=/config gelesen. Echte
# Umgebungsvariablen haben Vorrang; Secrets stehen nur in der Compose-.env.
# ============================================================================="""


class SetupError(RuntimeError):
    """Fehler mit einer fuer Anwender verstaendlichen Meldung (kein Traceback)."""


class SetupAborted(SetupError):
    """Abbruch durch den Benutzer (Strg+C/Strg+D) - Dateien bleiben unveraendert."""


def info(message: str) -> None:
    print(f"[i] {message}")


def note(message: str) -> None:
    print(f"[ii] {message}")


def ok(message: str) -> None:
    print(f"[ok] {message}")


def warn(message: str) -> None:
    print(f"[!] {message}")


def error(message: str) -> None:
    prefix = "" if message.startswith("[xx]") else "[xx] "
    print(f"{prefix}{message}", file=sys.stderr)


def heading(title: str) -> None:
    print(f"\n== {title} ==")


def _line_buffered_console() -> None:
    """Ausgabe zeilenweise puffern - sonst erscheinen [xx]-Meldungen vor dem Banner."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:  # pragma: no cover - exotische Streams
            continue
        try:
            reconfigure(line_buffering=True)
        except (OSError, ValueError):  # pragma: no cover
            pass


def configure_paths(root: Path) -> None:
    """Projektordner umstellen (``--root``); Pfade werden global nachgezogen."""
    global ROOT, CERTS, CADDY, CONFIG
    ROOT = Path(root).expanduser().resolve()
    CERTS = ROOT / "certs"
    CADDY = ROOT / "caddy"
    CONFIG = ROOT / "config"


# ---------------------------------------------------------------------------
# Eingaben
# ---------------------------------------------------------------------------
def new_token(length: int = 48) -> str:
    """Zufaelliger Zugangs-Token (mindestens 16 Zeichen, ohne Sonderzeichen)."""
    return "".join(secrets.choice(_TOKEN_ALPHABET) for _ in range(max(16, length)))


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):  # pragma: no cover - Sonderfaelle
        return False


def resolve_interactive(args: argparse.Namespace) -> bool:
    """Fragen stellen? Ohne Argumente immer - sonst nur, wenn eine Konsole da ist.

    ``python setup.py`` ohne Argumente ist damit ein Dialog. Ohne Konsole
    (z. B. ``docker run`` ohne ``-it``) bricht das Skript mit einem Hinweis ab,
    statt still Vorgaben zu schreiben - unbeaufsichtigt ist ``--yes`` gedacht.
    """
    if getattr(args, "yes", False) or getattr(args, "dry_run", False):
        return False
    if _stdin_is_tty():
        return True
    if not getattr(args, "arguments_given", True):
        raise SetupError(
            "Interaktives Setup braucht eine Konsole: 'python setup.py' im Terminal "
            "starten. Unbeaufsichtigt: python setup.py --yes "
            "--mode local|lan-http|lan"
        )
    return False


def ask(label: str, default: str = "") -> str:
    """Frage auf der Konsole; leer/Enter uebernimmt den Standardwert."""
    suffix = f" [{default}]" if default else ""
    try:
        raw = input(f"{label}{suffix}: ")
    except EOFError as exc:
        raise SetupAborted(
            "Eingabe beendet (Strg+D) - es wurde nichts geaendert."
        ) from exc
    return raw.strip() or default


_YES = {"j", "ja", "y", "yes", "1"}
_NO = {"n", "nein", "no", "0"}


def ask_yes(label: str, default: bool = True) -> bool:
    """Ja/Nein-Frage; ungueltige Eingaben werden wiederholt."""
    while True:
        raw = ask(f"{label} (j/n)", "j" if default else "n").lower()
        if not raw:
            return default
        if raw in _YES:
            return True
        if raw in _NO:
            return False
        warn("Bitte j oder n eingeben.")


def ask_choice(label: str, options: list[str], default: str) -> str:
    """Auswahl aus einer Liste (Zahl); Enter uebernimmt den Standardwert."""
    print(label)
    for index, option in enumerate(options, 1):
        mark = " (Standard)" if option == default else ""
        print(f"  {index}) {option}{mark}")
    fallback = str(options.index(default) + 1) if default in options else "1"
    while True:
        raw = ask("Auswahl", fallback)
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1]
        warn("Bitte eine Zahl aus der Liste eingeben.")


def ask_mode(current: str = LOCAL_MODE) -> str:
    """Betriebsart in zwei Fragen bestimmen: LAN ja/nein, danach TLS ja/nein."""
    network = ask_choice(
        "Betriebsart",
        [LOCAL_LABEL, LAN_LABEL],
        LAN_LABEL if current != LOCAL_MODE else LOCAL_LABEL,
    )
    if network != LAN_LABEL:
        return LOCAL_MODE
    encrypted = ask_yes(
        "Verschluesselung mit TLS (empfohlen - ohne TLS gehen Token und "
        "Passwoerter im Klartext durchs Netz)",
        current != LAN_HTTP_MODE,
    )
    return LAN_TLS_MODE if encrypted else LAN_HTTP_MODE


def ask_password(existing: str = "") -> str:
    """Admin-Startpasswort ohne Echo abfragen (leer = zufaellig/behalten)."""
    if existing:
        hint = "Enter = vorhandenes Passwort behalten"
    else:
        hint = "Enter = zufaelliges Passwort"
    label = (
        f"Admin-Startpasswort ({hint}; empfohlen mind. {MIN_PASSWORD_LENGTH} Zeichen)"
    )
    if not _stdin_is_tty():
        return ask(label, "") or existing
    while True:
        try:
            first = getpass.getpass(f"{label}: ").strip()
        except EOFError as exc:
            raise SetupAborted(
                "Eingabe beendet (Strg+D) - es wurde nichts geaendert."
            ) from exc
        if not first:
            return existing
        second = getpass.getpass("Passwort wiederholen: ").strip()
        if first == second:
            return first
        warn("Die Eingaben unterscheiden sich - bitte erneut.")


# ---------------------------------------------------------------------------
# Validierung
# ---------------------------------------------------------------------------
def parse_port(value: object, *, label: str = "Port") -> int:
    """Port pruefen (1-65535)."""
    text = str(value if value is not None else "").strip()
    if not text.isdigit():
        raise SetupError(f"{label}: '{text}' ist keine Zahl (erwartet 1-65535).")
    port = int(text)
    if not 1 <= port <= 65535:
        raise SetupError(f"{label}: {port} liegt ausserhalb von 1-65535.")
    return port


def ask_port(label: str, default: int) -> int:
    while True:
        try:
            return parse_port(ask(label, str(default)), label=label)
        except SetupError as exc:
            warn(str(exc))


HOST_RE = re.compile(r"^(?!-)[A-Za-z0-9.-]{1,253}(?<!-)$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_hostname(value: str) -> str:
    """Akzeptiert ``smemo.lan``, ``https://smemo.lan:8443`` oder ``smemo.lan.``."""
    text = (value or "").strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0].split(":", 1)[0]
    return text.strip(".")


def validate_hostname(value: str) -> str:
    host = normalize_hostname(value)
    if not host:
        raise SetupError(f"Hostname fehlt (z. B. {DEFAULT_HOST}).")
    if not HOST_RE.match(host):
        raise SetupError("Ungueltiger Hostname (nur Buchstaben, Ziffern, '.' und '-').")
    return host


def ask_hostname(label: str, default: str) -> str:
    while True:
        try:
            return validate_hostname(ask(label, default))
        except SetupError as exc:
            warn(str(exc))


def parse_ip_list(value: str) -> list[str]:
    """Kommagetrennte IP-Adressen pruefen (leere Eintraege werden verworfen)."""
    result: list[str] = []
    for item in (value or "").replace(";", ",").split(","):
        text = item.strip()
        if not text:
            continue
        try:
            ipaddress.ip_address(text)
        except ValueError as exc:
            raise SetupError(f"Ungueltige IP-Adresse: '{text}'.") from exc
        if text not in result:
            result.append(text)
    return result


def ask_ip_list(label: str, default: Iterable[str]) -> list[str]:
    current = ", ".join(item for item in default if item)
    while True:
        try:
            return parse_ip_list(ask(label, current))
        except SetupError as exc:
            warn(str(exc))


def validate_email(value: str, *, label: str = "E-Mail") -> str:
    text = (value or "").strip()
    if not _EMAIL_RE.match(text):
        raise SetupError(f"{label}: '{text}' sieht nicht wie eine E-Mail aus.")
    return text


def ask_email(label: str, default: str = "") -> str:
    while True:
        try:
            return validate_email(ask(label, default), label=label)
        except SetupError as exc:
            warn(str(exc))


def _port_or_default(env: Mapping[str, str], key: str, default: int) -> int:
    try:
        return parse_port(env.get(key, ""), label=key)
    except SetupError:
        return default


def _env_flag(env: Mapping[str, str], key: str, default: bool = False) -> bool:
    value = (env.get(key) or "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "ja", "yes", "on"}


# ---------------------------------------------------------------------------
# .env-Dateien (lesen, zusammenfuehren, atomar schreiben)
# ---------------------------------------------------------------------------
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def format_env_value(value: object) -> str:
    """Wert fuer eine ``.env``-Zeile maskieren (nur wenn noetig).

    Einfache Werte bleiben unveraendert (``SMEMO_PORT=8080``). Werte mit
    Leerzeichen, ``#``, Anfuehrungszeichen oder ``$`` werden gequotet, damit
    weder Docker Compose noch ``python-dotenv`` sie falsch interpretieren.
    """
    text = "" if value is None else str(value)
    if "\n" in text or "\r" in text:
        raise SetupError("Ein Wert enthaelt einen Zeilenumbruch - bitte entfernen.")
    if not text:
        return ""
    if not any(char in text for char in " \t'\"#$\\"):
        return text
    if "'" not in text:
        return f"'{text}'"
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
    return f'"{escaped}"'


def _unquote(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        inner = text[1:-1]
        if text[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return text


def read_env(path: Path) -> dict[str, str]:
    """``KEY=WERT``-Datei lesen (Kommentare/Leerzeilen ignorieren, Quotes loesen)."""
    values: dict[str, str] = {}
    target = Path(path)
    if not target.is_file():
        return values
    try:
        text = target.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:  # nicht lesbar: wie "nicht vorhanden" behandeln
        return values
    for line in text.splitlines():
        match = _ENV_LINE.match(line)
        if match:
            values[match.group(1)] = _unquote(match.group(2))
    return values


def render_env(values: Mapping[str, str], *, header: str | None = None) -> str:
    """Komplette ``.env`` erzeugen (Kopfkommentar + Werte in Reihenfolge)."""
    lines: list[str] = []
    if header:
        lines.extend(header.rstrip("\n").splitlines())
        lines.append("")
    lines.extend(f"{key}={format_env_value(value)}" for key, value in values.items())
    return "\n".join(lines).rstrip("\n") + "\n"


def merge_env_text(
    original: str,
    updates: Mapping[str, str],
    *,
    drop_keys: Iterable[str] = (),
) -> str:
    """Bestehende ``.env`` aktualisieren, ohne Kommentare/Reihenfolge zu verlieren.

    Nur die uebergebenen Schluessel werden ersetzt; alles andere bleibt Zeile
    fuer Zeile erhalten. Schluessel aus ``drop_keys`` werden entfernt (z. B.
    Secrets, die in ``config/.env`` nichts zu suchen haben). Neue Schluessel
    werden am Ende ergaenzt.
    """
    dropped = set(drop_keys)
    rendered = {key: format_env_value(value) for key, value in updates.items()}
    lines: list[str] = []
    seen: set[str] = set()
    normalized = original.replace("\r\n", "\n").replace("\r", "\n")
    for raw in normalized.split("\n"):
        match = _ENV_LINE.match(raw)
        if not match:
            lines.append(raw)
            continue
        key = match.group(1)
        if key in dropped:
            continue
        if key in rendered:
            lines.append(f"{key}={rendered[key]}")
            seen.add(key)
        else:
            lines.append(raw)
    missing = [key for key in updates if key not in seen]
    while lines and not lines[-1].strip():
        lines.pop()
    if missing:
        lines.append("")
        lines.append("# --- Vom Setup gesetzt " + "-" * 44)
        lines.extend(f"{key}={rendered[key]}" for key in missing)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n"


def _fsync_directory(directory: Path) -> None:
    """Verzeichniseintrag nach ``os.replace`` synchronisieren (POSIX, best effort)."""
    if os.name != "posix":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:  # pragma: no cover - z. B. exotische Dateisysteme
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover
        pass
    finally:
        os.close(fd)


def _atomic_write(target: Path, data: str | bytes, *, mode: int) -> None:
    """Datei atomar schreiben (Temp-Datei + ``os.replace``).

    Damit ist die Datei nach einem Abbruch/Stromausfall entweder alt oder neu -
    nie halb geschrieben. ``mkstemp`` erzeugt die Temp-Datei bereits mit 0600.
    """
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:  # pragma: no cover - Windows/Container
            pass
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    _fsync_directory(target.parent)


def backup_file(path: Path) -> Path | None:
    """Sicherungskopie ``<datei>.bak`` anlegen (gleiche Rechte wie das Original)."""
    target = Path(path)
    if not target.is_file():
        return None
    backup = target.with_name(target.name + ".bak")
    try:
        shutil.copy2(target, backup)
    except OSError as exc:
        warn(f"Sicherungskopie nicht moeglich ({backup}): {exc}")
        return None
    try:
        backup.chmod(target.stat().st_mode & 0o777)
    except OSError:  # pragma: no cover
        pass
    return backup


def write_env(values: Mapping[str, str], path: Path) -> Path:
    """Einfache ``KEY=WERT``-Datei atomar schreiben (nur fuer den Eigentuemer lesbar)."""
    target = Path(path)
    text = "\n".join(
        f"{key}={format_env_value(value)}" for key, value in values.items()
    )
    _atomic_write(target, text + "\n", mode=0o600)
    secure_env_permissions(target, container_readable=False)
    return target


def write_env_file(
    values: Mapping[str, str],
    path: Path,
    *,
    header: str | None = None,
    merge: bool = True,
    drop_keys: Iterable[str] = (),
    container_readable: bool = False,
) -> Path:
    """``.env`` schreiben: bestehende Datei zusammenfuehren, vorher sichern.

    Ist der Inhalt unveraendert, bleibt die Datei unangetastet (kein Backup,
    keine neuen Zeitstempel) - wiederholte Laeufe sind damit idempotent.
    """
    target = Path(path)
    original = ""
    if target.is_file():
        try:
            original = target.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError as exc:
            raise SetupError(permission_hint(target, exc)) from exc
    if merge and original.strip():
        text = merge_env_text(original, values, drop_keys=drop_keys)
    else:
        text = render_env(values, header=header)
    normalized = original.replace("\r\n", "\n").replace("\r", "\n")
    if normalized == text:
        note(f"Unveraendert: {target}")
        secure_env_permissions(target, container_readable=container_readable)
        return target
    if normalized.strip():
        backup = backup_file(target)
        if backup is not None:
            note(f"Sicherung der vorherigen Datei: {backup}")
    _atomic_write(target, text, mode=0o600)
    secure_env_permissions(target, container_readable=container_readable)
    return target


# ---------------------------------------------------------------------------
# Rechte und Vorpruefung
# ---------------------------------------------------------------------------
def _sudo_owner() -> tuple[int, int] | None:
    """UID/GID des aufrufenden Benutzers, wenn das Setup per ``sudo`` laeuft."""
    if os.name != "posix":
        return None
    try:
        if os.geteuid() != 0:
            return None
    except AttributeError:  # pragma: no cover
        return None
    uid = (os.environ.get("SUDO_UID") or "").strip()
    gid = (os.environ.get("SUDO_GID") or "").strip()
    if uid.isdigit() and gid.isdigit():
        return int(uid), int(gid)
    return None


def _file_owner() -> tuple[int, int] | None:
    """Besitzer, dem von root erzeugte Dateien gehoeren sollen.

    Unter ``sudo`` ist das ``$SUDO_USER``; bei einem reinen root-Lauf (z. B. per
    ``su``) der Eigentuemer des Projektordners - so bleiben ``.env`` und
    ``config/.env`` auch fuer spaetere Laeufe des normalen Benutzers schreibbar.
    Gehoert der Ordner selbst root, bleibt es bei den Container-Rechten.
    """
    owner = _sudo_owner()
    if owner is not None:
        return owner
    if os.name != "posix":
        return None
    try:
        if os.geteuid() != 0:
            return None
        details = ROOT.stat()
    except (AttributeError, OSError):  # pragma: no cover
        return None
    if details.st_uid == 0:
        return None
    return details.st_uid, details.st_gid


def _chown(path: Path, owner: tuple[int, int]) -> bool:
    try:
        os.chown(path, owner[0], owner[1])
    except (AttributeError, OSError):
        return False
    return True


def secure_env_permissions(path: Path, *, container_readable: bool) -> None:
    """Rechte fuer ``.env``/``config/.env`` setzen (Besitz bleibt beim Aufrufer).

    * Compose-``.env``: 0600 (enthaelt Secrets).
    * ``config/.env``:  0644 (keine Secrets, muss fuer Container-UID lesbar sein).
    * Bei ``sudo``: Dateien gehoeren danach dem aufrufenden Benutzer, damit ein
      spaeterer Lauf ohne ``sudo`` nicht an fremden Eigentuemern scheitert.
    * Nur wenn ohne ``sudo`` als root ausgefuehrt: ``config/.env`` der
      Container-UID uebergeben (0640), damit die Datei sicher lesbar ist.
    """
    mode = 0o644 if container_readable else 0o600
    if os.name == "posix":
        owner = _file_owner()
        if owner is not None and _chown(path, owner):
            mode = 0o644 if container_readable else 0o600
        elif container_readable:
            try:
                running_as_root = os.geteuid() == 0
            except AttributeError:  # pragma: no cover
                running_as_root = False
            if running_as_root and _chown(path, (CONTAINER_UID, CONTAINER_GID)):
                mode = 0o640
    try:
        path.chmod(mode)
    except OSError:  # pragma: no cover - Windows/Container
        pass


def make_container_readable(path: Path) -> None:
    """``config/.env`` fuer den API-Container lesbar halten (ohne Secrets)."""
    secure_env_permissions(path, container_readable=True)


def secure_file_permissions(path: Path, mode: int) -> None:
    """Datei-Rechte setzen und bei ``sudo`` dem Aufrufer uebergeben."""
    if os.name == "posix":
        owner = _file_owner()
        if owner is not None:
            _chown(path, owner)
    try:
        path.chmod(mode)
    except OSError:  # pragma: no cover
        pass


def _directory_writable(directory: Path) -> bool:
    """Schreibbarkeit eines Ordners real pruefen (ACL/read-only-Dateisystem)."""
    probe = Path(directory)
    while not probe.exists():
        if probe.parent == probe:
            return False
        probe = probe.parent
    if not probe.is_dir():
        return False
    try:
        fd, name = tempfile.mkstemp(prefix=".smemo-write-test-", dir=str(probe))
    except OSError:
        return False
    os.close(fd)
    try:
        Path(name).unlink()
    except OSError:  # pragma: no cover
        pass
    return True


def _file_writable(path: Path) -> bool:
    try:
        with path.open("ab"):
            return True
    except OSError:
        return False


def permission_hint(path: Path | None, exc: OSError | None = None) -> str:
    """Klartext-Hinweis mit Loesung, wenn eine Datei nicht schreibbar ist."""
    target = Path(path) if path is not None else None
    head = "Dateizugriff fehlgeschlagen"
    if target is not None:
        head = f"{target} kann nicht geschrieben werden"
    if exc is not None:
        head += f" ({exc.strerror or exc})"
    lines = [head + "."]
    if target is None:
        return "\n".join(lines)
    if os.name == "posix":
        probe = target if target.exists() else target.parent
        try:
            details = probe.stat()
        except OSError:
            details = None
        if details is not None:
            try:
                owner = pwd.getpwuid(details.st_uid).pw_name
            except KeyError:
                owner = str(details.st_uid)
            try:
                group = grp.getgrgid(details.st_gid).gr_name
            except KeyError:
                group = str(details.st_gid)
            lines.append(
                f"Besitzer: {owner}:{group}, Rechte {stat.filemode(details.st_mode)}."
            )
        try:
            user = pwd.getpwuid(os.geteuid()).pw_name
        except (AttributeError, KeyError):  # pragma: no cover
            user = os.environ.get("USER", "root")
        lines.append(f"Das Setup laeuft als '{user}'.")
        lines.append(
            f"Loesung:  sudo chown -R {user}: {shlex.quote(str(target.parent))}"
        )
        lines.append("          danach erneut: python3 setup.py")
    else:
        lines.append(
            "Datei/Ordner ist schreibgeschuetzt oder von einem anderen Benutzer gesperrt."
        )
        lines.append("Tipp: Eigenschaften -> Sicherheit -> Vollzugriff setzen.")
    return "\n".join(lines)


def preflight_targets(targets: Iterable[Path]) -> None:
    """Vor dem Schreiben pruefen, ob alle Zieldateien schreibbar sind.

    So scheitert das Setup nicht erst nach allen Fragen (und nicht mit einem
    Traceback) - und es bleibt kein halb geschriebener Zustand zurueck.
    """
    problems: list[str] = []
    for target in targets:
        target = Path(target)
        parent = target.parent
        if parent.exists() and not parent.is_dir():
            problems.append(
                f"{parent} ist eine Datei - dort kann kein Ordner/keine Datei angelegt werden."
            )
            continue
        if target.exists() and not target.is_file():
            problems.append(f"{target} ist bereits ein Verzeichnis.")
            continue
        unwritable = not _directory_writable(target.parent) or (
            target.exists() and not _file_writable(target)
        )
        if unwritable:
            problems.append(permission_hint(target))
    if problems:
        raise SetupError(
            "\n\n".join(problems)
            + "\n\nEs wurde nichts geschrieben. Danach bitte erneut ausfuehren."
        )


def config_dir_hint() -> str | None:
    """Warnen, wenn der Container ``config/`` nicht lesen kann."""
    if os.name != "posix":
        return None
    try:
        details = CONFIG.stat()
    except OSError:
        return None
    readable = bool(details.st_mode & stat.S_IROTH) and bool(
        details.st_mode & stat.S_IXOTH
    )
    if readable:
        return None
    return (
        f"{CONFIG} ist fuer andere Benutzer nicht lesbar - der Container "
        f"(UID {CONTAINER_UID}) kann config/.env nicht lesen. "
        f"Loesung: chmod o+rx {shlex.quote(str(CONFIG))}"
    )


# ---------------------------------------------------------------------------
# Docker
# ---------------------------------------------------------------------------
def _docker() -> str | None:
    return shutil.which("docker")


def _run_quiet(command: list[str], *, timeout: float = 15) -> bool:
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _docker_daemon_ready(docker: str) -> bool:
    """Docker-Daemon erreichbar? (haengt sonst bei kaputtem Socket)."""
    return _run_quiet([docker, "info"], timeout=20)


def _compose_available(docker: str) -> bool:
    return _run_quiet([docker, "compose", "version"])


def _ensure_image(docker: str) -> bool:
    """api-Image pruefen und bei Bedarf bauen (holt das Server-Repo)."""
    if _run_quiet([docker, "image", "inspect", IMAGE]):
        return True
    info(f"Image {IMAGE} fehlt - baue es (holt das Server-Repo, kann dauern) ...")
    try:
        code = subprocess.run(
            [docker, "compose", "build", "api"], cwd=str(ROOT), check=False
        ).returncode
    except OSError as exc:
        warn(f"Image-Build nicht startbar: {exc}")
        return False
    if code != 0:
        warn("Image-Build fehlgeschlagen (Ausgabe oben).")
        print("    Privates Repo: SMEMO_GIT_TOKEN in der .env setzen.")
        print("    Details: docs/TLS.md §3c / README.")
        return False
    return True


def gen_certificate(host: str, ips: list[str], *, force: bool = False) -> bool:
    """Lokale CA + Server-Zertifikat im api-Image erzeugen und pruefen."""
    docker = _docker()
    if docker is None:
        warn("Docker nicht gefunden - Zertifikat spaeter erzeugen (docs/TLS.md §3c).")
        return False
    if not _docker_daemon_ready(docker):
        warn("Docker-Daemon nicht erreichbar - Docker starten, dann setup.py erneut.")
        return False
    if not _compose_available(docker):
        warn("Docker Compose (Plugin) fehlt - Zertifikat nicht erzeugbar.")
        return False
    if not _ensure_image(docker):
        return False
    CERTS.mkdir(parents=True, exist_ok=True)
    command = [
        docker,
        "run",
        "--rm",
        "--user",
        "root",
        "-v",
        f"{CERTS}:/certs",
        IMAGE,
        "python",
        "-m",
        "app.certificates",
        "--host",
        host,
        "--out",
        "/certs",
        "--print-install-help",
    ]
    for ip in ips:
        command += ["--ip", ip]
    if force:
        command.append("--force")
    info("Erzeuge lokale CA und Server-Zertifikat im api-Image ...")
    try:
        code = subprocess.run(command, check=False).returncode
    except OSError as exc:
        warn(f"Zertifikatserzeugung nicht startbar: {exc}")
        return False
    if code != 0:
        warn("Zertifikatserzeugung fehlgeschlagen (Ausgabe oben; docs/TLS.md §3c).")
        return False
    try:
        warnings = verify_certificate(
            CERTS / "server.crt", CERTS / "server.key", host=host, ips=ips
        )
    except SetupError as exc:
        warn(str(exc))
        return False
    for message in warnings:
        warn(message)
    ok(f"Zertifikat erzeugt: {CERTS / 'server.crt'} (+ server.key)")
    return True


# ---------------------------------------------------------------------------
# Zertifikate
# ---------------------------------------------------------------------------
def inspect_certificate(cert: Path) -> dict[str, Any] | None:
    """Zertifikat lesen (Betreff/SAN/Ablauf) - nur mit CPython/OpenSSL."""
    decoder = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decoder is None:  # pragma: no cover - sehr exotische Python-Builds
        return None
    try:
        return decoder(str(cert))
    except (OSError, ValueError, ssl.SSLError):
        return None


_MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}


def _parse_cert_time(text: str) -> datetime | None:
    """``Jun  1 12:00:00 2027 GMT`` lesen - unabhaengig von der Systemsprache."""
    parts = " ".join((text or "").split()).split()
    if len(parts) != 5 or parts[0] not in _MONTHS:
        return None
    try:
        day = int(parts[1])
        hour, minute, second = (int(value) for value in parts[2].split(":"))
        year = int(parts[3])
        return datetime(
            year,
            _MONTHS[parts[0]],
            day,
            hour,
            minute,
            second,
            tzinfo=timezone.utc,  # noqa: UP017
        )
    except (TypeError, ValueError):
        return None


def certificate_warnings(
    cert: Path, host: str | None = None, ips: Iterable[str] = ()
) -> list[str]:
    """Pruefen, ob Zertifikat, Hostname und IPs zusammenpassen.

    Abgelaufene Zertifikate sind ein harter Fehler (Caddy startet damit nicht),
    fehlende SAN-Eintraege oder ein nahes Ablaufdatum nur Warnungen.
    """
    messages: list[str] = []
    details = inspect_certificate(cert)
    if details is None:
        return messages
    expiry = _parse_cert_time(str(details.get("notAfter") or ""))
    if expiry is not None:
        remaining = expiry - datetime.now(timezone.utc)  # noqa: UP017
        if remaining.total_seconds() <= 0:
            raise SetupError(
                f"Das Zertifikat ist abgelaufen ({details.get('notAfter')})."
            )
        if remaining.days < 30:
            messages.append(
                f"Zertifikat laeuft in {remaining.days} Tagen ab "
                f"({details.get('notAfter')})."
            )
    entries = details.get("subjectAltName") or ()
    names = {str(value).lower() for kind, value in entries if kind == "DNS"}
    addresses = {str(value) for kind, value in entries if kind in {"IP Address", "IP"}}
    if not entries:
        messages.append(
            "Zertifikat ohne subjectAltName - moderne Browser lehnen es ab."
        )
    if host:
        try:
            ipaddress.ip_address(host)
            host_is_ip = True
        except ValueError:
            host_is_ip = False
        if host_is_ip and host not in addresses:
            messages.append(f"Die IP {host} steht nicht als SAN im Zertifikat.")
        elif not host_is_ip and host.lower() not in names:
            messages.append(f"Der Name {host} steht nicht als SAN im Zertifikat.")
    for ip in ips:
        if ip not in addresses:
            messages.append(f"Die IP {ip} steht nicht als SAN im Zertifikat.")
    return messages


def verify_certificate(
    cert: Path, key: Path, *, host: str | None = None, ips: Iterable[str] = ()
) -> list[str]:
    """Zertifikat/Schluessel laden (Passung, Lesbarkeit) und Hinweise liefern."""
    cert = Path(cert)
    key = Path(key)
    if not cert.is_file():
        raise SetupError(f"Zertifikat fehlt: {cert}")
    if not key.is_file():
        raise SetupError(f"Privater Schluessel fehlt: {key}")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(
            certfile=str(cert), keyfile=str(key), password=lambda: ""
        )
    except ssl.SSLError as exc:
        raise SetupError(
            "Zertifikat und Schluessel passen nicht zusammen, oder der Schluessel "
            f"ist verschluesselt ({exc.reason or exc}). Caddy erwartet einen "
            "unverschluesselten PEM-Schluessel."
        ) from exc
    except OSError as exc:
        raise SetupError(f"Zertifikat/Schluessel nicht lesbar: {exc}") from exc
    return certificate_warnings(cert, host, ips)


def install_custom_certificate(
    cert_source: Path, key_source: Path, *, host: str, ips: Iterable[str]
) -> list[str]:
    """Vorhandenes Zertifikat pruefen und als ``certs/server.crt``/``.key`` ablegen."""
    cert_source = Path(cert_source)
    key_source = Path(key_source)
    verify_certificate(cert_source, key_source)
    CERTS.mkdir(parents=True, exist_ok=True)
    target_cert = CERTS / "server.crt"
    target_key = CERTS / "server.key"
    for source, target, mode in (
        (cert_source, target_cert, 0o644),
        (key_source, target_key, 0o600),
    ):
        if source.resolve() == target.resolve():
            secure_file_permissions(target, mode)
            continue
        try:
            data = source.read_bytes()
        except OSError as exc:
            raise SetupError(f"{source} ist nicht lesbar: {exc}") from exc
        _atomic_write(target, data, mode=mode)
        secure_file_permissions(target, mode)
    return certificate_warnings(target_cert, host, ips)


#: Dateien, die in ``certs/`` vom Setup verwaltet werden.
CERT_FILES = (
    "server.crt",
    "server.key",
    "smemo-ca.crt",
    "smemo-ca.key",
    "smemo-ca.cer",
    "smemo-server.pfx",
)


def existing_certificates(directory: Path | None = None) -> list[Path]:
    """Vorhandene Zertifikatsdateien in ``certs/`` (leer = noch keine)."""
    base = Path(directory) if directory is not None else CERTS
    if not base.is_dir():
        return []
    return [base / name for name in CERT_FILES if (base / name).is_file()]


def certificates_to_replace(cert_source: Path, key_source: Path) -> list[Path]:
    """Vorhandene Zieldateien, die ein eigenes Zertifikat ueberschreiben wuerde."""
    targets: list[Path] = []
    for target, source in (
        (CERTS / "server.crt", Path(cert_source)),
        (CERTS / "server.key", Path(key_source)),
    ):
        if target.is_file() and target.resolve() != source.resolve():
            targets.append(target)
    return targets


def confirm_overwrite_certificates(
    existing: Iterable[Path],
    *,
    interactive: bool,
    force: bool,
    keep_without_console: bool = True,
) -> bool:
    """Rueckfrage, ob vorhandene Zertifikate ueberschrieben werden duerfen.

    * keine Dateien vorhanden -> ``True`` (neu anlegen)
    * ``--force-certs`` -> ``True`` (ohne Rueckfrage)
    * keine Konsole -> ``keep_without_console``: vorhandene Dateien behalten
      (Standard) bzw. ausdruecklich ueberschreiben (z. B. eigenes Zertifikat)
    * sonst -> Ja/Nein-Frage, Standard ist **Nein** (nichts ungefragt ersetzen)
    """
    present = list(existing)
    if not present:
        return True
    if force:
        return True
    names = ", ".join(path.name for path in present)
    if not interactive:
        if not keep_without_console:
            note(f"Vorhandene Zertifikate werden ueberschrieben: {names}")
            return True
        note(
            f"Zertifikate vorhanden ({names}) - bleiben erhalten "
            "(neu ausstellen mit --force-certs)."
        )
        return False
    return ask_yes(
        f"Zertifikate vorhanden ({names}) - neu erstellen und ueberschreiben?",
        False,
    )


# ---------------------------------------------------------------------------
# Caddyfile
# ---------------------------------------------------------------------------
def tls_site_addresses(host: str, ips: list[str]) -> str:
    """Site-Adressen des Caddyfile: Hostname, Loopback und jede angegebene IP.

    Browser senden bei IP-Literalen **kein SNI** (RFC 6066 verbietet IP-Adressen
    im ``server_name``). Ohne eigene Site-Adresse findet Caddy fuer
    ``https://<ip>:8443`` kein Zertifikat und bricht den TLS-Handshake ab - der
    Client meldet dann "keine Antwort" (nicht einmal eine Zertifikatswarnung).
    Darum wird jede im Assistenten angegebene IP mit aufgenommen.
    """
    addresses = [
        f"https://{{$SMEMO_PUBLIC_HOST:{host}}}:443",
        "https://localhost:443",
        "https://127.0.0.1:443",
    ]
    for raw in ips:
        value = (raw or "").strip()
        if not value:
            continue
        # IPv6-Adressen muessen in eckigen Klammern stehen.
        literal = f"[{value}]" if ":" in value and not value.startswith("[") else value
        address = f"https://{literal}:443"
        if address not in addresses:
            addresses.append(address)
    return ", ".join(addresses)


def write_caddyfile_classic(host: str, ips: list[str] | None = None) -> None:
    content = (
        "{\n\tauto_https disable_redirects\n\tadmin off\n}\n\n"
        f"{tls_site_addresses(host, ips or [])} {{\n"
        "\ttls /certs/server.crt /certs/server.key\n"
        "\tencode zstd gzip\n"
        "\treverse_proxy api:8080 {\n"
        "\t\theader_up X-Forwarded-Proto https\n"
        "\t\theader_up X-Forwarded-Host {host}\n\t}\n"
        "\theader {\n\t\t-Server\n\t}\n"
        "}\n"
    )
    CADDY.mkdir(parents=True, exist_ok=True)
    target = CADDY / "Caddyfile"
    _atomic_write(target, content, mode=0o644)
    ok(f"Caddyfile geschrieben: {target}")


def write_caddyfile_acme(email: str, host: str) -> None:
    global_block = "{\n"
    if email:
        global_block += f"\temail {email}\n"
    global_block += "\tadmin off\n}\n\n"
    content = (
        global_block + f"https://{host} {{\n"
        "\tencode zstd gzip\n"
        "\treverse_proxy api:8080 {\n"
        "\t\theader_up X-Forwarded-Proto https\n"
        "\t\theader_up X-Forwarded-Host {host}\n\t}\n"
        "\theader {\n\t\t-Server\n\t}\n"
        "}\n"
    )
    CADDY.mkdir(parents=True, exist_ok=True)
    target = CADDY / "Caddyfile"
    _atomic_write(target, content, mode=0o644)
    ok(f"ACME-Caddyfile geschrieben: {target}")


def write_acme_compose_override() -> Path:
    """Compose-Override mit Port 80 fuer die Let's-Encrypt-Validierung."""
    target = ROOT / ACME_COMPOSE_FILE
    content = (
        "# Von setup.py erzeugt: Let's Encrypt (HTTP-01) braucht zusaetzlich Port 80;\n"
        "# 443 wird bereits ueber SMEMO_TLS_PORT veroeffentlicht.\n"
        "services:\n"
        "  caddy:\n"
        "    ports:\n"
        '      - "${SMEMO_ACME_HTTP_PORT:-80}:80"\n'
    )
    _atomic_write(target, content, mode=0o644)
    ok(f"Compose-Override fuer ACME geschrieben: {target}")
    print("    Voraussetzung: oeffentliche Domain, Ports 80 und 443 erreichbar.")
    return target


def per_os_help() -> None:
    print("\n=== CA auf den Geraeten installieren (nur bei lokaler CA noetig) ===")
    print(
        "Windows: certs\\smemo-ca.crt doppelklicken -> Vertrauenswuerdige Stammzertifizierungsstellen"
    )
    print(
        "Linux:   sudo cp certs/smemo-ca.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates"
    )
    print("macOS:   Schluesselbund -> Immer vertrauen")
    print("Android: certs/smemo-ca.cer als 'CA-Zertifikat' installieren")
    print("iOS:     certs/smemo-ca.cer als Profil -> Zertifikatsvertrauen aktivieren")


# ---------------------------------------------------------------------------
# Einstellungen
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Answers:
    """Antworten/Parameter des Setups (getrennt von der .env-Ausgabe)."""

    port: int
    lan: bool
    host: str
    ips: tuple[str, ...]
    tls_port: int
    http_extra: bool
    admin_password: str
    allow_default_admin: bool
    cert_mode: str
    acme_email: str
    #: LAN ohne TLS (API unverschluesselt erreichbar) - nur Test/Debug.
    lan_http: bool = False
    #: Autostart-Dienst einrichten (startet beim Hochfahren/Anmelden).
    service: bool = False
    #: GPU (CUDA) fuer die Transkription nutzen (nur wenn erkannt).
    gpu: bool = False

    def __post_init__(self) -> None:
        if self.lan and self.lan_http:
            raise SetupError("LAN mit TLS und LAN ohne TLS schliessen sich aus.")

    @property
    def mode(self) -> str:
        """Betriebsart als Kurzname (``local``, ``lan-http`` oder ``lan``)."""
        if self.lan:
            return LAN_TLS_MODE
        return LAN_HTTP_MODE if self.lan_http else LOCAL_MODE


def lan_from_env(env: Mapping[str, str]) -> bool:
    """LAN/TLS anhand der bestehenden ``.env`` erkennen."""
    bind = (env.get("SMEMO_LAN_BIND") or "").strip().lower()
    origin = (env.get("SMEMO_PUBLIC_ORIGIN") or "").strip().lower()
    return bind not in {"", "127.0.0.1", "localhost", "::1"} or origin.startswith(
        "https://"
    )


def mode_from_env(env: Mapping[str, str]) -> str:
    """Betriebsart aus der bestehenden ``.env`` ableiten."""
    if lan_from_env(env):
        return LAN_TLS_MODE
    if (env.get("SMEMO_BIND_ADDRESS") or "").strip() == "0.0.0.0":
        return LAN_HTTP_MODE
    return LOCAL_MODE


def mode_from_args(args: argparse.Namespace) -> str | None:
    """Betriebsart aus ``--mode``/``--local``/``--lan``/``--lan-http`` lesen.

    ``--tls``/``--no-tls`` schalten die Verschluesselung im LAN direkt:
    ``--lan --no-tls`` ist LAN ohne TLS, ``--lan --tls`` LAN mit TLS.
    """
    mode = getattr(args, "mode", None)
    if mode in {"lan-tls", "lan+tls"}:
        mode = LAN_TLS_MODE
    tls = getattr(args, "tls", None)
    if tls is None:
        return mode
    if mode == LOCAL_MODE:
        raise SetupError("--tls/--no-tls gelten nur im LAN-Betrieb.")
    if tls and mode == LAN_HTTP_MODE:
        raise SetupError("--tls passt nicht zu --lan-http/--mode lan-http.")
    return LAN_TLS_MODE if tls else LAN_HTTP_MODE


def local_ip_addresses() -> list[str]:
    """Eigene IPv4-Adresse vorschlagen (best effort, ohne Netzverkehr).

    Der UDP-``connect`` auf eine TEST-NET-Adresse waehlt nur die Route aus und
    versendet keine Pakete - funktioniert also auch offline.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
    except OSError:  # pragma: no cover - z. B. ohne Netzwerk-Stack
        return []
    if not address or address.startswith("127."):
        return []
    return [address]


def ips_from_env(env: Mapping[str, str], host: str) -> list[str]:
    """Zusaetzliche IPs aus ``SMEMO_ALLOWED_HOSTS`` (ohne Hostname)."""
    result: list[str] = []
    for item in (env.get("SMEMO_ALLOWED_HOSTS") or "").split(","):
        value = item.strip()
        if not value or value == host:
            continue
        try:
            ipaddress.ip_address(value)
        except ValueError:
            continue
        if value not in result:
            result.append(value)
    return result


def build_env(env: Mapping[str, str], answers: Answers, token: str) -> dict[str, str]:
    """Bestehende Werte uebernehmen und alle vom Setup verwalteten setzen."""
    values = dict(env)
    values["SMEMO_API_TOKEN"] = token
    values["SMEMO_ADMIN_INITIAL_PASSWORD"] = answers.admin_password
    values["SMEMO_ALLOW_DEFAULT_ADMIN"] = (
        "true" if answers.allow_default_admin else "false"
    )
    values["SMEMO_PORT"] = str(answers.port)
    # Hardware fuer die Transkription: GPU nur mit CUDA-faehigem Image/Compose.
    values["SMEMO_GPU"] = "1" if answers.gpu else "0"
    values["SMEMO_WHISPER_DEVICE"] = "cuda" if answers.gpu else "cpu"
    values["SMEMO_WHISPER_COMPUTE_TYPE"] = "float16" if answers.gpu else "int8"
    # Gilt fuer den Host-Port der API. Nur der Debug-Schalter (oder LAN ohne
    # TLS) gibt die API unverschluesselt im LAN frei.
    values["SMEMO_BIND_ADDRESS"] = "0.0.0.0" if answers.http_extra else "127.0.0.1"
    if answers.lan:
        values["SMEMO_LAN_BIND"] = "0.0.0.0"
        values["SMEMO_TLS_PORT"] = str(answers.tls_port)
        values["SMEMO_PUBLIC_HOST"] = answers.host
        values["SMEMO_PUBLIC_ORIGIN"] = f"https://{answers.host}:{answers.tls_port}"
        hosts = [answers.host, *answers.ips]
        values["SMEMO_ALLOWED_HOSTS"] = ",".join(dict.fromkeys(hosts))
        values["SMEMO_COOKIE_SECURE"] = "always"
        values["SMEMO_HSTS_SECONDS"] = str(HSTS_ONE_YEAR)
        # LAN: Benutzertrennung gilt - der Token ist kein Admin-Break-Glass.
        values["SMEMO_BREAK_GLASS"] = "false"
    elif answers.lan_http:
        # LAN ohne TLS: die API antwortet direkt (kein Caddy, kein Zertifikat).
        # Die IPs landen in ALLOWED_HOSTS, sonst lehnt die TrustedHost-Pruefung
        # Anfragen von anderen Geraeten mit "Invalid host header" ab.
        values["SMEMO_LAN_BIND"] = "127.0.0.1"
        values["SMEMO_PUBLIC_HOST"] = ""
        values["SMEMO_PUBLIC_ORIGIN"] = ""
        values["SMEMO_ALLOWED_HOSTS"] = ",".join(dict.fromkeys(answers.ips))
        values["SMEMO_COOKIE_SECURE"] = "auto"
        values["SMEMO_HSTS_SECONDS"] = "0"
        # Auch unverschluesselt bleibt der Token kein Admin-Break-Glass.
        values["SMEMO_BREAK_GLASS"] = "false"
    else:
        values["SMEMO_LAN_BIND"] = "127.0.0.1"
        values["SMEMO_PUBLIC_HOST"] = ""
        values["SMEMO_PUBLIC_ORIGIN"] = ""
        values["SMEMO_ALLOWED_HOSTS"] = ""
        values["SMEMO_COOKIE_SECURE"] = "auto"
        values["SMEMO_HSTS_SECONDS"] = "0"
        # Lokal bewusst: Token darf als Admin-Break-Glass fuer Client/App dienen.
        values["SMEMO_BREAK_GLASS"] = "true"
    if answers.http_extra:
        if not answers.lan:
            values["SMEMO_COOKIE_SECURE"] = "auto"
        hosts = [value for value in values["SMEMO_ALLOWED_HOSTS"].split(",") if value]
        hosts.extend(["127.0.0.1", *answers.ips])
        values["SMEMO_ALLOWED_HOSTS"] = ",".join(dict.fromkeys(hosts))
    return values


def _collect_network(
    env: Mapping[str, str],
    args: argparse.Namespace,
    *,
    interactive: bool,
    mode: str,
) -> tuple[str, list[str], int, str, str]:
    """Hostname, IPs, TLS-Port und Zertifikatsvariante bestimmen."""
    lan = mode == LAN_TLS_MODE
    lan_http = mode == LAN_HTTP_MODE
    host = normalize_hostname(env.get("SMEMO_PUBLIC_HOST") or "") or DEFAULT_HOST

    if lan_http:
        # Ohne TLS gibt es keinen Hostnamen und kein Zertifikat - nur die IPs,
        # die als Host-Header erlaubt sein muessen (TrustedHostMiddleware).
        if args.ip:
            ips = parse_ip_list(",".join(args.ip))
        elif interactive:
            ips = ask_ip_list(
                "IP-Adressen dieses Rechners im LAN (kommagetrennt)",
                ips_from_env(env, "") or local_ip_addresses(),
            )
        else:
            ips = ips_from_env(env, "")
        if args.host is not None:
            warn("--host gilt nur mit TLS - im LAN ohne TLS zaehlen die IP-Adressen.")
        if (
            args.tls_port is not None
            or args.cert_mode
            or args.acme_email
            or args.cert_file
            or args.key_file
        ):
            warn(
                "--tls-port/--cert/--acme-email/--cert-file/--key-file gelten "
                "nur mit TLS und werden ignoriert."
            )
        tls_port = _port_or_default(env, "SMEMO_TLS_PORT", DEFAULT_TLS_PORT)
        return host, ips, tls_port, "local", ""

    if not lan:
        if args.host or args.ip or args.tls_port:
            warn("--host/--ip/--tls-port gelten nur im LAN-Modus und werden ignoriert.")
        if args.cert_mode or args.acme_email or args.cert_file or args.key_file:
            warn("--cert/--acme-email/--cert-file/--key-file gelten nur im LAN-Modus.")
        tls_port = _port_or_default(env, "SMEMO_TLS_PORT", DEFAULT_TLS_PORT)
        return host, [], tls_port, "local", ""

    if args.host is not None:
        host = validate_hostname(args.host)
    elif interactive:
        host = ask_hostname("Hostname (z. B. smemo.lan)", host)
    else:
        host = validate_hostname(host)

    if args.ip:
        ips = parse_ip_list(",".join(args.ip))
    elif interactive:
        ips = ask_ip_list(
            "Weitere IP-Adressen (kommagetrennt, leer = keine)",
            ips_from_env(env, host) or local_ip_addresses(),
        )
    else:
        ips = ips_from_env(env, host)

    if args.tls_port is not None:
        tls_port = parse_port(args.tls_port, label="TLS-Port")
    elif interactive:
        tls_port = ask_port(
            "TLS-Port",
            _port_or_default(env, "SMEMO_TLS_PORT", DEFAULT_TLS_PORT),
        )
    else:
        tls_port = _port_or_default(env, "SMEMO_TLS_PORT", DEFAULT_TLS_PORT)

    cert_mode = args.cert_mode
    if cert_mode is None:
        if interactive:
            choice = ask_choice("Zertifikat", list(CERT_MODES), CERT_MODES[0])
            if choice.startswith("lokale"):
                cert_mode = "local"
            elif choice.startswith("Let"):
                cert_mode = "acme"
            else:
                cert_mode = "custom"
        else:
            cert_mode = "local"

    acme_email = (args.acme_email or "").strip()
    if cert_mode == "acme":
        if args.acme_email is None and interactive:
            acme_email = ask_email("E-Mail fuer Let's Encrypt", "")
        elif acme_email:
            acme_email = validate_email(acme_email)
        if not acme_email:
            warn("Ohne E-Mail gibt es keine Ablauf-Erinnerungen von Let's Encrypt.")

    return host, ips, tls_port, cert_mode, acme_email


def collect_answers(
    env: Mapping[str, str], args: argparse.Namespace, *, interactive: bool
) -> Answers:
    """Alle Einstellungen aus Parametern, bestehender .env oder Dialog ermitteln."""
    if args.port is not None:
        port = parse_port(args.port, label="Host-Port der Oberflaeche")
    elif interactive:
        port = ask_port(
            "Host-Port der Oberflaeche",
            _port_or_default(env, "SMEMO_PORT", DEFAULT_PORT),
        )
    else:
        port = _port_or_default(env, "SMEMO_PORT", DEFAULT_PORT)

    existing_mode = mode_from_env(env)
    requested_mode = mode_from_args(args)
    if requested_mode is not None:
        mode = requested_mode
    elif interactive:
        mode = ask_mode(existing_mode)
    else:
        mode = existing_mode
    lan = mode == LAN_TLS_MODE
    lan_http = mode == LAN_HTTP_MODE

    existing_password = (env.get("SMEMO_ADMIN_INITIAL_PASSWORD") or "").strip()
    if args.admin_password is not None:
        admin_password = args.admin_password.strip()
    elif interactive:
        admin_password = ask_password(existing_password)
    else:
        admin_password = existing_password

    allow_default = _env_flag(env, "SMEMO_ALLOW_DEFAULT_ADMIN") and not admin_password
    if args.allow_default_admin:
        allow_default = True
    elif interactive and not admin_password:
        allow_default = ask_yes(
            "Standard-Login admin/admin erlauben (nicht empfohlen)", allow_default
        )

    existing_http = (env.get("SMEMO_BIND_ADDRESS") or "").strip() == "0.0.0.0"
    if lan_http:
        # LAN ohne TLS ist immer unverschluesselt - keine Zusatzfrage.
        if args.http_extra is False:
            note(
                "LAN ohne TLS ist immer unverschluesselt - "
                "--no-http-extra wird ignoriert."
            )
        http_extra = True
    elif args.http_extra is not None:
        http_extra = bool(args.http_extra)
    elif interactive:
        http_extra = ask_yes(
            "Zusaetzlich unverschluesseltes HTTP erlauben (nur Debug)?", existing_http
        )
    else:
        http_extra = existing_http

    host, ips, tls_port, cert_mode, acme_email = _collect_network(
        env, args, interactive=interactive, mode=mode
    )

    existing_gpu = (
        (env.get("SMEMO_GPU") or "").strip().lower()
        in {"1", "true", "ja", "yes", "on"}
        or (env.get("SMEMO_WHISPER_DEVICE") or "").strip().lower() == "cuda"
    )
    gpu_possible = _gpu_available()
    hardware = getattr(args, "hardware", None)
    if hardware is not None:
        gpu = hardware == "gpu"
    elif interactive and gpu_possible:
        gpu = ask_choice(
            "Hardware",
            ["CPU (int8)", "GPU (NVIDIA/CUDA, float16)"],
            "GPU (NVIDIA/CUDA, float16)" if existing_gpu else "CPU (int8)",
        ).startswith("GPU")
    else:
        gpu = existing_gpu
    if gpu and not gpu_possible:
        reason = _gpu_preflight()[1]
        note(
            "Keine NVIDIA-GPU oder Docker-GPU-Unterstuetzung erkannt"
            + (f" ({reason})" if reason else "")
            + " - die Transkription laeuft auf der CPU."
        )
        gpu = False

    service = False
    if args.service is not None:
        service = bool(args.service)
    elif interactive:
        service = ask_yes(
            "Autostart beim Hochfahren/Anmelden einrichten (Smemo laeuft immer)?",
            False,
        )
    if service and not _platform_supports_service():
        note(
            "Autostart ist auf diesem System nicht verfügbar (Windows/systemd/macOS "
            "auf dem Host)."
        )
        service = False

    return Answers(
        port=port,
        lan=lan,
        host=host,
        ips=tuple(ips),
        tls_port=tls_port,
        http_extra=http_extra,
        admin_password=admin_password,
        allow_default_admin=allow_default,
        cert_mode=cert_mode,
        acme_email=acme_email,
        lan_http=lan_http,
        service=service,
        gpu=gpu,
    )


def _gpu_preflight() -> tuple[bool, str]:
    """GPU-Vorprüfung über control.py (NVIDIA-Treiber + Docker-Runtime)."""
    try:
        import control  # gleicher Ordner wie setup.py
    except Exception:  # noqa: BLE001 - z. B. Installer-Image
        return False, "control.py nicht verfuegbar"
    try:
        return control.gpu_setup_ready()
    except Exception as exc:  # noqa: BLE001 - Erkennung darf das Setup nie stoppen
        return False, f"GPU-Pruefung fehlgeschlagen: {exc}"


def _gpu_available() -> bool:
    """NVIDIA-GPU inkl. Docker-Runtime? (GPU-Option nur dann anbieten)"""
    return _gpu_preflight()[0]


def _platform_supports_service() -> bool:
    """Autostart nur auf dem Host mit bekannter Plattform anbieten."""
    try:
        import control  # gleicher Ordner wie setup.py
    except Exception:  # noqa: BLE001 - z. B. Installer-Image
        return False
    try:
        return control.platform_kind() in {"windows", "systemd", "launchd"}
    except Exception:  # noqa: BLE001 - Erkennung darf das Setup nie stoppen
        return False


def resolve_custom_paths(
    args: argparse.Namespace, *, interactive: bool
) -> tuple[Path, Path]:
    """Pfade des eigenen Zertifikats erfragen und vor dem Kopieren pruefen."""
    default_cert = CERTS / "server.crt"
    default_key = CERTS / "server.key"
    cert = Path(args.cert_file).expanduser() if args.cert_file else default_cert
    key = Path(args.key_file).expanduser() if args.key_file else default_key
    if not interactive:
        return cert, key
    while True:
        cert_text = ask("Zertifikat (PEM inkl. Kette)", str(cert))
        key_text = ask("Privater Schluessel (PEM, unverschluesselt)", str(key))
        candidate_cert = Path(cert_text).expanduser()
        candidate_key = Path(key_text).expanduser()
        try:
            verify_certificate(candidate_cert, candidate_key)
        except SetupError as exc:
            warn(str(exc))
            print("    Beispiele: docs/TLS.md §3a/§3b - Abbruch mit Strg+C.")
            cert, key = default_cert, default_key
            continue
        return candidate_cert, candidate_key


# ---------------------------------------------------------------------------
# Ablauf
# ---------------------------------------------------------------------------
def handle_certificates(
    answers: Answers, args: argparse.Namespace, *, interactive: bool
) -> list[str]:
    """Caddyfile schreiben und Zertifikat erzeugen/uebernehmen."""
    problems: list[str] = []
    if not answers.lan:
        return problems
    CERTS.mkdir(parents=True, exist_ok=True)
    if answers.cert_mode == "acme":
        existing = existing_certificates()
        if existing:
            names = ", ".join(path.name for path in existing)
            note(
                f"Vorhandene Dateien in certs/ ({names}) werden bei ACME nicht "
                "verwendet und bleiben unveraendert."
            )
        write_caddyfile_acme(answers.acme_email, answers.host)
        write_acme_compose_override()
        return problems
    write_caddyfile_classic(answers.host, list(answers.ips))
    if answers.cert_mode == "local":
        if args.skip_certs:
            note(
                "Zertifikatserzeugung uebersprungen (--skip-certs) - siehe docs/TLS.md §3c."
            )
            return problems
        existing = existing_certificates()
        overwrite = confirm_overwrite_certificates(
            existing, interactive=interactive, force=args.force_certs
        )
        if not overwrite:
            if (CERTS / "server.crt").is_file() and (CERTS / "server.key").is_file():
                try:
                    warnings = verify_certificate(
                        CERTS / "server.crt",
                        CERTS / "server.key",
                        host=answers.host,
                        ips=answers.ips,
                    )
                except SetupError as exc:
                    problems.append(
                        f"{exc} Neu ausstellen mit: --force-certs (docs/TLS.md §3)."
                    )
                else:
                    for message in warnings:
                        warn(message)
                    ok(
                        "Vorhandene Zertifikate bleiben erhalten: "
                        f"{CERTS / 'server.crt'} + {CERTS / 'server.key'}"
                    )
                    per_os_help()
            else:
                problems.append(
                    "Zertifikat fehlt: certs/server.crt + certs/server.key - ohne sie "
                    "startet der Caddy-Dienst nicht (neu ausstellen mit --force-certs, "
                    "docs/TLS.md §3)."
                )
            return problems
        if not gen_certificate(
            answers.host,
            list(answers.ips),
            # Vorhandene Dateien nur nach Zustimmung (oder --force-certs) ersetzen.
            force=args.force_certs or bool(existing),
        ):
            problems.append(
                "Zertifikat fehlt: certs/server.crt + certs/server.key - ohne sie "
                "startet der Caddy-Dienst nicht (docs/TLS.md §3)."
            )
        else:
            per_os_help()
        return problems
    cert_source, key_source = resolve_custom_paths(args, interactive=interactive)
    replace = certificates_to_replace(cert_source, key_source)
    if not confirm_overwrite_certificates(
        replace,
        interactive=interactive,
        force=args.force_certs,
        keep_without_console=False,
    ):
        note(
            "Vorhandene Zertifikate bleiben erhalten - eigenes Zertifikat nicht "
            "uebernommen (ueberschreiben mit --force-certs)."
        )
        return problems
    warnings = install_custom_certificate(
        cert_source, key_source, host=answers.host, ips=answers.ips
    )
    for message in warnings:
        warn(message)
    ok(f"Zertifikat uebernommen: {CERTS / 'server.crt'} + {CERTS / 'server.key'}")
    print("    Hinweis: Bei einer eigenen CA muss smemo-ca.crt auf den Geraeten")
    print("    installiert sein (docs/TLS.md §6).")
    return problems


def check_environment(env_path: Path, config_env_path: Path) -> int:
    """Umgebung pruefen (``--check``): Dateien, Rechte, Docker - nichts schreiben."""
    issues = 0
    print(f"Projektordner: {ROOT}")
    compose = ROOT / COMPOSE_FILE
    if compose.is_file():
        ok(f"{COMPOSE_FILE} vorhanden")
    else:
        warn(f"{COMPOSE_FILE} fehlt")
        issues += 1
    dockerfile = ROOT / "Dockerfile"
    backend = ROOT / "backend"
    if dockerfile.is_file() or (backend / "Dockerfile").is_file():
        ok("Build-Quelle vorhanden (Dockerfile/backend)")
    else:
        warn("Dockerfile bzw. backend/Dockerfile fehlt")
        issues += 1
    if (CONFIG / "config.json").is_file():
        ok("config/config.json vorhanden")
    else:
        warn("config/config.json fehlt - Standardkonfiguration ergaenzen")
        issues += 1
    env = read_env(env_path)
    if (env.get("SMEMO_API_TOKEN") or "").strip():
        ok(f".env vorhanden: {env_path}")
    else:
        warn(f".env fehlt oder ohne SMEMO_API_TOKEN: {env_path}")
    for target in (env_path, config_env_path):
        try:
            preflight_targets([target])
        except SetupError as exc:
            warn(str(exc))
            issues += 1
        else:
            ok(f"schreibbar: {target}")
    hint = config_dir_hint()
    if hint:
        warn(hint)
        issues += 1
    if os.name == "posix" and config_env_path.is_file():
        try:
            mode = config_env_path.stat().st_mode
        except OSError:  # pragma: no cover
            mode = 0
        if mode and not (mode & stat.S_IROTH):
            warn(
                f"{config_env_path} ist nicht fuer andere Benutzer lesbar "
                f"(Container-UID {CONTAINER_UID})."
            )
            issues += 1
    docker = _docker()
    if docker is None:
        warn("Docker-CLI nicht gefunden - Compose/Image/Zertifikate nicht nutzbar")
        issues += 1
    else:
        ok(f"Docker-CLI: {docker}")
        if not _docker_daemon_ready(docker):
            warn("Docker-Daemon nicht erreichbar")
            issues += 1
        else:
            ok("Docker-Daemon erreichbar")
        if not _compose_available(docker):
            warn("Docker Compose (Plugin) fehlt")
            issues += 1
        elif _run_quiet([docker, "image", "inspect", IMAGE]):
            ok(f"Image vorhanden: {IMAGE}")
        else:
            note(f"Image fehlt (wird bei Bedarf gebaut): {IMAGE}")
    print()
    if issues:
        warn(f"{issues} Punkt(e) offen.")
    else:
        ok("Keine Probleme gefunden.")
    return 0 if issues == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="setup.py",
        description=(
            "Smemo fuer den Docker-Betrieb einrichten - interaktiv oder "
            "unbeaufsichtigt. Schreibt .env und config/.env."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Beispiele:\n"
            "  python setup.py                        # Dialog: lokal/LAN + TLS?\n"
            "  python setup.py --lan                  # direkt: LAN mit TLS\n"
            "  python setup.py --lan --service        # LAN/TLS + Autostart-Dienst\n"
            "  python setup.py --lan --gpu            # LAN/TLS auf der NVIDIA-GPU\n"
            "  python setup.py --lan --no-tls         # direkt: LAN ohne TLS (Debug)\n"
            "  python setup.py --check\n"
            "  python setup.py --yes --mode local --port 8080\n"
            "  python setup.py --yes --mode lan --host smemo.lan "
            "--ip 192.168.1.20 --cert local\n"
            "  python setup.py --mode lan --cert custom "
            "--cert-file /etc/ssl/fullchain.pem --key-file /etc/ssl/privkey.pem\n"
        ),
    )
    parser.add_argument(
        "--root", default=None, help="Projektordner (Standard: Ordner von setup.py)"
    )
    parser.add_argument(
        "--yes", action="store_true", help="keine Rueckfragen (Vorgaben/.env/Parameter)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Werte nur anzeigen, nichts schreiben"
    )
    parser.add_argument(
        "--check", action="store_true", help="Umgebung pruefen und beenden"
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--token", default=None, help="API-Token (leer = erzeugen/behalten)"
    )
    parser.add_argument(
        "--admin-password",
        default=None,
        help="Startpasswort 'admin' ('' = Backend erzeugt eins)",
    )
    parser.add_argument(
        "--allow-default-admin",
        action="store_true",
        help="Standard-Login admin/admin erlauben (nicht empfohlen)",
    )
    hardware_group = parser.add_mutually_exclusive_group()
    hardware_group.add_argument(
        "--gpu",
        dest="hardware",
        action="store_const",
        const="gpu",
        default=None,
        help="GPU (CUDA) nutzen – nur wenn eine NVIDIA-GPU erkannt wird",
    )
    hardware_group.add_argument(
        "--cpu",
        dest="hardware",
        action="store_const",
        const="cpu",
        help="CPU (int8) nutzen",
    )
    parser.add_argument(
        "--service",
        dest="service",
        action="store_true",
        default=None,
        help="Autostart-Dienst einrichten (startet beim Hochfahren/Anmelden)",
    )
    parser.add_argument(
        "--no-service",
        dest="service",
        action="store_false",
        default=None,
        help="keinen Autostart-Dienst einrichten",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Host-Port der Oberflaeche (Standard {DEFAULT_PORT})",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--mode",
        choices=CLI_MODES,
        default=None,
        help=(
            "Betriebsart: local (nur Loopback), lan-http (LAN ohne TLS, Debug), "
            "lan/lan-tls/lan+tls (LAN mit TLS)"
        ),
    )
    mode_group.add_argument(
        "--local",
        dest="mode",
        action="store_const",
        const=LOCAL_MODE,
        help="nur lokal (Loopback)",
    )
    mode_group.add_argument(
        "--lan",
        dest="mode",
        action="store_const",
        const=LAN_TLS_MODE,
        help="LAN mit TLS (Caddy, Standard fuer LAN)",
    )
    mode_group.add_argument(
        "--lan-tls",
        dest="mode",
        action="store_const",
        const=LAN_TLS_MODE,
        help="LAN mit TLS (wie --lan)",
    )
    mode_group.add_argument(
        "--lan-http",
        dest="mode",
        action="store_const",
        const=LAN_HTTP_MODE,
        help="LAN ohne TLS (HTTP, nur Debug)",
    )
    parser.add_argument(
        "--tls",
        dest="tls",
        action="store_true",
        default=None,
        help="LAN mit TLS (mit --lan/--mode lan)",
    )
    parser.add_argument(
        "--no-tls",
        dest="tls",
        action="store_false",
        default=None,
        help="LAN ohne TLS (mit --lan)",
    )
    parser.add_argument(
        "--host", default=None, help=f"Hostname im LAN (Standard {DEFAULT_HOST})"
    )
    parser.add_argument(
        "--ip",
        action="append",
        default=None,
        help="IP-Adresse fuer Zertifikat/ALLOWED_HOSTS (mehrfach oder kommagetrennt)",
    )
    parser.add_argument(
        "--tls-port",
        type=int,
        default=None,
        help=f"TLS-Port (Standard {DEFAULT_TLS_PORT})",
    )
    parser.add_argument(
        "--cert",
        dest="cert_mode",
        choices=("local", "acme", "custom"),
        default=None,
        help="Zertifikat: lokale CA, Let's Encrypt oder vorhandenes",
    )
    parser.add_argument("--acme-email", default=None, help="E-Mail fuer Let's Encrypt")
    parser.add_argument(
        "--cert-file", default=None, help="vorhandenes Zertifikat (PEM inkl. Kette)"
    )
    parser.add_argument(
        "--key-file", default=None, help="privater Schluessel zum Zertifikat (PEM)"
    )
    parser.add_argument(
        "--skip-certs",
        action="store_true",
        help="keine Zertifikatserzeugung im Docker-Image",
    )
    parser.add_argument(
        "--force-certs", action="store_true", help="Zertifikat neu ausstellen"
    )
    parser.add_argument(
        "--http-extra",
        dest="http_extra",
        action="store_true",
        default=None,
        help="zusaetzlich HTTP freigeben (nur Debug)",
    )
    parser.add_argument(
        "--no-http-extra",
        dest="http_extra",
        action="store_false",
        help="HTTP-Freigabe entfernen",
    )
    return parser


def mask_secrets(values: Mapping[str, str]) -> dict[str, str]:
    """Vorschau: Geheimnisse nicht im Klartext ausgeben."""
    return {
        key: ("***" if key in SECRET_KEYS and value else value)
        for key, value in values.items()
    }


def compose_start_command(answers: Answers) -> str:
    """Passender ``docker compose``-Aufruf fuer die gewaehlte Betriebsart.

    Nur LAN **mit** TLS braucht den TLS-Override und das Profil ``lan``
    (Caddy). LAN ohne TLS laeuft mit der normalen Compose-Datei und gibt die
    API direkt auf dem Host-Port frei.
    """
    command = f"docker compose -f {COMPOSE_FILE}"
    if answers.gpu:
        command += f" -f {GPU_COMPOSE_FILE}"
    if answers.lan:
        command += " -f docker-compose.tls.yml"
        if answers.cert_mode == "acme":
            command += f" -f {ACME_COMPOSE_FILE}"
        command += " --profile lan"
    return command + " up -d --build"


def print_summary(
    answers: Answers,
    token: str,
    created_token: bool,
    problems: list[str],
    service_message: str = "",
) -> int:
    title = "Fertig" if not problems else "Fertig - mit offenen Punkten"
    heading(title)
    print(f"  Betriebsart: {answers.mode}")
    print(
        "  Hardware: "
        + ("GPU (NVIDIA/CUDA, float16)" if answers.gpu else "CPU (int8)")
    )
    if answers.lan:
        print(f"  Adresse: https://{answers.host}:{answers.tls_port}")
        for ip in answers.ips:
            literal = f"[{ip}]" if ":" in ip else ip
            print(f"  per IP:  https://{literal}:{answers.tls_port}")
    elif answers.lan_http:
        for ip in answers.ips or ("<IP>",):
            literal = f"[{ip}]" if ":" in ip else ip
            print(f"  Adresse: http://{literal}:{answers.port}  (ohne TLS)")
        if not answers.ips:
            warn(
                "Keine IP in SMEMO_ALLOWED_HOSTS - die API lehnt fremde "
                "Host-Header mit 400 ab (IP nachtragen oder Setup erneut starten)."
            )
    else:
        print(f"  Adresse: http://127.0.0.1:{answers.port}")
    print(f"  Start:   {compose_start_command(answers)}")
    print("  Steuern: python control.py start|stop|status|logs|update|service")
    if answers.service:
        print(
            f"  Autostart: {service_message}"
            if service_message
            else "  Autostart: angefordert - siehe Hinweise unten."
        )
    if created_token:
        print(f"  Token:   {token}")
    if answers.http_extra and not answers.lan_http:
        print(f"  HTTP (Debug): http://<ip>:{answers.port}")
    if answers.lan_http:
        print(
            "  Hinweis: Token und Passwoerter gehen im Klartext ueber das Netz - "
            "nur fuer Tests/Debug (docs/TLS.md)."
        )
        print(f"  Firewall: TCP-Port {answers.port} fuer das LAN freigeben.")
    if answers.lan and answers.cert_mode == "local":
        print("  Hinweis: CA auf den Geraeten installieren (docs/TLS.md §6).")
    if answers.lan and answers.cert_mode == "acme":
        print("  Hinweis: Erster Start braucht Internet (Caddy holt das Zertifikat).")
    if problems:
        print()
        for problem in problems:
            warn(problem)
        return 1
    return 0


def _enable_autostart(answers: Answers) -> tuple[str, str]:
    """Autostart-Dienst einrichten (Windows-Aufgabe, systemd oder launchd)."""
    try:
        import control  # gleicher Ordner wie setup.py
    except Exception as exc:  # noqa: BLE001 - z. B. Installer-Image
        return "", f"Autostart: control.py nicht verfuegbar ({exc})."
    try:
        ok, message = control.install_service(
            ROOT, mode=answers.mode, python_exe=sys.executable, dry_run=False
        )
    except Exception as exc:  # noqa: BLE001 - Setup darf daran nicht scheitern
        return "", f"Autostart konnte nicht eingerichtet werden: {exc}"
    if not ok:
        return "", f"Autostart: {message}"
    return message, ""


def run_setup(args: argparse.Namespace) -> int:
    if args.root:
        configure_paths(Path(args.root))
    print("== Smemo Setup-Assistent (Docker, CLI) ==")
    print(f"Projektordner: {ROOT}")
    env_path = ROOT / ".env"
    config_env_path = CONFIG / ".env"

    if args.check:
        return check_environment(env_path, config_env_path)
    if not (ROOT / COMPOSE_FILE).is_file():
        warn(f"{COMPOSE_FILE} fehlt in {ROOT} - falscher Projektordner (--root)?")

    interactive = resolve_interactive(args)
    if not args.yes and not args.dry_run and not interactive:
        note(
            "Keine Konsole erkannt - Vorgaben, .env und Parameter werden "
            "uebernommen (Dialog: Setup im Terminal starten)."
        )
    if not args.dry_run:
        preflight_targets([env_path, config_env_path])

    env = read_env(env_path)
    token = (args.token or env.get("SMEMO_API_TOKEN") or "").strip()
    created_token = False
    if not token:
        token = new_token(48)
        created_token = True

    answers = collect_answers(env, args, interactive=interactive)
    values = build_env(env, answers, token)

    if args.dry_run:
        print("\n[i] Probelauf - es wurde nichts geschrieben. Geplante Werte:")
        print(render_env(mask_secrets(values), header=_COMPOSE_HEADER))
        if answers.service:
            print(
                "\n[i] Autostart-Dienst wuerde eingerichtet "
                "(python control.py service install)."
            )
        return 0

    info("Schreibe Konfiguration ...")
    write_env_file(values, env_path, header=_COMPOSE_HEADER)
    write_env_file(
        {key: value for key, value in values.items() if key not in SECRET_KEYS},
        config_env_path,
        header=_CONFIG_HEADER,
        drop_keys=SECRET_KEYS,
        container_readable=True,
    )
    ok(f"Compose-.env: {env_path}")
    ok(f"App-Konfiguration (ohne Secrets): {config_env_path}")
    if created_token:
        print(f"[i] Neuer API-Token (bitte notieren): {token}")

    if not (CONFIG / "config.json").is_file():
        warn("config/config.json fehlt - Standardkonfiguration aus dem Repo ergaenzen.")
    hint = config_dir_hint()
    if hint:
        warn(hint)

    try:
        problems = handle_certificates(answers, args, interactive=interactive)
    except SetupError as exc:
        # Konfiguration ist geschrieben; das Zertifikat fehlt nur noch.
        problems = [str(exc)]

    service_message = ""
    if answers.service:
        service_message, service_problem = _enable_autostart(answers)
        if service_problem:
            problems.append(service_problem)
    return print_summary(
        answers, token, created_token, problems, service_message=service_message
    )


def main(argv: list[str] | None = None) -> int:
    _line_buffered_console()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(raw_argv)
    # Ohne jede Angabe ist das Setup ein Dialog (resolve_interactive).
    args.arguments_given = bool(raw_argv)
    try:
        return run_setup(args)
    except SetupAborted as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 130
    except SetupError as exc:
        error(str(exc))
        return 2
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        return 130
    except OSError as exc:
        filename = exc.filename
        error(permission_hint(Path(filename) if filename else None, exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
