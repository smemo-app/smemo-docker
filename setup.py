#!/usr/bin/env python3
"""Smemo Setup-Assistent (CLI) fuer den Docker-Betrieb. Aufruf:  python setup.py

Fuehrt durch die wichtigsten Einstellungen (Token, Admin-Passwort, Betriebsart,
TLS/HTTP, Zertifikat) und schreibt die ``.env`` (Compose) sowie ``config/.env``
(App-seitig). Zertifikate werden im ``smemo/api:headless``-Image erzeugt.
"""
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CERTS = ROOT / "certs"
CADDY = ROOT / "caddy"
CONFIG = ROOT / "config"
IMAGE = "smemo/api:headless"
CONTAINER_UID = int(os.environ.get("SMEMO_RUN_UID", "10001"))
CONTAINER_GID = int(os.environ.get("SMEMO_RUN_GID", "10001"))
_TOKEN_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def ask(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    raw = input(f"{label}{suffix}: ").strip()
    return raw or default


def ask_yes(label: str, default: bool = True) -> bool:
    raw = input(f"{label} (j/n) [{'j' if default else 'n'}]: ").strip().lower()
    if not raw:
        return default
    return raw.startswith(("j", "y"))


def ask_choice(label: str, options: list[str], default: str) -> str:
    print(label)
    for index, option in enumerate(options, 1):
        mark = " (Standard)" if option == default else ""
        print(f"  {index}) {option}{mark}")
    while True:
        raw = ask("Auswahl", str(options.index(default) + 1))
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1]
        print("  Bitte eine Zahl aus der Liste eingeben.")


def new_token(length: int = 48) -> str:
    return "".join(secrets.choice(_TOKEN_ALPHABET) for _ in range(max(16, length)))


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def write_env(values: dict[str, str], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"{k}={v}" for k, v in values.items()) + "\n", encoding="utf-8")
    # Zugangsdaten: nur der Eigentümer darf lesen (Windows/Container: best effort).
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover - Windows/Container
        pass
    return path


def make_container_readable(path: Path) -> None:
    """Config-Datei für den API-Container (UID/GID 10001) lesbar machen.

    ``config/.env`` wird vom API-Container gelesen, der als eigener Benutzer
    läuft. Wird das Setup mit ``sudo`` ausgeführt, entsteht die Datei sonst als
    ``root:root 0600`` und der Start scheitert mit ``Permission denied``.
    """
    if os.name != "posix":
        return
    try:
        os.chown(path, CONTAINER_UID, CONTAINER_GID)
    except OSError:
        # Kein Root: world-readable als Fallback (die Datei enthält keine
        # SMEMO_API_TOKEN/Admin-Passwörter – siehe SECRET_KEYS).
        try:
            path.chmod(0o644)
        except OSError:
            pass
    else:
        try:
            path.chmod(0o640)
        except OSError:
            pass


#: Werte, die Geheimnisse enthalten – sie gehören nur in die Compose-``.env``,
#: nicht zusätzlich in ``config/.env`` (das Backend liest sie aus der Umgebung).
SECRET_KEYS = frozenset(
    {"SMEMO_API_TOKEN", "SMEMO_ADMIN_INITIAL_PASSWORD", "SMEMO_REMOTE_LLM_API_KEY", "SMEMO_GIT_TOKEN"}
)


def _docker() -> str | None:
    return shutil.which("docker")


def _ensure_image() -> bool:
    """api-Image bauen, falls es noch nicht existiert (klont das Server-Repo)."""
    docker = _docker()
    if docker is None:
        return False
    if subprocess.call([docker, "image", "inspect", IMAGE],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
        return True
    print("[i] Baue api-Image (ruft das Server-Repo ab) ...")
    return subprocess.call([docker, "compose", "build", "api"]) == 0


def gen_certificate(host: str, ips: list[str]) -> None:
    """Lokale CA + Server-Zertifikat im api-Image erzeugen und Anleitung ausgeben."""
    if _docker() is None:
        print("\n[!] Docker nicht gefunden - Zertifikat bitte im Image erzeugen (siehe docs/TLS.md).")
        return
    if not _ensure_image():
        print("[!] api-Image fehlt und konnte nicht gebaut werden (SMEMO_GIT_TOKEN gesetzt?).")
        return
    CERTS.mkdir(parents=True, exist_ok=True)
    args = [
        _docker() or "docker", "run", "--rm", "--user", "root",
        "-v", f"{CERTS}:/certs", IMAGE,
        "python", "-m", "app.certificates",
        "--host", host, "--out", "/certs", "--print-install-help",
    ]
    for ip in ips:
        args += ["--ip", ip]
    print("\n[i] Erzeuge Zertifikat im api-Image ...")
    if subprocess.call(args) != 0:
        print("[!] Zertifikatserzeugung fehlgeschlagen (Ausgabe oben).")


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
        "\theader {\n\t\t-Server\n\t}\n}\n"
    )
    CADDY.mkdir(parents=True, exist_ok=True)
    (CADDY / "Caddyfile").write_text(content, encoding="utf-8")
    print(f"[ok] Caddyfile geschrieben: {CADDY / 'Caddyfile'}")


def write_caddyfile_acme(email: str, host: str) -> None:
    content = (
        "{\n"
        f"\temail {email}\n"
        "\tadmin off\n}\n\n"
        f"https://{host} {{\n"
        "\tencode zstd gzip\n"
        "\treverse_proxy api:8080 {\n"
        "\t\theader_up X-Forwarded-Proto https\n"
        "\t\theader_up X-Forwarded-Host {host}\n\t}\n"
        "\theader {\n\t\t-Server\n\t}\n}\n"
    )
    CADDY.mkdir(parents=True, exist_ok=True)
    (CADDY / "Caddyfile").write_text(content, encoding="utf-8")
    print(f"[ok] ACME-Caddyfile geschrieben: {CADDY / 'Caddyfile'}")
    print("    Voraussetzung: oeffentliche Domain + Ports 80 UND 443 erreichbar (LE-Profil).")


def per_os_help() -> None:
    print("\n=== CA auf den Geraeten installieren (nur bei lokaler CA noetig) ===")
    print("Windows: certs\\smemo-ca.crt doppelklicken -> Vertrauenswuerdige Stammzertifizierungsstellen")
    print("Linux:   sudo cp certs/smemo-ca.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates")
    print("macOS:   Schluesselbund -> Immer vertrauen")
    print("Android: certs/smemo-ca.cer als 'CA-Zertifikat' installieren")
    print("iOS:     certs/smemo-ca.cer als Profil -> Zertifikatsvertrauen aktivieren")


def main() -> int:
    print("== Smemo Setup-Assistent (Docker, CLI) ==")
    env_path = ROOT / ".env"
    env = read_env(env_path)

    token = env.get("SMEMO_API_TOKEN", "").strip()
    if not token:
        token = new_token(48)
        print(f"[i] Neuer API-Token erzeugt: {token}  (wird nur hier angezeigt – bitte notieren)")
    else:
        print("[i] Vorhandener API-Token bleibt erhalten.")
    env["SMEMO_API_TOKEN"] = token

    password = ask(
        "Admin-Startpasswort (leer = zufälliges Passwort in <data>/initial-admin-password.txt)",
        env.get("SMEMO_ADMIN_INITIAL_PASSWORD", ""),
    )
    env["SMEMO_ADMIN_INITIAL_PASSWORD"] = password
    allow_default = False
    if not password:
        allow_default = ask_yes(
            "Standard-Login admin/admin erlauben (nicht empfohlen)", False
        )
    env["SMEMO_ALLOW_DEFAULT_ADMIN"] = "true" if allow_default else "false"
    port = ask("Host-Port der Oberflaeche", env.get("SMEMO_PORT", "8080"))
    env["SMEMO_PORT"] = port

    mode = ask_choice(
        "Betriebsart", ["nur lokal (Loopback)", "LAN/Netz mit TLS"], "LAN/Netz mit TLS"
    )
    lan = mode.startswith("LAN")
    http_extra = ask_yes("Zusaetzlich unverschluesseltes HTTP erlauben (nur Debug)?", False)

    host = env.get("SMEMO_PUBLIC_HOST", "smemo.lan")
    ips: list[str] = []
    cert_mode = "lokal"
    if lan:
        host = ask("Hostname (z. B. smemo.lan)", host)
        raw_ips = ask("Weitere IP-Adressen (kommagetrennt, leer = keine)", "")
        ips = [item.strip() for item in raw_ips.replace(";", ",").split(",") if item.strip()]
        tls_port = ask("TLS-Port", env.get("SMEMO_TLS_PORT", "8443"))
        cert_mode = ask_choice(
            "Zertifikat",
            ["lokale CA (klassisch)", "Let's Encrypt (ACME)", "eigenes Zertifikat"],
            "lokale CA (klassisch)",
        )
        env["SMEMO_LAN_BIND"] = "0.0.0.0"
        env["SMEMO_TLS_PORT"] = tls_port
        env["SMEMO_PUBLIC_HOST"] = host
        env["SMEMO_PUBLIC_ORIGIN"] = f"https://{host}:{tls_port}"
        env["SMEMO_ALLOWED_HOSTS"] = ",".join([host, *ips])
        env["SMEMO_COOKIE_SECURE"] = "always"
        env["SMEMO_HSTS_SECONDS"] = "31536000"
        # LAN: Benutzertrennung gilt – der Token ist kein Admin-Break-Glass.
        env["SMEMO_BREAK_GLASS"] = "false"
    else:
        env["SMEMO_LAN_BIND"] = "127.0.0.1"
        env["SMEMO_PUBLIC_ORIGIN"] = ""
        env["SMEMO_ALLOWED_HOSTS"] = ""
        env["SMEMO_COOKIE_SECURE"] = "auto"
        env["SMEMO_HSTS_SECONDS"] = "0"
        # Lokal bewusst: Token darf als Admin-Break-Glass für Client/App dienen.
        env["SMEMO_BREAK_GLASS"] = "true"

    if http_extra:
        env["SMEMO_BIND_ADDRESS"] = "0.0.0.0"
        if not lan:
            env["SMEMO_COOKIE_SECURE"] = "auto"
        current_hosts = [h for h in env.get("SMEMO_ALLOWED_HOSTS", "").split(",") if h]
        for extra_host in ["127.0.0.1", *ips]:
            if extra_host:
                current_hosts.append(extra_host)
        env["SMEMO_ALLOWED_HOSTS"] = ",".join(dict.fromkeys(current_hosts))

    write_env(env, env_path)
    CONFIG.mkdir(parents=True, exist_ok=True)
    # Secrets bleiben ausschließlich in der Compose-``.env``; ``config/.env``
    # enthält nur Einstellungen (weniger Kopien von Zugangsdaten).
    write_env({k: v for k, v in env.items() if k not in SECRET_KEYS}, CONFIG / ".env")
    make_container_readable(CONFIG / ".env")
    print(f"\n[ok] .env geschrieben: {env_path} (+ {CONFIG / '.env'}, ohne Secrets)")
    if not password and not allow_default:
        print("[i] Admin-Startpasswort: wird beim ersten Start zufällig erzeugt und")
        print("    liegt danach im Daten-Volume als initial-admin-password.txt (0600).")
    if not (CONFIG / "config.json").is_file():
        print("[!] config/config.json fehlt - lege die Standard-Konfiguration an (siehe Repo/config).")

    if lan:
        CERTS.mkdir(parents=True, exist_ok=True)
        if cert_mode.startswith("lokale"):
            write_caddyfile_classic(host, ips)
            gen_certificate(host, ips)
            per_os_help()
        elif cert_mode.startswith("Let"):
            write_caddyfile_acme(ask("E-Mail fuer Let's Encrypt", ""), host)
        else:
            write_caddyfile_classic(host, ips)
            print("\n[i] Eigenes Zertifikat: lege certs/server.crt und certs/server.key ab (PEM inkl. Kette).")
            print("    Der Name muss zu SMEMO_PUBLIC_HOST passen.")

    tls_port = env.get("SMEMO_TLS_PORT", "8443")
    addr = f"https://{host}:{tls_port}" if lan else f"http://127.0.0.1:{port}"
    print("\n== Fertig ==")
    print(f"  Adresse: {addr}")
    if lan:
        for ip in ips:
            print(f"  per IP:  https://{ip}:{tls_port}")
        print("  Start:   docker compose -f docker-compose.yml -f docker-compose.tls.yml --profile lan up -d --build")
    else:
        print("  Start:   docker compose up -d --build")
    if http_extra:
        print(f"  HTTP (Debug): http://<ip>:{port}  -> Host in SMEMO_ALLOWED_HOSTS, SMEMO_COOKIE_SECURE=auto")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        raise SystemExit(1)
