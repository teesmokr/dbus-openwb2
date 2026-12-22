# Changelog

## [2.1.2] – 2026-12-22

Schwerpunkt: openWB mit aktiver **Benutzerverwaltung** ([#11](https://github.com/teesmokr/dbus-openwb2/issues/11)).
Geprüft gegen den openWB-Quellcode und automatische Tests, **nicht** auf echter Hardware.

### Korrigiert
- **MQTT über TLS im Web-Interface einstellbar** („TLS verwenden", „Zertifikat nicht
  prüfen"). Bei aktiver Benutzerverwaltung schließt die openWB Port 1883; offen ist
  nur Port 8883 mit TLS und einem selbstsignierten Zertifikat. Bisher konnte weder
  der Scan TLS sprechen noch der Treiber ein selbstsigniertes Zertifikat akzeptieren
  (neu: `[MQTT] tls_insecure`).
- **Scan meldet die echte Ursache.** Statt pauschal „Verbunden, aber keine
  SimpleAPI-Topics" unterscheidet er jetzt: Verbindung abgelehnt, TLS-Fehler,
  Anmeldung abgelehnt, keine Antwort vom Broker, angemeldet aber keine Daten.
- **HTTP: keine Phantom-Ladepunkte mehr.** Die openWB beantwortet jede Ladepunkt-ID
  mit Standardwerten, auch wenn es den Ladepunkt nicht gibt. Der Scan fragt jetzt
  die Komponentenliste ab bzw. übernimmt nur Ladepunkte, die die openWB kennt.
- **HTTP: eine Abfrage je Ladepunkt statt bis zu 15.** Das entfernt auch die
  Einzelabfragen, bei denen ältere openWB-Versionen „nicht angesteckt" falsch
  melden konnten (mögliche Ursache für Status „Getrennt").
- **HTTP blockiert den Treiber nicht mehr.** Polling und Steuerbefehle laufen in
  eigenen Threads statt in der D-Bus-Hauptschleife; der Watchdog richtet sich nach
  dem Poll-Intervall.
- HTTP-Fehler sind verständlich (401 Zugangsdaten, 403 Berechtigung, TLS, nicht
  erreichbar); ein konfigurierter, der openWB unbekannter Ladepunkt wird im Log gemeldet.
- `transport = http` verlangt keine MQTT-Broker-Adresse mehr.
- MQTT-Benutzername wird auch ohne Passwort gesendet.
- Doku korrigiert: Mit Benutzerverwaltung bleibt Port 1883 **nicht** erreichbar
  (anders als in 2.1.1 beschrieben).

### Sicherheit
- HTTP-Zugangsdaten der openWB werden im Rumpf der Anfrage gesendet, nicht mehr in der URL.
- Web-Interface-Passwort als **gesalzener PBKDF2-Hash**; bestehende Passwörter
  funktionieren weiter und werden beim nächsten Ändern umgestellt.
- **Anmelde-Bremse**: nach 5 Fehlversuchen 60 s Sperre für die Adresse.

### Intern
- Versionsnummer kommt überall aus der `version`-Datei.
- Status- und Sitzungslogik in `openwb_logic.py` ausgelagert; **automatische Tests**
  (`tests/`) für Ladezeit/Sitzung, HTTP-Transport und Passwortschutz, laufen in der CI.
- CI prüft jetzt alle Python-Dateien; Releases bekommen ein ZIP als Anhang.

## [2.1.1] – 2026-10-15

### Korrigiert (Doku & Defaults nach Community-Feedback aus dem openWB-Forum)
Dank an **seaspotter** (Autor von `ioBroker.openwb2`) für die Richtigstellung:
- **Kein „MQTT wird abgeschaltet".** Es gibt keine MQTT-An/Aus-Einstellung; Port
  1883 (unverschlüsselt) und 8883 (TLS) sind dauerhaft vorhanden. Bei aktiver
  **Benutzerverwaltung** wird der Zugriff per **ACL** geregelt → man trägt einfach
  **Benutzer/Passwort** ein (das kann der Treiber bereits). **MQTT bleibt der
  empfohlene Weg**, auch mit Benutzerverwaltung.
- **HTTP-SimpleAPI muss nicht aktiviert werden.** MQTT- und HTTP-Layer laufen in
  der openWB immer parallel; es gibt keinen Schalter. Entsprechende Hinweise in
  README/Web-Interface entfernt.
- **HTTP ist langsam** (~1–2,5 s pro Abfrage durch Prozess-Spawn in der openWB).
  Der HTTP-Transport ist daher nur ein **Fallback**; `poll_interval`-Default von
  **5 s → 30 s** angehoben und im Web-Interface/README klar so benannt.

Rein Doku/Defaults; der Code des HTTP-Transports bleibt funktional unverändert.

## [2.1.0] – 2026-10-14

### Neu
- **Optionaler HTTP-Transport für die SimpleAPI** (experimentell). openWB bietet
  dieselbe SimpleAPI neben MQTT auch über **HTTP** an (Port 80/443, mit Bearer-Token
  oder Benutzer/Passwort). Nützlich als Fallback, wenn MQTT in einem Setup nicht
  nutzbar ist. Neu:
  - `[SOURCE] transport = mqtt|http` (Default **mqtt** – für bestehende Setups
    ändert sich nichts).
  - Neues Modul `openwb_http.py` (nur Standardbibliothek): Lesen per Polling
    (`get_chargepoint_all` + Einzel-Getter als Fallback), Steuerung per POST
    (`set_chargemode`, `chargecurrent`), Auth per Token oder Benutzer/Passwort,
    optionaler TLS-Verify-Schalter für selbstsignierte Zertifikate.
  - Web-Interface: Umschalter **Datenquelle (MQTT/HTTP)**, HTTP-Felder und
    HTTP-Scan.
  - `config.ini`: neue Abschnitte `[SOURCE]` und `[HTTP]` (siehe `config.sample.ini`).

> **Hinweis:** Der HTTP-Transport ist noch **nicht auf Hardware getestet** und als
> **langsamer Fallback** gedacht – MQTT (push) bleibt der empfohlene Standard, auch
> bei aktiver openWB-Benutzerverwaltung (dann mit Zugangsdaten). Das genaue
> JSON-Schema von `get_chargepoint_all` ist in der openWB-Doku nur als Auszug
> dokumentiert; das Mapping ist defensiv und sollte gegen eine echte openWB
> verifiziert werden. (Siehe Korrekturen in 2.1.1.)

## [2.0.5] – 2026-09-03

### Geändert (Web-Interface)
- **„Position" wird erklärt.** Das Feld sorgte für Fragezeichen („warum 2 Eingänge
  und ein Ausgang?"). Ein Hinweis macht jetzt klar: Es ist die **elektrische
  Position** der Wallbox im Victron-System (nur fürs Energiefluss-Diagramm) und
  hat **nichts** mit der Anzahl der Ladepunkte zu tun. Die meisten openWB-Anlagen
  hängen am Netzanschluss → **AC-Eingang 1** (Standard); der Wert beeinflusst nur
  die Darstellung, nicht die Messwerte. (Rückmeldung aus dem openWB-Forum.)
- **Laufende Version im Web-Interface sichtbar** (Fußzeile). So sieht man sofort,
  ob ein Update wirklich gegriffen hat – zeigt das Interface noch die alte
  Oberfläche, hat der Web-Dienst die neuen Dateien nicht übernommen
  (Browser hart neu laden mit Strg+F5 bzw. `bash restart.sh`).
- **Mehrere Ladepunkte:** Der Hinweis betont jetzt, dass **ein einziges Speichern
  genügt** (alle IDs kommagetrennt bzw. im Scan mehrere anklicken) – kein
  umständliches Hinzufügen und Neustarten nacheinander.

### Hinweis
Rein am Web-Interface (`webconfig.py`); Treiberlogik und `config.ini` bleiben
unverändert.

## [2.0.4] – 2026-09-03

### Behoben
- **Ladezeit zählt hoch, obwohl nicht geladen wird** ([#1](https://github.com/teesmokr/dbus-openwb2/issues/1)):
  Die Venus-EVCS-Anzeige liest die „Ladezeit" aus **`/Session/Time`** (Kachel und
  Detailseite, siehe gui-v2). Dieses Feld wurde bisher als Dauer *seit Anstecken*
  befüllt und lief daher hoch, sobald ein Fahrzeug steckte – auch bei openWB-Modus
  „Stop". Jetzt speisen sich `/Session/Time` **und** `/ChargingTime` aus der reinen
  Ladezeit: Sie läuft nur, während tatsächlich geladen wird (`plug_state` **und**
  `charge_state`), friert bei Ladepausen ein und setzt beim Abstecken zurück.
  (Der v2.0.1-Fix hatte nur `/ChargingTime` angepasst – das die GUI gar nicht anzeigt.)

## [2.0.3] – 2026-09-03

### Behoben
- **Absturzschleife bei mehreren Ladepunkten** ([#1](https://github.com/teesmokr/dbus-openwb2/issues/1)):
  Bei mehr als einer `chargepoint_id` in der Config (kommagetrennt) legt der Treiber
  mehrere `evcharger`-Services in einem Prozess an. Da `VeDbusService` bislang ohne
  eigene D-Bus-Verbindung aufgerufen wurde, teilten sich alle Ladepunkte dieselbe
  (von `dbus.SystemBus()` gecachte) Verbindung – beim zweiten/dritten Ladepunkt
  kollidierte die Registrierung des Root-Objekts `/` mit `KeyError: Can't register
  the object-path handler for '/': there is already a handler`, der Dienst
  crashte und wurde vom Supervisor endlos neu gestartet. Jeder Ladepunkt bekommt
  jetzt eine eigene private D-Bus-Verbindung.

## [2.0.2] – 2026-09-02

### Geändert
- **Web-Interface: mehrere Ladepunkte einfacher einrichten.** Im Scan lassen sich
  jetzt **mehrere Ladepunkte anklicken** – jeder Klick nimmt den Ladepunkt in die
  (kommagetrennte) Liste auf oder entfernt ihn wieder; bereits konfigurierte
  Ladepunkte sind vorab markiert. Bisher überschrieb ein Klick die vorherige Auswahl.
- **VRM-Instanz klarer beschriftet** („VRM-Instanz (Basis)"): Eine **Live-Vorschau**
  zeigt jetzt, welcher Ladepunkt welche VRM-Instanz bekommt (z. B. `LP1 → 53, LP2 → 54`).
  Damit ist ersichtlich, dass nur **eine Basis-Instanz** einzutragen ist und die
  weiteren Ladepunkte automatisch fortlaufende Instanzen erhalten – man muss **nicht**
  pro Ladepunkt eine eigene VRM-ID vergeben. (Rückmeldung aus dem openWB-Forum.)

### Hinweis
Rein am Web-Interface (`webconfig.py`); der Treiber selbst und die `config.ini`
bleiben unverändert. Der Treiber konnte mehrere Ladepunkte bereits über eine
kommagetrennte `chargepoint_id` verwalten – nur die Bedienung war umständlich.

## [2.0.1] – 2026-09-02

### Behoben
- **Ladezeit lief, obwohl nicht geladen wurde** ([#1](https://github.com/teesmokr/dbus-openwb2/issues/1)):
  `/ChargingTime` zählte bisher ab dem Anstecken hoch – unabhängig davon, ob
  tatsächlich geladen wurde. Jetzt zählt `/ChargingTime` nur noch, während
  wirklich geladen wird (`plug_state` **und** `charge_state`), und akkumuliert
  korrekt über Ladepausen hinweg. Die Dauer seit dem Anstecken bleibt weiterhin
  als `/Session/Time` verfügbar.

## [2.0.0] – 2026-08-29

### Geändert (Breaking)
- **Nur noch die openWB-SimpleAPI.** Auf Empfehlung des openWB-Teams
  ([openWB/core#3876](https://github.com/openWB/core/discussions/3876)) liest und
  steuert der Treiber ausschließlich über `openWB/simpleAPI/…`. Die SimpleAPI ist
  in aktuellen openWB-2-Versionen **immer aktiv** (nicht abschaltbar).
- **Interner Topic-Modus entfernt** (`api_mode`, `charge_template_id` in der
  Config entfallen). Grund: Das `charge_template`-Handling der internen Topics war
  die häufigste Ursache für zerschossene openWB-Konfigurationen – die SimpleAPI
  vermeidet das komplett.
- Findet der Scan keine SimpleAPI-Topics (sehr alte openWB), gibt es eine klare
  Meldung „openWB aktualisieren"; der Treiber beendet sich per Watchdog mit
  entsprechendem Log.

### Hinweis zum Update
Bestehende `config.ini` funktioniert weiter – `api_mode`/`charge_template_id`
werden schlicht ignoriert. Da die SimpleAPI immer aktiv ist, läuft die Anzeige
nach dem Update ohne Zutun weiter.

### Intern
- Treiber deutlich verschlankt (interne JSON-Parser, `charge_template`-Logik,
  Frequenz-Pfad und der `api_mode`-Zweig entfernt).

## [1.6.1] – 2026-08-29

### Behoben
- **SimpleAPI chargemode-Lesewert**: Die openWB-SimpleAPI reicht den chargemode
  beim Lesen **unverändert** durch (internes Vokabular, z. B. `pv_charging`) und
  benennt nur das Topic um. v1.6.0 mappte nur die Kurzform (`pv`) → `/Mode` war
  im SimpleAPI-Modus teils falsch. Jetzt werden **beide** Vokabeln abgedeckt.
  (Verifiziert gegen die openWB-core-Implementierung `simpleAPI/simpleAPI_mqtt.py`;
  die SET-Topics akzeptieren ohnehin beide Formen.)

## [1.6.0] – 2026-08-29

### Neu
- **openWB SimpleAPI-Unterstützung** (`api_mode = simple`, empfohlen vom
  openWB-Team): liest den von openWB **versionsstabil** gehaltenen Topic-Baum
  `openWB/simpleAPI/…` (power, imported, currents/1-3, voltages/1-3,
  phases_in_use, evse_current, plug_state, charge_state, soc, chargemode).
- **Deutlich einfachere Steuerung** im SimpleAPI-Modus über
  `simpleAPI/set/chargepoint/<id>/chargemode` und `/chargecurrent` – **kein
  `charge_template`-Handling** mehr nötig.
- **Scan erkennt automatisch**, ob SimpleAPI oder die internen Topics verfügbar
  sind, und stellt bei SimpleAPI direkt darauf um; Auswahl **„API"** im
  Web-Interface.
- Die internen Topics (`api_mode = internal`, Standard) bleiben als voll
  kompatibler Fallback erhalten.

## [1.5.0] – 2026-08-28

Ergebnis eines umfassenden Multi-Agenten-Reviews (Korrektheit, Sicherheit,
Robustheit, Protokolltreue, Shell/Install, UX) mit adversarialer Verifikation.

### Sicherheit
- **XSS behoben**: alle openWB-/Config-Werte im Web-Interface werden escaped;
  Ladepunkt-Auswahl per Event-Delegation statt interpoliertem `onclick`.
- **CSRF-Schutz**: POST-Endpunkte verlangen JSON-Content-Type + eigenen Header
  und prüfen die Origin gegen den Host.
- **Keine Geheimnisse mehr ans UI**: MQTT-Passwort wird (wie der Web-Passwort-Hash)
  nicht mehr über `/api/config` ausgeliefert; `config.ini` wird auf `600` gesetzt.
- POST-Body-Größe begrenzt.

### Behoben (Korrektheit/Robustheit)
- **install.sh nutzte `python`** (existiert auf Venus OS nicht) → durchgängig
  `python3`; kein `opkg update` mehr bei jedem Boot.
- **Log-Viewer las falschen Pfad** (`/data/log` statt `/var/log`) → jetzt korrekt.
- **Watchdog**: `os._exit` statt `sys.exit` im GLib-Callback (Neustart greift jetzt);
  feuert auch, wenn nie eine Nachricht ankam; `periodic()` gegen Exceptions gehärtet.
- **MQTT-Reconnect**: `connect_async` + Backoff — kein Crash-Loop mehr, wenn die
  openWB beim Start nicht erreichbar ist.
- **Kaputte/halbe `config.ini`** wird abgefangen (kein Sekundentakt-Crash);
  `config.ini` wird atomar geschrieben (tmp + fsync + rename).
- **Web-„Speichern" bewahrt** nun per SSH gepflegte Werte (`tls_enabled`, `timeout`,
  `nominal_voltage`, MQTT-Passwort) durch Merge statt Überschreiben; DEFAULT-Keys
  werden nicht mehr in andere Sektionen dupliziert.
- **`/MaxCurrent`** löst keinen Ladebefehl mehr aus (nur lokales Limit);
  `/SetCurrent` wird auf 6…Max A begrenzt.
- `/Status` meldet zusätzlich **4 = „Warte auf Sonne"** bei PV-Laden.
- Scan-Client-ID eindeutig (uuid).

### Robustheit/Betrieb
- **`status.json` im tmpfs** (`/run`) statt auf der eMMC → kein Flash-Verschleiß.
- **`paho-mqtt` gebündelt** (`ext/paho-mqtt/`) → Installation ohne Internet/pip;
  systemweites paho wird bevorzugt.
- **SetupHelper**: `run`-Scripts pfad-unabhängig (behebt Crash-Loop bei Installation
  nach `/data/<pkg>`); `setup` nutzt `installService`/`removeService` und sichert die
  Reboot-Persistenz zusätzlich über einen `rc.local`-Eintrag; `install.sh` wartet
  per `svok` auf supervise; `uninstall.sh` stoppt Log-Runner/multilog sauber.

### Doku
- Log-Pfade, Sitzungs-/SoC-/Status-Zuordnung, Mehrfach-Ladepunkt-Hinweis im UI,
  Sicherheitsabschnitt, korrigierter Satz in den Voraussetzungen.

## [1.4.0] – 2026-08-28

### Neu
- **Sitzungsenergie auf der EVCS-Kachel**: Der Treiber publiziert jetzt
  `/Session/Energy` und `/Session/Time` – die Venus-EVCS-Kachel liest genau
  diese Pfade und zeigt damit während des Ladens die **geladene kWh** und die
  **Ladedauer der aktuellen Sitzung** (vorher „--kWh"). Sitzung = seit Anstecken;
  beim Abstecken wird sie zurückgesetzt (Kachel zeigt „--").
- Live-Status im Web-Interface zeigt zusätzlich **kWh Sitzung**.

### Intern
- Sitzungslogik über `plug_state`/`imported`-Delta statt Leistungs-Heuristik.

## [1.3.1] – 2026-08-28

### Behoben
- **Update greift jetzt sofort**: `install.sh` und das SetupHelper-`setup`
  starten nach einem Update **beide Dienste neu** (Treiber *und*
  Web-Interface). Vorher lief das Web-Interface nach einem Update noch mit der
  alten Version weiter (fehlende neue Karten wie „Sicherheit").
- **Kein veralteter Browser-Cache** mehr: Das Web-Interface sendet
  `Cache-Control: no-store`.

### Verbessert
- **SoC robuster**: akzeptiert JSON (`{"soc": …}`) *und* nackte Zahl; Debug-Log
  bei Empfang.
- **openWB-Scan** zeigt jetzt pro Ladepunkt den **SoC** (oder „kein SoC") – so
  ist sofort sichtbar, ob die openWB überhaupt einen Ladestand liefert.

> Hinweis bei SoC-Problemen: Die openWB sendet nur dann einen Fahrzeug-Ladestand,
> wenn für das Fahrzeug ein **SoC-Modul** konfiguriert ist. Ohne SoC-Quelle in
> der openWB bleibt der Wert leer.

## [1.3.0] – 2026-08-28

### Neu
- **Passwortschutz fürs Web-Interface** (optional, HTTP Basic Auth):
  - Benutzername + Passwort im UI konfigurierbar (Abschnitt „Sicherheit")
  - Passwort wird nur als **SHA-256-Hash** gespeichert, nie im Klartext und
    nie über `/api/config` ausgeliefert
  - abschaltbar; bei vergessenem Passwort `[WEB] password_hash` per SSH leeren
- **README: Update-Anleitung** – wie man eine installierte Version auf dem
  Cerbo aktualisiert (SetupHelper und manuell), `config.ini` bleibt erhalten.

## [1.2.0] – 2026-08-28

### Neu
- **Mehrere Ladepunkte**: `chargepoint_id` akzeptiert eine Liste (`1,2`),
  je Ladepunkt entsteht ein eigener `evcharger`-Service (fortlaufende Instanz).
- **Fahrzeug-Ladestand (SoC)** auf `/Soc` und **`/Ac/Frequency`** neu.
- **Live-Status im Web-Interface**: Leistung, Sollstrom, Phasen, kWh und SoC
  je Ladepunkt mit Status-Pill, Auto-Refresh (`/api/live`, Treiber-`status.json`).
- **Log-Viewer im Web-Interface** (`/api/log`, `tail` + `tai64nlocal`).
- **SetupHelper-Kompatibilität** (Beta): `setup`-Script + `version` für den
  Package Manager von Kevin Windrem.
- **GitHub Actions CI** (py_compile, pyflakes, bash -n, ShellCheck),
  Issue-/PR-Templates, `CONTRIBUTING.md`, VRM-Screenshot in der README.

### Intern
- Treiber um eine `ChargePoint`-Klasse refaktoriert (sauberes Multi-Instanz-Handling).

## [1.1.0] – 2026-08-28

### Neu / Verbessert
- Deutlich hochwertigeres Web-Interface: Hero-Header mit Farbverlauf
  (openWB-Grün → Victron-Blau), animierter Energiefluss (Wallbox → Speicher),
  Marken-Badges (openWB / Victron Energy), Sektions-Icons, Verlaufs-Button
  und Footer. Alle Grafiken als eingebettetes SVG → voll offline-fähig.
- README: Screenshot des Web-Interface (`docs/web-interface.png`).
- README: Abschnitt „openWB vorbereiten (MQTT)" – Direktverbindung (Port 1883)
  und MQTT-Brücke als Alternative, inkl. Feld-für-Feld-Tabelle.
- `.gitattributes`: Binärdateien (PNG/JPG/ZIP) explizit als `binary` markiert.

## [1.0.0] – 2026-08-28

Erste Veröffentlichung.

### Neu
- Treiber `dbus-openwb2.py`: openWB 2.x (software2) als
  `com.victronenergy.evcharger` in Venus OS.
- Vollständiges openWB-2-MQTT-Mapping (power, imported, currents, voltages,
  phases_in_use, evse_current, plug_state, charge_state, connected_vehicle/config).
- Dediziertes Web-Interface (`webconfig.py`, Port 8088) mit Live-Scan der
  openWB, Ladepunkt-Erkennung, Speichern und Dienst-Neustart.
- Optionale Steuerung (Start/Stop, Ladestrom, Modus) über die openWB-2
  `charge_template`-Set-Topics; `charge_template`-ID wird automatisch erkannt.
- Kompatibilität mit paho-mqtt 1.x und 2.x.
- Installer mit daemontools-Diensten, Autostart via `rc.local`, CRLF-Schutz.
