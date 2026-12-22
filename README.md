# dbus-openwb2

Integriert eine **openWB 2.x** (software2) Wallbox als Ladestation
(`com.victronenergy.evcharger`) in **Venus OS** – inklusive **dediziertem
Web-Interface** zur Konfiguration und **optionaler Steuerung** aus Venus OS.

Inspiriert von [gvzdus/dbus-mqtt-openwb](https://github.com/gvzdus/dbus-mqtt-openwb)
(nur openWB 1.9), neu geschrieben für die openWB-2-Topic-Struktur.

![dbus-openwb2 Web-Interface](docs/web-interface.png)

---

## Was es kann

- **Anzeige** der openWB in Venus-GUI und VRM: Leistung (gesamt + pro Phase),
  Energie, Ladestrom, Status (getrennt/verbunden/lädt), Phasenzahl
  und **Fahrzeug-Ladestand (SoC)**.
- **Stabile openWB-SimpleAPI** (`openWB/simpleAPI/…`): in aktuellen openWB-2-Versionen
  immer aktiv, versionsstabil, robust – keine `charge_template`-Fummelei.
  Transport **MQTT** (Standard, push; auch über TLS mit Zugangsdaten bei aktiver
  openWB-Benutzerverwaltung) oder optional **HTTP** (langsamer Fallback, siehe unten).
- **Mehrere Ladepunkte**: je openWB-Ladepunkt ein eigener Venus-Ladestation-Service.
  Im Web-Interface alle IDs kommagetrennt eintragen (oder im Scan mehrere anklicken) –
  jeder Ladepunkt bekommt **automatisch** eine eigene, fortlaufende VRM-Instanz ab der
  eingetragenen Basis-Zahl. Es muss **nicht** pro Ladepunkt eine eigene VRM-ID gesetzt werden.
- **Web-Interface** unter `http://<venus-ip>:8088`:
  - **Live-Status** (Leistung, Sollstrom, Phasen, kWh, SoC) mit Auto-Refresh
  - **Log-Viewer** – Treiber-Log im Browser, ohne SSH
  - openWB live **scannen** → erkennt Ladepunkte und Live-Werte automatisch
  - Broker, Ladepunkt-ID(s), Name, VRM-Instanz, Max-Strom, Position einstellen
  - optionaler **Passwortschutz** (HTTP Basic Auth, Passwort nur als Hash gespeichert)
  - **Speichern** schreibt `config.ini` und startet den Treiber neu
- **Steuerung (optional, abschaltbar)**: Start/Stop, Ladestrom und Lademodus
  aus Venus OS zurück in die openWB (Modus *Sofortladen* / *Stop* / *PV*).

### So sieht es in Venus OS / VRM aus

<img src="docs/vrm-dashboard.jpg" alt="openWB als EVCS-Kachel in der VRM-App" width="360">

Die openWB erscheint als **EVCS-Kachel** neben Netz, Lasten, PV und Batterie
(hier mit 727 kWh Gesamtenergie).

## Voraussetzungen

- Venus-OS-Gerät (entwickelt für und getestet auf dem Cerbo GX) mit **root/SSH-Zugang**
- openWB **2.x** (MQTT-Broker: Port 1883, mit Benutzerverwaltung Port 8883/TLS; Root-Topic `openWB`)

## Schnellinstallation (Endnutzer)

Per SSH auf dem Venus-OS-Gerät:

```bash
cd /tmp
wget -O dbus-openwb2.zip https://github.com/teesmokr/dbus-openwb2/archive/refs/heads/main.zip
unzip -o dbus-openwb2.zip
rm -rf /data/etc/dbus-openwb2
cp -R dbus-openwb2-main /data/etc/dbus-openwb2
bash /data/etc/dbus-openwb2/install.sh
```

Danach **`http://<venus-ip>:8088`** im Browser öffnen und konfigurieren.

## Installation via SetupHelper (Beta)

Wenn du den [SetupHelper](https://github.com/kwindrem/SetupHelper) von Kevin
Windrem installiert hast, kannst du `dbus-openwb2` über den **Package Manager**
verwalten (Download, Update, automatische Neuinstallation nach Firmware-Updates):

**GX-GUI → Settings → Package manager → Inactive packages → new** und eintragen:

| Feld | Wert |
|------|------|
| Package name | `dbus-openwb2` |
| GitHub user   | `teesmokr` |
| GitHub branch/tag | `main` (oder `v2.1.2`) |

Dann **Proceed / Install**. Das mitgelieferte [`setup`](setup)-Script installiert
`paho-mqtt`, legt die `config.ini` an und verlinkt beide Dienste.

> Beta: Die SetupHelper-Integration ist noch nicht auf Hardware getestet.
> Rückmeldungen willkommen. Ohne SetupHelper einfach die Schnellinstallation
> oder `install.sh` nutzen.

## Installation (manuell)

```bash
# 1. Projekt auf den Cerbo kopieren (per scp) nach:
#    /data/etc/dbus-openwb2/
# 2. Installer ausführen:
bash /data/etc/dbus-openwb2/install.sh
```

Der Installer setzt Rechte, installiert `paho-mqtt` (falls nötig), verlinkt beide
Dienste in `/service/` und trägt sich in `/data/rc.local` ein (übersteht
Firmware-Updates).

Danach im Browser: **`http://<venus-ip>:8088`** öffnen, openWB scannen,
Ladepunkt übernehmen, speichern. Fertig – die Wallbox erscheint in der Geräteliste.

## Aktualisieren (Update)

Deine `config.ini` bleibt bei allen Wegen erhalten (sie wird nie überschrieben,
nur angelegt, falls sie fehlt).

**Mit SetupHelper:** GX-GUI → **Settings → Package manager → Active packages →
dbus-openwb2 → Proceed** (bzw. „Check for updates" / „Update"). SetupHelper zieht
die neueste Version und reinstalliert automatisch.

**Manuell / Schnellinstallation:** einfach erneut ausführen – das Skript
überschreibt die Programmdateien und lässt die `config.ini` in Ruhe:

```bash
cd /tmp
wget -O dbus-openwb2.zip https://github.com/teesmokr/dbus-openwb2/archive/refs/heads/main.zip
unzip -o dbus-openwb2.zip
# Programmdateien aktualisieren, config.ini behalten:
cp -R dbus-openwb2-main/* /data/etc/dbus-openwb2/
bash /data/etc/dbus-openwb2/install.sh
```

`install.sh` erkennt eine vorhandene Installation, aktualisiert die Dienste und
startet sie neu. Danach im Browser neu laden (Strg+F5).

Aktuell installierte Version prüfen:

```bash
cat /data/etc/dbus-openwb2/version
```

## SimpleAPI

Der Treiber liest ausschließlich die **openWB-SimpleAPI** (`openWB/simpleAPI/…`) –
ein von openWB **versionsstabil** gehaltener Topic-Baum. Sie ist in aktuellen
openWB-2-Versionen **immer aktiv** und muss nicht eingeschaltet werden.

Vorteile (Empfehlung des openWB-Teams, siehe
[openWB/core#3876](https://github.com/openWB/core/discussions/3876)):
- stabil über openWB-Versionen hinweg – kein Nachziehen bei internen Topic-Änderungen
- **keine `charge_template`-Manipulation** – genau die war früher die häufigste
  Ursache für zerschossene openWB-Konfigurationen

Findet der Scan im Web-Interface keine SimpleAPI-Topics, ist die openWB
vermutlich zu alt → **openWB aktualisieren**.

## openWB vorbereiten (MQTT)

Der Treiber liest die Daten über MQTT. Es gibt zwei Wege – **Variante A ist der
Normalfall und braucht keine openWB-Einstellung.**

### Variante A – direkt mit dem openWB-Broker verbinden (empfohlen)

openWB 2.x betreibt intern einen MQTT-Broker, der im Heimnetz auf **Port 1883**
erreichbar ist (mit aktiver Benutzerverwaltung stattdessen Port 8883 mit TLS, siehe
[openWB mit Benutzerverwaltung](#openwb-mit-benutzerverwaltung)). Es ist **keine
Konfiguration an der openWB nötig** – einfach im Web-Interface eintragen:

| Feld            | Wert                          |
|-----------------|-------------------------------|
| openWB IP       | IP der openWB (z. B. `192.168.1.50`) |
| MQTT-Port       | `1883`                        |
| Root-Topic      | `openWB`                      |
| Benutzer/Passwort | leer                        |

Dann **„openWB scannen"** klicken – die Ladepunkte erscheinen automatisch.

### Variante B – MQTT-Brücke (nur wenn A nicht geht)

Falls Port 1883 der openWB nicht erreichbar ist oder du die Daten bewusst an
einen **anderen** Broker (z. B. einen eigenen Mosquitto oder den auf dem Cerbo)
weiterleiten willst, richtest du in der openWB eine **MQTT-Brücke** ein:

**openWB-Menü:** `System → MQTT-Brücken → „+" (Neue Brücke)`

| Feld in der openWB      | Wert                                              |
|-------------------------|---------------------------------------------------|
| Bezeichnung             | z. B. `Venus`                                     |
| Brücke aktivieren       | **Ja**                                            |
| Entfernter Server       | IP des Ziel-Brokers (z. B. Cerbo/Mosquitto)       |
| Entfernter Port         | Port des Ziel-Brokers (Standard `1883`)           |
| Benutzername / Passwort | Login des Ziel-Brokers (falls gesetzt)            |
| Präfix                  | `openWB/`                                         |
| Client ID               | z. B. `openWB`                                     |
| MQTT Protokoll          | `v3.1.1`                                           |
| **Alle Statusdaten**    | **An**  ← wichtig, sonst kommen keine Ladepunkt-Werte |
| Datenserien für Diagramme | Aus (optional)                                  |
| Fernkonfiguration ermöglichen | nur **An**, wenn die Steuerung (Variante mit Set-Topics) über diesen Broker laufen soll |

Danach im Web-Interface als **openWB IP** die Adresse dieses **Ziel-Brokers**
eintragen (nicht die der openWB).

> ⚠️ Die openWB warnt zu Recht: Eine Brücke gibt alle weitergeleiteten Daten an
> jeden frei, der Zugriff auf den Ziel-Broker hat. Für Brücken zu externen
> Servern TLS + Login verwenden. Im rein lokalen Heimnetz (openWB → Cerbo) ist
> das meist unkritisch.

## openWB mit Benutzerverwaltung

Aktivierst du in der openWB die **Benutzerverwaltung**, ändert sich der Zugang
(geprüft gegen den openWB-Quellcode, `openWB/core`):

- Der unverschlüsselte MQTT-Port **1883 wird geschlossen**. Offen bleibt nur der
  **TLS-Port 8883**, und der verlangt openWB-**Benutzer/Passwort**.
- Die openWB nutzt ein **selbstsigniertes Zertifikat** – das kann der Cerbo nicht
  prüfen, daher „Zertifikat nicht prüfen" aktivieren.
- **HTTP** wird auf **HTTPS** umgeleitet.

**Empfohlener Weg – MQTT über TLS.** Im Web-Interface unter **1 · Verbindung**:

| Feld | Wert |
|------|------|
| MQTT-Port | `8883` |
| TLS verwenden | an |
| Zertifikat nicht prüfen | an |
| Benutzer / Passwort | ein openWB-Benutzer |

Bzw. in der `config.ini`:

```ini
[MQTT]
broker_port = 8883
username = ...
password = ...
tls_enabled = 1
tls_insecure = 1
```

Der Benutzer braucht in der openWB **Leserechte** auf den Ladepunkt. Für die
**Steuerung** (Start/Stopp, Strom, Modus) muss er auf die Set-Topics der SimpleAPI
schreiben dürfen – in der openWB ist das die Rolle mit **Vollzugriff**.

Der Scan sagt dir, woran es hängt: „Verbindung abgelehnt" (falscher Port),
„TLS-Fehler" (Zertifikatsprüfung), „Anmeldung abgelehnt" (Zugangsdaten) oder
„angemeldet, aber keine Topics" (Berechtigung).

### HTTP-Transport (optional, langsamer Fallback)

openWB stellt dieselbe SimpleAPI **auch über HTTP** bereit. Der Treiber fragt dann
alle 30 s ab, statt die Werte sofort gemeldet zu bekommen – nimm HTTP nur, wenn
MQTT in deinem Setup nicht geht.

Im Web-Interface unter **1 · Verbindung** die **Datenquelle auf „HTTP-SimpleAPI"**
umstellen, Host/Schema/Authentifizierung eintragen und scannen. In der `config.ini`:

```ini
[SOURCE]
transport = http

[HTTP]
host = 192.168.1.50
scheme = https            ; mit Benutzerverwaltung https, sonst http
auth_mode = userpass      ; none | userpass (token nur bei älteren openWB)
username = ...
password = ...
verify_tls = 0            ; selbstsigniertes Zertifikat der openWB
poll_interval = 30
```

Benutzer/Passwort sind die normalen openWB-Zugangsdaten; sie werden im Rumpf der
Anfrage gesendet, nicht in der URL. Bearer-Tokens gab es nur in älteren
openWB-Versionen.

> **Nicht auf echter Hardware getestet.** Der HTTP-Transport ist gegen den
> openWB-Quellcode und einen nachgebauten Testserver geprüft, nicht gegen jede
> openWB-Version. Rückmeldungen sind willkommen.

## Sicherheit

Das Web-Interface ist für das **lokale Heimnetz** gedacht:

- Optionaler **Passwortschutz** (HTTP Basic Auth), Passwort nur als gesalzener Hash (PBKDF2)
  in der (auf `600` gesetzten) `config.ini`. Ohne gesetztes Passwort ist das
  Interface im LAN offen – für ein reines Heimnetz üblich.
- Schutz gegen **CSRF** (POST verlangt JSON-Content-Type + eigenen Header und
  prüft die Origin) und gegen **XSS** (alle openWB-/Config-Werte werden escaped).
- **Kein TLS**: Bei Basic Auth wird das Passwort im Klartext übertragen. Wer das
  Interface über das Heimnetz hinaus erreichbar macht, sollte einen
  Reverse-Proxy mit HTTPS davorsetzen und den Port nicht ins Internet öffnen.

## Hinweise / Haftung

Privates Projekt, keine Gewähr. Die openWB-2-Set-Topics können sich je nach
Version unterscheiden – die Steuerung ist bewusst standardmäßig **aus** und
sollte nach dem ersten Livetest kontrolliert werden. Die VRM-Instanz (`53`)
muss eindeutig sein; bei Konflikt eine andere Zahl wählen.

`paho-mqtt` ist unter `ext/paho-mqtt/` **mitgeliefert** – die Installation
funktioniert damit auch ohne Internet/pip. Ein systemweit installiertes
paho-mqtt wird bevorzugt. `status.json` (Live-Daten) liegt im tmpfs (`/run`),
um die eMMC zu schonen.

## Credits

- [gvzdus/dbus-mqtt-openwb](https://github.com/gvzdus/dbus-mqtt-openwb) – Vorlage (openWB 1.9)
- [mr-manuel/venus-os_dbus-mqtt-*](https://github.com/mr-manuel) – ursprüngliche MQTT-Treiber
- [Victron Energy](https://github.com/victronenergy/velib_python) – `velib_python`
- openWB-2-Topic-Referenz aus [a529987659852/openwb2mqtt](https://github.com/a529987659852/openwb2mqtt)

## Beitragen

Pull Requests willkommen – insbesondere getestete openWB-2-Set-Topics für die
Steuerung über verschiedene openWB-Versionen hinweg. Siehe [CONTRIBUTING.md](CONTRIBUTING.md).
