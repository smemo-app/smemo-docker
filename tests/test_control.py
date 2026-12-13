"""Tests für ``control.py`` – Compose-Befehle ohne echtes Docker."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import control


class FakeRunner:
    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, command, *, cwd=None, check=False, **kwargs):
        self.calls.append((list(command), str(cwd)))
        return SimpleNamespace(returncode=self.code)


class FakeStdin:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        "SMEMO_PORT=8099\nSMEMO_LAN_BIND=127.0.0.1\nSMEMO_API_TOKEN=test-token\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture()
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner()
    monkeypatch.setattr(control.subprocess, "run", fake)
    monkeypatch.setattr(control.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(control, "_health", lambda env: (True, "http://127.0.0.1:8099"))
    return fake


def _run(root: Path, *args: str) -> int:
    return control.main(["--root", str(root), *args])


def test_lan_detection_from_env() -> None:
    assert control.lan_enabled({"SMEMO_LAN_BIND": "0.0.0.0"})
    assert control.lan_enabled({"SMEMO_PUBLIC_ORIGIN": "https://smemo.lan:8443"})
    assert not control.lan_enabled({"SMEMO_LAN_BIND": "127.0.0.1"})


def test_resolve_root_explicit_and_missing(tmp_path: Path, root: Path) -> None:
    assert control.resolve_root(str(root)) == root.resolve()
    with pytest.raises(control.ControlError):
        control.resolve_root(str(tmp_path / "fehlt"))


def test_start_builds_compose_command(root: Path, runner: FakeRunner) -> None:
    assert _run(root, "start") == 0
    command, cwd = runner.calls[0]
    assert command[:4] == ["/usr/bin/docker", "compose", "-f", str(root / "docker-compose.yml")]
    assert command[4:8] == ["up", "-d", "--wait", "--wait-timeout"]
    assert command[8] == str(control.DEFAULT_TIMEOUT)
    assert cwd == str(root)
    assert "--profile" not in command


def test_start_build_and_lan_profile(root: Path, runner: FakeRunner) -> None:
    env = root / ".env"
    env.write_text("SMEMO_LAN_BIND=0.0.0.0\nSMEMO_PORT=8099\n", encoding="utf-8")
    assert _run(root, "start", "--build") == 0
    command = runner.calls[0][0]
    assert ["--profile", "lan"] == command[4:6]
    assert command[-1] == "--build"


def test_stop_restart_soft_and_logs(root: Path, runner: FakeRunner) -> None:
    assert _run(root, "stop") == 0
    assert runner.calls[-1][0][-1] == "stop"

    assert _run(root, "restart", "--soft") == 0
    assert runner.calls[-1][0][-1] == "restart"

    assert _run(root, "restart") == 0
    assert "--force-recreate" in runner.calls[-1][0]

    assert _run(root, "logs", "--follow", "--lines", "7", "--service", "ollama") == 0
    command = runner.calls[-1][0]
    assert command[-4:] == ["--tail", "7", "-f", "ollama"]


def test_down_without_yes_refuses_volumes(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(False))
    assert _run(root, "down", "--volumes") == 2
    assert runner.calls == []

    assert _run(root, "down", "--volumes", "--yes") == 0
    assert runner.calls[-1][0][-2:] == ["down", "--volumes"]


def test_status_runs_health(root: Path, runner: FakeRunner, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(root, "status") == 0
    output = capsys.readouterr().out
    assert "API: erreichbar" in output
    assert "127.0.0.1:8099" in output


def test_start_failure_shows_logs(
    root: Path, runner: FakeRunner, capsys: pytest.CaptureFixture[str]
) -> None:
    runner.code = 1
    assert _run(root, "start") == 1
    commands = [call[0] for call in runner.calls]
    assert any("logs" in command for command in commands)
    assert "Start fehlgeschlagen" in capsys.readouterr().err


def test_diagnose_prints_status_check_and_logs(
    root: Path, runner: FakeRunner, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(root, "diagnose") == 0
    commands = [call[0] for call in runner.calls]
    assert any("ps" in command for command in commands)
    assert any("logs" in command for command in commands)
    output = capsys.readouterr().out
    assert "Projektordner" in output
    assert "API-Token" in output


def test_dry_run_does_not_call_docker(
    root: Path, runner: FakeRunner, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(root, "--dry-run", "start") == 0
    assert runner.calls == []
    assert "docker compose" in capsys.readouterr().out
