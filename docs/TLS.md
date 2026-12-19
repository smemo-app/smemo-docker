# Zugriff aus dem Netz & TLS-Zertifikate (Docker)

Standardmäßig ist Smemo im Container **nur lokal** erreichbar: Die API ist an
`127.0.0.1` gebunden (`SMEMO_BIND_ADDRESS=127.0.0.1`), Ollama hat gar keinen
Host-Port. Zugriff von anderen Geräten (LAN/Internet) gibt es **nur über TLS** –
der `caddy`-Dienst (Compose-Profil `lan`) terminiert HTTPS und leitet an die API.

> Kurzablauf: `.env` (LAN-Variablen) → `certs/` + `caddy/` anlegen (Compose-Override
> bindet sie ein) → Zertifikat erstellen → `--profile lan` starten → CA auf den
> Geräten installieren.

## 0. Grafik: welche Datei gehört wohin?

```text
 ERZEUGEN (auf dem Server)                          VERWENDET VON
 ─────────────────────────                          ─────────────
 certs/smemo-ca.key  ──signiert──►  certs/server.crt ──┐
 certs/smemo-ca.crt                 certs/server.key ──┼─► Caddy
        │                                             └─►  tls /certs/server.crt
        │  smemo-ca.crt (bzw. .cer) auf JEDES               /certs/server.key
        │  Client-Gerät kopieren und als CA installieren     = HTTPS :8443
        ▼
 Clients (Browser/App): trust store enthält smemo-ca.crt → keine Warnung
```

| Datei | Wohin? | Zweck |
|---|---|---|
| `certs/server.crt` + `certs/server.key` | **nur Server** (Caddy, `/certs`) | TLS des Servers |
| `certs/smemo-ca.key` | **nur Server**, geheim | signiert das Server-Zertifikat |
| `certs/smemo-ca.crt` (PEM) / `smemo-ca.cer` (DER) | **jedes Client-Gerät** (trust store) | Verbindung wird vertrauenswürdig |
| `certs/smemo-server.pfx` | optional (Windows-Import) | Zert + Key + CA in einer Datei |

## 1. Verzeichnisse anlegen

```bash
mkdir -p certs caddy
```

`caddy/Caddyfile` (HTTPS-Reverse-Proxy zur API):

```caddyfile
{
	auto_https disable_redirects
	admin off
}

https://{$SMEMO_PUBLIC_HOST:smemo.lan}:443, https://localhost:443, https://127.0.0.1:443 {
	tls /certs/server.crt /certs/server.key

	encode zstd gzip

	reverse_proxy api:8080 {
		header_up X-Forwarded-Proto https
		header_up X-Forwarded-Host {host}
	}

	header {
		-Server
	}

	log {
		output stdout
		format console
	}
}
```

## 2. Compose-Override (certs/caddy vom Host einbinden)

Die `docker-compose.yml` nutzt für TLS benannte Volumes (`certs`, `caddy-conf`).
Zum einfachen Verwalten binden wir lokale Ordner ein – als `docker-compose.tls.yml`:

```yaml
# docker-compose.tls.yml – bindet ./certs und ./caddy aus dem Host ein.
services:
  caddy:
    volumes:
      - ./caddy:/etc/caddy:ro
      - ./certs:/certs:ro
```

Starten dann immer mit beiden Dateien:
`docker compose -f docker-compose.yml -f docker-compose.tls.yml …`

## 3. Zertifikat erstellen – mehrere Wege

Alle Varianten legen **`certs/server.crt`** und **`certs/server.key`** (PEM) an, mit
dem Namen aus `SMEMO_PUBLIC_HOST` (z. B. `smemo.lan`). Caddy liest genau diese Dateien.

### 3a) Eigenes Zertifikat – „eigene CA + Server-Zertifikat" mit openssl (empfohlen)

Vorteil: Du hast eine **eigene CA** (`certs/smemo-ca.crt`), die du auf den Geräten
installierst – danach keine Warnungen mehr.

```bash
# 1) Eigene CA
openssl genrsa -out certs/smemo-ca.key 3072
openssl req -x509 -new -nodes -key certs/smemo-ca.key -sha256 -days 3650 \
  -out certs/smemo-ca.crt -subj "/CN=Smemo local CA"

# 2) Server-Schlüssel + CSR
openssl genrsa -out certs/server.key 3072
openssl req -new -key certs/server.key -out certs/server.csr -subj "/CN=smemo.lan"

# 3) SAN-Datei (Name MUSS zu SMEMO_PUBLIC_HOST passen, IPs mit aufnehmen)
cat > certs/server.ext <<'EOF'
subjectAltName=DNS:smemo.lan,IP:192.168.1.20
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
EOF

# 4) Server-Zertifikat mit der CA signieren
openssl x509 -req -in certs/server.csr -CA certs/smemo-ca.crt -CAkey certs/smemo-ca.key \
  -CAcreateserial -out certs/server.crt -days 825 -sha256 -extfile certs/server.ext
```

### 3b) Einfaches Self-Signed-Zertifikat (nur zum Testen)

```bash
openssl req -x509 -newkey rsa:3072 -sha256 -days 825 -nodes \
  -keyout certs/server.key -out certs/server.crt \
  -subj "/CN=smemo.lan" \
  -addext "subjectAltName=DNS:smemo.lan,IP:192.168.1.20"
```

Ohne CA-Import zeigt der Browser eine Warnung. Für dauerhaften Betrieb nimm 3a
(eigene CA) oder ein öffentliches Zertifikat (3d).

### 3c) Zertifikat vom Projekt erzeugen (lokale CA, wie im Launcher)

Das api-Image enthält `app.certificates`. In das lokale `certs/` schreiben:

```bash
docker compose build api            # einmalig, falls das Image noch fehlt
docker run --rm --user root \
  -v "$PWD/certs:/certs" \
  smemo/api:headless \
  python -m app.certificates --host smemo.lan --ip 192.168.1.20 --out /certs
```

Erzeugt `smemo-ca.crt/.cer`, `server.crt`/`server.key`, `smemo-server.pfx` in
`./certs/`.

Hostname und alle `--ip`-Werte landen als SAN im Zertifikat (plus `localhost`,
`127.0.0.1` und `::1`, weil Caddy diese Adressen ebenfalls bedient). Ändern sich
Hostname oder IPs, stellt der nächste Lauf das Zertifikat **automatisch neu** aus;
`--force` erzwingt das jederzeit. Danach Caddy neu starten:
`docker compose … up -d --force-recreate caddy`.

`python setup.py` prüft vor der Erzeugung, ob in `certs/` schon Zertifikate
liegen, und fragt dann nach, ob sie überschrieben werden sollen (Standard:
**nicht** überschreiben). Ohne Konsole bleiben vorhandene Dateien erhalten,
`--force-certs` erzwingt ein Neuausstellen; der Caddyfile-Eintrag wird dabei
immer auf den aktuellen Hostnamen/die IPs gebracht.

### 3d) Vorhandenes / öffentliches Zertifikat einspielen

Hast du bereits ein Zertifikat (z. B. Let's Encrypt oder ein Firmen-Zertifikat),
lege es als PEM (inkl. Kette) ab:

```bash
cp /pfad/fullchain.pem certs/server.crt
cp /pfad/privkey.pem   certs/server.key
```

Der Name im Zertifikat muss zu `SMEMO_PUBLIC_HOST` passen. Ein öffentlich
vertrauenswürdiges Zertifikat **erspart die CA-Installation** auf den Geräten –
setzt aber eine öffentliche Domain voraus (für `smemo.lan`/private IPs gibt es
kein öffentliches Zertifikat).

Der Setup-Assistent prüft ein vorhandenes Zertifikat und übernimmt es direkt –
inklusive Besitzer/Rechten (`server.key` 0600) und Prüfung der SAN-Einträge:

```bash
python setup.py --mode lan --cert custom \
  --cert-file /pfad/fullchain.pem --key-file /pfad/privkey.pem
```

Geprüft werden die Passung Zertifikat/Schlüssel, das Ablaufdatum (abgelaufen =
Abbruch) und Hostname/IPs in `subjectAltName`. Ein passwortgeschützter Schlüssel
wird abgelehnt, weil Caddy einen unverschlüsselten PEM-Schlüssel erwartet.

**Let's Encrypt (ACME):** `python setup.py --mode lan --cert acme --acme-email
mail@example.org` schreibt das ACME-`Caddyfile` und zusätzlich
`docker-compose.acme.yml` (veröffentlicht Port 80 für die HTTP-01-Prüfung).
Voraussetzung ist eine öffentliche Domain, die auf den Server zeigt; Start:

```bash
docker compose -f docker-compose.yml -f docker-compose.tls.yml \
  -f docker-compose.acme.yml --profile lan up -d
```

### 3e) Zugriff über die IP-Adresse (ohne DNS-Namen)

Caddy bedient **nur die Adressen, die im `Caddyfile` stehen**. Browser senden bei
IP-Literalen **kein SNI** (RFC 6066 verbietet IP-Adressen im `server_name`) –
ohne Site-Adresse für die IP bricht Caddy den TLS-Handshake ab, und der Client
meldet „keine Antwort" (nicht einmal eine Zertifikatswarnung). Für IP-Zugriff:

1. IP als Site-Adresse in `caddy/Caddyfile` ergänzen:

   ```caddyfile
   https://{$SMEMO_PUBLIC_HOST:smemo.lan}:443, https://localhost:443, https://127.0.0.1:443, https://192.168.1.20:443 {
   ```

2. Zertifikat **mit** dieser IP als SAN ausstellen (`--ip`, nicht nur `--host` –
   `--host` landet als DNS-SAN im Zertifikat):

   ```bash
   docker run --rm --user root -v "$PWD/certs:/certs" smemo/api:headless \
     python -m app.certificates --host smemo.lan --ip 192.168.1.20 --out /certs --force
   ```

3. IP in `SMEMO_ALLOWED_HOSTS` aufnehmen (sonst antwortet die API mit
   `400 Invalid host header`), z. B. `SMEMO_ALLOWED_HOSTS=smemo.lan,192.168.1.20`.
4. Caddy neu erzeugen: `docker compose … up -d --force-recreate caddy`.

`python setup.py` trägt die im Dialog angegebenen IP-Adressen automatisch als
Site-Adressen ein.

## 4. `.env` für LAN/TLS setzen

```dotenv
SMEMO_LAN_BIND=0.0.0.0
SMEMO_PUBLIC_HOST=smemo.lan
SMEMO_PUBLIC_ORIGIN=https://smemo.lan:8443
SMEMO_ALLOWED_HOSTS=smemo.lan,192.168.1.20
SMEMO_TLS_PORT=8443
SMEMO_COOKIE_SECURE=always
SMEMO_HSTS_SECONDS=31536000
```

(Außerdem wie immer `SMEMO_API_TOKEN` setzen.)

## 5. Starten

```bash
docker compose -f docker-compose.yml -f docker-compose.tls.yml --profile lan up -d --wait
# Oberfläche: https://smemo.lan:8443
```

Es wird nur `SMEMO_TLS_PORT` (→ 443) nach außen veröffentlicht; die API bleibt
intern auf Loopback. Prüfen (mit installierter CA bzw. `--cacert`):

```bash
curl --cacert certs/smemo-ca.crt https://smemo.lan:8443/api/health
```

Danach ist Smemo unter `https://<host>:8443` erreichbar.

## 6. CA auf den Geräten installieren

| System | Vorgehen |
|---|---|
| Windows | `smemo-ca.crt` doppelklicken → „Vertrauenswürdige Stammzertifizierungsstellen", oder `certutil -addstore -f Root smemo-ca.crt` |
| Linux | `sudo cp smemo-ca.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates` (Firefox/Chromium ggf. eigener Speicher) |
| macOS | Schlüsselbund → „Immer vertrauen", oder `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain smemo-ca.crt` |
| Android | `smemo-ca.cer` als „CA-Zertifikat" installieren (Einstellungen → Sicherheit) |
| iOS | `smemo-ca.cer` als Profil installieren → Info → Zertifikatsvertrauen aktivieren |

Hinweis (Mobile-App): iOS vertraut einer installierten und freigegebenen CA
automatisch. Die Android-App bringt eine eigene `network_security_config` mit
(`<certificates src="user"/>`, siehe `smemo-mobile/plugins/`), die installierte
Nutzer-CAs einbezieht – ohne sie würde die App trotz installierter CA die
Verbindung ablehnen. Im System-Browser klappt es in der Regel ebenfalls.

**Aufnahme-Client (Python, Windows/Linux):** Ein **öffentliches** Zertifikat
funktioniert ohne Einrichtung (System-Speicher über `truststore`, sonst `certifi`).
Bei einer **eigenen CA** genügt der Import in den System-Speicher (Tabelle oben) –
alternativ `smemo-client trust --ca certs/smemo-ca.crt` (Kombi-Bundle),
`SMEMO_CA_BUNDLE=<pfad>` oder das Feld „CA-Datei" im Einrichtungsdialog.
Anleitung: `smemo-client` → `client/docs/TLS.md`.

## 7. Benannte Volumes statt Bind-Mount (Alternative)

Ohne Compose-Override kannst du die Dateien in die benannten Volumes des
Compose-Projekts `smemo-headless` kopieren:

```bash
# certs -> Volume
docker run --rm -v smemo-headless_certs:/certs -v "$PWD/certs":/src alpine:3 \
  sh -c 'cp /src/server.crt /src/server.key /certs/'
# Caddyfile -> Volume
docker run --rm -v smemo-headless_caddy-conf:/etc/caddy -v "$PWD/caddy":/src alpine:3 \
  sh -c 'cp /src/Caddyfile /etc/caddy/Caddyfile'
```

Dann ohne Override: `docker compose --profile lan up -d --wait`.

## 8. Hinweise

- **Nicht ins Repo committen:** `certs/` (Schlüssel!) gehört nicht ins Git –
  `.gitignore` prüfen.
- **Erneuern:** `server.crt`/`server.key` ersetzen und
  `docker compose … up -d --force-recreate caddy`.
- **Internet:** Portfreigabe/Reverse-Proxy/DynDNS nötig, HTTPS Pflicht. Sicherer
  als eine Portfreigabe ist ein **VPN** (WireGuard/Tailscale); für öffentliche
  Erreichbarkeit eignen sich ein vorgeschalteter Reverse-Proxy oder Caddy mit
  ACME/Let's Encrypt und öffentlicher Domain (Port 80/443 erreichbar).
- **Konfigurationsordner (`config.json` + `.env`):** per Volume `./config` → `/config`
  binden und `SMEMO_CONFIG_DIR=/config` setzen. Die App liest beides beim Start neu →
  Änderungen greifen mit `docker compose restart api` (kein Neu-Build nötig).
- **Nur zum Debuggen – HTTP im LAN:** `SMEMO_BIND_ADDRESS=0.0.0.0` gibt die API
  unverschlüsselt auf `:8080` frei (**nicht für Produktion**). `SMEMO_LAN_BIND`
  betrifft nur Caddy (HTTPS `:8443`). Das Setup kennt dafür die Variante
  `python setup.py --lan --no-tls` (bzw. `--mode lan-http`); es trägt die
  angegebenen IPs als `SMEMO_ALLOWED_HOSTS` ein.

