#!/usr/bin/env python3
"""Smemo Docker-Control: start, stop, restart, status, logs, down, update, service.

Beispiele::

    python control.py                     # interaktives Menue (Konsole)
    python control.py start               # startet mit der Betriebsart aus .env
    python control.py start --lan         # startet mit LAN + TLS (Caddy)
    python control.py start --gpu         # NVIDIA-GPU (nur wenn erkannt, einmalig)
    python control.py start --cpu         # CPU (int8, einmalig)
    python control.py hardware --gpu      # dauerhaft auf GPU umstellen (.env)
    python control.py hardware            # erkannte/gespeicherte Hardware anzeigen
    python control.py start --lan-http    # LAN ohne TLS (nur Debug)
    python control.py update --yes        # stop + Repo aktualisieren + Rebuild + Start
    python control.py update --branch dev # auf Branch dev wechseln (Änderungen gesichert)
    python control.py service install     # Autostart beim Hochfahren/Anmelden

Der Compose-Ordner wird über ``--root``, ``SMEMO_ROOT``, das aktuelle
Verzeichnis oder ``/install/smemo`` gefunden. Die Betriebsart kommt aus
``SMEMO_LAN_BIND``/``SMEMO_PUBLIC_ORIGIN``/``SMEMO_BIND_ADDRESS`` in der
``.env`` – oder direkt über ``--mode``/``--lan``/``--lan-http``/``--local``.
Die Hardware (CPU/GPU) kommt aus ``SMEMO_GPU``/``SMEMO_WHISPER_DEVICE`` oder
``--gpu``/``--cpu``; GPU wird nur angeboten, wenn ``nvidia-smi`` sie meldet.
Dauerhaft umstellen: ``python control.py hardware --gpu|--cpu`` (oder der
Menüpunkt) schreibt die Werte in die ``.env``.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from xml.sax import saxutils

COMPOSE_NAME = "docker-compose.yml"
TLS_COMPOSE_NAME = "docker-compose.tls.yml"
ACME_COMPOSE_NAME = "docker-compose.acme.yml"
INSTALL_ROOT = Path("/install/smemo")
DEFAULT_TIMEOUT = 120
DEFAULT_LOG_LINES = 100

#: Betriebsarten (wie ``setup.py``): ``SC`` = Service Command.
LOCAL_MODE = "local"
LAN_TLS_MODE = "lan"
LAN_HTTP_MODE = "lan-http"
CLI_MODES = (LOCAL_MODE, LAN_HTTP_MODE, LAN_TLS_MODE, "lan-tls", "lan+tls")

MODE_CHOICES = (
    ("1", LOCAL_MODE, "nur lokal (Loopback)"),
    ("2", LAN_HTTP_MODE, "LAN ohne TLS (HTTP, nur Debug)"),
    ("3", LAN_TLS_MODE, "LAN/Netz mit TLS (Caddy, empfohlen)"),
)

#: Hardware (wird nur angeboten, wenn eine NVIDIA-GPU erkannt wurde).
HARDWARE_CPU = "cpu"
HARDWARE_GPU = "gpu"
GPU_COMPOSE_NAME = "docker-compose.gpu.yml"
HARDWARE_CHOICES = (
    ("1", HARDWARE_CPU, "CPU (int8)"),
    ("2", HARDWARE_GPU, "GPU (NVIDIA/CUDA, float16)"),
)

#: Werte, die ``hardware --gpu|--cpu`` dauerhaft in die ``.env`` schreibt.
HARDWARE_ENV_VALUES: dict[str, dict[str, str]] = {
    HARDWARE_CPU: {
        "SMEMO_GPU": "0",
        "SMEMO_WHISPER_DEVICE": "cpu",
        "SMEMO_WHISPER_COMPUTE_TYPE": "int8",
    },
    HARDWARE_GPU: {
        "SMEMO_GPU": "1",
        "SMEMO_WHISPER_DEVICE": "cuda",
        "SMEMO_WHISPER_COMPUTE_TYPE": "float16",
    },
}

#: Autostart-Dienst
SERVICE_NAME = "smemo"
SERVICE_TASK_NAME = "Smemo"
SERVICE_DIRNAME = "service"
SERVICE_LABEL = "local.smemo.autostart"
DEFAULT_API_IMAGE = "smemo/api:headless"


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


def mode_from_env(env: Mapping[str, str]) -> str:
    """Betriebsart aus der ``.env`` ableiten (wie ``setup.py``)."""
    if lan_enabled(env):
        return LAN_TLS_MODE
    if (env.get("SMEMO_BIND_ADDRESS") or "").strip() == "0.0.0.0":
        return LAN_HTTP_MODE
    return LOCAL_MODE


def resolve_mode(
    value: str | None, tls: bool | None, env: Mapping[str, str]
) -> str:
    """Betriebsart aus ``--mode``/``--tls`` ableiten (sonst ``.env``)."""
    mode = (value or "").strip()
    if mode in {"lan-tls", "lan+tls"}:
        mode = LAN_TLS_MODE
    if tls is not None:
        if mode == LOCAL_MODE:
            raise ControlError("--tls/--no-tls gelten nur im LAN-Betrieb.")
        if tls and mode == LAN_HTTP_MODE:
            raise ControlError("--tls passt nicht zu --lan-http.")
        mode = LAN_TLS_MODE if tls else LAN_HTTP_MODE
    if not mode:
        return mode_from_env(env)
    if mode not in {LOCAL_MODE, LAN_HTTP_MODE, LAN_TLS_MODE}:
        raise ControlError(f"Unbekannte Betriebsart: {mode}")
    return mode


def mode_label(mode: str) -> str:
    for _, value, label in MODE_CHOICES:
        if value == mode:
            return label
    return mode


def gpu_available() -> bool:
    """NVIDIA-GPU auf dem Host verfügbar? (nur dann wird GPU angeboten)

    Erkannt über ``nvidia-smi -L`` (Windows/Linux). macOS hat kein CUDA;
    im Installer-Container fehlt ``nvidia-smi`` – dort wird GPU daher nicht
    angeboten (bewusst: der Host-Wert ist maßgeblich).
    """
    if sys.platform == "darwin":
        return False
    executable = shutil.which("nvidia-smi")
    if not executable:
        return False
    try:
        result = subprocess.run(
            [executable, "-L"], capture_output=True, text=True, check=False
        )
    except OSError:  # pragma: no cover - Treiber-/Pfadproblem
        return False
    return int(result.returncode) == 0 and "GPU" in str(result.stdout)


def amd_gpu_available() -> tuple[bool, str]:
    """AMD-GPU/ROCm auf dem Host erkennen (nur Linux, nur Diagnose)."""
    if sys.platform == "darwin" or os.name == "nt":
        return False, "AMD/ROCm wird unter Windows/macOS nicht unterstützt."
    tools = [name for name in ("rocm-smi", "rocminfo") if shutil.which(name)]
    if tools:
        return True, ", ".join(tools) + " gefunden"
    if Path("/dev/kfd").exists():
        return True, "/dev/kfd vorhanden"
    return False, "keine ROCm-Geräte/-Werkzeuge gefunden"


#: Hinweise für die häufigste Ursache: NVIDIA-Treiber da, Docker-Runtime fehlt.
NVIDIA_TOOLKIT_HINTS = (
    "Linux (Debian/Ubuntu): sudo apt-get install -y nvidia-container-toolkit",
    "  sudo nvidia-ctk runtime configure --runtime=docker",
    "  sudo systemctl restart docker",
    "Prüfen: docker run --rm --gpus all hello-world",
)


def _docker_runtimes(docker: str) -> tuple[bool, set[str], str]:
    """Docker-Daemon erreichbar? Registrierte Runtimes (z. B. ``nvidia``)."""
    try:
        result = subprocess.run(
            [docker, "info", "--format", "{{json .Runtimes}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, set(), f"Docker nicht erreichbar: {exc}"
    stdout = str(getattr(result, "stdout", "") or "").strip()
    if int(getattr(result, "returncode", 1)) != 0:
        detail = str(
            getattr(result, "stderr", "") or stdout or "docker info fehlgeschlagen"
        ).strip()
        return False, set(), detail[:300]
    try:
        payload = json.loads(stdout or "{}")
    except ValueError:
        return True, set(), "Docker-Runtimes nicht lesbar."
    runtimes = (
        {str(key).lower() for key in payload} if isinstance(payload, dict) else set()
    )
    return True, runtimes, ""


def _docker_gpu_smoke_test(docker: str) -> tuple[bool, str]:
    """Funktionstest ohne CUDA-Image: validiert ``--gpus all`` bei Docker."""
    try:
        result = subprocess.run(
            [docker, "run", "--rm", "--gpus", "all", "hello-world"],
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if int(getattr(result, "returncode", 1)) == 0:
        return True, ""
    output = str(
        getattr(result, "stderr", "") or getattr(result, "stdout", "") or ""
    ).strip()
    return False, output[:300]


def docker_gpu_ready(docker: str | None) -> tuple[bool, str]:
    """Ist die NVIDIA-Runtime im Docker-Daemon registriert?"""
    if not docker:
        return False, "Docker-CLI nicht gefunden."
    reachable, runtimes, detail = _docker_runtimes(docker)
    if not reachable:
        return False, detail or "Docker nicht erreichbar."
    if "nvidia" in runtimes:
        return True, ""
    return False, (
        "Docker-Runtime 'nvidia' fehlt (NVIDIA Container Toolkit nicht "
        "installiert oder Docker nicht neu gestartet)."
    )


def gpu_setup_ready() -> tuple[bool, str]:
    """Für ``setup.py``: GPU nur anbieten, wenn Treiber + Docker-Runtime ok."""
    if not gpu_available():
        return False, "keine NVIDIA-GPU (nvidia-smi) gefunden"
    wanted = (os.environ.get("SMEMO_DOCKER") or "docker").strip()
    docker = shutil.which(wanted)
    if not docker:
        return False, "Docker-CLI nicht gefunden"
    return docker_gpu_ready(docker)


def gpu_support_report(
    docker: str | None = None, *, functional_test: bool = False
) -> dict[str, Any]:
    """Gesamtbild: NVIDIA-Treiber, AMD/ROCm, Docker-Runtime und Nutzbarkeit."""
    nvidia = bool(gpu_available())
    amd, amd_detail = amd_gpu_available()
    report: dict[str, Any] = {
        "nvidia_driver": nvidia,
        "amd": amd,
        "amd_detail": amd_detail,
        "vendor": "nvidia" if nvidia else ("amd" if amd else ""),
        "docker_reachable": False,
        "docker_runtime": False,
        "usable": False,
        "missing": [],
        "hints": [],
        "detail": "",
    }
    if not nvidia:
        if amd:
            report["missing"].append(
                "AMD-GPU-Beschleunigung für Whisper (offizielle "
                "CTranslate2-/faster-whisper-Wheels ohne ROCm)"
            )
            report["hints"].append(
                "Smemo nutzt auf AMD die CPU; die AMD-Erkennung dient nur "
                "der Diagnose."
            )
        else:
            report["missing"].append("NVIDIA-GPU (nvidia-smi nicht gefunden)")
        return report

    if not docker:
        report["missing"].append("Docker-CLI nicht gefunden")
        return report

    reachable, runtimes, detail = _docker_runtimes(docker)
    report["docker_reachable"] = reachable
    if not reachable:
        report["missing"].append("Docker nicht erreichbar")
        report["detail"] = detail
        return report

    report["docker_runtime"] = "nvidia" in runtimes
    if not report["docker_runtime"]:
        report["missing"].append(
            "NVIDIA Container Toolkit (Docker-Runtime 'nvidia')"
        )
        report["hints"].extend(NVIDIA_TOOLKIT_HINTS)
        return report

    report["usable"] = True
    if functional_test:
        ok, smoke_detail = _docker_gpu_smoke_test(docker)
        if not ok:
            report["usable"] = False
            report["missing"].append("Docker-GPU-Funktionstest (--gpus all)")
            report["detail"] = smoke_detail
            report["hints"].append("Prüfen: docker run --rm --gpus all hello-world")
    return report


def print_gpu_report(report: Mapping[str, Any], *, file: Any = None) -> None:
    """GPU-Prüfbericht ausgeben (Konsole, bei Fehlern auch stderr)."""
    stream = file or sys.stdout
    print("GPU-Prüfung:", file=stream)
    print(
        f"  NVIDIA-Treiber: {'ja' if report.get('nvidia_driver') else 'nein'}",
        file=stream,
    )
    amd_line = "ja" if report.get("amd") else "nein"
    if report.get("amd"):
        amd_line = f"ja ({report.get('amd_detail')})"
    print(f"  AMD/ROCm:       {amd_line}", file=stream)
    if report.get("nvidia_driver"):
        print(
            "  Docker:         "
            + ("erreichbar" if report.get("docker_reachable") else "nicht erreichbar"),
            file=stream,
        )
        print(
            "  NVIDIA-Runtime: "
            + ("ok" if report.get("docker_runtime") else "fehlt"),
            file=stream,
        )
    state = "nutzbar (NVIDIA/CUDA)" if report.get("usable") else "nicht nutzbar"
    print(f"  Ergebnis:       {state}", file=stream)
    for item in report.get("missing") or ():
        print(f"  - fehlt: {item}", file=stream)
    for hint in report.get("hints") or ():
        print(f"  {hint}", file=stream)
    detail = str(report.get("detail") or "").strip()
    if detail:
        print(f"  Details: {detail}", file=stream)


def hardware_from_env(env: Mapping[str, str]) -> str:
    """Hardware aus der ``.env`` ableiten (``SMEMO_GPU``/``whisper_device``)."""
    flag = (env.get("SMEMO_GPU") or "").strip().lower()
    if flag in {"1", "true", "ja", "yes", "on"}:
        return HARDWARE_GPU
    if (env.get("SMEMO_WHISPER_DEVICE") or "").strip().lower() == "cuda":
        return HARDWARE_GPU
    return HARDWARE_CPU


def hardware_label(hardware: str) -> str:
    """Anzeigename der Hardware (CPU/GPU)."""
    return "GPU (CUDA, float16)" if hardware == HARDWARE_GPU else "CPU (int8)"


def ask_hardware(default: str) -> str:
    """Hardware interaktiv abfragen (nur aufrufen, wenn GPU verfügbar ist)."""
    if not sys.stdin.isatty():
        return default
    print("Hardware")
    for key, value, label in HARDWARE_CHOICES:
        print(f"  {key}) {label}" + (" (Standard)" if value == default else ""))
    while True:
        try:
            raw = input("Auswahl: ").strip()
        except (EOFError, KeyboardInterrupt) as exc:
            raise ControlError("Abgebrochen.") from exc
        if not raw:
            return default
        for key, value, _ in HARDWARE_CHOICES:
            if raw == key:
                return value
        print("[!] Bitte 1 oder 2 eingeben.")


def resolve_hardware(
    args: argparse.Namespace,
    env: Mapping[str, str],
    *,
    interactive: bool,
    dry_run: bool,
    ask: bool,
) -> str:
    """Hardware aus Flags/.env/Dialog bestimmen (GPU nur bei Erkennung)."""
    available = gpu_available()
    explicit = getattr(args, "hardware", None)
    if explicit == HARDWARE_GPU and not available:
        print(
            "[!] --gpu angefordert, aber keine NVIDIA-GPU erkannt – nutze CPU.",
            file=sys.stderr,
        )
        explicit = HARDWARE_CPU
    if explicit:
        return explicit
    default = hardware_from_env(env)
    if default == HARDWARE_GPU and not available:
        print(
            "[!] .env verlangt GPU, aber keine NVIDIA-GPU erkannt – nutze CPU.",
            file=sys.stderr,
        )
        default = HARDWARE_CPU
    if ask and interactive and available and not dry_run:
        return ask_hardware(default)
    return default


def _setup_env_writer():
    """``setup.py`` laden und dessen Modul (``write_env_file``) zurückgeben.

    Damit nutzt ``control.py`` dieselbe Logik wie das Setup: bestehende
    Kommentare/Reihenfolge bleiben erhalten, vorher entsteht ``.env.bak``,
    und die Rechte werden auf 0600 gesetzt.
    """
    import importlib.util

    module_name = "smemo_setup_env"
    cached = sys.modules.get(module_name)
    if cached is not None and hasattr(cached, "write_env_file"):
        return cached

    setup_path = Path(__file__).resolve().with_name("setup.py")
    spec = importlib.util.spec_from_file_location(module_name, setup_path)
    if spec is None or spec.loader is None:
        raise ControlError(f"setup.py nicht gefunden: {setup_path}")
    module = importlib.util.module_from_spec(spec)
    # ``dataclass`` in setup.py erwartet das Modul in ``sys.modules``.
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def persist_hardware(root: Path, hardware: str, *, dry_run: bool = False) -> Path:
    """Hardware dauerhaft in der ``.env`` speichern (Kommentare bleiben)."""
    target = root / ".env"
    values = HARDWARE_ENV_VALUES.get(hardware)
    if values is None:
        raise ControlError(f"Unbekannte Hardware: {hardware}")
    if dry_run:
        print(
            f"+ {target}: "
            + ", ".join(f"{key}={value}" for key, value in values.items())
        )
        return target
    module = _setup_env_writer()
    module.write_env_file(
        values, target, header=getattr(module, "_COMPOSE_HEADER", None)
    )
    return target


def run_hardware(
    root: Path,
    env: Mapping[str, str],
    *,
    explicit: str | None = None,
    ask: bool = False,
    dry_run: bool = False,
    docker: str | None = None,
) -> int:
    """Hardware anzeigen oder dauerhaft umstellen (``hardware``/Menüpunkt)."""
    functional = bool(docker) and (explicit is not None or ask)
    report = gpu_support_report(docker, functional_test=functional)
    print_gpu_report(report)
    current = hardware_from_env(env)
    print(f".env:              {hardware_label(current)}")
    nvidia = bool(report["nvidia_driver"])
    usable = bool(report["usable"])
    if current == HARDWARE_GPU and not usable:
        print(
            "[!] .env verlangt GPU, aber GPU ist aktuell nicht nutzbar – "
            "start/update nutzen CPU.",
            file=sys.stderr,
        )

    if explicit:
        target = explicit
    elif ask and sys.stdin.isatty():
        if usable:
            target = ask_hardware(current)
        else:
            print("[ii] GPU ist aktuell nicht nutzbar – nur CPU möglich.")
            target = HARDWARE_CPU
    else:
        print(
            "Umstellen: python control.py hardware --gpu|--cpu "
            "(oder Menüpunkt 10)."
        )
        return 0

    if target == HARDWARE_GPU and not nvidia:
        print(
            "[!] --gpu angefordert, aber keine NVIDIA-GPU erkannt – nutze CPU.",
            file=sys.stderr,
        )
        target = HARDWARE_CPU

    target_path = persist_hardware(root, target, dry_run=dry_run)
    if dry_run:
        print("[i] Probelauf: Hardware würde dauerhaft gespeichert.")
        return 0
    print(f"[ok] Hardware dauerhaft auf {hardware_label(target)} gesetzt: {target_path}")
    if target == HARDWARE_GPU and not usable:
        print(
            "[!] GPU-Wunsch gespeichert, aber aktuell nicht nutzbar: start/update "
            "läuft auf CPU, bis die oben genannten Voraussetzungen erfüllt sind.",
            file=sys.stderr,
        )
    print(
        "Übernehmen: python control.py update --yes oder python control.py "
        "start/restart – das Image wird bei GPU-Bedarf automatisch neu gebaut."
    )
    return 0


def ask_mode(default: str) -> str:
    """Betriebsart interaktiv abfragen (1 lokal, 2 LAN ohne TLS, 3 LAN/TLS)."""
    if not sys.stdin.isatty():
        return default
    print("Betriebsart")
    for key, value, label in MODE_CHOICES:
        print(f"  {key}) {label}" + (" (Standard)" if value == default else ""))
    while True:
        try:
            raw = input("Auswahl: ").strip()
        except (EOFError, KeyboardInterrupt) as exc:
            raise ControlError("Abgebrochen.") from exc
        if not raw:
            return default
        for key, value, _ in MODE_CHOICES:
            if raw == key:
                return value
        print("[!] Bitte 1, 2 oder 3 eingeben.")


def compose_prefix(docker: str, files: Sequence[Path], *, lan: bool) -> list[str]:
    """Basisaufruf für ``docker compose`` inklusive Dateien und Profil."""
    command = [docker, "compose"]
    for path in files:
        command += ["-f", str(path)]
    if lan:
        command += ["--profile", "lan"]
    return command


def compose_files(
    root: Path,
    requested: Sequence[str] | None,
    *,
    mode: str,
    gpu: bool = False,
) -> list[Path]:
    """Compose-Dateien: Standard, ``--file``-Overrides, TLS- und GPU-Override."""
    files = resolve_files(root, requested)
    if mode == LAN_TLS_MODE:
        for name in (TLS_COMPOSE_NAME, ACME_COMPOSE_NAME):
            extra = root / name
            if extra.is_file() and extra.resolve() not in files:
                files.append(extra.resolve())
    if gpu:
        extra = root / GPU_COMPOSE_NAME
        if extra.is_file() and extra.resolve() not in files:
            files.append(extra.resolve())
    return files


def compose_env(
    env: Mapping[str, str], *, mode: str, hardware: str = ""
) -> dict[str, str]:
    """Umgebung für den Compose-Aufruf (Bind-Adresse und Hardware)."""
    overrides = dict(os.environ)
    if mode == LAN_HTTP_MODE:
        overrides["SMEMO_BIND_ADDRESS"] = "0.0.0.0"
    else:
        # Loopback: nur lokal erreichbar (LAN/TLS übernimmt der Caddy-Proxy).
        overrides["SMEMO_BIND_ADDRESS"] = "127.0.0.1"
    if hardware == HARDWARE_GPU:
        overrides["SMEMO_GPU"] = "1"
        overrides["SMEMO_WHISPER_DEVICE"] = "cuda"
        overrides["SMEMO_WHISPER_COMPUTE_TYPE"] = "float16"
    elif hardware == HARDWARE_CPU:
        overrides["SMEMO_GPU"] = "0"
        overrides["SMEMO_WHISPER_DEVICE"] = "cpu"
        overrides["SMEMO_WHISPER_COMPUTE_TYPE"] = "int8"
    for key, value in env.items():
        if key.startswith("SMEMO_"):
            overrides.setdefault(key, value)
    return overrides


def image_cuda_built(docker: str, image: str) -> bool:
    """Wurde das api-Image mit CUDA-Bibliotheken gebaut (``SMEMO_CUDA=1``)?

    Der Wert steckt als ``SMEMO_CUDA_BUILD`` in den Image-Umgebungsvariablen
    (siehe Dockerfile). Fehlt er oder ist er ``0``, enthält das Image kein
    cuBLAS/cuDNN – CTranslate2 findet dann im Container keine GPU und Whisper
    fällt still auf die CPU zurück. In dem Fall muss das Image neu gebaut
    werden.
    """
    try:
        result = subprocess.run(
            [
                docker,
                "image",
                "inspect",
                "--format",
                "{{range .Config.Env}}{{println .}}{{end}}",
                image,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return "SMEMO_CUDA_BUILD=1" in (result.stdout or "")


def needs_cuda_build(docker: str, gpu: bool, env: Mapping[str, str]) -> bool:
    """Muss das api-Image für GPU-Betrieb neu gebaut werden?

    Nur relevant, wenn GPU gewünscht ist: dann muss das Image die CUDA-
    Bibliotheken enthalten. Ist das nicht nachweisbar, erzwingt der Aufrufer
    ein ``--build`` (dank Layer-Cache schnell, sofern schon einmal gebaut).
    """
    if not gpu:
        return False
    image = (env.get("SMEMO_API_IMAGE") or DEFAULT_API_IMAGE).strip()
    return not image_cuda_built(docker, image)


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


def find_docker_optional(explicit: str | None = None) -> str | None:
    """Wie :func:`find_docker`, aber ohne Fehler (für Status/Diagnose)."""
    try:
        return find_docker(explicit)
    except ControlError:
        return None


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


# ---------------------------------------------------------------------------
# Autostart-Dienst (Windows-Aufgabe, systemd, launchd)
# ---------------------------------------------------------------------------
def inside_container() -> bool:
    """Läuft das Skript in einem Container? (Dort ist kein Host-Dienst möglich.)"""
    return (
        Path("/.dockerenv").exists()
        or Path("/run/.containerenv").exists()
        or os.environ.get("SMEMO_IN_CONTAINER", "").strip() == "1"
    )


def platform_kind() -> str:
    """Autostart-Plattform: ``windows`` | ``systemd`` | ``launchd`` | ``container``."""
    if inside_container():
        return "container"
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "launchd"
    if Path("/run/systemd/system").is_dir():
        return "systemd"
    return "unsupported"


def service_dir(root: Path) -> Path:
    """Ablage der erzeugten Dienst-Dateien (nicht im Git-Repo)."""
    return root / SERVICE_DIRNAME


def service_command(
    root: Path, *, docker: str, mode: str, gpu: bool = False, timeout: int = 600
) -> list[str]:
    """Compose-Befehl, den der Autostart ausführt (ohne Rückfragen)."""
    files = compose_files(root, None, mode=mode, gpu=gpu)
    prefix = compose_prefix(docker, files, lan=(mode == LAN_TLS_MODE))
    return [*prefix, "up", "-d", "--wait", "--wait-timeout", str(timeout)]


def _ps_quote(value: object) -> str:
    """Wert als PowerShell-Literal (einfache Anführungszeichen)."""
    return "'" + str(value).replace("'", "''") + "'"


def _systemd_quote(value: object) -> str:
    """Wert für ``ExecStart`` (systemd: doppelte Quotes, % verdoppeln)."""
    text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{text}"'


def windows_start_script(
    root: Path, *, python_exe: str, docker: str, mode: str, gpu: bool = False
) -> str:
    """PowerShell-Skript: Docker Desktop starten (falls nötig), dann Smemo."""
    control_py = root / "control.py"
    log = service_dir(root) / "autostart.log"
    hardware_flag = "--gpu" if gpu else "--cpu"
    lines = [
        "# Erzeugt von Smemo (control.py service install).",
        "# Startet Docker Desktop (falls noetig) und danach Smemo.",
        "$ErrorActionPreference = 'SilentlyContinue'",
        f"$log = {_ps_quote(log)}",
        f"$root = {_ps_quote(root)}",
        f"$docker = {_ps_quote(docker)}",
        f"$python = {_ps_quote(python_exe)}",
        '"$(Get-Date -Format o) Autostart: pruefe Docker" | Out-File -LiteralPath $log -Append -Encoding utf8',
        "& $docker info *> $null",
        "if ($LASTEXITCODE -ne 0) {",
        f"  $desktop = Join-Path $env:ProgramFiles {_ps_quote('Docker\\Docker\\Docker Desktop.exe')}",
        "  if (Test-Path -LiteralPath $desktop) { Start-Process -FilePath $desktop }",
        "  for ($i = 0; $i -lt 90; $i++) {",
        "    Start-Sleep -Seconds 4",
        "    & $docker info *> $null",
        "    if ($LASTEXITCODE -eq 0) { break }",
        "  }",
        "}",
        "Set-Location -LiteralPath $root",
        f"& $python {_ps_quote(control_py)} --root $root start --mode {mode} {hardware_flag} *>> $log",
        "exit $LASTEXITCODE",
    ]
    return "\r\n".join(lines) + "\r\n"


def _windows_user() -> str:
    """Aktueller Windows-Benutzer (``DOMAIN\\Name``) für die Aufgabenplanung."""
    user = (os.environ.get("USERNAME") or "").strip()
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    if user and domain and "\\" not in user:
        return f"{domain}\\{user}"
    return user


def windows_task_xml(script: Path) -> str:
    """Aufgabenplanung-XML: bei Anmeldung starten, ohne Zeitlimit."""
    arguments = (
        "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass "
        f'-File "{script}"'
    )
    user = _windows_user()
    principal_user = (
        f"      <UserId>{saxutils.escape(user)}</UserId>\n" if user else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>Smemo starten (Docker Compose) - erzeugt von control.py</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "      <Delay>PT20S</Delay>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"{principal_user}"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <Enabled>true</Enabled>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Hidden>false</Hidden>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <RestartOnFailure><Interval>PT5M</Interval><Count>3</Count></RestartOnFailure>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{saxutils.escape('powershell.exe')}</Command>\n"
        f"      <Arguments>{saxutils.escape(arguments)}</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )

def systemd_unit(root: Path, *, docker: str, mode: str, gpu: bool = False) -> str:
    """systemd-Unit (``oneshot``): startet Compose bei Systemstart."""
    start = " ".join(
        _systemd_quote(part)
        for part in service_command(root, docker=docker, mode=mode, gpu=gpu)
    )
    stop_parts = [docker, "compose"]
    for path in compose_files(root, None, mode=mode, gpu=gpu):
        stop_parts += ["-f", str(path)]
    stop_parts.append("down")
    stop = " ".join(_systemd_quote(part) for part in stop_parts)
    bind = "0.0.0.0" if mode == LAN_HTTP_MODE else "127.0.0.1"
    return (
        "[Unit]\n"
        "Description=Smemo (Docker Compose)\n"
        "Documentation=https://github.com/smemo-app/smemo-docker\n"
        "After=network-online.target docker.service\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"WorkingDirectory={_systemd_quote(root)}\n"
        f"Environment=SMEMO_BIND_ADDRESS={bind}\n"
        f"ExecStart={start}\n"
        f"ExecStop={stop}\n"
        "TimeoutStartSec=600\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def launchd_script(
    root: Path, *, python_exe: str, docker: str, mode: str, gpu: bool = False
) -> str:
    """Startskript für launchd (macOS): Docker Desktop starten, dann Smemo."""
    control_py = root / "control.py"
    log = service_dir(root) / "autostart.log"
    hardware_flag = "--gpu" if gpu else "--cpu"
    return "\n".join(
        [
            "#!/bin/bash",
            "# Erzeugt von Smemo (control.py service install).",
            f'ROOT="{root}"',
            f'LOG="{log}"',
            'mkdir -p "$(dirname "$LOG")"',
            'echo "$(date -u +%FT%TZ) Autostart" >>"$LOG"',
            f'"{docker}" info >/dev/null 2>&1 || open -a Docker',
            "for _ in $(seq 1 90); do",
            f'  "{docker}" info >/dev/null 2>&1 && break',
            "  sleep 4",
            "done",
            'cd "$ROOT" || exit 1',
            f'"{python_exe}" "{control_py}" --root "$ROOT" start --mode {mode} {hardware_flag} >>"$LOG" 2>&1',
            "exit $?",
        ]
    ) + "\n"


def launchd_plist(script: Path) -> str:
    """LaunchAgent-Plist (macOS): Start beim Anmelden."""
    log = script.parent / "autostart.log"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        f"  <key>Label</key><string>{SERVICE_LABEL}</string>\n"
        "  <key>ProgramArguments</key>\n"
        f"  <array><string>/bin/bash</string><string>{saxutils.escape(str(script))}</string></array>\n"
        "  <key>RunAtLoad</key><true/>\n"
        f"  <key>StandardOutPath</key><string>{saxutils.escape(str(log))}</string>\n"
        f"  <key>StandardErrorPath</key><string>{saxutils.escape(str(log))}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def _run(command: Sequence[str], *, capture: bool = False) -> tuple[int, str]:
    """Externen Befehl ausführen (ohne Exception bei Rückgabecode != 0)."""
    try:
        result = subprocess.run(
            list(command), capture_output=capture, text=True, check=False
        )
    except FileNotFoundError as exc:
        raise ControlError(f"Befehl nicht gefunden: {command[0]}") from exc
    return int(result.returncode), str(getattr(result, "stdout", "") or "")


def _write(path: Path, data: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding=encoding)


def _install_windows(
    root: Path,
    *,
    docker: str,
    mode: str,
    python_exe: str,
    gpu: bool,
    dry_run: bool,
) -> tuple[bool, str]:
    folder = service_dir(root)
    script = folder / "smemo-start.ps1"
    xml = folder / "smemo-task.xml"
    task = ["schtasks", "/Create", "/TN", SERVICE_TASK_NAME, "/XML", str(xml), "/F"]
    if dry_run:
        print(f"Skript: {script}")
        print(f"Aufgabe: {SERVICE_TASK_NAME} (Trigger: bei Anmeldung)")
        print(f"Hardware: {'GPU (CUDA)' if gpu else 'CPU'}")
        print(f"+ {shlex.join(task)}")
        return True, "Probelauf: Aufgabe würde angelegt."
    _write(
        script,
        windows_start_script(
            root, python_exe=python_exe, docker=docker, mode=mode, gpu=gpu
        ),
    )
    # Aufgabenplanung erwartet die XML-Datei als UTF-16 (mit BOM).
    _write(xml, windows_task_xml(script), encoding="utf-16")
    code, output = _run(task, capture=True)
    if code != 0:
        raise ControlError(
            "Aufgabe konnte nicht angelegt werden (schtasks). "
            f"Ausgabe: {output.strip()[:300]}"
        )
    return True, (
        f"Autostart eingerichtet: Aufgabe '{SERVICE_TASK_NAME}' startet Smemo bei "
        f"der Anmeldung (Betriebsart {mode_label(mode)}, "
        f"Hardware {'GPU' if gpu else 'CPU'}). "
        f"Log: {folder / 'autostart.log'}"
    )


def _install_systemd(
    root: Path, *, docker: str, mode: str, gpu: bool, dry_run: bool
) -> tuple[bool, str]:
    user_scope = getattr(os, "geteuid", lambda: 1)() != 0
    base = (
        Path.home() / ".config/systemd/user"
        if user_scope
        else Path("/etc/systemd/system")
    )
    unit_path = base / f"{SERVICE_NAME}.service"
    unit = systemd_unit(root, docker=docker, mode=mode, gpu=gpu)
    scope = ["systemctl", "--user"] if user_scope else ["systemctl"]
    if dry_run:
        print(f"Unit: {unit_path}")
        print(unit)
        print(f"+ {shlex.join([*scope, 'daemon-reload'])}")
        print(f"+ {shlex.join([*scope, 'enable', '--now', f'{SERVICE_NAME}.service'])}")
        return True, "Probelauf: systemd-Unit würde installiert."
    _write(unit_path, unit)
    code, output = _run([*scope, "daemon-reload"], capture=True)
    if code != 0:
        raise ControlError(f"systemctl daemon-reload fehlgeschlagen: {output.strip()}")
    code, output = _run([*scope, "enable", "--now", f"{SERVICE_NAME}.service"], capture=True)
    if code != 0:
        raise ControlError(f"systemctl enable fehlgeschlagen: {output.strip()}")
    hint = ""
    if user_scope:
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        if user:
            _run(["loginctl", "enable-linger", user], capture=True)
        hint = (
            " (Benutzer-Unit: startet beim Anmelden; ohne Anmeldung dauerhaft nur "
            "mit aktiver Linger-Funktion)"
        )
    return True, f"Autostart eingerichtet: {unit_path}{hint}"


def _install_launchd(
    root: Path,
    *,
    docker: str,
    mode: str,
    python_exe: str,
    gpu: bool,
    dry_run: bool,
) -> tuple[bool, str]:
    folder = service_dir(root)
    script = folder / "smemo-start.sh"
    plist = Path.home() / "Library/LaunchAgents" / f"{SERVICE_LABEL}.plist"
    if dry_run:
        print(f"Skript: {script}")
        print(f"LaunchAgent: {plist}")
        print(f"Hardware: {'GPU' if gpu else 'CPU'}")
        print(f"+ launchctl load -w {plist}")
        return True, "Probelauf: LaunchAgent würde installiert."
    _write(
        script,
        launchd_script(root, python_exe=python_exe, docker=docker, mode=mode, gpu=gpu),
    )
    try:
        script.chmod(0o755)
    except OSError:  # pragma: no cover - exotische Dateisysteme
        pass
    _write(plist, launchd_plist(script))
    _run(["launchctl", "unload", str(plist)], capture=True)
    code, output = _run(["launchctl", "load", "-w", str(plist)], capture=True)
    if code != 0:
        raise ControlError(f"launchctl load fehlgeschlagen: {output.strip()}")
    return True, f"Autostart eingerichtet: {plist} (Betriebsart {mode_label(mode)})"


def install_service(
    root: Path,
    *,
    mode: str,
    gpu: bool = False,
    python_exe: str | None = None,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Autostart einrichten (Windows-Aufgabe, systemd oder launchd)."""
    kind = platform_kind()
    if kind == "container":
        raise ControlError(
            "Autostart kann nur auf dem Host eingerichtet werden – im "
            "Installer-Container ist das nicht möglich. Auf dem Host: "
            "python control.py service install"
        )
    if kind == "unsupported":
        raise ControlError(
            "Autostart wird hier nicht unterstützt (Windows, systemd oder macOS)."
        )
    docker = find_docker()
    python_exe = python_exe or sys.executable or "python"
    if gpu and not gpu_available():
        print(
            "[!] GPU angefordert, aber keine NVIDIA-GPU erkannt – nutze CPU.",
            file=sys.stderr,
        )
        gpu = False
    if kind == "windows":
        return _install_windows(
            root,
            docker=docker,
            mode=mode,
            python_exe=python_exe,
            gpu=gpu,
            dry_run=dry_run,
        )
    if kind == "systemd":
        return _install_systemd(
            root, docker=docker, mode=mode, gpu=gpu, dry_run=dry_run
        )
    return _install_launchd(
        root,
        docker=docker,
        mode=mode,
        python_exe=python_exe,
        gpu=gpu,
        dry_run=dry_run,
    )


def _remove_generated_files(root: Path) -> None:
    folder = service_dir(root)
    for name in ("smemo-start.ps1", "smemo-task.xml", "smemo-start.sh"):
        try:
            (folder / name).unlink()
        except OSError:
            continue


def remove_service(
    *, root: Path | None = None, dry_run: bool = False
) -> tuple[bool, str]:
    """Autostart wieder entfernen (Aufgabe/Unit/LaunchAgent + Dateien)."""
    kind = platform_kind()
    if kind == "container":
        raise ControlError("Autostart wird auf dem Host verwaltet, nicht im Container.")
    if kind == "windows":
        task = ["schtasks", "/Delete", "/TN", SERVICE_TASK_NAME, "/F"]
        if dry_run:
            print(f"+ {shlex.join(task)}")
            return True, "Probelauf: Aufgabe würde entfernt."
        code, output = _run(task, capture=True)
        if root is not None:
            _remove_generated_files(root)
        lowered = output.lower()
        if code != 0 and "cannot find" not in lowered and "nicht" not in lowered:
            raise ControlError(f"Aufgabe konnte nicht entfernt werden: {output.strip()}")
        return True, f"Autostart entfernt (Aufgabe '{SERVICE_TASK_NAME}')."
    if kind == "systemd":
        user_scope = getattr(os, "geteuid", lambda: 1)() != 0
        scope = ["systemctl", "--user"] if user_scope else ["systemctl"]
        unit_path = (
            Path.home() / ".config/systemd/user" if user_scope else Path("/etc/systemd/system")
        ) / f"{SERVICE_NAME}.service"
        if dry_run:
            print(f"+ {shlex.join([*scope, 'disable', '--now', f'{SERVICE_NAME}.service'])}")
            print(f"Datei entfernen: {unit_path}")
            return True, "Probelauf: Unit würde entfernt."
        _run([*scope, "disable", "--now", f"{SERVICE_NAME}.service"], capture=True)
        try:
            unit_path.unlink()
        except OSError:
            pass
        _run([*scope, "daemon-reload"], capture=True)
        return True, f"Autostart entfernt ({unit_path})."
    plist = Path.home() / "Library/LaunchAgents" / f"{SERVICE_LABEL}.plist"
    if dry_run:
        print(f"+ launchctl unload {plist}")
        return True, "Probelauf: LaunchAgent würde entfernt."
    _run(["launchctl", "unload", str(plist)], capture=True)
    try:
        plist.unlink()
    except OSError:
        pass
    return True, f"Autostart entfernt ({plist})."


def service_status() -> tuple[bool, str]:
    """Ist der Autostart eingerichtet? (plattformspezifisch geprüft)"""
    kind = platform_kind()
    if kind == "container":
        return False, "Im Container nicht verfügbar (Host-Dienst)."
    if kind == "unsupported":
        return False, "Autostart wird auf dieser Plattform nicht unterstützt."
    if kind == "windows":
        code, _ = _run(["schtasks", "/Query", "/TN", SERVICE_TASK_NAME], capture=True)
        if code == 0:
            return True, f"Autostart aktiv: Aufgabe '{SERVICE_TASK_NAME}' (bei Anmeldung)."
        return False, "Kein Autostart eingerichtet (Aufgabe fehlt)."
    if kind == "systemd":
        user_scope = getattr(os, "geteuid", lambda: 1)() != 0
        scope = ["systemctl", "--user"] if user_scope else ["systemctl"]
        code, output = _run(
            [*scope, "is-enabled", f"{SERVICE_NAME}.service"], capture=True
        )
        state = output.strip() or ("enabled" if code == 0 else "disabled")
        return code == 0, f"systemd: {SERVICE_NAME}.service ist {state}."
    plist = Path.home() / "Library/LaunchAgents" / f"{SERVICE_LABEL}.plist"
    if plist.is_file():
        return True, f"LaunchAgent vorhanden: {plist}."
    return False, "Kein LaunchAgent eingerichtet."


# ---------------------------------------------------------------------------
# Update: aktueller Git-Branch + Rebuild
# ---------------------------------------------------------------------------
def _git(path: Path, *args: str) -> subprocess.CompletedProcess:
    """Git-Befehl in ``path`` ausführen (ohne Exception bei Rückgabecode != 0)."""
    try:
        return subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ControlError("git nicht gefunden – Update braucht Git auf dem Host.") from exc


def git_branch(path: Path) -> str | None:
    """Aktueller Branch (``None`` bei kein Repo oder detached HEAD)."""
    result = _git(path, "symbolic-ref", "--short", "-q", "HEAD")
    if int(getattr(result, "returncode", 1)) != 0:
        return None
    return str(getattr(result, "stdout", "") or "").strip() or None


def git_head(path: Path) -> str:
    result = _git(path, "rev-parse", "--short", "HEAD")
    if int(getattr(result, "returncode", 1)) != 0:
        return ""
    return str(getattr(result, "stdout", "") or "").strip()


def git_dirty(path: Path) -> bool:
    result = _git(path, "status", "--porcelain")
    return bool(str(getattr(result, "stdout", "") or "").strip())


#: Lokale Konfigdateien, die ein Update nie verlieren darf: ihr Inhalt wird vor
#: dem Verwerfen gesichert und danach wiederhergestellt – auch wenn die Datei
#: versioniert ist (wie ``config/config.json``). Nicht versionierte Pfade
#: (``config/.env``) sind zusätzlich über ``.gitignore`` geschützt.
PROTECTED_LOCAL_FILES: tuple[str, ...] = ("config/config.json", "config/.env")

#: Ersatz-Identität für ``git stash`` (ein Commit braucht Name/E-Mail; ein
#: frisch installierter Host hat oft keine globale Git-Identität).
_STASH_IDENTITY = ("-c", "user.name=Smemo Update", "-c", "user.email=smemo@localhost")


def _read_protected(path: Path) -> dict[Path, bytes]:
    """Inhalt der geschützten Konfigdateien merken (Datei -> Bytes)."""
    saved: dict[Path, bytes] = {}
    for name in PROTECTED_LOCAL_FILES:
        file = path / name
        if file.is_file():
            saved[file] = file.read_bytes()
    return saved


def _restore_protected(
    saved: Mapping[Path, bytes], *, dry_run: bool = False
) -> list[Path]:
    """Geschützte Konfigdateien zurückschreiben; gibt die geänderten zurück."""
    restored: list[Path] = []
    for file, data in saved.items():
        try:
            unchanged = file.read_bytes() == data
        except OSError:
            unchanged = False
        if unchanged:
            continue
        if not dry_run:
            try:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
            except OSError as exc:
                print(
                    f"[!] {file} konnte nicht wiederhergestellt werden: {exc}",
                    file=sys.stderr,
                )
                continue
        restored.append(file)
    return restored


def _stash_count(path: Path) -> int:
    """Anzahl der vorhandenen Stashes (``git stash list``)."""
    result = _git(path, "stash", "list")
    return len(
        [line for line in str(getattr(result, "stdout", "") or "").splitlines() if line.strip()]
    )


def _permission_hint(path: Path, detail: str) -> str:
    """Zusatzhinweis, wenn Git an fehlenden Dateirechten scheitert."""
    if "permission denied" not in detail.lower():
        return ""
    return (
        " Gehören Dateien in diesem Ordner dem Benutzer 'root' "
        f"(Setup per sudo)? Dann 'sudo chown -R \"$USER\" {path}' ausführen."
    )


def _reset_protected(path: Path) -> None:
    """Versionierte geschützte Dateien auf HEAD zurücksetzen.

    Ihr Inhalt ist bereits in Erinnerung; so landen sie nicht im Stash und
    ``git stash pop`` bleibt konfliktfrei. Nicht versionierte Pfade (z. B.
    ``config/.env``) rührt Git ohnehin nicht an.
    """
    listed = _git(path, "ls-files", "--", *PROTECTED_LOCAL_FILES)
    names = [line.strip() for line in str(getattr(listed, "stdout", "") or "").splitlines()]
    names = [name for name in names if name]
    if names:
        _git(path, "checkout", "HEAD", "--", *names)


def update_repo(
    path: Path,
    *,
    branch: str | None = None,
    dry_run: bool = False,
) -> str:
    """Ein Git-Repo aktualisieren – immer, auch mit lokalen Änderungen.

    Ablauf: lokale Änderungen werden in einem ``git stash`` gesichert und der
    Arbeitsbaum geleert (ignorierte Dateien wie ``.env``, ``config/.env``,
    ``data/``, ``keys/``, ``certs/`` bleiben unangetastet), dann wird – mit
    ``--branch`` – auf den gewünschten Branch gewechselt (verwerfend) oder der
    aktuelle Branch per ``git pull --ff-only`` aktualisiert. Das Verzeichnis
    ``config/`` wird beim Stash ausgenommen (Dateien können dem Benutzer ``root``
    gehören) und nach dem Update wiederhergestellt; der Stash bleibt für
    ``git stash pop`` erhalten.
    """
    if not (path / ".git").exists():
        return f"{path}: kein Git-Repository – übersprungen."

    target = (branch or "").strip() or None
    current = git_branch(path)

    if dry_run:
        steps = [
            f"git -C {path} -c user.name=... stash push -u (lokale Änderungen sichern)"
        ]
        if target:
            steps.append(f"git -C {path} fetch origin {target}")
            steps.append(f"git -C {path} checkout -B {target} origin/{target}")
        else:
            steps.append(f"git -C {path} pull --ff-only ({current or 'HEAD'})")
        return "+ " + " && + ".join(steps)

    # 1) Geschützte Konfigdateien merken (überleben das Verwerfen).
    saved = _read_protected(path)
    # Versionierte davon auf HEAD setzen, damit sie nicht im Stash landen
    # (kein Konflikt beim späteren ``git stash pop``); danach wiederherstellen.
    _reset_protected(path)

    # 2) Lokale Änderungen sichern und Arbeitsbaum leeren (ignorierte bleiben).
    #    ``config/`` wird ausgenommen: diese Dateien gehören ggf. dem Benutzer
    #    'root' (Setup per sudo) und dürfen ein Update nicht blockieren – sie
    #    bleiben unangetastet und werden unten wiederhergestellt.
    stashed = False
    if git_dirty(path):
        message = f"smemo-update {time.strftime('%Y-%m-%d %H:%M:%S')}"
        before_stashes = _stash_count(path)
        result = _git(
            path,
            *_STASH_IDENTITY,
            "stash",
            "push",
            "--include-untracked",
            "-m",
            message,
            "--",
            ".",
            ":(exclude)config",
        )
        if int(result.returncode) != 0:
            stderr = str(getattr(result, "stderr", "") or "").strip()
            raise ControlError(
                f"{path}: lokale Änderungen konnten nicht gesichert werden: "
                f"{stderr[:300]}{_permission_hint(path, stderr)}"
            )
        stashed = _stash_count(path) > before_stashes

    before = git_head(path)

    # 3) Branch wechseln (verwerfend) oder aktuellen Branch aktualisieren.
    if target:
        fetch = _git(path, "fetch", "origin", target)
        if int(fetch.returncode) != 0:
            _restore_protected(saved)
            stderr = str(getattr(fetch, "stderr", "") or "").strip()
            raise ControlError(
                f"git fetch origin {target} fehlgeschlagen in {path}: "
                f"{stderr[:300]}{_permission_hint(path, stderr)}"
            )
        checkout = _git(path, "checkout", "-B", target, f"origin/{target}")
        if int(checkout.returncode) != 0:
            _restore_protected(saved)
            stderr = str(getattr(checkout, "stderr", "") or "").strip()
            raise ControlError(
                f"Branch-Wechsel nach '{target}' fehlgeschlagen in {path}: "
                f"{stderr[:300]}{_permission_hint(path, stderr)}"
            )
        action = f"Branch → '{target}'"
    elif current is None:
        _restore_protected(saved)
        return f"{path}: detached HEAD – kein Pull (mit --branch <name> wechseln)."
    else:
        pull = _git(path, "pull", "--ff-only")
        if int(pull.returncode) != 0:
            _restore_protected(saved)
            stderr = str(getattr(pull, "stderr", "") or "").strip()
            raise ControlError(
                f"git pull fehlgeschlagen in {path} ({current}): "
                f"{stderr[:300]}{_permission_hint(path, stderr)}"
            )
        action = f"pull ({current})"

    after = git_head(path)

    # 4) Geschützte Konfigdateien wiederherstellen.
    restored = _restore_protected(saved)

    if before and after and before == after and not target:
        detail = f"{current} bereits aktuell ({after})"
    elif before and after:
        detail = f"{action} {before}..{after}"
    else:
        detail = action
    parts = [detail]
    if stashed:
        parts.append("lokale Änderungen gesichert (zurückholen: git stash pop)")
    if restored:
        names = ", ".join(str(p.relative_to(path)) for p in restored)
        parts.append(f"Konfiguration erhalten: {names}")
    return f"{path}: " + "; ".join(parts) + "."


def update_sources(root: Path) -> list[Path]:
    """Git-Repositories, die ein Update aktualisieren soll."""
    candidates: list[Path] = [root.resolve()]
    for value in ((os.environ.get("SMEMO_SRC") or "").strip(), str(INSTALL_ROOT)):
        if not value:
            continue
        path = Path(value).expanduser()
        if path.is_dir():
            resolved = path.resolve()
            if resolved not in candidates:
                candidates.append(resolved)
    return [path for path in candidates if (path / ".git").exists()]


def run_update(
    args: argparse.Namespace,
    *,
    root: Path,
    docker: str,
    env: Mapping[str, str],
    mode: str,
    gpu: bool = False,
) -> int:
    """Container anhalten, Repo aktualisieren (Branch-Wechsel möglich) + Rebuild."""
    dry = bool(getattr(args, "dry_run", False))
    if not getattr(args, "yes", False) and not dry:
        if not sys.stdin.isatty():
            raise ControlError(
                "Ohne Konsole nur mit --yes: python control.py update --yes"
            )
        answer = input(
            "Container anhalten, neueste Version holen, Image bauen und danach "
            "neu starten? (j/N) "
        )
        if answer.strip().lower() not in {"j", "ja", "y", "yes"}:
            print("Abgebrochen.")
            return 1

    hardware = HARDWARE_GPU if gpu else HARDWARE_CPU
    files = compose_files(root, getattr(args, "file", None), mode=mode, gpu=gpu)
    base = compose_prefix(docker, files, lan=(mode == LAN_TLS_MODE))
    run_env = compose_env(env, mode=mode, hardware=hardware)

    # Laufende Container zuerst anhalten, damit das Update nicht in den laufenden
    # Dienst greift (Image/Container werden waehrend des Stops getauscht).
    print("[i] Container anhalten ...")
    if _execute([*base, "stop"], root, dry_run=dry, env=run_env) != 0:
        raise ControlError(
            "Anhalten vor dem Update fehlgeschlagen (docker compose stop)."
        )

    if not getattr(args, "no_pull", False):
        sources = update_sources(root)
        branch = (getattr(args, "branch", None) or "").strip() or None
        if not sources:
            print("[ii] Kein Git-Repository gefunden – Pull übersprungen.")
        for path in sources:
            print(f"[i] {update_repo(path, branch=branch, dry_run=dry)}")
    else:
        print("[ii] git pull übersprungen (--no-pull).")

    # Ollama-Image mit aktualisieren: Compose zieht ein bereits vorhandenes
    # ``:latest``-Image bei ``up`` nicht erneut – ohne expliziten Pull bliebe
    # Ollama auf dem alten Stand. Fehler (z. B. offline) sind nicht fatal, damit
    # das Update nicht daran scheitert.
    if not getattr(args, "no_ollama_pull", False):
        print("[i] Ollama-Image aktualisieren (neueste Version) ...")
        pull_code = _execute(
            [*base, "pull", "ollama"], root, dry_run=dry, env=run_env
        )
        if pull_code != 0:
            print(
                "[!] Ollama-Image konnte nicht aktualisiert werden – "
                "es wird das vorhandene Image verwendet.",
                file=sys.stderr,
            )
    else:
        print("[ii] Ollama-Pull übersprungen (--no-ollama-pull).")

    ref = (getattr(args, "ref", None) or env.get("SMEMO_REF") or "").strip()
    if not ref:
        ref = git_branch(root) or "main"
    image = (env.get("SMEMO_API_IMAGE") or DEFAULT_API_IMAGE).strip()

    if not getattr(args, "no_build", False):
        local_backend = root / "backend" / "Dockerfile"
        if local_backend.is_file():
            build = [docker, "build", "-t", image, str(root / "backend")]
            build_env = None
            print(f"[i] Image aus lokalem Backend bauen: {root / 'backend'}")
        else:
            build = [*base, "build", "--pull", "api"]
            build_env = dict(os.environ)
            build_env["SMEMO_REF"] = ref
            # CACHEBUST erzwingt den frischen Git-Clone im Image.
            build_env["SMEMO_CACHEBUST"] = str(int(time.time()))
            print(f"[i] Image bauen (Projekt-Quelle: {ref}) ...")
        code = _execute(build, root, dry_run=dry, env=build_env)
        if code != 0:
            raise ControlError("Image-Build fehlgeschlagen (Details oben).")
    else:
        print("[ii] Build übersprungen (--no-build).")

    if getattr(args, "no_start", False):
        print("[ii] Start übersprungen (--no-start) – Container bleiben angehalten.")
        return 0

    command = [
        *base,
        "up",
        "-d",
        "--force-recreate",
        "--wait",
        "--wait-timeout",
        str(DEFAULT_TIMEOUT),
    ]
    code = _execute(
        command,
        root,
        dry_run=dry,
        env=run_env,
    )
    if code != 0:
        raise ControlError(
            "Start nach dem Update fehlgeschlagen (docker compose logs api)."
        )
    if dry:
        print("[i] Probelauf: Update wuerde jetzt Container neu erzeugen.")
    else:
        print("[ok] Update abgeschlossen (aktueller Branch, neues Image).")
    return code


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
        "--only-service",
        dest="service",
        default=argparse.SUPPRESS,
        help="nur diesen Dienst ansprechen (z. B. api, ollama)",
    )
    mode_group = common.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--mode",
        choices=CLI_MODES,
        default=argparse.SUPPRESS,
        help="Betriebsart: local, lan-http (LAN ohne TLS), lan/lan-tls (LAN mit TLS)",
    )
    mode_group.add_argument(
        "--local",
        dest="mode",
        action="store_const",
        const=LOCAL_MODE,
        default=argparse.SUPPRESS,
        help="nur lokal (Loopback)",
    )
    mode_group.add_argument(
        "--lan",
        dest="mode",
        action="store_const",
        const=LAN_TLS_MODE,
        default=argparse.SUPPRESS,
        help="Compose-Profil 'lan' (LAN mit TLS)",
    )
    mode_group.add_argument(
        "--lan-tls",
        dest="mode",
        action="store_const",
        const=LAN_TLS_MODE,
        default=argparse.SUPPRESS,
        help="LAN mit TLS (wie --lan)",
    )
    mode_group.add_argument(
        "--lan-http",
        dest="mode",
        action="store_const",
        const=LAN_HTTP_MODE,
        default=argparse.SUPPRESS,
        help="LAN ohne TLS (HTTP, nur Debug)",
    )
    mode_group.add_argument(
        "--no-lan",
        dest="mode",
        action="store_const",
        const=LOCAL_MODE,
        default=argparse.SUPPRESS,
        help="kein LAN (nur Loopback)",
    )
    common.add_argument(
        "--tls",
        dest="tls",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Verschlüsselung im LAN erzwingen",
    )
    common.add_argument(
        "--no-tls",
        dest="tls",
        action="store_false",
        default=argparse.SUPPRESS,
        help="LAN ohne TLS (HTTP, nur Debug)",
    )
    hardware_group = common.add_mutually_exclusive_group()
    hardware_group.add_argument(
        "--gpu",
        dest="hardware",
        action="store_const",
        const=HARDWARE_GPU,
        default=argparse.SUPPRESS,
        help="GPU (CUDA) verwenden – nur wenn eine NVIDIA-GPU erkannt wird",
    )
    hardware_group.add_argument(
        "--cpu",
        dest="hardware",
        action="store_const",
        const=HARDWARE_CPU,
        default=argparse.SUPPRESS,
        help="CPU verwenden (int8)",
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
            "  python control.py                       # interaktives Menue\n"
            "  python control.py start --lan --build   # LAN/TLS, Image bauen\n"
            "  python control.py start --lan-http      # LAN ohne TLS (Debug)\n"
            "  python control.py update --yes          # stop + Repo aktualisieren + Rebuild\n"
            "  python control.py update --branch dev   # auf Branch wechseln (Änderungen gesichert)\n"
            "  python control.py service install       # Autostart einrichten\n"
            "  python control.py hardware --gpu       # dauerhaft auf GPU umstellen\n"
            "  python control.py stop | restart | status | logs -f | down\n"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=False)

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

    update = commands.add_parser(
        "update",
        help="Container anhalten, Repo aktualisieren (Branch-Wechsel möglich), "
        "Image bauen, optional neu starten",
        parents=[common],
    )
    update.add_argument(
        "--branch",
        "-b",
        default=None,
        help="Compose-Repo auf diesen Branch wechseln (lokale Änderungen werden "
        "gesichert und verworfen); der Server-Build nutzt danach diesen Branch "
        "(außer SMEMO_REF/--ref ist gesetzt)",
    )
    update.add_argument(
        "--ref", default=None, help="Projekt-Ref für den Build (Default: aktueller Branch)"
    )
    update.add_argument(
        "--no-pull", action="store_true", help="kein git pull (nur bauen/neu starten)"
    )
    update.add_argument(
        "--no-build", action="store_true", help="kein Image-Build (nur neu starten)"
    )
    update.add_argument(
        "--no-ollama-pull",
        action="store_true",
        help="Ollama-Image nicht aktualisieren (nur Repo/Server-Image)",
    )
    update.add_argument(
        "--no-start",
        action="store_true",
        help="nach dem Update nicht starten (Container bleiben angehalten)",
    )

    service = commands.add_parser(
        "service", help="Autostart-Dienst verwalten (install/remove/status)", parents=[common]
    )
    service_actions = service.add_subparsers(dest="service_action", required=True)
    service_actions.add_parser("install", help="Autostart einrichten", parents=[common])
    service_actions.add_parser("remove", help="Autostart entfernen", parents=[common])
    service_actions.add_parser("status", help="Autostart-Status anzeigen", parents=[common])

    hardware_cmd = commands.add_parser(
        "hardware",
        help="Hardware (CPU/GPU) anzeigen oder dauerhaft in .env umstellen",
        parents=[common],
    )
    hardware_cmd.add_argument(
        "--ask", action="store_true", help="Wahl interaktiv abfragen (Menü)"
    )
    return parser


def _execute(
    command: Sequence[str],
    root: Path,
    *,
    dry_run: bool,
    env: Mapping[str, str] | None = None,
) -> int:
    printable = shlex.join(list(command))
    if dry_run:
        print(f"+ cd {shlex.quote(str(root))} && {printable}")
        return 0
    try:
        return subprocess.run(
            command, cwd=str(root), check=False, env=env
        ).returncode
    except FileNotFoundError as exc:
        raise ControlError(f"Befehl nicht gefunden: {command[0]}") from exc
    except OSError as exc:
        raise ControlError(f"Befehl konnte nicht gestartet werden: {exc}") from exc


def run(args: argparse.Namespace) -> int:
    root = resolve_root(getattr(args, "root", None))
    env = read_env(root / ".env")
    dry = bool(getattr(args, "dry_run", False))

    if args.command == "hardware":
        return run_hardware(
            root,
            env,
            explicit=getattr(args, "hardware", None),
            ask=bool(getattr(args, "ask", False)),
            dry_run=dry,
            docker=find_docker_optional(getattr(args, "docker", None)),
        )

    explicit_mode = (
        getattr(args, "mode", None) is not None or getattr(args, "tls", None) is not None
    )
    mode = resolve_mode(getattr(args, "mode", None), getattr(args, "tls", None), env)

    if not (root / ".env").is_file():
        print(
            f"[ii] Keine .env in {root} – Compose nutzt nur die Umgebung.",
            file=sys.stderr,
        )

    if (
        args.command in {"start", "update"}
        and not explicit_mode
        and sys.stdin.isatty()
        and not dry
    ):
        mode = ask_mode(mode)

    service_action = getattr(args, "service_action", "")
    docker = find_docker(getattr(args, "docker", None))
    hardware = resolve_hardware(
        args,
        env,
        interactive=sys.stdin.isatty(),
        dry_run=dry,
        ask=args.command == "start"
        or (args.command == "service" and service_action == "install"),
    )
    gpu = hardware == HARDWARE_GPU
    explicit_hardware = getattr(args, "hardware", None)
    gpu_requested = (
        hardware == HARDWARE_GPU
        or explicit_hardware == HARDWARE_GPU
        or (explicit_hardware is None and hardware_from_env(env) == HARDWARE_GPU)
    )
    starts_containers = args.command in {"start", "update", "restart"} or (
        args.command == "service" and service_action == "install"
    )
    if gpu_requested and starts_containers:
        report = gpu_support_report(docker)
        if not report["usable"]:
            print_gpu_report(report, file=sys.stderr)
            print(
                "[i] GPU nicht nutzbar – Fallback auf CPU (int8). "
                "Der GPU-Wunsch bleibt in der .env gespeichert.",
                file=sys.stderr,
            )
            hardware = HARDWARE_CPU
            gpu = False

    if getattr(args, "hardware", None) and args.command in {"start", "update"} and not dry:
        print(
            "[i] Hardware gilt nur für diesen Lauf – dauerhaft: "
            "python control.py hardware --gpu|--cpu."
        )

    files = compose_files(root, getattr(args, "file", None), mode=mode, gpu=gpu)
    base = compose_prefix(docker, files, lan=(mode == LAN_TLS_MODE))
    service = (getattr(args, "service", None) or "").strip() or None
    run_env = compose_env(env, mode=mode, hardware=hardware)

    if args.command == "service":
        action = getattr(args, "service_action", "status")
        if action == "install":
            if not explicit_mode and sys.stdin.isatty() and not dry:
                mode = ask_mode(mode)
            # Autostart und .env dürfen nicht auseinanderlaufen.
            if not dry:
                persist_hardware(root, hardware)
            ok, message = install_service(
                root,
                mode=mode,
                gpu=gpu,
                python_exe=sys.executable,
                dry_run=dry,
            )
            print(f"[ok] {message}" if ok else f"[ii] {message}")
            return 0 if ok else 1
        if action == "remove":
            ok, message = remove_service(root=root, dry_run=dry)
            print(f"[ok] {message}" if ok else f"[ii] {message}")
            return 0 if ok else 1
        ok, message = service_status()
        print(f"[ok] {message}" if ok else f"[ii] {message}")
        return 0 if ok else 1

    if args.command == "update":
        return run_update(
            args, root=root, docker=docker, env=env, mode=mode, gpu=gpu
        )

    if args.command == "diagnose":
        print(f"Projektordner: {root}")
        print(f".env:          {'vorhanden' if (root / '.env').is_file() else 'FEHLT'}")
        print(
            "API-Token:     "
            f"{'gesetzt' if (env.get('SMEMO_API_TOKEN') or '').strip() else 'FEHLT'}"
        )
        print(f"Betriebsart:   {mode_label(mode)}")
        print(f"Hardware:      {'GPU (CUDA)' if gpu else 'CPU (int8)'}")
        print("\n--- GPU-Prüfung ---")
        print_gpu_report(gpu_support_report(docker, functional_test=True))
        code = _execute(
            [*base, "ps", "--all"], root, dry_run=dry, env=run_env
        )
        print("\n--- API-Logs (letzte 100 Zeilen) ---")
        logs_code = _execute(
            [*base, "logs", "--tail", "100", "api"], root, dry_run=dry, env=run_env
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
        # GPU gewünscht, aber das Image enthält noch kein CUDA? Dann neu bauen.
        if args.build or needs_cuda_build(docker, gpu, run_env):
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
            # Nach dem Wechsel auf GPU muss das Image ggf. erst CUDA erhalten.
            if needs_cuda_build(docker, gpu, run_env):
                command.append("--build")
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
    code = _execute(command, root, dry_run=dry, env=run_env)
    if args.command == "start" and not dry:
        if mode == LAN_TLS_MODE and not (env.get("SMEMO_PUBLIC_ORIGIN") or "").strip():
            print(
                "[!] Für LAN/TLS fehlen SMEMO_PUBLIC_* in .env – zuerst "
                "python setup.py --lan ausführen.",
                file=sys.stderr,
            )
        if mode == LAN_HTTP_MODE and not (env.get("SMEMO_ALLOWED_HOSTS") or "").strip():
            print(
                "[!] SMEMO_ALLOWED_HOSTS ist leer – die API lehnt fremde Host-Header "
                "ab (python setup.py --lan-http).",
                file=sys.stderr,
            )

    if args.command == "start" and code != 0 and not dry:
        print(
            "\nStart fehlgeschlagen – letzte API-Logs (Ursache steht unten):",
            file=sys.stderr,
        )
        _execute([*base, "logs", "--tail", "80", "api"], root, dry_run=False, env=run_env)
        print(
            "Hinweis: python control.py diagnose   (Status + Logs + Env-Prüfung)",
            file=sys.stderr,
        )

    if args.command == "status" and not dry:
        ok, detail = _health(env)
        print(f"Betriebsart: {mode_label(mode)}")
        print(f"Hardware:    {'GPU (CUDA)' if gpu else 'CPU (int8)'}")
        print(f"API: {'erreichbar' if ok else 'nicht erreichbar'} – {detail}")
        if not ok:
            print("Tipp: python control.py diagnose   (Status + API-Logs)")
        if code == 0 and not ok:
            code = 1
    elif args.command == "down" and code == 0 and not dry:
        if args.volumes:
            print("Container und alle Smemo-Volumes wurden entfernt.")
        else:
            print("Container entfernt; Daten- und Modell-Volumes bleiben erhalten.")
    elif args.command == "start" and code == 0 and not dry:
        port = (env.get("SMEMO_PORT") or "8080").strip()
        hardware_label = "GPU (CUDA)" if gpu else "CPU (int8)"
        if mode == LAN_TLS_MODE:
            host = (env.get("SMEMO_PUBLIC_HOST") or "smemo.lan").strip()
            tls_port = (env.get("SMEMO_TLS_PORT") or "8443").strip()
            print(
                f"Smemo gestartet (LAN/TLS, {hardware_label}) – Oberfläche: "
                f"https://{host}:{tls_port}"
            )
        elif mode == LAN_HTTP_MODE:
            print(
                f"Smemo gestartet (LAN ohne TLS, nur Debug, {hardware_label}) – "
                f"Oberfläche: http://<IP>:{port}"
            )
        else:
            print(
                f"Smemo gestartet (nur lokal, {hardware_label}) – Oberfläche: "
                f"http://127.0.0.1:{port}"
            )
    return code


def interactive_menu(raw: Sequence[str]) -> int:
    """Ohne Unterbefehl: Menü auf der Konsole (nur mit TTY)."""
    if not sys.stdin.isatty():
        print(
            "[xx] Keine Konsole: Befehl angeben "
            "(start|stop|restart|status|logs|update|service|down).",
            file=sys.stderr,
        )
        return 2
    actions: dict[str, tuple[str, list[str]]] = {
        "1": ("Starten", ["start"]),
        "2": ("Stoppen", ["stop"]),
        "3": ("Neustart", ["restart"]),
        "4": ("Status", ["status"]),
        "5": ("Logs (API)", ["logs"]),
        "6": ("Update (anhalten, aktualisieren, Neustart)", ["update"]),
        "7": ("Autostart installieren", ["service", "install"]),
        "8": ("Autostart entfernen", ["service", "remove"]),
        "9": ("Autostart-Status", ["service", "status"]),
        "10": ("Hardware umstellen (CPU/GPU)", ["hardware", "--ask"]),
        "11": ("Update auf anderen Branch", ["update"]),
        "0": ("Beenden", []),
    }
    while True:
        print("\n== Smemo-Steuerung ==")
        for key, (label, _) in actions.items():
            print(f"  {key}) {label}")
        try:
            choice = input("Auswahl [1]: ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if choice == "0":
            return 0
        if choice not in actions:
            print("[!] Bitte eine Zahl aus der Liste eingeben.")
            continue
        label, extra = actions[choice]
        print(f"\n== {label} ==")
        if choice == "11":
            try:
                branch = input("Branch-Name (leer = abbrechen): ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if not branch:
                print("Abgebrochen.")
                continue
            extra = ["update", "--branch", branch]
        code = main([*raw, *extra])
        if code != 0:
            print(f"[i] Beendet mit Code {code}.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(raw)
    try:
        if args.command is None:
            return interactive_menu(raw)
        return run(args)
    except ControlError as exc:
        print(f"[xx] {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
