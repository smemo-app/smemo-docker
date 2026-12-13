#!/usr/bin/env python3
"""Smemo Docker-Control: start, stop, restart, status, logs und down.

Läuft **auf dem Host** (Docker Engine/Desktop) oder im **Installer-Container**
(Docker-Socket und Projekt unter ``/install/smemo``). Der normale API-Container
hat absichtlich keinen Docker-Socket – dort funktioniert das Skript nicht.

Beispiele::

    python control.py start
    python control.py start --build
    python control.py stop
    python control.py restart
    python control.py status
    python control.py logs -f
    python control.py down --volumes --yes

Der Compose-Ordner wird über ``--root``, ``SMEMO_ROOT``, das aktuelle
Verzeichnis oder ``/install/smemo`` gefunden. Die LAN/TLS-Konfiguration wird aus
``SMEMO_LAN_BIND``/``SMEMO_PUBLIC_ORIGIN`` in der ``.env`` erkannt.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path

COMPOSE_NAME = "docker-compose.yml"
INSTALL_ROOT = Path("/install/smemo")
DEFAULT_TIMEOUT = 120
DEFAULT_LOG_LINES = 100


class ControlError(RuntimeError):
    """Fehler mit einer für Anwender verständlichen Meldung."""


def read_env(path: Path) -> dict[str, str]:
    """Einfache ``KEY=WERT``-Datei lesen (Kommentare/Leerzeilen ignorieren)."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def resolve_root(
    value: str | None,
    *,
    cwd: Path | None = None,
    script_dir: Path | None = None,
) -> Path:
    """Compose-Ordner bestimmen (explizit, Umgebung, cwd, Installer-Pfad)."""
    explicit = (value or "").strip()
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not (path / COMPOSE_NAME).is_file():
            raise ControlError(f"Keine {COMPOSE_NAME} in: {path}")
        return path

    env_root = (os.environ.get("SMEMO_ROOT") or "").strip()
    if env_root:
        path = Path(env_root).expanduser().resolve()
        if not (path / COMPOSE_NAME).is_file():
            raise ControlError(
                f"SMEMO_ROOT zeigt nicht auf einen Compose-Ordner: {path}"
            )
        return path

    candidates = [
        cwd or Path.cwd(),
        INSTALL_ROOT,
        script_dir or Path(__file__).resolve().parent,
    ]
    for candidate in candidates:
        path = candidate.expanduser().resolve()
        if (path / COMPOSE_NAME).is_file():
            return path
    raise ControlError(
        "Kein Smemo-Compose-Ordner gefunden. Mit --root <ordner> angeben "
        "(erwartet: docker-compose.yml)."
    )


def resolve_files(root: Path, requested: Sequence[str] | None) -> list[Path]:
    """Compose-Dateien: Standard plus optionale ``--file``-Overrides."""
    files = [root / COMPOSE_NAME]
    for item in requested or ():
        path = Path(item).expanduser()
        if not path.is_absolute():
            path = root / path
        path = path.resolve()
        if not path.is_file():
            raise ControlError(f"Compose-Datei nicht gefunden: {path}")
        if path not in files:
            files.append(path)
    return files


def lan_enabled(env: Mapping[str, str]) -> bool:
    """LAN/TLS anhand der Setup-Werte erkennen."""
    bind = (env.get("SMEMO_LAN_BIND") or "").strip().lower()
    origin = (env.get("SMEMO_PUBLIC_ORIGIN") or "").strip().lower()
    return bind not in {"", "127.0.0.1", "localhost", "::1"} or origin.startswith(
        "https://"
    )


def compose_prefix(docker: str, files: Sequence[Path], *, lan: bool) -> list[str]:
    """Basisaufruf für ``docker compose`` inklusive Dateien und Profil."""
    command = [docker, "compose"]
    for path in files:
        command += ["-f", str(path)]
    if lan:
        command += ["--profile", "lan"]
    return command


def find_docker(explicit: str | None = None) -> str:
    """Docker-CLI finden (``--docker`` oder PATH)."""
    wanted = (explicit or os.environ.get("SMEMO_DOCKER") or "docker").strip()
    found = shutil.which(wanted)
    if not found:
        raise ControlError(
            f"Docker-CLI '{wanted}' nicht gefunden. Docker Desktop/Engine starten "
            "oder --docker <pfad> setzen."
        )
    return found


def _confirm_volumes(yes: bool) -> bool:
    if yes:
        return True
    print(
        "WARNUNG: --volumes löscht Datenbank, Aufnahmen, Keys und Modelle "
        "unwiderruflich.",
        file=sys.stderr,
    )
    if not sys.stdin.isatty():
        raise ControlError(
            "Ohne Konsole nur mit --yes: python control.py down --volumes --yes"
        )
    answer = input("Wirklich alle Volumes löschen? (j/N) ").strip().lower()
    return answer in {"j", "ja", "y", "yes"}


def _health(env: Mapping[str, str]) -> tuple[bool, str]:
    """Lokalen /api/health-Endpunkt prüfen (ohne Zusatzabhängigkeit)."""
    port = (env.get("SMEMO_PORT") or "8080").strip()
    if not port.isdigit():
        port = "8080"
    url = f"http://127.0.0.1:{port}/api/health"
    headers = {}
    token = (env.get("SMEMO_API_TOKEN") or "").strip()
    if token:
        headers["X-API-Token"] = token
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=4) as response:
            return response.status == 200, url
    except (urllib.error.URLError, OSError) as exc:
        return False, f"{url} ({exc})"


def _common_parser() -> argparse.ArgumentParser:
    """Optionen, die vor oder nach dem Unterbefehl stehen dürfen."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--root", default=argparse.SUPPRESS, help="Compose-Ordner (Default: Autostart)"
    )
    common.add_argument(
        "--file",
        action="append",
        default=argparse.SUPPRESS,
        help="zusätzliche Compose-Datei (mehrfach möglich, z. B. TLS-Override)",
    )
    common.add_argument(
        "--docker", default=argparse.SUPPRESS, help="Docker-CLI (Default: docker)"
    )
    common.add_argument(
        "--service", default=argparse.SUPPRESS, help="nur diesen Dienst ansprechen"
    )
    common.add_argument(
        "--lan",
        dest="lan",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Compose-Profil 'lan'",
    )
    common.add_argument(
        "--no-lan",
        dest="lan",
        action="store_false",
        default=argparse.SUPPRESS,
        help="kein LAN-Profil",
    )
    common.add_argument(
        "--yes",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Rückfragen bejahen (z. B. down --volumes)",
    )
    common.add_argument(
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Befehle nur anzeigen, nicht ausführen",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="control.py",
        description="Smemo-Container steuern (Docker Compose).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
        epilog=(
            "Beispiele:\n"
            "  python control.py start --build\n"
            "  python control.py stop\n"
            "  python control.py restart\n"
            "  python control.py status\n"
            "  python control.py logs -f\n"
            "  python control.py down\n"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    start = commands.add_parser("start", help="Container starten", parents=[common])
    start.add_argument("--build", action="store_true", help="Image vorher bauen")
    start.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT, help="Wartezeit in Sekunden"
    )

    commands.add_parser("stop", help="Container anhalten (Daten bleiben)", parents=[common])
    restart = commands.add_parser(
        "restart", help="Container neu erzeugen/neu starten", parents=[common]
    )
    restart.add_argument(
        "--soft", action="store_true", help="nur 'docker compose restart' (keine Env-Neuladung)"
    )

    commands.add_parser("status", help="Status und /api/health anzeigen", parents=[common])

    commands.add_parser(
        "diagnose",
        help="Compose-Status, Env-Prüfung und API-Logs ausgeben",
        parents=[common],
    )

    logs = commands.add_parser("logs", help="API-Logs anzeigen", parents=[common])
    logs.add_argument("-f", "--follow", action="store_true", help="live verfolgen")
    logs.add_argument(
        "--lines", type=int, default=DEFAULT_LOG_LINES, help="Anzahl der Zeilen"
    )

    down = commands.add_parser(
        "down", help="Container/Netz entfernen (Volumes bleiben)", parents=[common]
    )
    down.add_argument(
        "--volumes", action="store_true", help="zusätzlich alle Volumes löschen"
    )
    return parser
def _execute(command: Sequence[str], root: Path, *, dry_run: bool) -> int:
    printable = shlex.join(list(command))
    if dry_run:
        print(f"+ cd {shlex.quote(str(root))} && {printable}")
        return 0
    try:
        return subprocess.run(command, cwd=str(root), check=False).returncode
    except FileNotFoundError as exc:
        raise ControlError(f"Befehl nicht gefunden: {command[0]}") from exc
    except OSError as exc:
        raise ControlError(f"Befehl konnte nicht gestartet werden: {exc}") from exc


def run(args: argparse.Namespace) -> int:
    root = resolve_root(getattr(args, "root", None))
    files = resolve_files(root, getattr(args, "file", None))
    docker = find_docker(getattr(args, "docker", None))
    env = read_env(root / ".env")
    configured_lan = getattr(args, "lan", None)
    use_lan = configured_lan if configured_lan is not None else lan_enabled(env)

    if not (root / ".env").is_file():
        print(
            f"[ii] Keine .env in {root} – Compose nutzt nur die Umgebung.",
            file=sys.stderr,
        )

    base = compose_prefix(docker, files, lan=use_lan)
    service = (getattr(args, "service", None) or "").strip() or None

    if args.command == "diagnose":
        print(f"Projektordner: {root}")
        print(f".env:          {'vorhanden' if (root / '.env').is_file() else 'FEHLT'}")
        print(
            "API-Token:     "
            f"{'gesetzt' if (env.get('SMEMO_API_TOKEN') or '').strip() else 'FEHLT'}"
        )
        print(f"LAN/TLS:       {'aktiv' if use_lan else 'aus'}")
        code = _execute(
            [*base, "ps", "--all"], root, dry_run=getattr(args, "dry_run", False)
        )
        print("\n--- API-Logs (letzte 100 Zeilen) ---")
        logs_code = _execute(
            [*base, "logs", "--tail", "100", "api"],
            root,
            dry_run=getattr(args, "dry_run", False),
        )
        return code or logs_code

    if args.command == "start":
        command = [
            *base,
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            str(args.timeout),
        ]
        if args.build:
            command.append("--build")
        if service:
            command.append(service)
    elif args.command == "stop":
        command = [*base, "stop"]
        if service:
            command.append(service)
    elif args.command == "restart":
        if args.soft:
            command = [*base, "restart"]
            if service:
                command.append(service)
        else:
            command = [
                *base,
                "up",
                "-d",
                "--force-recreate",
                "--wait",
                "--wait-timeout",
                str(DEFAULT_TIMEOUT),
            ]
            if service:
                command.append(service)
    elif args.command == "status":
        command = [*base, "ps"]
        if service:
            command.append(service)
    elif args.command == "logs":
        command = [*base, "logs", "--tail", str(max(1, args.lines))]
        if args.follow:
            command.append("-f")
        command.append(service or "api")
    elif args.command == "down":
        if service:
            raise ControlError("down unterstützt keinen --service (alle Dienste).")
        if args.volumes and not _confirm_volumes(getattr(args, "yes", False)):
            print("Abgebrochen – Volumes bleiben erhalten.", file=sys.stderr)
            return 1
        command = [*base, "down"]
        if args.volumes:
            command.append("--volumes")
    else:  # pragma: no cover - argparse verhindert das
        raise ControlError(f"Unbekannter Befehl: {args.command}")

    sys.stdout.flush()
    code = _execute(command, root, dry_run=getattr(args, "dry_run", False))

    if args.command == "start" and code != 0 and not getattr(args, "dry_run", False):
        print(
            "\nStart fehlgeschlagen – letzte API-Logs (Ursache steht unten):",
            file=sys.stderr,
        )
        _execute([*base, "logs", "--tail", "80", "api"], root, dry_run=False)
        print(
            "Hinweis: python control.py diagnose   (Status + Logs + Env-Prüfung)",
            file=sys.stderr,
        )

    if args.command == "status" and not getattr(args, "dry_run", False):
        ok, detail = _health(env)
        print(f"API: {'erreichbar' if ok else 'nicht erreichbar'} – {detail}")
        if not ok:
            print("Tipp: python control.py diagnose   (Status + API-Logs)")
        if code == 0 and not ok:
            code = 1
    elif args.command == "down" and code == 0 and not getattr(args, "dry_run", False):
        if args.volumes:
            print("Container und alle Smemo-Volumes wurden entfernt.")
        else:
            print("Container entfernt; Daten- und Modell-Volumes bleiben erhalten.")
    elif args.command == "start" and code == 0 and not getattr(args, "dry_run", False):
        port = (env.get("SMEMO_PORT") or "8080").strip()
        print(f"Smemo gestartet – Oberfläche: http://127.0.0.1:{port}")
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run(args)
    except ControlError as exc:
        print(f"[xx] {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
