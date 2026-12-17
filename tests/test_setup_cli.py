"""CLI-Assistent (Repo-Root ``setup.py``): ``Caddyfile`` mit IP-Site-Adressen.

Der Assistent schreibt ``caddy/Caddyfile``. Damit auch der Zugriff ueber die
IP-Adresse funktioniert, muss jede im Dialog angegebene IP eine eigene
Site-Adresse bekommen: Browser senden bei IP-Literalen kein SNI (RFC 6066),
sonst bricht Caddy den TLS-Handshake ohne Zertifikat ab („keine Antwort").
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_setup_module() -> ModuleType:
    """``setup.py`` aus dem Repo-Root laden (nicht das ``setup`` von setuptools)."""
    spec = importlib.util.spec_from_file_location("smemo_setup_cli", ROOT / "setup.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_tls_site_addresses_include_hostname_loopback_and_ip() -> None:
    setup = load_setup_module()
    addresses = setup.tls_site_addresses("smemo.lan", ["192.168.1.20", ""])

    assert addresses.split(", ") == [
        "https://{$SMEMO_PUBLIC_HOST:smemo.lan}:443",
        "https://localhost:443",
        "https://127.0.0.1:443",
        "https://192.168.1.20:443",
    ]


def test_tls_site_addresses_dedupe_and_bracket_ipv6() -> None:
    setup = load_setup_module()
    addresses = setup.tls_site_addresses(
        "smemo.lan", ["192.168.1.20", "192.168.1.20", " fd00::5 ", ""]
    )

    assert addresses.count("https://192.168.1.20:443") == 1
    assert "https://[fd00::5]:443" in addresses


def test_tls_site_addresses_without_ip_keeps_default_three() -> None:
    setup = load_setup_module()

    assert setup.tls_site_addresses("smemo.lan", []) == (
        "https://{$SMEMO_PUBLIC_HOST:smemo.lan}:443, "
        "https://localhost:443, https://127.0.0.1:443"
    )


def test_write_caddyfile_classic_serves_host_and_ip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = load_setup_module()
    monkeypatch.setattr(setup, "CADDY", tmp_path / "caddy")

    setup.write_caddyfile_classic("smemo.lan", ["192.168.1.20"])

    content = (tmp_path / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "https://{$SMEMO_PUBLIC_HOST:smemo.lan}:443" in content
    assert "https://192.168.1.20:443" in content
    assert "tls /certs/server.crt /certs/server.key" in content
    assert "reverse_proxy api:8080" in content
    assert content.startswith("{\n\tauto_https disable_redirects\n\tadmin off\n}\n\n")


def test_format_env_value_quotes_only_when_needed() -> None:
    setup = load_setup_module()

    assert setup.format_env_value("8080") == "8080"
    assert setup.format_env_value("") == ""
    assert setup.format_env_value("a b") == "'a b'"
    assert setup.format_env_value("a#b") == "'a#b'"
    assert setup.format_env_value("pa$$wort!") == "'pa$$wort!'"
    with pytest.raises(setup.SetupError):
        setup.format_env_value("zwei\nzeilen")


def test_parse_ip_list_accepts_and_rejects() -> None:
    setup = load_setup_module()

    assert setup.parse_ip_list("192.168.1.20, fd00::5; 192.168.1.20") == [
        "192.168.1.20",
        "fd00::5",
    ]
    assert setup.parse_ip_list("") == []
    with pytest.raises(setup.SetupError):
        setup.parse_ip_list("smemo.lan")


def test_validate_hostname_normalizes_input() -> None:
    setup = load_setup_module()

    assert setup.validate_hostname("https://Smemo.LAN:8443/") == "smemo.lan"
    assert setup.validate_hostname("smemo.lan.") == "smemo.lan"
    with pytest.raises(setup.SetupError):
        setup.validate_hostname("bad host!")


def test_write_env_is_atomic_and_leaves_no_temp_files(tmp_path: Path) -> None:
    import os

    setup = load_setup_module()
    target = tmp_path / "config" / ".env"

    setup.write_env({"SMEMO_API_TOKEN": "geheim"}, target)

    assert target.read_text(encoding="utf-8") == "SMEMO_API_TOKEN=geheim\n"
    assert not list(target.parent.glob(".env.*.tmp"))
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600


def test_write_env_file_merges_and_drops_secrets(tmp_path: Path) -> None:
    setup = load_setup_module()
    target = tmp_path / ".env"
    target.write_text(
        "# eigene Notiz\n"
        "SMEMO_API_TOKEN=altes-geheimnis\n"
        "SMEMO_PORT=8080\n"
        "SMEMO_LOG_LEVEL=DEBUG\n",
        encoding="utf-8",
    )

    setup.write_env_file(
        {"SMEMO_PORT": "8090", "SMEMO_WHISPER_MODEL": "/models/whisper/small"},
        target,
        header="# neu\n",
        drop_keys=setup.SECRET_KEYS,
    )

    text = target.read_text(encoding="utf-8")
    assert "# eigene Notiz" in text
    assert "SMEMO_PORT=8090" in text
    assert "SMEMO_LOG_LEVEL=DEBUG" in text
    assert "SMEMO_WHISPER_MODEL=/models/whisper/small" in text
    assert "SMEMO_API_TOKEN" not in text
    backup = target.with_name(".env.bak")
    assert backup.is_file()
    assert "SMEMO_API_TOKEN=altes-geheimnis" in backup.read_text(encoding="utf-8")


def test_write_env_file_is_idempotent(tmp_path: Path) -> None:
    setup = load_setup_module()
    target = tmp_path / ".env"
    values = {"SMEMO_PORT": "8080", "SMEMO_API_TOKEN": "abc"}

    setup.write_env_file(values, target, header="# Kopf\n")
    first = target.stat().st_mtime_ns
    setup.write_env_file(values, target, header="# Kopf\n")

    assert target.stat().st_mtime_ns == first
    assert "# Kopf" in target.read_text(encoding="utf-8")


def test_build_env_local_resets_lan_values() -> None:
    setup = load_setup_module()
    old = {
        "SMEMO_LAN_BIND": "0.0.0.0",
        "SMEMO_PUBLIC_HOST": "smemo.lan",
        "SMEMO_PUBLIC_ORIGIN": "https://smemo.lan:8443",
        "SMEMO_ALLOWED_HOSTS": "smemo.lan,192.168.1.20",
        "SMEMO_BIND_ADDRESS": "0.0.0.0",
        "SMEMO_COOKIE_SECURE": "always",
    }
    answers = setup.Answers(
        port=8081,
        lan=False,
        host="smemo.lan",
        ips=(),
        tls_port=8443,
        http_extra=False,
        admin_password="",
        allow_default_admin=False,
        cert_mode="local",
        acme_email="",
    )

    values = setup.build_env(old, answers, "token")

    assert values["SMEMO_BIND_ADDRESS"] == "127.0.0.1"
    assert values["SMEMO_LAN_BIND"] == "127.0.0.1"
    assert values["SMEMO_PUBLIC_HOST"] == ""
    assert values["SMEMO_PUBLIC_ORIGIN"] == ""
    assert values["SMEMO_ALLOWED_HOSTS"] == ""
    assert values["SMEMO_COOKIE_SECURE"] == "auto"
    assert values["SMEMO_BREAK_GLASS"] == "true"
    assert values["SMEMO_API_TOKEN"] == "token"


def test_build_env_lan_includes_ips_and_http_debug() -> None:
    setup = load_setup_module()
    answers = setup.Answers(
        port=8080,
        lan=True,
        host="smemo.lan",
        ips=("192.168.1.20",),
        tls_port=9443,
        http_extra=True,
        admin_password="streng-geheim-123",
        allow_default_admin=False,
        cert_mode="local",
        acme_email="",
    )

    values = setup.build_env({}, answers, "token")

    assert values["SMEMO_PUBLIC_ORIGIN"] == "https://smemo.lan:9443"
    assert values["SMEMO_ALLOWED_HOSTS"] == "smemo.lan,192.168.1.20,127.0.0.1"
    assert values["SMEMO_COOKIE_SECURE"] == "always"
    assert values["SMEMO_HSTS_SECONDS"] == str(setup.HSTS_ONE_YEAR)
    assert values["SMEMO_BREAK_GLASS"] == "false"
    assert values["SMEMO_BIND_ADDRESS"] == "0.0.0.0"
    assert values["SMEMO_ADMIN_INITIAL_PASSWORD"] == "streng-geheim-123"


def test_verify_certificate_reports_missing_files(tmp_path: Path) -> None:
    setup = load_setup_module()

    with pytest.raises(setup.SetupError, match="Zertifikat fehlt"):
        setup.verify_certificate(tmp_path / "server.crt", tmp_path / "server.key")


def test_main_dry_run_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = load_setup_module()

    code = setup.main(
        ["--root", str(tmp_path), "--yes", "--dry-run", "--mode", "local"]
    )

    assert code == 0
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "config").exists()
    output = capsys.readouterr().out
    assert "Probelauf" in output
    assert "SMEMO_API_TOKEN=***" in output
    assert "SMEMO_PORT=8080" in output


def test_main_version_exits_zero() -> None:
    setup = load_setup_module()

    with pytest.raises(SystemExit) as excinfo:
        setup.main(["--version"])

    assert excinfo.value.code == 0


def test_collect_answers_non_interactive_uses_env() -> None:
    setup = load_setup_module()
    args = setup.build_parser().parse_args(["--yes"])
    env = {
        "SMEMO_PORT": "8090",
        "SMEMO_LAN_BIND": "0.0.0.0",
        "SMEMO_PUBLIC_HOST": "smemo.lan",
        "SMEMO_ALLOWED_HOSTS": "smemo.lan,192.168.1.20",
        "SMEMO_TLS_PORT": "9443",
        "SMEMO_ADMIN_INITIAL_PASSWORD": "bestehendes-passwort",
    }

    answers = setup.collect_answers(env, args, interactive=False)

    assert answers.port == 8090
    assert answers.lan is True
    assert answers.host == "smemo.lan"
    assert answers.ips == ("192.168.1.20",)
    assert answers.tls_port == 9443
    assert answers.admin_password == "bestehendes-passwort"
    assert answers.cert_mode == "local"


def test_parse_cert_time_is_locale_independent() -> None:
    setup = load_setup_module()

    parsed = setup._parse_cert_time("Jun  5 10:20:30 2030 GMT")

    assert parsed is not None
    assert (parsed.year, parsed.month, parsed.day) == (2030, 6, 5)
    assert (parsed.hour, parsed.minute, parsed.second) == (10, 20, 30)
    assert setup._parse_cert_time("") is None
    assert setup._parse_cert_time("Quatsch 1 2 3 4") is None


def test_compose_start_command_for_all_modes() -> None:
    setup = load_setup_module()

    def answers(lan: bool, cert: str) -> object:
        return setup.Answers(
            port=8080,
            lan=lan,
            host="smemo.lan",
            ips=(),
            tls_port=8443,
            http_extra=False,
            admin_password="",
            allow_default_admin=False,
            cert_mode=cert,
            acme_email="",
        )

    assert setup.compose_start_command(answers(False, "local")) == (
        "docker compose -f docker-compose.yml up -d --build"
    )
    assert setup.compose_start_command(answers(True, "local")) == (
        "docker compose -f docker-compose.yml -f docker-compose.tls.yml "
        "--profile lan up -d --build"
    )
    acme = setup.compose_start_command(answers(True, "acme"))
    assert "-f docker-compose.acme.yml" in acme
    assert "--profile lan" in acme


def test_main_rejects_invalid_port_without_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = load_setup_module()

    code = setup.main(
        ["--root", str(tmp_path), "--yes", "--dry-run", "--port", "70000"]
    )

    assert code == 2
    assert "70000" in capsys.readouterr().err


def test_existing_certificates_lists_only_managed_files(tmp_path: Path) -> None:
    setup = load_setup_module()
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "server.crt").write_text("x", encoding="utf-8")
    (certs / "smemo-ca.crt").write_text("x", encoding="utf-8")
    (certs / "notiz.txt").write_text("x", encoding="utf-8")

    names = [path.name for path in setup.existing_certificates(certs)]

    assert names == ["server.crt", "smemo-ca.crt"]
    assert setup.existing_certificates(tmp_path / "fehlt") == []


def test_confirm_overwrite_certificates_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = load_setup_module()
    existing = [tmp_path / "server.crt", tmp_path / "server.key"]

    assert (
        setup.confirm_overwrite_certificates([], interactive=False, force=False) is True
    )
    assert (
        setup.confirm_overwrite_certificates(existing, interactive=False, force=False)
        is False
    )
    assert (
        setup.confirm_overwrite_certificates(existing, interactive=False, force=True)
        is True
    )
    assert (
        setup.confirm_overwrite_certificates(
            existing,
            interactive=False,
            force=False,
            keep_without_console=False,
        )
        is True
    )

    prompts: list[str] = []
    monkeypatch.setattr(
        setup,
        "ask_yes",
        lambda label, default=True: (prompts.append(label), default)[1],
    )
    assert (
        setup.confirm_overwrite_certificates(existing, interactive=True, force=False)
        is False
    )
    assert prompts and "server.crt" in prompts[-1]
    monkeypatch.setattr(setup, "ask_yes", lambda label, default=True: True)
    assert (
        setup.confirm_overwrite_certificates(existing, interactive=True, force=False)
        is True
    )


def test_certificates_to_replace_detects_existing_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = load_setup_module()
    certs = tmp_path / "certs"
    certs.mkdir()
    target_cert = certs / "server.crt"
    target_cert.write_text("alt", encoding="utf-8")
    monkeypatch.setattr(setup, "CERTS", certs)
    source = tmp_path / "fullchain.pem"
    source.write_text("neu", encoding="utf-8")
    key = tmp_path / "privkey.pem"
    key.write_text("key", encoding="utf-8")

    assert setup.certificates_to_replace(source, key) == [target_cert]
    # Quelle ist bereits die Zieldatei -> nichts zu ersetzen
    assert setup.certificates_to_replace(target_cert, key) == []


def _lan_setup(setup, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    certs = tmp_path / "certs"
    certs.mkdir()
    monkeypatch.setattr(setup, "CERTS", certs)
    monkeypatch.setattr(setup, "CADDY", tmp_path / "caddy")
    monkeypatch.setattr(setup, "ROOT", tmp_path)
    return certs


def _lan_answers(setup):
    return setup.Answers(
        port=8080,
        lan=True,
        host="smemo.lan",
        ips=(),
        tls_port=8443,
        http_extra=False,
        admin_password="",
        allow_default_admin=False,
        cert_mode="local",
        acme_email="",
    )


def test_handle_certificates_asks_before_overwriting_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = load_setup_module()
    certs = _lan_setup(setup, monkeypatch, tmp_path)
    (certs / "server.crt").write_text("alt", encoding="utf-8")
    (certs / "server.key").write_text("alt", encoding="utf-8")
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        setup,
        "gen_certificate",
        lambda host, ips, **kwargs: (
            calls.append({"host": host, "force": kwargs.get("force")}) or True
        ),
    )
    monkeypatch.setattr(setup, "verify_certificate", lambda *args, **kwargs: [])
    prompts: list[str] = []
    monkeypatch.setattr(
        setup,
        "ask_yes",
        lambda label, default=True: (prompts.append(label), default)[1],
    )
    args = setup.build_parser().parse_args(["--mode", "lan", "--cert", "local"])

    problems = setup.handle_certificates(_lan_answers(setup), args, interactive=True)

    assert problems == []
    assert calls == []  # Standard "Nein": nichts ueberschrieben
    assert prompts and "server.crt" in prompts[0]
    assert (tmp_path / "caddy" / "Caddyfile").is_file()

    monkeypatch.setattr(setup, "ask_yes", lambda label, default=True: True)
    problems = setup.handle_certificates(_lan_answers(setup), args, interactive=True)

    assert problems == []
    assert calls == [{"host": "smemo.lan", "force": True}]


def test_handle_certificates_non_interactive_keeps_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = load_setup_module()
    certs = _lan_setup(setup, monkeypatch, tmp_path)
    (certs / "server.crt").write_text("alt", encoding="utf-8")
    (certs / "server.key").write_text("alt", encoding="utf-8")
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        setup,
        "gen_certificate",
        lambda host, ips, **kwargs: calls.append(kwargs) or True,
    )
    monkeypatch.setattr(setup, "verify_certificate", lambda *args, **kwargs: [])

    args = setup.build_parser().parse_args(
        ["--yes", "--mode", "lan", "--cert", "local"]
    )
    problems = setup.handle_certificates(_lan_answers(setup), args, interactive=False)

    assert problems == []
    assert calls == []  # ohne Konsole bleibt Vorhandenes erhalten

    force_args = setup.build_parser().parse_args(
        ["--yes", "--mode", "lan", "--cert", "local", "--force-certs"]
    )
    problems = setup.handle_certificates(
        _lan_answers(setup), force_args, interactive=False
    )

    assert problems == []
    assert calls == [{"force": True}]


def test_handle_certificates_custom_respects_overwrite_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = load_setup_module()
    certs = _lan_setup(setup, monkeypatch, tmp_path)
    (certs / "server.crt").write_text("alt", encoding="utf-8")
    (certs / "server.key").write_text("alt", encoding="utf-8")
    installs: list[tuple[object, object]] = []
    monkeypatch.setattr(
        setup,
        "resolve_custom_paths",
        lambda args, interactive: (tmp_path / "neu.crt", tmp_path / "neu.key"),
    )
    monkeypatch.setattr(
        setup,
        "install_custom_certificate",
        lambda cert, key, **kwargs: installs.append((cert, key)) or [],
    )
    answers = setup.Answers(
        port=8080,
        lan=True,
        host="smemo.lan",
        ips=(),
        tls_port=8443,
        http_extra=False,
        admin_password="",
        allow_default_admin=False,
        cert_mode="custom",
        acme_email="",
    )
    args = setup.build_parser().parse_args(["--mode", "lan", "--cert", "custom"])
    monkeypatch.setattr(setup, "ask_yes", lambda label, default=True: False)

    problems = setup.handle_certificates(answers, args, interactive=True)

    assert problems == []
    assert installs == []  # "Nein" -> vorhandene Zertifikate bleiben
    assert (certs / "server.crt").read_text(encoding="utf-8") == "alt"

    monkeypatch.setattr(setup, "ask_yes", lambda label, default=True: True)
    problems = setup.handle_certificates(answers, args, interactive=True)

    assert problems == []
    assert len(installs) == 1
def test_mode_from_args_supports_direct_variants() -> None:
    setup = load_setup_module()

    def mode(argv: list[str]) -> str | None:
        return setup.mode_from_args(setup.build_parser().parse_args(argv))

    assert mode([]) is None
    assert mode(["--mode", "local"]) == "local"
    assert mode(["--mode", "lan-http"]) == "lan-http"
    assert mode(["--mode", "lan"]) == "lan"
    assert mode(["--mode", "lan-tls"]) == "lan"
    assert mode(["--mode", "lan+tls"]) == "lan"
    assert mode(["--local"]) == "local"
    assert mode(["--lan"]) == "lan"
    assert mode(["--lan-tls"]) == "lan"
    assert mode(["--lan-http"]) == "lan-http"
    assert mode(["--lan", "--tls"]) == "lan"
    # "lan" und "lan + tls": ohne TLS ist die LAN-Variante unverschluesselt.
    assert mode(["--lan", "--no-tls"]) == "lan-http"
    assert mode(["--mode", "lan", "--no-tls"]) == "lan-http"

    with pytest.raises(setup.SetupError):
        mode(["--mode", "local", "--tls"])
    with pytest.raises(setup.SetupError):
        mode(["--lan-http", "--tls"])


def test_mode_from_env_detects_plain_http_lan() -> None:
    setup = load_setup_module()

    assert setup.mode_from_env({}) == "local"
    assert setup.mode_from_env({"SMEMO_LAN_BIND": "127.0.0.1"}) == "local"
    assert setup.mode_from_env({"SMEMO_BIND_ADDRESS": "0.0.0.0"}) == "lan-http"
    assert setup.mode_from_env({"SMEMO_LAN_BIND": "0.0.0.0"}) == "lan"
    assert (
        setup.mode_from_env({"SMEMO_PUBLIC_ORIGIN": "https://smemo.lan:8443"}) == "lan"
    )


def test_build_env_lan_http_is_plain_http() -> None:
    setup = load_setup_module()
    answers = setup.Answers(
        port=8080,
        lan=False,
        host="smemo.lan",
        ips=("192.168.1.20",),
        tls_port=8443,
        http_extra=True,
        admin_password="",
        allow_default_admin=False,
        cert_mode="local",
        acme_email="",
        lan_http=True,
    )

    values = setup.build_env({}, answers, "token")

    assert answers.mode == "lan-http"
    assert values["SMEMO_BIND_ADDRESS"] == "0.0.0.0"
    assert values["SMEMO_LAN_BIND"] == "127.0.0.1"
    assert values["SMEMO_PUBLIC_HOST"] == ""
    assert values["SMEMO_PUBLIC_ORIGIN"] == ""
    assert values["SMEMO_ALLOWED_HOSTS"] == "192.168.1.20,127.0.0.1"
    assert values["SMEMO_COOKIE_SECURE"] == "auto"
    assert values["SMEMO_HSTS_SECONDS"] == "0"
    assert values["SMEMO_BREAK_GLASS"] == "false"


def test_answers_reject_lan_with_and_without_tls() -> None:
    setup = load_setup_module()

    with pytest.raises(setup.SetupError):
        setup.Answers(
            port=8080,
            lan=True,
            host="smemo.lan",
            ips=(),
            tls_port=8443,
            http_extra=False,
            admin_password="",
            allow_default_admin=False,
            cert_mode="local",
            acme_email="",
            lan_http=True,
        )


def test_compose_start_command_lan_http_without_tls() -> None:
    setup = load_setup_module()
    answers = setup.Answers(
        port=8080,
        lan=False,
        host="smemo.lan",
        ips=("192.168.1.20",),
        tls_port=8443,
        http_extra=True,
        admin_password="",
        allow_default_admin=False,
        cert_mode="local",
        acme_email="",
        lan_http=True,
    )

    assert (
        setup.compose_start_command(answers)
        == "docker compose -f docker-compose.yml up -d --build"
    )


def test_collect_answers_interactive_lan_without_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = load_setup_module()
    args = setup.build_parser().parse_args([])
    monkeypatch.setattr(setup, "ask_port", lambda label, default: 8081)
    monkeypatch.setattr(setup, "ask_password", lambda existing="": "")
    monkeypatch.setattr(setup, "ask_choice", lambda label, options, default: options[1])
    yes_answers = iter([False, False, False])  # kein TLS, kein admin/admin, keine Konto-Sperre
    monkeypatch.setattr(setup, "ask_yes", lambda label, default=True: next(yes_answers))
    monkeypatch.setattr(setup, "ask_ip_list", lambda label, default: ["192.168.1.20"])
    monkeypatch.setattr(setup, "_gpu_available", lambda: False)

    answers = setup.collect_answers({}, args, interactive=True)

    assert answers.mode == "lan-http"
    assert answers.lan is False
    assert answers.lan_http is True
    assert answers.http_extra is True
    assert answers.port == 8081
    assert answers.ips == ("192.168.1.20",)

def test_collect_answers_interactive_lan_with_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = load_setup_module()
    args = setup.build_parser().parse_args([])

    def ask_choice(label: str, options: list[str], default: str) -> str:
        return options[1] if label == "Betriebsart" else options[0]

    monkeypatch.setattr(
        setup, "ask_port", lambda label, default: 8443 if "TLS" in label else 8080
    )
    monkeypatch.setattr(setup, "ask_password", lambda existing="": "")
    monkeypatch.setattr(setup, "ask_choice", ask_choice)
    yes_answers = iter([True, False, False, False])  # TLS, kein admin/admin, kein HTTP, kein Dienst
    monkeypatch.setattr(setup, "ask_yes", lambda label, default=True: next(yes_answers))
    monkeypatch.setattr(setup, "ask_hostname", lambda label, default: "smemo.lan")
    monkeypatch.setattr(setup, "ask_ip_list", lambda label, default: [])
    monkeypatch.setattr(setup, "_gpu_available", lambda: False)

    answers = setup.collect_answers({}, args, interactive=True)

    assert answers.mode == "lan"
    assert answers.lan is True
    assert answers.lan_http is False
    assert answers.host == "smemo.lan"
    assert answers.tls_port == 8443
    assert answers.cert_mode == "local"
    assert answers.http_extra is False


def test_resolve_interactive_no_arguments_requires_console(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = load_setup_module()
    args = setup.build_parser().parse_args([])
    args.arguments_given = False
    monkeypatch.setattr(setup, "_stdin_is_tty", lambda: False)

    with pytest.raises(setup.SetupError, match="Konsole"):
        setup.resolve_interactive(args)
    # main() meldet den Fehler ohne Traceback (Exit-Code 2).
    assert setup.main([]) == 2
    assert "Konsole" in capsys.readouterr().err

    monkeypatch.setattr(setup, "_stdin_is_tty", lambda: True)
    assert setup.resolve_interactive(args) is True

    yes_args = setup.build_parser().parse_args(["--yes"])
    yes_args.arguments_given = True
    assert setup.resolve_interactive(yes_args) is False

def test_answers_service_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = load_setup_module()
    monkeypatch.setattr(setup, "_platform_supports_service", lambda: True)

    enabled = setup.collect_answers(
        {},
        setup.build_parser().parse_args(["--yes", "--service", "--mode", "local"]),
        interactive=False,
    )
    disabled = setup.collect_answers(
        {},
        setup.build_parser().parse_args(["--yes", "--no-service"]),
        interactive=False,
    )
    default = setup.collect_answers(
        {}, setup.build_parser().parse_args(["--yes"]), interactive=False
    )

    assert enabled.service is True
    assert disabled.service is False
    assert default.service is False


def test_enable_autostart_reports_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = load_setup_module()
    monkeypatch.setattr(setup, "ROOT", tmp_path)
    import control as docker_control

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("kein Dienst moeglich")

    monkeypatch.setattr(docker_control, "install_service", boom)
    answers = setup.Answers(
        port=8080,
        lan=False,
        host="smemo.lan",
        ips=(),
        tls_port=8443,
        http_extra=False,
        admin_password="",
        allow_default_admin=False,
        cert_mode="local",
        acme_email="",
        service=True,
    )

    message, problem = setup._enable_autostart(answers)

    assert message == ""
    assert "kein Dienst moeglich" in problem


def test_dry_run_mentions_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    setup = load_setup_module()
    monkeypatch.setattr(setup, "_platform_supports_service", lambda: True)

    code = setup.main(
        [
            "--root",
            str(tmp_path),
            "--yes",
            "--dry-run",
            "--mode",
            "local",
            "--service",
        ]
    )

    assert code == 0
    assert "Autostart-Dienst wuerde" in capsys.readouterr().out


def test_print_summary_shows_autostart(
    capsys: pytest.CaptureFixture[str],
) -> None:
    setup = load_setup_module()
    answers = setup.Answers(
        port=8080,
        lan=False,
        host="smemo.lan",
        ips=(),
        tls_port=8443,
        http_extra=False,
        admin_password="",
        allow_default_admin=False,
        cert_mode="local",
        acme_email="",
        service=True,
    )

    code = setup.print_summary(
        answers, "token", False, [], service_message="Autostart eingerichtet: Test"
    )

    assert code == 0
    assert "Autostart: Autostart eingerichtet: Test" in capsys.readouterr().out


def _gpu_answers(setup, *, gpu: bool):
    return setup.Answers(
        port=8080,
        lan=False,
        host="smemo.lan",
        ips=(),
        tls_port=8443,
        http_extra=False,
        admin_password="",
        allow_default_admin=False,
        cert_mode="local",
        acme_email="",
        gpu=gpu,
    )


def test_answers_gpu_flags_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = load_setup_module()
    monkeypatch.setattr(setup, "_gpu_available", lambda: True)

    gpu = setup.collect_answers(
        {},
        setup.build_parser().parse_args(["--yes", "--gpu", "--mode", "local"]),
        interactive=False,
    )
    cpu = setup.collect_answers(
        {},
        setup.build_parser().parse_args(["--yes", "--cpu", "--mode", "local"]),
        interactive=False,
    )
    env_gpu = setup.collect_answers(
        {"SMEMO_GPU": "1"}, setup.build_parser().parse_args(["--yes"]), interactive=False
    )

    assert gpu.gpu is True
    assert cpu.gpu is False
    assert env_gpu.gpu is True


def test_gpu_without_hardware_falls_back(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = load_setup_module()
    monkeypatch.setattr(setup, "_gpu_available", lambda: False)

    answers = setup.collect_answers(
        {}, setup.build_parser().parse_args(["--yes", "--gpu"]), interactive=False
    )

    assert answers.gpu is False
    assert "Keine NVIDIA-GPU" in capsys.readouterr().out


def test_build_env_gpu_keys() -> None:
    setup = load_setup_module()

    values = setup.build_env({}, _gpu_answers(setup, gpu=True), "token")

    assert values["SMEMO_GPU"] == "1"
    assert values["SMEMO_WHISPER_DEVICE"] == "cuda"
    assert values["SMEMO_WHISPER_COMPUTE_TYPE"] == "float16"

    cpu_values = setup.build_env({}, _gpu_answers(setup, gpu=False), "token")
    assert cpu_values["SMEMO_GPU"] == "0"
    assert cpu_values["SMEMO_WHISPER_DEVICE"] == "cpu"
    assert cpu_values["SMEMO_WHISPER_COMPUTE_TYPE"] == "int8"


def test_compose_start_command_gpu() -> None:
    setup = load_setup_module()

    command = setup.compose_start_command(_gpu_answers(setup, gpu=True))

    assert command == (
        "docker compose -f docker-compose.yml -f docker-compose.gpu.yml "
        "up -d --build"
    )


def test_print_summary_shows_hardware(capsys: pytest.CaptureFixture[str]) -> None:
    setup = load_setup_module()

    code = setup.print_summary(_gpu_answers(setup, gpu=True), "token", False, [])

    assert code == 0
    assert "Hardware: GPU (NVIDIA/CUDA, float16)" in capsys.readouterr().out

