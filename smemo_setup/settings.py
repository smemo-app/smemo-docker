"""Headless-Einstellungen: Werte, ``.env``-Ausgabe und Zusammenfassung.

Portiert aus ``launcher/headless.py`` des Smemo-Projekts. Der Dialog liegt in
:mod:`smemo_setup.prompt`, die ``.env``-Grundfunktionen in
:mod:`smemo_setup.envfile`.

Wichtig für Container: ``docker-compose.yml`` liest alle Einstellungen über
``SMEMO_*`` aus der ``.env`` (Umgebung schlägt ``config.json`` im Backend).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from .db import (
    ENGINES,
    ENGINE_LABELS,
    DatabaseSettings,
    default_port,
    env_values as database_env_values,
    normalize_engine,
)
from .envfile import generate_token, read_env
from .lan import LanSettings, build_env_values, parse_ip_list, validate_hostname

#: Standard-Port der Oberfläche (Host-Port; im Container bleibt es 8080).
DEFAULT_PORT = 8080
#: Geprüfter Download (SHA256) über ``app.tools.fetch_whisper``.
DEFAULT_WHISPER = "small"
#: Standard-LLM im Compose-Netz (``ollama``).
DEFAULT_LLM = "llama3.1:8b"
#: Auswahl im Dialog; andere Namen lädt ``faster-whisper`` beim ersten Lauf.
WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3")
#: Modell-Volume im Container (``SMEMO_WHISPER_DOWNLOAD_ROOT``).
WHISPER_ROOT = "/models/whisper"
DEFAULT_TLS_PORT = 8443
DEFAULT_LAN_HOST = "smemo.lan"
#: Mindestlänge, die das Backend für neue Passwörter akzeptiert.
MIN_PASSWORD_LENGTH = 10
_ENV_NAME = ".env"


@dataclass(frozen=True, slots=True)
class HeadlessSettings:
    """Alle Werte, die das Headless-Setup in die ``.env`` schreibt."""

    port: int = DEFAULT_PORT
    whisper_model: str = DEFAULT_WHISPER
    #: Leer = keine lokale KI-Auswertung (Backend nutzt dann den Mock-Provider).
    llm_model: str = DEFAULT_LLM
    database: DatabaseSettings = field(default_factory=DatabaseSettings)
    lan: LanSettings = field(default_factory=LanSettings)
    #: Startpasswort des Admin-Kontos; leer = Backend erzeugt eins und legt es ab.
    admin_password: str = ""

    @property
    def base_url(self) -> str:
        """Adresse, unter der die Oberfläche erreichbar ist."""
        if self.lan.enabled:
            return self.lan.public_origin
        return f"http://127.0.0.1:{self.port}"

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_model.strip())


def parse_port(value: object) -> int:
    """Port prüfen (1–65535)."""
    text = str(value if value is not None else "").strip()
    if not text.isdigit():
        raise ValueError(f"Ungültiger Port: '{text}' (erwartet 1–65535)")
    port = int(text)
    if not 1 <= port <= 65535:
        raise ValueError(f"Port außerhalb 1–65535: {port}")
    return port


def parse_whisper_model(value: object) -> str:
    """Whisper-Modell als Name (``small``) oder Pfad (``/models/whisper/small``)."""
    text = str(value if value is not None else "").strip()
    if not text:
        return DEFAULT_WHISPER
    if text.startswith(("/", "\\")) or "/" in text or "\\" in text:
        return text
    key = text.lower()
    if key not in WHISPER_MODELS:
        raise ValueError(
            f"Unbekanntes Whisper-Modell '{text}'. Erlaubt: {', '.join(WHISPER_MODELS)}"
        )
    return key


def whisper_env_value(model: str) -> str:
    """Wert für ``SMEMO_WHISPER_MODEL`` (Pfad im Modell-Volume)."""
    text = (model or DEFAULT_WHISPER).strip()
    if text.startswith(("/", "\\")) or "/" in text or "\\" in text:
        return text
    return f"{WHISPER_ROOT}/{text}"


def parse_llm_model(value: object) -> str:
    """LLM-Name; ``none``/``off``/``nein``/``aus``/leer schaltet die Auswertung ab."""
    text = str(value if value is not None else "").strip()
    if text.lower() in {
        "",
        "none",
        "off",
        "aus",
        "keins",
        "keine",
        "nein",
        "no",
        "false",
        "0",
        "-",
    }:
        return ""
    return text


def database_from_mapping(payload: Mapping[str, object] | str | None) -> DatabaseSettings:
    """Datenbank-Auswahl aus ``setup.json``/CLI lesen (``sqlite`` als Standard)."""
    if payload is None:
        return DatabaseSettings()
    if isinstance(payload, str):
        payload = {"engine": payload}
    if not isinstance(payload, Mapping):
        raise ValueError("'database' muss ein Objekt oder ein Engine-Name sein")

    engine = normalize_engine(str(payload.get("engine") or payload.get("db_engine") or "sqlite"))
    raw_port = payload.get("port", payload.get("db_port", 0))
    try:
        port = int(str(raw_port).strip() or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Ungültiger Datenbank-Port: {raw_port!r}") from exc
    if port and not 1 <= port <= 65535:
        raise ValueError(f"Datenbank-Port außerhalb 1–65535: {port}")

    def text(*keys: str) -> str:
        for key in keys:
            value = payload.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""

    return DatabaseSettings(
        engine=engine,
        host=text("host", "db_host"),
        port=port,
        name=text("name", "db_name"),
        user=text("user", "db_user"),
        password=text("password", "db_password"),
    )


def lan_from_mapping(payload: Mapping[str, object] | bool | None) -> LanSettings:
    """LAN/TLS-Auswahl aus ``setup.json``/CLI lesen (Standard: nur lokal)."""
    if payload is None:
        return LanSettings()
    if isinstance(payload, bool):
        payload = {"enabled": payload}
    if not isinstance(payload, Mapping):
        raise ValueError("'lan' muss ein Objekt oder true/false sein")

    enabled = bool(payload.get("enabled", False))
    hostname = str(payload.get("hostname") or DEFAULT_LAN_HOST).strip()
    if enabled:
        hostname = validate_hostname(hostname)
    else:
        hostname = hostname or DEFAULT_LAN_HOST
    raw_ips = payload.get("ip_addresses", payload.get("ips", ""))
    if isinstance(raw_ips, str):
        ip_addresses = parse_ip_list(raw_ips)
    elif isinstance(raw_ips, (list, tuple)):
        ip_addresses = tuple(str(item).strip() for item in raw_ips if str(item).strip())
    else:
        ip_addresses = ()
    tls_port = parse_port(payload.get("tls_port", DEFAULT_TLS_PORT))
    pfx_password = str(payload.get("pfx_password") or "").strip() or "smemo"
    disable_break_glass = bool(payload.get("disable_break_glass", True))
    return LanSettings(
        enabled=enabled,
        hostname=hostname,
        ip_addresses=ip_addresses,
        tls_port=tls_port,
        pfx_password=pfx_password,
        disable_break_glass=disable_break_glass,
    )


def settings_from_mapping(payload: Mapping[str, object] | None) -> HeadlessSettings:
    """``setup.json`` (oder ein CLI-Overlay) in :class:`HeadlessSettings` wandeln."""
    data: Mapping[str, object] = payload or {}
    base = HeadlessSettings()

    port = parse_port(data.get("port", base.port))
    whisper_model = parse_whisper_model(data.get("whisper_model", base.whisper_model))

    raw_llm = data.get("llm_model", data.get("llm"))
    if raw_llm is None:
        llm_model = base.llm_model
    elif isinstance(raw_llm, bool):
        llm_model = DEFAULT_LLM if raw_llm else ""
    else:
        llm_model = parse_llm_model(raw_llm)

    database = database_from_mapping(data.get("database", data.get("db")))
    lan = lan_from_mapping(data.get("lan"))
    admin_password = str(data.get("admin_password") or "").strip()

    return HeadlessSettings(
        port=port,
        whisper_model=whisper_model,
        llm_model=llm_model,
        database=database,
        lan=lan,
        admin_password=admin_password,
    )


#: Reihenfolge und Überschriften der ``.env``-Blöcke.
SECTION_ORDER: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Netzwerk", ("SMEMO_PORT", "SMEMO_BIND_ADDRESS")),
    ("Modelle", ("SMEMO_WHISPER_MODEL", "SMEMO_OLLAMA_MODEL", "SMEMO_LLM_BACKEND")),
    ("KI-Dienst", ("SMEMO_OLLAMA_URL",)),
    (
        "Datenbank (vorbereitet - aktiv ist SQLite)",
        (
            "SMEMO_DB_ENGINE",
            "SMEMO_DB_HOST",
            "SMEMO_DB_PORT",
            "SMEMO_DB_NAME",
            "SMEMO_DB_USER",
            "SMEMO_DB_PASSWORD",
        ),
    ),
    ("Benutzer", ("SMEMO_ADMIN_INITIAL_PASSWORD",)),
    (
        "TLS / LAN",
        (
            "SMEMO_LAN_BIND",
            "SMEMO_TLS_PORT",
            "SMEMO_PUBLIC_HOST",
            "SMEMO_PUBLIC_ORIGIN",
            "SMEMO_ALLOWED_HOSTS",
            "SMEMO_COOKIE_SECURE",
            "SMEMO_HSTS_SECONDS",
            "SMEMO_ALLOW_INSECURE",
            "SMEMO_GATE_MODE",
            "SMEMO_BREAK_GLASS",
        ),
    ),
    ("Zugang", ("SMEMO_API_TOKEN",)),
)


def env_values(settings: HeadlessSettings) -> dict[str, str]:
    """``.env``-Werte des Setups (der Zugangs-Token gehört nicht dazu)."""
    values: dict[str, str] = {
        "SMEMO_PORT": str(settings.port),
        "SMEMO_WHISPER_MODEL": whisper_env_value(settings.whisper_model),
        # Ohne lokales LLM antwortet der Mock-Provider statt mit Fehlern.
        "SMEMO_OLLAMA_MODEL": settings.llm_model or DEFAULT_LLM,
        "SMEMO_LLM_BACKEND": "ollama" if settings.llm_enabled else "mock",
        "SMEMO_OLLAMA_URL": "http://ollama:11434",
        "SMEMO_ADMIN_INITIAL_PASSWORD": settings.admin_password,
    }
    values.update(build_env_values(settings.lan))
    values.update(database_env_values(settings.database))
    # Lokal bleibt der Token Break-Glass-Zugang (CLI/Aufnahme-Client/App).
    # Im LAN-Betrieb mit Benutzerkonten wird er bewusst entzogen (nur Anmeldung).
    values["SMEMO_BREAK_GLASS"] = (
        "false" if settings.lan.enabled and settings.lan.disable_break_glass else "true"
    )
    # Kein Standard-Login admin/admin: ohne Startpasswort erzeugt das Backend eins
    # und legt es in <data>/initial-admin-password.txt (0600) ab.
    values["SMEMO_ALLOW_DEFAULT_ADMIN"] = "false"
    return values


def render_env(values: Mapping[str, str]) -> str:
    """``.env``-Text mit Kommentaren und stabiler Reihenfolge erzeugen."""
    lines = [
        "# Smemo - Umgebung und Secrets (vom Headless-Setup erzeugt).",
        "# Einstellungen (Schwellen, Limits) stehen in backend/config.json;",
        "# Werte hier haben Vorrang. Diese Datei kann Zugangsdaten enthalten und",
        "# gehoert deshalb nicht ins Repository (siehe .gitignore).",
        "",
    ]
    used: set[str] = set()
    for title, keys in SECTION_ORDER:
        block = [(key, values[key]) for key in keys if key in values]
        if not block:
            continue
        rules = "-" * max(3, 66 - len(title))
        lines.append(f"# --- {title} {rules}")
        for key, value in block:
            lines.append(f"{key}={value}")
            used.add(key)
        lines.append("")
    remaining = [(key, value) for key, value in values.items() if key not in used]
    if remaining:
        lines.append("# --- Weitere Werte " + "-" * 48)
        lines.extend(f"{key}={value}" for key, value in remaining)
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def apply(settings: HeadlessSettings, root: Path, *, dry_run: bool = False) -> Path:
    """Werte in ``<root>/.env`` schreiben (bestehende Schlüssel bleiben erhalten)."""
    base = Path(root)
    env_path = base / _ENV_NAME
    values = read_env(env_path)
    # Alte Installationen nicht zerstören: nur setzen, was das Setup kennt.
    values.update(env_values(settings))
    if not (values.get("SMEMO_API_TOKEN") or "").strip():
        values["SMEMO_API_TOKEN"] = generate_token()
    text = render_env(values)
    if dry_run:
        return env_path
    base.mkdir(parents=True, exist_ok=True)
    env_path.write_text(text, encoding="utf-8")
    try:  # Windows kennt keine 0600-Rechte - best effort
        env_path.chmod(0o600)
    except OSError:  # pragma: no cover - Windows/Container
        pass
    return env_path


def token_from_env(root: Path) -> str:
    """Zugangs-Token aus ``<root>/.env`` (leer, wenn nicht vorhanden)."""
    return (read_env(Path(root) / _ENV_NAME).get("SMEMO_API_TOKEN") or "").strip()


def summary(settings: HeadlessSettings, root: Path) -> list[str]:
    """Menschenlesbare Zusammenfassung für das Protokoll."""
    token = token_from_env(root)
    lines = [
        f"Adresse:       {settings.base_url}",
        "Benutzer:      admin",
        (
            "Startpasswort: aus dem Setup"
            if settings.admin_password
            else "Startpasswort: zufällig beim ersten Start (initial-admin-password.txt im Daten-Volume)"
        ),
        f"Zugangs-Token: {token or '(fehlt)'}",
        f"Whisper:       {whisper_env_value(settings.whisper_model)}",
        f"KI-Modell:     {settings.llm_model or 'keins (Mock-Auswertung)'}",
        f"Datenbank:     {settings.database.label}",
        (
            f"LAN/TLS:       https://{settings.lan.hostname}:{settings.lan.tls_port}"
            if settings.lan.enabled
            else "LAN/TLS:       nur lokal (127.0.0.1)"
        ),
        "Backup:        <data>/keys/master.key getrennt sichern - ohne sie sind",
        "               verschluesselte Aufnahmen spaeter nicht mehr lesbar.",
    ]
    if settings.admin_password and len(settings.admin_password) < MIN_PASSWORD_LENGTH:
        lines.append(
            f"Hinweis:       Startpasswort kuerzer als {MIN_PASSWORD_LENGTH} Zeichen."
        )
    if settings.lan.enabled:
        lines.append(
            "Hinweis:       LAN braucht Zertifikate + Caddyfile in den Volumes "
            "'certs'/'caddy-conf' (docs/HEADLESS.md) und das Compose-Profil 'lan'."
        )
    return lines


def example_setup() -> dict[str, object]:
    """Beispiel für ``setup.json`` (dokumentiert alle Schlüssel)."""
    return {
        "port": DEFAULT_PORT,
        "whisper_model": DEFAULT_WHISPER,
        "llm_model": DEFAULT_LLM,
        "admin_password": "",
        "lan": {
            "enabled": False,
            "hostname": DEFAULT_LAN_HOST,
            "ip_addresses": [],
            "tls_port": DEFAULT_TLS_PORT,
        },
        "database": {
            "engine": "sqlite",
            "host": "",
            "port": 0,
            "name": "",
            "user": "",
            "password": "",
        },
    }


__all__ = [
    "DEFAULT_LAN_HOST",
    "DEFAULT_LLM",
    "DEFAULT_PORT",
    "DEFAULT_TLS_PORT",
    "DEFAULT_WHISPER",
    "ENGINES",
    "ENGINE_LABELS",
    "HeadlessSettings",
    "MIN_PASSWORD_LENGTH",
    "SECTION_ORDER",
    "WHISPER_MODELS",
    "WHISPER_ROOT",
    "apply",
    "database_from_mapping",
    "default_port",
    "env_values",
    "example_setup",
    "lan_from_mapping",
    "normalize_engine",
    "parse_llm_model",
    "parse_port",
    "parse_whisper_model",
    "render_env",
    "settings_from_mapping",
    "summary",
    "token_from_env",
    "whisper_env_value",
]


