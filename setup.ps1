<#
.SYNOPSIS
  Smemo-Installer (Windows): baut das Installer-Image und startet es.

.DESCRIPTION
  Auf dem Zielrechner wird nur Docker Desktop (Linux-Container) benötigt.
  Das Image enthält Python, git und die Docker-CLI; der Container klont das
  Projekt-Repository und richtet Smemo headless ein (keine GUI, keine
  winget-Pakete).

  Der Docker-Socket wird eingebunden (Docker-out-of-Docker). Das ist auf eigenen
  Rechnern üblich, entspricht aber Root-Rechten – nicht auf fremden Hosts nutzen.

.PARAMETER DockerArgs
  Zusätzliche Argumente für "docker run", z. B. -DockerArgs '-e','SMEMO_YES=1'.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File setup.ps1

.EXAMPLE
  $env:SMEMO_UPDATE=1
  powershell -ExecutionPolicy Bypass -File setup.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File setup.ps1 -DockerArgs '-e','SMEMO_YES=1','-e','SMEMO_PORT=8082'
#>
[CmdletBinding()]
param(
    [string[]]$DockerArgs = @()
)

$ErrorActionPreference = "Stop"

$repoUrl = if ($env:SMEMO_INSTALLER_REPO) { $env:SMEMO_INSTALLER_REPO } else { "" }
$ref = if ($env:SMEMO_INSTALLER_REF) { $env:SMEMO_INSTALLER_REF } else { "main" }
$image = if ($env:SMEMO_INSTALLER_IMAGE) { $env:SMEMO_INSTALLER_IMAGE } else { "smemo/installer:local" }
$volume = if ($env:SMEMO_INSTALL_VOLUME) { $env:SMEMO_INSTALL_VOLUME } else { "smemo-install" }
$update = if ($env:SMEMO_UPDATE) { $env:SMEMO_UPDATE } else { "0" }

function Say([string]$text) { Write-Host $text }
function Fail([string]$text) { Write-Host "[xx]   $text" -ForegroundColor Red; exit 1 }

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Fail "Docker fehlt - bitte Docker Desktop installieren und starten."
}
docker info 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Fail "Der Docker-Daemon laeuft nicht - Docker Desktop starten und warten, bis er bereit ist."
}

if ($repoUrl) {
    Say "Baue Installer-Image: $image"
    Say "  Quelle: $repoUrl#$ref"
    docker build -f Dockerfile.installer -t $image "$repoUrl#$ref"
} else {
    Push-Location $PSScriptRoot
    Say "Baue Installer-Image: $image (lokales Repo)"
    docker build -f Dockerfile.installer -t $image .
    Pop-Location
}
if ($LASTEXITCODE -ne 0) { Fail "Build des Installer-Images fehlgeschlagen (Internet/Proxy pruefen)." }

Say "Starte Installer (Abbruch mit Strg+C)"
Say ""
Say "Hinweis: Der Installer-Container bindet den Docker-Socket ein."
Say "         Das entspricht Root-Rechten auf diesem Rechner - nur auf eigenen Hosts nutzen."
$assumeYes = $env:SMEMO_YES -match '^(1|true|ja|yes|on)$'
if (-not $assumeYes) {
    $answer = Read-Host "Trotzdem fortfahren? (j/N)"
    if ($answer -notmatch '^(j|ja|y|yes)$') {
        Fail "Abgebrochen. Fuer unbeaufsichtigte Laeufe `$env:SMEMO_YES=1 setzen."
    }
}

$runArgs = @(
    "run", "--rm", "-it",
    "-v", "//var/run/docker.sock:/var/run/docker.sock",
    "-v", "${volume}:/install",
    "-e", "SMEMO_UPDATE=$update"
) + $DockerArgs + @($image)

& docker @runArgs
exit $LASTEXITCODE
