"""Headless-Setup: Werte, ``.env``-Ausgabe und Konsolen-Dialog."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from smemo_setup.envfile import read_env
from smemo_setup.prompt import prompt_settings
from smemo_setup.settings import (
    DEFAULT_LLM,
    DEFAULT_WHISPER,
    HeadlessSettings,
    apply,
    env_values,
    example_setup,
    parse_llm_model,
    parse_port,
    parse_whisper_model,
    render_env,
    settings_from_mapping,
    summary,
    token_from_env,
    whisper_env_value,
)


def fake_console(answers: list[str]) -> tuple[object, list[str]]:
    """Ersatz für ``input``/``print``: Antworten der Reihe nach, Ausgabe sammeln."""
    remaining = list(answers)
    printed: list[str] = []

    def ask(_prompt: str) -> str:
        if not remaining:
            raise AssertionError("Es wurden mehr Fragen gestellt als erwartet")
        return remaining.pop(0)

    def out(text: str) -> None:
        printed.append(text)

    return (ask, out), printed


def test_parse_port_accepts_and_rejects() -> None:
    assert parse_port("8080") == 8080
    assert parse_port(9090) == 9090
    for value in ("", "abc", "0", "70000"):
        with pytest.raises(ValueError):
            parse_port(value)


def test_parse_whisper_model_name_and_path() -> None:
    assert parse_whisper_model("") == DEFAULT_WHISPER
    assert parse_whisper_model("Small") == "small"
    assert parse_whisper_model("large-v3") == "large-v3"
    # Pfad bleibt unverändert (z. B. aus einer bestehenden Installation)
    assert parse_whisper_model("/models/whisper/mine") == "/models/whisper/mine"
    with pytest.raises(ValueError):
        parse_whisper_model("enormous")


def test_whisper_env_value_maps_to_model_volume() -> None:
    assert whisper_env_value("small") == "/models/whisper/small"
    assert whisper_env_value("/data/models/x") == "/data/models/x"


def test_parse_llm_model_switch_off() -> None:
    assert parse_llm_model("llama3.1:8b") == "llama3.1:8b"
    for value in ("", "none", "AUS", "0", "-", None):
        assert parse_llm_model(value) == ""


def test_settings_from_mapping_defaults() -> None:
    settings = settings_from_mapping({})
    assert settings.port == 8080
    assert settings.whisper_model == DEFAULT_WHISPER
    assert settings.llm_model == DEFAULT_LLM
    assert settings.database.engine == "sqlite"
    assert settings.lan.enabled is False
    assert settings.base_url == "http://127.0.0.1:8080"


def test_settings_from_mapping_reads_all_blocks() -> None:
    payload = {
        "port": 8090,
        "whisper_model": "medium",
        "llm": False,
        "admin_password": "streng-geheim-123",
        "lan": {
            "enabled": True,
            "hostname": "Smemo.LAN",
            "ip_addresses": ["192.168.1.20", "10.0.0.5"],
            "tls_port": 9443,
        },
        "database": {"engine": "postgres", "host": "db.local", "port": 5432,
                     "name": "smemo", "user": "smemo", "password": "pw"},
    }
    settings = settings_from_mapping(payload)
    assert settings.port == 8090
    assert settings.whisper_model == "medium"
    assert settings.llm_model == ""
    assert settings.database.engine == "postgresql"
    assert settings.database.effective_port == 5432
    assert settings.database.name == "smemo"
    assert settings.lan.hostname == "smemo.lan"
    assert settings.lan.ip_addresses == ("192.168.1.20", "10.0.0.5")
    assert settings.lan.tls_port == 9443
    assert settings.base_url == "https://smemo.lan:9443"


def test_settings_from_mapping_accepts_shorthand() -> None:
    settings = settings_from_mapping({"db": "mariadb", "lan": True})
    assert settings.database.engine == "mariadb"
    assert settings.lan.enabled is True


def test_env_values_local_and_llm_off() -> None:
    values = env_values(HeadlessSettings(llm_model=""))
    assert values["SMEMO_PORT"] == "8080"
    assert values["SMEMO_WHISPER_MODEL"] == "/models/whisper/small"
    assert values["SMEMO_LLM_BACKEND"] == "mock"
    assert values["SMEMO_OLLAMA_URL"] == "http://ollama:11434"
    assert values["SMEMO_LAN_BIND"] == "127.0.0.1"
    assert values["SMEMO_PUBLIC_HOST"] == ""  # wie im Launcher: lokal kein LAN-Name
    assert values["SMEMO_PUBLIC_ORIGIN"] == ""
    assert values["SMEMO_BREAK_GLASS"] == "true"  # lokal bleibt der Token nutzbar
    assert values["SMEMO_ALLOW_DEFAULT_ADMIN"] == "false"  # kein admin/admin
    assert "SMEMO_API_TOKEN" not in values  # Token bleibt erhalten/kommt aus apply


def test_env_values_lan_and_database() -> None:
    settings = settings_from_mapping(
        {
            "llm_model": "llama3.2:3b",
            "lan": {"enabled": True, "hostname": "smemo.lan", "ip_addresses": ["10.0.0.5"]},
            "database": {"engine": "mssql", "host": "db", "port": 1433, "name": "smemo"},
        }
    )
    values = env_values(settings)
    assert values["SMEMO_LLM_BACKEND"] == "ollama"
    assert values["SMEMO_OLLAMA_MODEL"] == "llama3.2:3b"
    assert values["SMEMO_LAN_BIND"] == "0.0.0.0"
    assert values["SMEMO_PUBLIC_ORIGIN"] == "https://smemo.lan:8443"
    assert values["SMEMO_ALLOWED_HOSTS"] == "smemo.lan,10.0.0.5"
    assert values["SMEMO_COOKIE_SECURE"] == "always"
    assert values["SMEMO_BREAK_GLASS"] == "false"  # LAN: nur Anmeldung, kein Token-Admin
    assert values["SMEMO_DB_ENGINE"] == "mssql"
    assert values["SMEMO_DB_HOST"] == "db"
    assert values["SMEMO_DB_PORT"] == "1433"


def test_write_env_sets_owner_only_permissions(tmp_path: Path) -> None:
    """Die Compose-``.env`` enthält Zugangsdaten – nur der Eigentümer darf lesen."""
    import os

    import setup as wizard  # lokal: damit pytest.ini/conftest den Root nutzt

    path = tmp_path / "config" / ".env"
    wizard.write_env({"SMEMO_API_TOKEN": "geheim"}, path)
    assert path.read_text(encoding="utf-8") == "SMEMO_API_TOKEN=geheim\n"
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    assert "SMEMO_API_TOKEN" in wizard.SECRET_KEYS
    assert "SMEMO_GIT_TOKEN" in wizard.SECRET_KEYS


def test_render_env_writes_sections_and_values() -> None:
    text = render_env({"SMEMO_PORT": "8080", "SMEMO_API_TOKEN": "abc", "EXTRA": "1"})
    assert text.endswith("\n")
    assert "# --- Netzwerk" in text
    assert "SMEMO_PORT=8080" in text
    assert "SMEMO_API_TOKEN=abc" in text
    assert "# --- Weitere Werte" in text
    assert "EXTRA=1" in text


def test_apply_creates_env_with_token(tmp_path: Path) -> None:
    env_path = apply(HeadlessSettings(port=8091), tmp_path)
    values = read_env(env_path)
    assert values["SMEMO_PORT"] == "8091"
    assert len(values["SMEMO_API_TOKEN"]) >= 16
    assert values["SMEMO_WHISPER_MODEL"] == "/models/whisper/small"
    # Kommentare bleiben erhalten (Nachvollziehbarkeit im Container)
    assert "# Smemo - Umgebung" in env_path.read_text(encoding="utf-8")


def test_apply_keeps_existing_token_and_unknown_keys(tmp_path: Path) -> None:
    original = "SMEMO_API_TOKEN=bestehender-token\nSMEMO_LOG_LEVEL=DEBUG\n"
    (tmp_path / ".env").write_text(original, encoding="utf-8")

    apply(HeadlessSettings(port=8082, whisper_model="base"), tmp_path)

    values = read_env(tmp_path / ".env")
    assert values["SMEMO_API_TOKEN"] == "bestehender-token"
    assert values["SMEMO_LOG_LEVEL"] == "DEBUG"
    assert values["SMEMO_PORT"] == "8082"
    assert values["SMEMO_WHISPER_MODEL"] == "/models/whisper/base"


def test_apply_dry_run_writes_nothing(tmp_path: Path) -> None:
    target = tmp_path / ".env"
    apply(HeadlessSettings(), tmp_path, dry_run=True)
    assert not target.exists()


def test_prompt_settings_local_mode() -> None:
    (ask, out), printed = fake_console(["", "1", "", "n", "sqlite", ""])
    settings = prompt_settings(ask=ask, out=out)  # type: ignore[arg-type]
    assert settings.port == 8080
    assert settings.lan.enabled is False
    assert settings.whisper_model == DEFAULT_WHISPER
    assert settings.llm_model == ""
    assert settings.database.engine == "sqlite"
    assert settings.admin_password == ""
    assert any("Smemo einrichten" in line for line in printed)


def test_prompt_settings_lan_mode() -> None:
    answers = [
        "8091",       # Port
        "2",          # LAN mit TLS
        "smemo.lan",  # Hostname
        "192.168.1.20, 10.0.0.5",
        "9443",       # TLS-Port
        "medium",     # Whisper
        "j",          # LLM laden
        "postgresql",  # Datenbank
        "db.local",
        "",           # Port (Standard 5432)
        "smemo",
        "smemo",
        "pw",
        "streng-geheim-123",  # Admin-Passwort
    ]
    (ask, out), _ = fake_console(answers)
    settings = prompt_settings(ask=ask, out=out)  # type: ignore[arg-type]
    assert settings.port == 8091
    assert settings.lan.enabled is True
    assert settings.lan.hostname == "smemo.lan"
    assert settings.lan.ip_addresses == ("192.168.1.20", "10.0.0.5")
    assert settings.lan.tls_port == 9443
    assert settings.whisper_model == "medium"
    assert settings.llm_model == DEFAULT_LLM
    assert settings.database.engine == "postgresql"
    assert settings.database.effective_port == 5432
    assert settings.admin_password == "streng-geheim-123"


def test_prompt_settings_reprompts_on_bad_input() -> None:
    # "abc" ist kein Port -> Rückfrage, erst "8085" wird übernommen
    answers = ["abc", "8085", "1", "", "n", "sqlite", ""]
    (ask, out), printed = fake_console(answers)
    settings = prompt_settings(ask=ask, out=out)  # type: ignore[arg-type]
    assert settings.port == 8085
    assert any("Ungültiger Port" in line for line in printed)


def test_summary_reports_url_and_token(tmp_path: Path) -> None:
    settings = HeadlessSettings(port=8087)
    apply(settings, tmp_path)
    lines = "\n".join(summary(settings, tmp_path))
    assert "http://127.0.0.1:8087" in lines
    assert token_from_env(tmp_path) in lines
    assert "master.key" in lines


def test_installer_downloads_models_into_writable_volume() -> None:
    """``models`` läuft read-only; Downloads müssen nach /models (rw) gehen."""
    entrypoint = (Path(__file__).resolve().parents[1] / "install" / "entrypoint.sh")
    text = entrypoint.read_text(encoding="utf-8")
    assert "python -m app.tools.fetch_models --dir /models/sherpa" in text
    assert "python -m app.tools.fetch_whisper --dir /models/whisper/small" in text


def test_installer_ships_control_script() -> None:
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile.installer").read_text(encoding="utf-8")
    entrypoint = (root / "install" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "COPY control.py ./control.py" in dockerfile
    assert "cp /opt/smemo/control.py" in entrypoint


def test_example_setup_is_json_serialisable() -> None:
    example = example_setup()
    assert example["port"] == 8080
    assert example["database"]["engine"] == "sqlite"  # type: ignore[index]
    assert json.loads(json.dumps(example)) == example


