"""Tests für ``control.py`` – Compose-Befehle ohne echtes Docker."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import control


class FakeRunner:
    def __init__(self, code: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.code = code
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[tuple[list[str], str]] = []
        self.envs: list[dict[str, str] | None] = []

    def __call__(self, command, *, cwd=None, check=False, env=None, **kwargs):
        self.calls.append((list(command), str(cwd)))
        self.envs.append(dict(env) if env is not None else None)
        return SimpleNamespace(
            returncode=self.code, stdout=self.stdout, stderr=self.stderr
        )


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
    monkeypatch.setattr(control, "gpu_available", lambda: False)
    monkeypatch.setattr(control, "amd_gpu_available", lambda: (False, ""))
    # Docker-Runtime für GPU-Tests standardmäßig verfügbar. Einzelne Tests
    # überschreiben das, um die NVIDIA-Toolkit-Meldung zu prüfen.
    monkeypatch.setattr(
        control, "_docker_runtimes", lambda docker: (True, {"runc", "nvidia"}, "")
    )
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
    assert runner.envs[0] is not None
    assert runner.envs[0]["SMEMO_WHISPER_DEVICE"] == "cpu"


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

    assert _run(root, "logs", "--follow", "--lines", "7", "--only-service", "ollama") == 0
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


def test_start_mode_lan_uses_tls_override_and_loopback(
    root: Path, runner: FakeRunner
) -> None:
    (root / "docker-compose.tls.yml").write_text("services: {}\n", encoding="utf-8")

    assert _run(root, "start", "--mode", "lan") == 0

    command, _ = runner.calls[0]
    assert str(root / "docker-compose.tls.yml") in command
    index = command.index("--profile")
    assert command[index : index + 2] == ["--profile", "lan"]
    assert runner.envs[0] is not None
    assert runner.envs[0]["SMEMO_BIND_ADDRESS"] == "127.0.0.1"


def test_start_mode_lan_http_sets_bind_address(root: Path, runner: FakeRunner) -> None:
    assert _run(root, "start", "--lan-http") == 0

    command, _ = runner.calls[0]
    assert "--profile" not in command
    assert runner.envs[0] is not None
    assert runner.envs[0]["SMEMO_BIND_ADDRESS"] == "0.0.0.0"


def test_start_mode_from_env_is_local(root: Path, runner: FakeRunner) -> None:
    assert _run(root, "start") == 0
    assert runner.envs[0] is not None
    assert runner.envs[0]["SMEMO_BIND_ADDRESS"] == "127.0.0.1"


def test_resolve_mode_variants() -> None:
    lan_env = {"SMEMO_LAN_BIND": "0.0.0.0"}

    assert control.resolve_mode(None, None, lan_env) == "lan"
    assert control.resolve_mode("local", None, lan_env) == "local"
    assert control.resolve_mode("lan", False, lan_env) == "lan-http"
    assert control.resolve_mode(None, True, lan_env) == "lan"
    assert control.resolve_mode("lan+tls", None, lan_env) == "lan"
    assert (
        control.resolve_mode(None, None, {"SMEMO_BIND_ADDRESS": "0.0.0.0"})
        == "lan-http"
    )
    with pytest.raises(control.ControlError):
        control.resolve_mode("local", True, lan_env)
    with pytest.raises(control.ControlError):
        control.resolve_mode("lan-http", True, lan_env)


def test_service_install_windows_dry_run(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control, "platform_kind", lambda: "windows")

    code = control.main(
        ["--root", str(root), "service", "install", "--dry-run", "--mode", "local"]
    )

    assert code == 0
    assert runner.calls == []  # schtasks wird im Probelauf nicht aufgerufen
    assert not (root / "service").exists()


def test_task_xml_and_systemd_unit(root: Path) -> None:
    xml = control.windows_task_xml(root / "service" / "smemo-start.ps1")
    assert "<LogonTrigger>" in xml
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml
    assert "<RestartOnFailure>" in xml

    unit = control.systemd_unit(root, docker="/usr/bin/docker", mode="lan")
    assert "--profile" in unit and '"lan"' in unit
    assert "Environment=SMEMO_BIND_ADDRESS=127.0.0.1" in unit
    assert "WantedBy=multi-user.target" in unit


def test_update_dry_run_prints_build_and_up(
    root: Path, runner: FakeRunner, capsys: pytest.CaptureFixture[str]
) -> None:
    code = control.main(
        ["--root", str(root), "update", "--dry-run", "--yes", "--no-pull"]
    )

    assert code == 0
    assert all("docker" not in call[0] for call in runner.calls)
    output = capsys.readouterr().out
    assert "build --pull api" in output
    assert "--force-recreate" in output


def test_update_stops_containers_before_rebuild(
    root: Path, runner: FakeRunner
) -> None:
    code = control.main(
        ["--root", str(root), "update", "--yes", "--no-pull", "--no-build"]
    )

    assert code == 0
    # Erst anhalten, dann bauen/neu starten.
    assert runner.calls[0][0][-1] == "stop"
    assert "up" in runner.calls[-1][0]
    assert "--force-recreate" in runner.calls[-1][0]


def test_update_pulls_ollama_image(root: Path, runner: FakeRunner) -> None:
    """Beim Update wird auch das Ollama-Image auf den neuesten Stand gezogen."""
    code = control.main(
        [
            "--root",
            str(root),
            "update",
            "--yes",
            "--no-pull",
            "--no-build",
            "--no-start",
        ]
    )

    assert code == 0
    commands = [call[0] for call in runner.calls]
    assert any(command[-2:] == ["pull", "ollama"] for command in commands)


def test_update_can_skip_ollama_pull(root: Path, runner: FakeRunner) -> None:
    code = control.main(
        [
            "--root",
            str(root),
            "update",
            "--yes",
            "--no-pull",
            "--no-build",
            "--no-start",
            "--no-ollama-pull",
        ]
    )

    assert code == 0
    commands = [call[0] for call in runner.calls]
    assert all("pull" not in command for command in commands)


def test_update_tolerates_failed_ollama_pull(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ein fehlgeschlagener Ollama-Pull bricht das Update nicht ab."""

    class FailOllamaPull(FakeRunner):
        def __call__(self, command, *, cwd=None, check=False, env=None, **kwargs):
            result = super().__call__(
                command, cwd=cwd, check=check, env=env, **kwargs
            )
            if list(command)[-2:] == ["pull", "ollama"]:
                result.returncode = 1
            return result

    monkeypatch.setattr(control.subprocess, "run", FailOllamaPull())

    code = control.main(
        [
            "--root",
            str(root),
            "update",
            "--yes",
            "--no-pull",
            "--no-build",
            "--no-start",
        ]
    )

    assert code == 0


def test_update_no_start_keeps_containers_stopped(
    root: Path, runner: FakeRunner
) -> None:
    code = control.main(
        [
            "--root",
            str(root),
            "update",
            "--yes",
            "--no-pull",
            "--no-build",
            "--no-start",
        ]
    )

    assert code == 0
    assert runner.calls[0][0][-1] == "stop"
    assert all("up" not in call[0] for call in runner.calls)


def test_update_requires_yes_without_console(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(False))

    code = control.main(["--root", str(root), "update", "--no-pull", "--no-build"])

    assert code == 2
    assert runner.calls == []


def test_interactive_menu_without_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(False))
    assert control.main([]) == 2


def test_interactive_menu_can_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(True))
    monkeypatch.setattr("builtins.input", lambda prompt="": "0")
    assert control.main([]) == 0


def test_ask_mode_prompts_and_accepts_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: ``ask_mode`` muss existieren und Eingaben/Standard verarbeiten."""
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(True))
    answers = iter(["", "7", "3", "2"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert control.ask_mode("local") == "local"  # leere Eingabe = Standard
    assert control.ask_mode("local") == "lan"  # 7 ungültig, dann 3
    assert control.ask_mode("local") == "lan-http"


def test_update_interactive_asks_mode(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Menü-Update (ohne --mode) fragt die Betriebsart ab statt zu crashen."""
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(True))
    monkeypatch.setattr(control, "ask_mode", lambda default: "lan-http")

    code = control.main(
        ["--root", str(root), "update", "--yes", "--no-pull", "--no-build"]
    )

    assert code == 0
    assert runner.calls
    assert "--profile" not in runner.calls[-1][0]
    assert runner.envs[-1] is not None
    assert runner.envs[-1]["SMEMO_BIND_ADDRESS"] == "0.0.0.0"


def test_gpu_available_detects_nvidia(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control.sys, "platform", "linux")
    monkeypatch.setattr(control.shutil, "which", lambda name: "/usr/bin/nvidia-smi")

    class Result:
        returncode = 0
        stdout = "GPU 0: NVIDIA GeForce RTX 3060 (12GB)\n"

    monkeypatch.setattr(control.subprocess, "run", lambda *args, **kwargs: Result())

    assert control.gpu_available() is True


def test_gpu_available_without_nvidia(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control.shutil, "which", lambda name: None)
    assert control.gpu_available() is False


def test_resolve_hardware_asks_only_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = SimpleNamespace(hardware=None)

    def fail(default: str) -> str:  # pragma: no cover - darf nicht aufgerufen werden
        raise AssertionError("Hardware-Frage darf ohne GPU nicht erscheinen")

    monkeypatch.setattr(control, "gpu_available", lambda: False)
    monkeypatch.setattr(control, "ask_hardware", fail)
    assert (
        control.resolve_hardware(args, {}, interactive=True, dry_run=False, ask=True)
        == "cpu"
    )

    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(control, "ask_hardware", lambda default: "gpu")
    assert (
        control.resolve_hardware(args, {}, interactive=True, dry_run=False, ask=True)
        == "gpu"
    )


def test_start_gpu_adds_override_and_env(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "docker-compose.gpu.yml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(control, "gpu_available", lambda: True)

    assert _run(root, "start", "--gpu") == 0

    command, _ = runner.calls[-1]
    assert str(root / "docker-compose.gpu.yml") in command
    assert runner.envs[-1] is not None
    assert runner.envs[-1]["SMEMO_WHISPER_DEVICE"] == "cuda"
    assert runner.envs[-1]["SMEMO_WHISPER_COMPUTE_TYPE"] == "float16"
    assert runner.envs[-1]["SMEMO_GPU"] == "1"


def test_start_gpu_rebuilds_image_without_cuda(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GPU gewünscht, aber Image ohne CUDA -> ``--build`` erzwingen."""
    (root / "docker-compose.gpu.yml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(control, "image_cuda_built", lambda docker, image: False)

    assert _run(root, "start", "--gpu") == 0

    command = runner.calls[0][0]
    assert "--build" in command


def test_start_gpu_skips_rebuild_when_image_has_cuda(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bereits mit CUDA gebautes Image -> kein unnötiger Rebuild."""
    (root / "docker-compose.gpu.yml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(control, "image_cuda_built", lambda docker, image: True)

    assert _run(root, "start", "--gpu") == 0

    command = runner.calls[0][0]
    assert "--build" not in command


def test_restart_gpu_rebuilds_image_without_cuda(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auch ``restart`` erhält das passende Image (Wechsel auf GPU)."""
    (root / "docker-compose.gpu.yml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(control, "image_cuda_built", lambda docker, image: False)

    assert _run(root, "restart", "--gpu") == 0

    command = runner.calls[0][0]
    assert "--force-recreate" in command
    assert "--build" in command


def test_start_gpu_without_gpu_falls_back(
    root: Path,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(root, "start", "--gpu") == 0

    command, _ = runner.calls[0]
    assert "docker-compose.gpu.yml" not in " ".join(command)
    assert runner.envs[0] is not None
    assert runner.envs[0]["SMEMO_WHISPER_DEVICE"] == "cpu"
    assert "--gpu angefordert" in capsys.readouterr().err


def test_start_cpu_sets_device_env(root: Path, runner: FakeRunner) -> None:
    assert _run(root, "start", "--cpu") == 0

    assert runner.envs[0] is not None
    assert runner.envs[0]["SMEMO_WHISPER_DEVICE"] == "cpu"
    assert runner.envs[0]["SMEMO_WHISPER_COMPUTE_TYPE"] == "int8"
    assert runner.envs[0]["SMEMO_GPU"] == "0"


def test_service_command_and_unit_include_gpu(root: Path) -> None:
    (root / "docker-compose.gpu.yml").write_text("services: {}\n", encoding="utf-8")

    command = control.service_command(
        root, docker="/usr/bin/docker", mode="local", gpu=True
    )
    assert str(root / "docker-compose.gpu.yml") in command

    unit = control.systemd_unit(root, docker="/usr/bin/docker", mode="lan", gpu=True)
    assert "docker-compose.gpu.yml" in unit
    assert "--profile" in unit


def test_hardware_command_persists_gpu(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``hardware --gpu`` schreibt dauerhaft in die .env (Kommentare bleiben)."""
    env_file = root / ".env"
    env_file.write_text(
        "# eigener Kommentar\nSMEMO_PORT=8099\nSMEMO_API_TOKEN=test-token\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(control, "gpu_available", lambda: True)

    assert _run(root, "hardware", "--gpu") == 0

    content = env_file.read_text(encoding="utf-8")
    assert "SMEMO_GPU=1" in content
    assert "SMEMO_WHISPER_DEVICE=cuda" in content
    assert "SMEMO_WHISPER_COMPUTE_TYPE=float16" in content
    assert "# eigener Kommentar" in content
    assert "SMEMO_PORT=8099" in content
    assert (root / ".env.bak").is_file()


def test_hardware_command_persists_cpu(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: True)

    assert _run(root, "hardware", "--cpu") == 0

    content = (root / ".env").read_text(encoding="utf-8")
    assert "SMEMO_GPU=0" in content
    assert "SMEMO_WHISPER_DEVICE=cpu" in content
    assert "SMEMO_WHISPER_COMPUTE_TYPE=int8" in content


def test_hardware_command_without_gpu_falls_back(
    root: Path,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: False)

    assert _run(root, "hardware", "--gpu") == 0

    content = (root / ".env").read_text(encoding="utf-8")
    assert "SMEMO_GPU=0" in content
    assert "SMEMO_WHISPER_DEVICE=cpu" in content
    assert "--gpu angefordert" in capsys.readouterr().err


def test_hardware_command_shows_status_without_writing(
    root: Path, runner: FakeRunner, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file = root / ".env"
    before = env_file.read_text(encoding="utf-8")

    assert _run(root, "hardware") == 0

    assert env_file.read_text(encoding="utf-8") == before
    output = capsys.readouterr().out
    assert "GPU-Prüfung" in output
    assert "Umstellen" in output


def test_hardware_dry_run_does_not_write(
    root: Path,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    before = (root / ".env").read_text(encoding="utf-8")

    assert _run(root, "--dry-run", "hardware", "--gpu") == 0

    assert (root / ".env").read_text(encoding="utf-8") == before
    assert "SMEMO_WHISPER_DEVICE=cuda" in capsys.readouterr().out


def test_menu_hardware_persists_choice(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(True))
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    answers = iter(["10", "2", "0"])  # Menüpunkt 10, GPU, beenden
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert control.main(["--root", str(root)]) == 0

    content = (root / ".env").read_text(encoding="utf-8")
    assert "SMEMO_WHISPER_DEVICE=cuda" in content
    assert "SMEMO_GPU=1" in content


def test_resolve_hardware_falls_back_when_env_gpu_unavailable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: False)
    args = SimpleNamespace(hardware=None)

    hardware = control.resolve_hardware(
        args, {"SMEMO_GPU": "1"}, interactive=False, dry_run=False, ask=False
    )

    assert hardware == "cpu"
    assert ".env verlangt GPU" in capsys.readouterr().err


def test_start_gpu_is_one_off(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: True)

    assert _run(root, "start", "--gpu") == 0

    assert "SMEMO_WHISPER_DEVICE" not in (root / ".env").read_text(encoding="utf-8")


def test_service_install_persists_hardware(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(control, "install_service", lambda *a, **k: (True, "ok"))

    code = control.main(["--root", str(root), "service", "install", "--gpu"])

    assert code == 0
    content = (root / ".env").read_text(encoding="utf-8")
    assert "SMEMO_WHISPER_DEVICE=cuda" in content



def test_docker_runtimes_reads_nvidia(monkeypatch: pytest.MonkeyPatch) -> None:
    class Result:
        returncode = 0
        stdout = '{"runc": {}, "nvidia": {}}'
        stderr = ""

    monkeypatch.setattr(control.subprocess, "run", lambda *a, **k: Result())

    reachable, runtimes, detail = control._docker_runtimes("/usr/bin/docker")

    assert reachable is True
    assert "nvidia" in runtimes
    assert detail == ""


def test_gpu_report_reports_missing_toolkit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(control, "amd_gpu_available", lambda: (False, ""))
    monkeypatch.setattr(
        control, "_docker_runtimes", lambda docker: (True, {"runc"}, "")
    )

    report = control.gpu_support_report("/usr/bin/docker")

    assert report["usable"] is False
    assert any("Container Toolkit" in item for item in report["missing"])
    assert any("nvidia-container-toolkit" in hint for hint in report["hints"])


def test_docker_smoke_test_reports_driver_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Result:
        returncode = 1
        stdout = ""
        stderr = 'could not select device driver "nvidia" with capabilities: [[gpu]]'

    monkeypatch.setattr(control.subprocess, "run", lambda *a, **k: Result())

    ok, detail = control._docker_gpu_smoke_test("/usr/bin/docker")

    assert ok is False
    assert "device driver" in detail


def test_gpu_report_amd_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: False)
    monkeypatch.setattr(
        control, "amd_gpu_available", lambda: (True, "rocm-smi gefunden")
    )

    report = control.gpu_support_report(None)

    assert report["vendor"] == "amd"
    assert report["usable"] is False
    assert any("AMD-GPU" in item for item in report["missing"])


def test_gpu_setup_ready_requires_docker_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(control.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        control, "_docker_runtimes", lambda docker: (True, {"runc"}, "")
    )

    ready, reason = control.gpu_setup_ready()

    assert ready is False
    assert "nvidia" in reason.lower()


def test_start_gpu_falls_back_without_toolkit(
    root: Path,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (root / "docker-compose.gpu.yml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(
        control, "_docker_runtimes", lambda docker: (True, {"runc"}, "")
    )

    assert _run(root, "start", "--gpu") == 0

    command, _ = runner.calls[0]
    assert "docker-compose.gpu.yml" not in " ".join(command)
    assert runner.envs[0] is not None
    assert runner.envs[0]["SMEMO_WHISPER_DEVICE"] == "cpu"
    error = capsys.readouterr().err
    assert "Container Toolkit" in error
    assert "Fallback auf CPU" in error


def test_start_gpu_falls_back_for_amd(
    root: Path,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        control, "amd_gpu_available", lambda: (True, "rocm-smi gefunden")
    )

    assert _run(root, "start", "--gpu") == 0

    assert runner.envs[0] is not None
    assert runner.envs[0]["SMEMO_WHISPER_DEVICE"] == "cpu"
    error = capsys.readouterr().err
    assert "AMD-GPU" in error
    assert "Fallback auf CPU" in error


def test_hardware_gpu_persists_wish_without_toolkit(
    root: Path,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(
        control, "_docker_runtimes", lambda docker: (True, {"runc"}, "")
    )

    assert _run(root, "hardware", "--gpu") == 0

    content = (root / ".env").read_text(encoding="utf-8")
    assert "SMEMO_WHISPER_DEVICE=cuda" in content
    captured = capsys.readouterr()
    assert "Container Toolkit" in captured.out
    assert "GPU-Wunsch gespeichert" in captured.err


def test_menu_hardware_without_toolkit_persists_cpu(
    root: Path,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(True))
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(
        control, "_docker_runtimes", lambda docker: (True, {"runc"}, "")
    )
    answers = iter(["10", "0"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert control.main(["--root", str(root)]) == 0

    content = (root / ".env").read_text(encoding="utf-8")
    assert "SMEMO_GPU=0" in content
    assert "SMEMO_WHISPER_DEVICE=cpu" in content
    assert "nur CPU möglich" in capsys.readouterr().out


def test_diagnose_includes_gpu_report(
    root: Path,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(control, "gpu_available", lambda: True)
    monkeypatch.setattr(
        control, "_docker_runtimes", lambda docker: (True, {"runc"}, "")
    )

    assert _run(root, "diagnose") == 0

    output = capsys.readouterr().out
    assert "GPU-Prüfung" in output
    assert "Container Toolkit" in output


# ---------------------------------------------------------------------------
# Update: Repo-Aktualisierung mit gesicherten/verworfenen Änderungen
# ---------------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True
    )
    return result.stdout


def _make_repo(tmp_path: Path) -> Path:
    """Bare-Remote + Klon mit den Branches ``main`` und ``dev``; liefert den Klon."""
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True
    )
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "Test")
    (work / ".gitignore").write_text("data/\n", encoding="utf-8")
    (work / "config").mkdir()
    (work / "config" / "config.json").write_text('{"a": 1}\n', encoding="utf-8")
    (work / "config" / ".env.example").write_text("example\n", encoding="utf-8")
    (work / "f.txt").write_text("v1\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "init")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-qb", "dev")
    (work / "f.txt").write_text("dev\n", encoding="utf-8")
    _git(work, "commit", "-qam", "dev")
    _git(work, "push", "-q", "origin", "dev")
    _git(work, "checkout", "-q", "main")

    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(remote), str(local)], check=True)
    return local


def test_update_repo_stashes_changes_and_keeps_config(tmp_path: Path) -> None:
    local = _make_repo(tmp_path)
    work = tmp_path / "work"

    # Neue Fassung im Remote (das „echte“ Update).
    (work / "f.txt").write_text("v2\n", encoding="utf-8")
    _git(work, "commit", "-qam", "v2")
    _git(work, "push", "-q", "origin", "main")

    # Lokale Änderungen: versioniert, nicht versioniert und ignoriert.
    (local / "f.txt").write_text("lokaler Edit\n", encoding="utf-8")
    (local / "config" / "config.json").write_text('{"a": 99}\n', encoding="utf-8")
    (local / "note.txt").write_text("untracked\n", encoding="utf-8")
    (local / "data").mkdir()
    (local / "data" / "keep.txt").write_text("bleibt\n", encoding="utf-8")
    assert control.git_dirty(local) is True

    message = control.update_repo(local)

    assert "pull" in message
    # Aktualisiert: lokale Änderung verworfen, Remote-Stand aktiv.
    assert (local / "f.txt").read_text(encoding="utf-8") == "v2\n"
    # Nicht versionierte Datei ist im Stash (nicht verloren).
    assert not (local / "note.txt").exists()
    assert "smemo-update" in _git(local, "stash", "list")
    # Ignorierte Dateien bleiben unangetastet.
    assert (local / "data" / "keep.txt").read_text(encoding="utf-8") == "bleibt\n"
    # Geschützte Konfiguration wird wiederhergestellt.
    assert (
        local / "config" / "config.json"
    ).read_text(encoding="utf-8") == '{"a": 99}\n'
    assert control.git_dirty(local) is True  # config.json absichtlich geändert

    # Der Stash enthält die geschützte Konfiguration nicht -> Pop bleibt konfliktfrei.
    stashed_names = _git(local, "stash", "show", "--name-only", "stash@{0}")
    assert "config.json" not in stashed_names


def test_update_repo_switches_branch_and_discards(tmp_path: Path) -> None:
    local = _make_repo(tmp_path)
    (local / "f.txt").write_text("lokaler Edit\n", encoding="utf-8")

    message = control.update_repo(local, branch="dev")

    assert "dev" in message
    assert control.git_branch(local) == "dev"
    assert (local / "f.txt").read_text(encoding="utf-8") == "dev\n"


def test_update_repo_dry_run_plans_without_touching(tmp_path: Path) -> None:
    local = _make_repo(tmp_path)
    (local / "f.txt").write_text("edit\n", encoding="utf-8")

    message = control.update_repo(local, branch="dev", dry_run=True)

    assert "checkout -B dev" in message
    assert control.git_branch(local) == "main"
    assert (local / "f.txt").read_text(encoding="utf-8") == "edit\n"


def test_update_repo_without_git_is_skipped(tmp_path: Path) -> None:
    assert "kein Git-Repository" in control.update_repo(tmp_path)


def test_update_branch_argument_is_parsed() -> None:
    parser = control.build_parser()
    args = parser.parse_args(["update", "--branch", "dev"])
    assert args.branch == "dev"
    args_short = parser.parse_args(["update", "-b", "main"])
    assert args_short.branch == "main"


def test_update_no_ollama_pull_argument_is_parsed() -> None:
    parser = control.build_parser()
    assert parser.parse_args(["update"]).no_ollama_pull is False
    assert parser.parse_args(["update", "--no-ollama-pull"]).no_ollama_pull is True


def test_menu_can_update_to_other_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control.sys, "stdin", FakeStdin(True))
    calls: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        calls.append(list(argv))
        return 0

    monkeypatch.setattr(control, "main", fake_main)
    answers = iter(["11", "dev", "0"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert control.interactive_menu([]) == 0
    assert ["update", "--branch", "dev"] in calls


def test_update_passes_branch_to_update_repo(
    root: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / ".git").mkdir()
    seen: dict[str, object] = {}

    def fake_update_repo(path: Path, *, branch=None, dry_run: bool = False) -> str:
        seen["path"] = path
        seen["branch"] = branch
        return "ok"

    monkeypatch.setattr(control, "update_repo", fake_update_repo)

    code = control.main(
        [
            "--root",
            str(root),
            "update",
            "--yes",
            "--branch",
            "dev",
            "--no-build",
            "--no-start",
        ]
    )

    assert code == 0
    assert seen["branch"] == "dev"
    assert seen["path"] == root.resolve()


_RUNS_AS_ROOT = getattr(os, "geteuid", lambda: 1)() == 0


@pytest.mark.skipif(_RUNS_AS_ROOT, reason="root umgeht Dateirechte")
def test_update_repo_tolerates_readonly_config(tmp_path: Path) -> None:
    """``config/`` kann 'root' gehören (Setup per sudo) - Update läuft trotzdem."""
    local = _make_repo(tmp_path)
    work = tmp_path / "work"

    (work / "f.txt").write_text("v2\n", encoding="utf-8")
    _git(work, "commit", "-qam", "v2")
    _git(work, "push", "-q", "origin", "main")

    (local / "f.txt").write_text("lokaler Edit\n", encoding="utf-8")
    (local / "config" / ".env.example").write_text("lokal\n", encoding="utf-8")
    os.chmod(local / "config", 0o555)
    try:
        message = control.update_repo(local)
    finally:
        os.chmod(local / "config", 0o755)

    assert "pull" in message
    # Nicht schreibbare Dateien unter config/ blockieren das Update nicht.
    assert (local / "f.txt").read_text(encoding="utf-8") == "v2\n"
    assert (local / "config" / ".env.example").read_text(encoding="utf-8") == "lokal\n"


@pytest.mark.skipif(_RUNS_AS_ROOT, reason="root umgeht Dateirechte")
def test_update_repo_reports_permission_hint(tmp_path: Path) -> None:
    """Bei fehlenden Rechten außerhalb config/ gibt es einen chown-Hinweis."""
    local = _make_repo(tmp_path)
    (local / "sub").mkdir()
    (local / "sub" / "x.txt").write_text("a\n", encoding="utf-8")
    _git(local, "add", "-A")
    _git(local, "commit", "-qm", "sub")
    (local / "sub" / "x.txt").write_text("b\n", encoding="utf-8")
    os.chmod(local / "sub", 0o555)
    try:
        with pytest.raises(control.ControlError) as excinfo:
            control.update_repo(local)
    finally:
        os.chmod(local / "sub", 0o755)

    assert "chown" in str(excinfo.value)





