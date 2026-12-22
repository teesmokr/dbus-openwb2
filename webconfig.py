#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
webconfig.py  --  Dediziertes Web-Interface fuer dbus-openwb2.

Laeuft als eigener Dienst auf dem Venus-OS-Geraet und stellt unter
http://<venus-ip>:8088 eine Konfigurationsseite bereit:

  * MQTT-Broker der openWB eintragen und live testen ("Scan")
  * erkannte Ladepunkte inkl. Live-Werten auswaehlen
  * Geraetename, VRM-Instanz, Max-Strom, Position einstellen
  * Steuerung (Start/Stop, Ladestrom) an-/abschalten
  * Speichern -> schreibt config.ini und startet den Treiber-Dienst neu

Nur Python-Standardbibliothek + paho-mqtt (fuer den Scan).
Alle Grafiken sind eingebettetes SVG -> keine externen Requests (offline-faehig).
"""

import os
import ssl
import json
import time
import threading
import hmac
import base64
import hashlib
import configparser
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import uuid

HERE = os.path.dirname(os.path.realpath(__file__))

# paho-mqtt: System bevorzugen, sonst die gebuendelte Kopie unter ext/ nutzen
try:
    import paho.mqtt.client as mqtt
except ImportError:
    import sys
    sys.path.insert(1, os.path.join(HERE, "ext", "paho-mqtt"))
    import paho.mqtt.client as mqtt


def make_mqtt_client(client_id):
    """paho-mqtt 1.x/2.x kompatibel."""
    try:
        from paho.mqtt.enums import CallbackAPIVersion  # paho >= 2.0
        return mqtt.Client(CallbackAPIVersion.VERSION1, client_id=client_id)
    except ImportError:
        return mqtt.Client(client_id)


def _status_dir():
    """Muss mit dbus-openwb2.py uebereinstimmen: status.json liegt im tmpfs."""
    for base in ("/run", "/var/volatile/run", "/var/volatile", "/tmp"):
        if os.path.isdir(base):
            d = os.path.join(base, "dbus-openwb2")
            try:
                os.makedirs(d, exist_ok=True)
                return d
            except OSError:
                continue
    return HERE


CONFIG_FILE = os.path.join(HERE, "config.ini")
SAMPLE_FILE = os.path.join(HERE, "config.sample.ini")
VERSION_FILE = os.path.join(HERE, "version")
STATUS_FILE = os.path.join(_status_dir(), "status.json")
DRIVER_SERVICE = "dbus-openwb2"
LOG_FILE = "/var/log/dbus-openwb2/current"
MAX_BODY = 256 * 1024  # 256 KiB Obergrenze fuer POST-Bodies


def read_version():
    """Laufende Version aus der version-Datei (fuer die Anzeige im Web-Interface).
    So sieht man sofort, ob ein Update wirklich gegriffen hat."""
    try:
        with open(VERSION_FILE) as fh:
            return fh.read().strip() or "?"
    except OSError:
        return "?"

DEFAULTS = {
    "DEFAULT": {"logging": "WARNING", "device_name": "openWB",
                "device_instance": "53", "timeout": "60"},
    "WALLBOX": {"chargepoint_id": "1", "max_current": "16",
                "position": "1", "nominal_voltage": "230"},
    "CONTROL": {"enabled": "0"},
    "WEB":     {"port": "8088", "username": "admin", "password_hash": ""},
    "MQTT":    {"broker_address": "IP_ADDR_OR_FQDN", "broker_port": "1883",
                "username": "", "password": "", "tls_enabled": "0",
                "tls_insecure": "0", "mqtt_root": "openWB"},
    "SOURCE":  {"transport": "mqtt"},
    "HTTP":    {"host": "", "scheme": "http", "port": "",
                "path": "/openWB/simpleAPI/simpleapi.php", "auth_mode": "none",
                "token": "", "username": "", "password": "",
                "verify_tls": "1", "poll_interval": "30"},
}


# --------------------------------------------------------------------------
# Config lesen / schreiben
# --------------------------------------------------------------------------
def read_config():
    cfg = configparser.ConfigParser()
    data = {sec: dict(vals) for sec, vals in DEFAULTS.items()}
    if os.path.exists(CONFIG_FILE):
        try:
            cfg.read(CONFIG_FILE)
        except configparser.Error:
            # defekte config.ini: mit Defaults weiterarbeiten, damit das
            # Web-Interface der Rettungsanker bleibt
            return data
        if cfg.defaults():
            data["DEFAULT"].update(dict(cfg.defaults()))
        # Nur die sektions-eigenen Optionen uebernehmen (nicht die aus [DEFAULT]
        # geerbten), sonst dupliziert der Merge-Save die DEFAULT-Keys in jede Sektion.
        for sec in cfg.sections():
            data.setdefault(sec, {})
            data[sec].update(dict(cfg._sections.get(sec, {})))
    return data


def write_config(data):
    cfg = configparser.ConfigParser()
    for key, val in data.get("DEFAULT", {}).items():
        cfg["DEFAULT"][key] = str(val)
    for sec in ("WALLBOX", "CONTROL", "WEB", "MQTT", "SOURCE", "HTTP"):
        cfg[sec] = {k: str(v) for k, v in data.get(sec, {}).items()}
    # atomar schreiben: tmp + fsync + rename
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w") as fh:
        fh.write("; erzeugt vom dbus-openwb2 Web-Interface\n")
        cfg.write(fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, CONFIG_FILE)
    # Passwort-Hash + MQTT-Zugangsdaten nicht world-readable
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass


# --------------------------------------------------------------------------
# Passwortschutz (optional, HTTP Basic Auth)
# --------------------------------------------------------------------------
PBKDF2_ITER = 60000
_auth_ok = {}          # (gespeicherter Hash, Fingerabdruck der Anmeldung) -> True
_auth_fail = {}        # IP -> (Fehlversuche, gesperrt bis)
_auth_lock = threading.Lock()
MAX_FAILS = 5
LOCK_SECONDS = 60


def hash_pw(plain, salt=None):
    """Passwort-Hash mit Salt: pbkdf2$<runden>$<salt-hex>$<hash-hex>."""
    salt = salt if salt is not None else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt, PBKDF2_ITER)
    return "pbkdf2$%d$%s$%s" % (PBKDF2_ITER, salt.hex(), dk.hex())


def verify_pw(plain, stored):
    """Prueft gegen den gespeicherten Hash (neu: pbkdf2, alt: SHA-256 ohne Salt)."""
    if stored.startswith("pbkdf2$"):
        try:
            _, rounds, salt_hex, hash_hex = stored.split("$")
            dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"),
                                     bytes.fromhex(salt_hex), int(rounds))
        except ValueError:
            return False
        return hmac.compare_digest(dk.hex(), hash_hex)
    legacy = hashlib.sha256(plain.encode("utf-8")).hexdigest()
    return hmac.compare_digest(legacy, stored)


def auth_settings():
    web = read_config().get("WEB", {})
    return web.get("username", "admin"), web.get("password_hash", "")


def check_credentials(user, pw):
    cfg_user, cfg_hash = auth_settings()
    if not cfg_hash:
        return True  # Schutz nicht aktiv
    if not hmac.compare_digest(user or "", cfg_user or ""):
        return False
    # Der Browser schickt die Anmeldung bei jeder Anfrage mit. Das (absichtlich
    # langsame) PBKDF2 wird deshalb nur einmal je Anmeldung gerechnet.
    key = (cfg_hash, hashlib.sha256(("%s\0%s" % (user, pw)).encode("utf-8")).hexdigest())
    if _auth_ok.get(key):
        return True
    if verify_pw(pw or "", cfg_hash):
        with _auth_lock:
            _auth_ok.clear()
            _auth_ok[key] = True
        return True
    return False


def login_blocked(ip):
    with _auth_lock:
        fails, until = _auth_fail.get(ip, (0, 0))
        return fails >= MAX_FAILS and time.time() < until


def login_failed(ip):
    with _auth_lock:
        fails, until = _auth_fail.get(ip, (0, 0))
        if fails >= MAX_FAILS and time.time() >= until:
            fails = 0   # Sperre abgelaufen
        _auth_fail[ip] = (fails + 1, time.time() + LOCK_SECONDS)
        if len(_auth_fail) > 500:
            _auth_fail.clear()


def login_ok(ip):
    with _auth_lock:
        _auth_fail.pop(ip, None)


# --------------------------------------------------------------------------
# openWB live scannen
# --------------------------------------------------------------------------
MQTT_RC_TEXT = {
    1: "Protokollversion vom Broker abgelehnt",
    2: "Client-ID abgelehnt",
    3: "Broker nicht verfuegbar",
    4: "Benutzer oder Passwort falsch",
    5: "nicht berechtigt - Benutzer/Passwort pruefen",
}


def scan_openwb(broker, port, user, password, root, tls=False, tls_insecure=False,
                duration=4.0):
    """Verbindet kurz mit dem openWB-Broker und sammelt Ladepunkte aus der
    stabilen SimpleAPI (openWB/simpleAPI/chargepoint/<id>/...)."""
    result = {"ok": False, "error": None, "chargepoints": {}}
    root = (root or "openWB").rstrip("/")
    found = {}  # cp -> {sub: payload}
    state = {"connected": False}

    def _on_connect(cli, u, flags, rc):
        if rc == 0:
            state["connected"] = True
            cli.subscribe(root + "/simpleAPI/chargepoint/#", qos=0)
        else:
            result["error"] = "MQTT-Anmeldung abgelehnt: %s (rc=%s)." % (
                MQTT_RC_TEXT.get(rc, "unbekannter Grund"), rc)

    def _on_message(cli, u, msg):
        parts = msg.topic.split("/")
        try:
            i = parts.index("chargepoint")
            cp = parts[i + 1]
            if not cp.isdigit():
                return
        except (ValueError, IndexError):
            return
        sub = "/".join(parts[i + 2:])
        found.setdefault(cp, {})[sub] = msg.payload.decode("utf-8", "ignore")

    try:
        port = int(port)
        cli = make_mqtt_client("openwb2-webscan-%s" % uuid.uuid4().hex[:8])
        cli.on_connect = _on_connect
        cli.on_message = _on_message
        if user:
            cli.username_pw_set(user, password or None)
        if tls:
            if tls_insecure:
                cli.tls_set(cert_reqs=ssl.CERT_NONE)
                cli.tls_insecure_set(True)
            else:
                cli.tls_set()
        cli.connect(broker, port, keepalive=10)
        cli.loop_start()
        time.sleep(duration)
        cli.loop_stop()
        cli.disconnect()
    except ssl.SSLError as e:
        if isinstance(e, ssl.SSLCertVerificationError):
            result["error"] = ("Das TLS-Zertifikat der openWB laesst sich nicht pruefen (selbstsigniert) - "
                               "'Zertifikat nicht pruefen' aktivieren.")
        else:
            result["error"] = ("TLS-Fehler (%s). Port %d spricht vermutlich kein TLS - "
                               "TLS abschalten oder Port 8883 verwenden." % (e, port))
        return result
    except ConnectionRefusedError:
        result["error"] = ("Verbindung abgelehnt (Port %d). Bei aktiver openWB-Benutzerverwaltung "
                           "ist nur Port 8883 mit TLS offen." % port)
        return result
    except Exception as e:  # noqa: BLE001
        result["error"] = "Keine Verbindung zum Broker: %s" % e
        return result

    def _num(v):
        try:
            return float(v)
        except (ValueError, TypeError):
            return None

    for cp, d in found.items():
        result["chargepoints"][cp] = {
            "power": d.get("power"),
            "imported": d.get("imported"),
            "plug_state": d.get("plug_state"),
            "charge_state": d.get("charge_state"),
            "evse_current": d.get("evse_current"),
            "phases_in_use": d.get("phases_in_use"),
            "chargemode": d.get("chargemode"),
            "soc": _num(d.get("soc")),
        }
    if result["error"]:
        return result
    if not state["connected"]:
        result["error"] = (
            "Der Broker hat nicht geantwortet (keine MQTT-Anmeldung zustande gekommen). "
            + ("TLS ist aktiv - ist das wirklich der TLS-Port (8883)?" if tls else
               "Ist das ein TLS-Port (8883)? Dann 'TLS verwenden' aktivieren."))
        return result
    if not result["chargepoints"]:
        result["error"] = (
            "Verbunden und angemeldet, aber keine SimpleAPI-Topics empfangen. "
            "Moegliche Ursachen: dem openWB-Benutzer fehlt die Leseberechtigung, das "
            "Root-Topic stimmt nicht (Standard 'openWB'), oder die openWB ist zu alt "
            "fuer die SimpleAPI.")
        return result
    result["ok"] = True
    return result


def scan_openwb_http(host, scheme, port, path, auth_mode, token, username, password, verify_tls):
    """Scan ueber die HTTP-SimpleAPI (optional, bei aktiver openWB-Benutzerverwaltung)."""
    result = {"ok": False, "error": None, "chargepoints": {}}
    if not host:
        result["error"] = "openWB-Host/IP fehlt."
        return result
    try:
        from openwb_http import OpenWBHttp
    except ImportError as e:
        result["error"] = "HTTP-Modul nicht gefunden: %s" % e
        return result
    verify = verify_tls if isinstance(verify_tls, bool) else str(verify_tls) == "1"
    try:
        cli = OpenWBHttp(host=host, scheme=scheme, port=port, path=path,
                         auth_mode=auth_mode, token=token, username=username,
                         password=password, verify_tls=verify)
        result["chargepoints"] = cli.scan()
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
        return result
    result["ok"] = result["error"] is None
    if result["ok"] and not result["chargepoints"]:
        result["error"] = ("Die openWB antwortet, meldet aber keinen Ladepunkt. "
                           "Zugangsdaten und Berechtigungen des openWB-Benutzers pruefen "
                           "(Pfad-Standard: /openWB/simpleAPI/simpleapi.php).")
        result["ok"] = False
    return result


# --------------------------------------------------------------------------
# Dienst-Steuerung
# --------------------------------------------------------------------------
def restart_driver():
    try:
        subprocess.run(["svc", "-t", "/service/" + DRIVER_SERVICE],
                       timeout=10, check=False)
        return True, "Treiber-Dienst neu gestartet."
    except Exception as e:  # noqa: BLE001
        return False, "Konnte Dienst nicht neu starten: %s" % e


def driver_status():
    try:
        out = subprocess.check_output(["svstat", "/service/" + DRIVER_SERVICE],
                                      timeout=10).decode()
        return out.strip()
    except Exception as e:  # noqa: BLE001
        return "Status unbekannt: %s" % e


def read_status():
    """Live-Werte, die der Treiber in status.json schreibt."""
    try:
        with open(STATUS_FILE) as fh:
            data = json.load(fh)
        data["stale"] = (time.time() - data.get("updated", 0)) > 15
        return data
    except Exception:  # noqa: BLE001
        return {"chargepoints": [], "error": "noch keine Live-Daten "
                "(laeuft der Treiber und ist er verbunden?)"}


def read_log(lines=120):
    """Letzte Zeilen des Treiber-Logs (mit tai64nlocal, falls vorhanden)."""
    if not os.path.exists(LOG_FILE):
        return "Logdatei %s nicht gefunden (nur auf dem Venus-Geraet vorhanden)." % LOG_FILE
    try:
        raw = subprocess.check_output(["tail", "-n", str(lines), LOG_FILE], timeout=10)
        try:
            p = subprocess.run(["tai64nlocal"], input=raw, stdout=subprocess.PIPE, timeout=10)
            raw = p.stdout or raw
        except Exception:  # noqa: BLE001
            pass
        return raw.decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        return "Log konnte nicht gelesen werden: %s" % e


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def _json_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length < 0 or length > MAX_BODY:
            raise ValueError("Request-Body zu gross")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw or b"{}")

    def _csrf_ok(self):
        """Blockt Simple-Request-CSRF: verlangt JSON-Content-Type + eigenen
        Header und prueft, falls vorhanden, Origin gegen Host."""
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return False
        if (self.headers.get("X-Requested-With") or "") != "dbus-openwb2":
            return False
        origin = self.headers.get("Origin")
        if origin:
            from urllib.parse import urlparse
            try:
                if urlparse(origin).netloc != (self.headers.get("Host") or ""):
                    return False
            except Exception:  # noqa: BLE001
                return False
        return True

    def _authorized(self):
        """True, wenn kein Schutz aktiv oder Basic-Auth stimmt. Sonst 401."""
        auth = self.headers.get("Authorization", "")
        user = pw = ""
        if auth.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
            except Exception:  # noqa: BLE001
                user = pw = ""
        ip = self.client_address[0]
        if login_blocked(ip):
            self.send_response(429)
            self.send_header("Retry-After", str(LOCK_SECONDS))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"Zu viele Fehlversuche - bitte kurz warten"}')
            return False
        if check_credentials(user, pw):
            login_ok(ip)
            return True
        if auth:
            login_failed(ip)   # nur echte Fehlversuche zaehlen, nicht die erste Abfrage
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="dbus-openwb2"')
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error":"Anmeldung erforderlich"}')
        return False

    def do_GET(self):
        if not self._authorized():
            return
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/api/config":
            cfg = read_config()
            web = cfg.get("WEB", {})
            web["protected"] = bool(web.pop("password_hash", ""))   # Hash nie ausliefern
            mq = cfg.get("MQTT", {})
            mq["password_set"] = bool(mq.pop("password", ""))       # MQTT-Passwort nie ausliefern
            ht = cfg.get("HTTP", {})
            ht["password_set"] = bool(ht.pop("password", ""))       # HTTP-Passwort nie ausliefern
            ht["token_set"] = bool(ht.pop("token", ""))             # HTTP-Token nie ausliefern
            self._send(200, json.dumps(cfg))
        elif self.path == "/api/status":
            self._send(200, json.dumps({"driver": driver_status(),
                                        "version": read_version()}))
        elif self.path == "/api/live":
            self._send(200, json.dumps(read_status()))
        elif self.path == "/api/log":
            self._send(200, read_log(), "text/plain; charset=utf-8")
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        if not self._authorized():
            return
        if not self._csrf_ok():
            self._send(403, json.dumps({"error": "CSRF-Schutz: ungueltige Anfrage"}))
            return
        try:
            if self.path == "/api/scan":
                b = self._json_body()
                transport = (b.get("transport") or "mqtt").strip().lower()
                if transport == "http":
                    cur_http = read_config().get("HTTP", {})
                    token = b.get("token") or cur_http.get("token", "")
                    pw = b.get("password") or cur_http.get("password", "")
                    res = scan_openwb_http(
                        b.get("host"), b.get("scheme", "http"), b.get("port", ""),
                        b.get("path", "/openWB/simpleAPI/simpleapi.php"),
                        b.get("auth_mode", "none"), token,
                        b.get("username", ""), pw,
                        b.get("verify_tls", True))
                else:
                    cur_mqtt = read_config().get("MQTT", {})
                    user = b.get("username") or cur_mqtt.get("username", "")
                    pw = b.get("password") or cur_mqtt.get("password", "")
                    res = scan_openwb(b.get("broker_address"), b.get("broker_port", 1883),
                                      user, pw, b.get("mqtt_root", "openWB"),
                                      tls=bool(b.get("tls")),
                                      tls_insecure=bool(b.get("tls_insecure")))
                self._send(200, json.dumps(res))
            elif self.path == "/api/save":
                data = self._json_body()
                cur = read_config()
                # Merge: bestehende Config als Basis, nur gelieferte Felder ueberschreiben
                # -> per SSH gepflegte Werte (tls_enabled, timeout, ...) bleiben erhalten
                merged = {sec: dict(cur.get(sec, {}))
                          for sec in ("DEFAULT", "WALLBOX", "CONTROL", "WEB", "MQTT",
                                      "SOURCE", "HTTP")}
                for sec in ("DEFAULT", "WALLBOX", "CONTROL", "MQTT", "SOURCE", "HTTP"):
                    for k, v in (data.get(sec) or {}).items():
                        merged[sec][k] = v

                # WEB: Passwort-Hash-Logik (nur bei neuem Passwort aendern)
                cur_web = cur.get("WEB", {})
                web_in = data.get("WEB", {})
                if web_in.get("disable"):
                    new_hash = ""
                elif web_in.get("new_password"):
                    new_hash = hash_pw(web_in["new_password"])
                else:
                    new_hash = cur_web.get("password_hash", "")
                merged["WEB"]["username"] = (web_in.get("username")
                                             or cur_web.get("username") or "admin").strip()
                merged["WEB"]["password_hash"] = new_hash
                merged["WEB"].pop("protected", None)

                # MQTT-Passwort: leeres Feld = unveraendert (wird nie ans UI geliefert)
                if not (merged["MQTT"].get("password") or "").strip():
                    merged["MQTT"]["password"] = cur.get("MQTT", {}).get("password", "")
                merged["MQTT"].pop("password_set", None)

                # HTTP-Passwort/Token: leeres Feld = unveraendert (werden nie ans UI geliefert)
                if not (merged["HTTP"].get("password") or "").strip():
                    merged["HTTP"]["password"] = cur.get("HTTP", {}).get("password", "")
                if not (merged["HTTP"].get("token") or "").strip():
                    merged["HTTP"]["token"] = cur.get("HTTP", {}).get("token", "")
                merged["HTTP"].pop("password_set", None)
                merged["HTTP"].pop("token_set", None)

                write_config(merged)
                ok, msg = restart_driver()
                if new_hash and not cur_web.get("password_hash"):
                    msg += " Passwortschutz aktiv – bitte Seite neu laden und anmelden."
                self._send(200, json.dumps({"ok": ok, "message": msg}))
            elif self.path == "/api/restart":
                ok, msg = restart_driver()
                self._send(200, json.dumps({"ok": ok, "message": msg}))
            else:
                self._send(404, json.dumps({"error": "not found"}))
        except Exception as e:  # noqa: BLE001
            self._send(500, json.dumps({"error": str(e)}))


# --------------------------------------------------------------------------
# HTML (inline, theme-aware, alle Grafiken als SVG eingebettet)
# --------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>openWB 2.x - Venus OS</title>
<style>
  :root{
    --bg:#eef1f5; --card:#ffffff; --fg:#1c2430; --muted:#5b6774;
    --border:#e2e7ee; --accent:#1f6fb2; --accent2:#3aa93c;
    --accent-fg:#fff; --ok:#1a9e5f; --err:#d64545; --chip:#eef2f7;
    --shadow:0 6px 22px rgba(20,40,70,.08); --radius:14px;
    --owb:#3aa93c; --vic:#1f6fb2;
  }
  @media (prefers-color-scheme: dark){
    :root{ --bg:#0f141a; --card:#1a2029; --fg:#e6ebf1; --muted:#93a1b0;
      --border:#28313d; --accent:#4a90e2; --chip:#232b35;
      --shadow:0 6px 24px rgba(0,0,0,.35); --owb:#49c24b; --vic:#4a90e2; }
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);
    font:15px/1.55 -apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif}
  .wrap{max-width:840px;margin:0 auto;padding:0 16px 72px}

  /* ---------- Hero ---------- */
  .hero{margin:22px 0 8px;border-radius:var(--radius);overflow:hidden;
    box-shadow:var(--shadow);
    background:linear-gradient(120deg,var(--owb) 0%,#2f8f77 48%,var(--vic) 100%)}
  .hero .inner{padding:26px 24px 22px;color:#fff;text-align:center;
    background:rgba(6,20,32,.10)}
  .hero h1{margin:14px 0 2px;font-size:23px;font-weight:700;letter-spacing:.2px}
  .hero p{margin:0;opacity:.92;font-size:14px}
  .flow{width:100%;max-width:460px;height:110px;display:block;margin:0 auto}
  .brands{display:flex;justify-content:center;gap:10px;margin-top:14px;flex-wrap:wrap}
  .badge{display:inline-flex;align-items:center;gap:8px;background:rgba(255,255,255,.16);
    border:1px solid rgba(255,255,255,.28);padding:6px 12px;border-radius:999px;
    font-size:13px;font-weight:600;color:#fff;backdrop-filter:blur(2px)}
  .badge svg{display:block}

  /* ---------- Message ---------- */
  #msg{padding:11px 15px;border-radius:10px;margin:16px 0 4px;display:none;font-size:14px}
  .m-ok{background:rgba(26,158,95,.15);color:var(--ok)}
  .m-err{background:rgba(214,69,69,.15);color:var(--err)}
  .m-info{background:rgba(31,111,178,.14);color:var(--accent)}

  /* ---------- Cards ---------- */
  .card{background:var(--card);border:1px solid var(--border);border-radius:var(--radius);
    padding:20px 22px;margin-top:18px;box-shadow:var(--shadow)}
  .card h2{font-size:16px;margin:0 0 4px;display:flex;align-items:center;gap:11px}
  .card .hint{color:var(--muted);font-size:13px;margin:0 0 8px 39px}
  .ico{width:28px;height:28px;border-radius:8px;display:inline-flex;
    align-items:center;justify-content:center;flex:0 0 28px}
  .ico.g{background:rgba(58,169,60,.15);color:var(--owb)}
  .ico.b{background:rgba(31,111,178,.15);color:var(--vic)}
  .ico.o{background:rgba(217,138,0,.16);color:#d98a00}

  label{display:block;font-size:12.5px;color:var(--muted);margin:12px 0 5px;font-weight:500}
  input,select{width:100%;padding:10px 12px;border:1px solid var(--border);
    border-radius:9px;background:var(--bg);color:var(--fg);font-size:14px;transition:border-color .15s}
  input:focus,select:focus{outline:none;border-color:var(--accent);
    box-shadow:0 0 0 3px rgba(31,111,178,.15)}
  .row{display:flex;gap:14px;flex-wrap:wrap}
  .row>div{flex:1;min-width:150px}
  .switch{display:flex;align-items:center;gap:11px;margin:6px 0 2px}
  .switch input{width:20px;height:20px;accent-color:var(--accent2)}
  .switch label{margin:0;color:var(--fg);font-size:14px;font-weight:500}

  button{cursor:pointer;border:none;border-radius:10px;padding:11px 18px;
    font-size:14px;font-weight:600;transition:transform .05s,filter .15s}
  button:active{transform:translateY(1px)}
  .primary{background:linear-gradient(120deg,var(--accent2),var(--accent));color:#fff;
    box-shadow:0 4px 14px rgba(31,111,178,.28)}
  .primary:hover{filter:brightness(1.05)}
  .ghost{background:var(--chip);color:var(--fg)}
  .ghost:hover{filter:brightness(.97)}
  .bar{display:flex;gap:10px;flex-wrap:wrap;margin-top:20px}
  .note{font-size:13px;color:var(--muted);margin-top:10px}
  code{background:var(--chip);padding:1px 6px;border-radius:5px;font-size:12.5px}

  .cp{border:1px solid var(--border);border-radius:10px;padding:11px 13px;margin-top:9px;
    cursor:pointer;display:flex;justify-content:space-between;gap:10px;transition:.12s}
  .cp:hover{border-color:var(--accent);transform:translateY(-1px)}
  .cp.sel{border-color:var(--accent2);background:rgba(58,169,60,.08)}
  .cp small{color:var(--muted)}
  .status{font-size:12.5px;color:var(--muted);margin-top:12px;text-align:center}
  .foot{text-align:center;color:var(--muted);font-size:12px;margin-top:26px}
  .foot b{color:var(--fg)}

  /* Live-Status */
  .lp{border:1px solid var(--border);border-radius:10px;padding:12px 14px;margin-top:10px}
  .lp .lphead{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}
  .lp .lpname{font-weight:600}
  .pill{font-size:11.5px;font-weight:700;padding:3px 9px;border-radius:999px}
  .p-charging{background:rgba(58,169,60,.16);color:var(--accent2)}
  .p-connected{background:rgba(31,111,178,.16);color:var(--accent)}
  .p-idle{background:var(--chip);color:var(--muted)}
  .metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(90px,1fr));gap:10px}
  .metric{background:var(--bg);border-radius:9px;padding:9px 11px}
  .metric .v{font-size:18px;font-weight:700;line-height:1.1}
  .metric .k{font-size:11px;color:var(--muted);margin-top:2px}
  .stale{color:var(--err);font-size:12px;margin-top:8px}
  .logbox{background:#0d1117;color:#c8d2dc;border-radius:9px;padding:12px;
    font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
    max-height:320px;overflow:auto;white-space:pre-wrap;margin-top:10px}
</style>
</head>
<body>
<div class="wrap">

  <div class="hero"><div class="inner">
    <svg class="flow" viewBox="0 0 460 110" xmlns="http://www.w3.org/2000/svg" aria-label="openWB zu Venus OS">
      <!-- openWB Wallbox -->
      <g transform="translate(40,18)">
        <rect x="0" y="0" width="58" height="80" rx="10" fill="#ffffff" opacity=".95"/>
        <rect x="10" y="10" width="38" height="26" rx="4" fill="#2f7d33"/>
        <circle cx="29" cy="23" r="7" fill="none" stroke="#eaffea" stroke-width="2.5"/>
        <rect x="14" y="46" width="30" height="6" rx="3" fill="#3aa93c"/>
        <rect x="14" y="57" width="22" height="6" rx="3" fill="#cfe9d0"/>
        <path d="M44 68 q12 0 12 12" fill="none" stroke="#3aa93c" stroke-width="3"/>
        <circle cx="56" cy="82" r="4" fill="#3aa93c"/>
      </g>
      <!-- Flusslinie mit wandernden Energie-Punkten -->
      <line x1="112" y1="58" x2="348" y2="58" stroke="#ffffff" stroke-opacity=".55" stroke-width="3" stroke-dasharray="2 8" stroke-linecap="round"/>
      <g fill="#ffffff">
        <circle r="4" cx="118" cy="58" opacity="0"><animate attributeName="cx" values="118;344" dur="2.2s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;1;1;0" dur="2.2s" repeatCount="indefinite"/></circle>
        <circle r="4" cx="118" cy="58" opacity="0"><animate attributeName="cx" values="118;344" dur="2.2s" begin="0.73s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;1;1;0" dur="2.2s" begin="0.73s" repeatCount="indefinite"/></circle>
        <circle r="4" cx="118" cy="58" opacity="0"><animate attributeName="cx" values="118;344" dur="2.2s" begin="1.46s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;1;1;0" dur="2.2s" begin="1.46s" repeatCount="indefinite"/></circle>
      </g>
      <!-- Venus / Victron Energiespeicher -->
      <g transform="translate(360,20)">
        <rect x="0" y="6" width="60" height="70" rx="9" fill="#ffffff" opacity=".95"/>
        <rect x="22" y="0" width="16" height="9" rx="3" fill="#ffffff" opacity=".95"/>
        <path d="M33 16 L20 44 L30 44 L26 64 L42 34 L31 34 Z" fill="#1f6fb2"/>
      </g>
    </svg>
    <h1>openWB&nbsp;2.x&nbsp; &rarr; &nbsp;Venus&nbsp;OS</h1>
    <p>MQTT-Br&uuml;cke &amp; Konfiguration &middot; <code style="color:#fff;background:rgba(255,255,255,.18)">dbus-openwb2</code></p>
    <div class="brands">
      <span class="badge">
        <svg width="16" height="16" viewBox="0 0 16 16"><circle cx="8" cy="8" r="7" fill="#3aa93c"/><path d="M9 3 L5 9 H8 L7 13 L11 6 H8 Z" fill="#fff"/></svg>
        openWB
      </span>
      <span class="badge">
        <svg width="16" height="16" viewBox="0 0 16 16"><rect x="1" y="1" width="14" height="14" rx="3" fill="#1f6fb2"/><path d="M8 3 L4 9 H7 L6.5 13 L11 7 H8 Z" fill="#fff"/></svg>
        Victron&nbsp;Energy
      </span>
    </div>
  </div></div>

  <div id="msg"></div>

  <div class="card" id="livecard" style="display:none">
    <h2><span class="ico g">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>
    </span>Live-Status</h2>
    <div id="live"></div>
  </div>

  <div class="card">
    <h2><span class="ico g">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20V6a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v14"/><path d="M2 20h14"/><path d="M14 9h2a2 2 0 0 1 2 2v5a1.5 1.5 0 0 0 3 0V9l-3-3"/></svg>
    </span>1 &middot; Verbindung zur openWB</h2>
    <div class="row">
      <div><label>Datenquelle (Transport)</label>
        <select id="transport" onchange="transportChanged()">
          <option value="mqtt">MQTT (Standard, empfohlen)</option>
          <option value="http">HTTP-SimpleAPI (langsamer Fallback)</option>
        </select></div>
    </div>

    <div id="mqttfields">
      <p class="hint">MQTT-Broker der openWB: Port <b>1883</b> ohne Benutzerverwaltung,
        Port <b>8883 mit TLS</b> bei aktiver openWB-Benutzerverwaltung.</p>
      <div class="row">
        <div><label>openWB IP / Hostname</label>
          <input id="broker_address" placeholder="192.168.1.50"></div>
        <div><label>MQTT-Port</label><input id="broker_port" value="1883"></div>
        <div><label>Root-Topic</label><input id="mqtt_root" value="openWB"></div>
      </div>
      <div class="row">
        <div><label>Benutzer (optional)</label><input id="username"></div>
        <div><label>Passwort (optional)</label><input id="password" type="password"></div>
      </div>
      <div class="switch">
        <input type="checkbox" id="mqtt_tls" onchange="tlsChanged()">
        <label for="mqtt_tls">TLS verwenden (Port 8883)</label>
      </div>
      <div class="switch" id="mqtt_tls_insecure_row" style="display:none">
        <input type="checkbox" id="mqtt_tls_insecure">
        <label for="mqtt_tls_insecure">Zertifikat nicht prüfen (nötig beim selbstsignierten Zertifikat der openWB)</label>
      </div>
      <p class="note">Nutzt die stabile <b>openWB-SimpleAPI</b> (<code>openWB/simpleAPI/…</code>) –
        in aktuellen openWB-2-Versionen immer aktiv. <b>Ohne</b> Benutzerverwaltung: Port 1883,
        keine Zugangsdaten. <b>Mit</b> openWB-Benutzerverwaltung ist Port 1883 geschlossen:
        Port <b>8883</b>, <b>TLS</b> an, „Zertifikat nicht prüfen" an, dazu openWB-Benutzer und
        Passwort. Für die <b>Steuerung</b> über MQTT braucht dieser Benutzer in der openWB die
        Rolle mit Vollzugriff.</p>
    </div>

    <div id="httpfields" style="display:none">
      <p class="hint">HTTP-SimpleAPI der openWB – <b>langsamer Fallback</b>: Die Werte werden
        nur alle 30 s abgefragt statt sofort gemeldet. Empfohlen bleibt MQTT. Bei aktiver
        openWB-Benutzerverwaltung leitet die openWB auf <b>https</b> um: Schema „https",
        Authentifizierung „Benutzer/Passwort", Zertifikatsprüfung aus.</p>
      <div class="row">
        <div><label>openWB IP / Hostname</label>
          <input id="http_host" placeholder="192.168.1.50"></div>
        <div><label>Schema</label>
          <select id="http_scheme"><option value="http">http</option><option value="https">https</option></select></div>
        <div><label>Port (leer = Standard)</label><input id="http_port" placeholder="80 / 443"></div>
      </div>
      <div class="row">
        <div style="flex:2 1 320px"><label>Pfad</label>
          <input id="http_path" value="/openWB/simpleAPI/simpleapi.php"></div>
        <div><label>Authentifizierung</label>
          <select id="http_auth_mode" onchange="transportChanged()">
            <option value="none">keine</option>
            <option value="userpass">Benutzer/Passwort</option>
            <option value="token">Bearer-Token (nur ältere openWB)</option>
          </select></div>
      </div>
      <div class="row" id="http_userpass">
        <div><label>Benutzer</label><input id="http_username"></div>
        <div><label>Passwort</label><input id="http_password" type="password"></div>
      </div>
      <div class="row" id="http_tokenrow" style="display:none">
        <div><label>Bearer-Token</label><input id="http_token" type="password"></div>
      </div>
      <div class="switch">
        <input type="checkbox" id="http_verify_tls" checked>
        <label for="http_verify_tls">TLS-Zertifikat prüfen (bei selbstsigniertem Zertifikat deaktivieren)</label>
      </div>
    </div>

    <div class="bar"><button class="ghost" onclick="scan()">&#128246;&nbsp; openWB scannen</button></div>
    <div id="scanresult"></div>
  </div>

  <div class="card">
    <h2><span class="ico b">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 3v4M6 3v4"/><rect x="4" y="7" width="16" height="14" rx="2"/><path d="M13 11l-3 4h4l-3 4"/></svg>
    </span>2 &middot; Ladepunkt &amp; Anzeige</h2>
    <div class="row">
      <div><label>Ladepunkt-ID(s) (mehrere kommagetrennt: 1,2)</label>
        <input id="chargepoint_id" value="1" oninput="cpChanged()"></div>
      <div><label>Ger&auml;tename (in Venus)</label><input id="device_name" value="openWB"></div>
    </div>
    <div class="row">
      <div><label>VRM-Instanz (Basis)</label>
        <input id="device_instance" value="53" oninput="cpMap()"></div>
      <div><label>Max. Strom (A)</label><input id="max_current" value="16"></div>
      <div><label>Position</label>
        <select id="position" title="Elektrische Position der Wallbox im Victron-System (nur fürs Energiefluss-Diagramm)">
          <option value="1">AC-Eingang 1</option>
          <option value="2">AC-Eingang 2</option>
          <option value="0">AC-Ausgang</option>
        </select></div>
    </div>
    <p class="note" id="cpmap">&nbsp;</p>
    <p class="note"><b>Position</b> = wo die Wallbox <b>elektrisch</b> im Victron-System
      sitzt (nur fürs Energiefluss-Diagramm) – <b>nicht</b> die Anzahl der Ladepunkte.
      Die meisten openWB-Anlagen hängen am Netzanschluss/der Hausverteilung →
      <b>AC-Eingang 1</b> (Standard). „AC-Ausgang" nur wählen, wenn die Wallbox
      hinter dem Wechselrichter/Multiplus hängt, „AC-Eingang 2" nur bei einem zweiten
      AC-Eingang. Der Wert beeinflusst nur die Darstellung, nicht die Messwerte.</p>
    <p class="note">Mehrere Ladepunkte? Einfach alle IDs kommagetrennt eintragen
      (oder oben im Scan mehrere anklicken) – <b>ein einziges Speichern genügt</b>,
      kein Hinzufügen nacheinander. Jeder Ladepunkt wird als eigene
      Venus-Ladestation angelegt und bekommt <b>automatisch</b> eine eigene,
      fortlaufende VRM-Instanz ab der Basis-Zahl – hier nur die Basis eintragen,
      <b>nicht</b> pro Ladepunkt eine eigene.</p>
  </div>

  <div class="card">
    <h2><span class="ico o">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>
    </span>3 &middot; Steuerung (optional)</h2>
    <div class="switch">
      <input type="checkbox" id="control_enabled">
      <label for="control_enabled">Steuerung aus Venus OS erlauben (Start/Stop, Ladestrom, Modus)</label>
    </div>
    <p class="note">Bei aktiver Steuerung setzt Venus in der openWB über die SimpleAPI
      den Lademodus (<code>Sofortladen</code> / <code>Stop</code> / <code>PV</code>)
      und den Ladestrom. Kein <code>charge_template</code>-Handling nötig.</p>
    <div class="row">
      <div><label>Log-Level</label>
        <select id="logging">
          <option>WARNING</option><option>INFO</option>
          <option>DEBUG</option><option>ERROR</option></select></div>
    </div>
  </div>

  <div class="card">
    <h2><span class="ico b">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
    </span>4 &middot; Sicherheit (Web-Zugang)</h2>
    <p class="hint" id="secstate">&nbsp;</p>
    <div class="row">
      <div><label>Benutzername</label><input id="web_username" value="admin"></div>
      <div><label>Neues Passwort (leer = unver&auml;ndert)</label>
        <input id="web_new_password" type="password" placeholder="&bull;&bull;&bull;&bull;&bull;&bull;"></div>
    </div>
    <div class="switch">
      <input type="checkbox" id="web_disable">
      <label for="web_disable">Passwortschutz deaktivieren</label>
    </div>
    <p class="note">Sch&uuml;tzt dieses Web-Interface per Login (HTTP Basic Auth).
      Das Passwort wird nur als gesalzener Hash (PBKDF2) gespeichert; nach 5 Fehlversuchen
      ist die Anmeldung von dieser Adresse 60 s gesperrt.
      Passwort vergessen? Per SSH in <code>config.ini</code> unter
      <code>[WEB] password_hash</code> leeren.</p>
  </div>

  <div class="bar">
    <button class="primary" onclick="save()">&#128190;&nbsp; Speichern &amp; Treiber neu starten</button>
    <button class="ghost" onclick="restart()">&#8635;&nbsp; Nur neu starten</button>
  </div>
  <div class="status" id="drvstatus"></div>

  <div class="card">
    <h2><span class="ico o">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 17l6-6-6-6"/><line x1="12" y1="19" x2="20" y2="19"/></svg>
    </span>Treiber-Log</h2>
    <div class="bar" style="margin-top:4px">
      <button class="ghost" onclick="loadLog()">Log laden</button>
      <button class="ghost" onclick="$('logbox').textContent=''">Leeren</button>
    </div>
    <pre id="logbox" class="logbox"></pre>
  </div>

  <div class="foot">
    <b>dbus-openwb2</b> <span id="ver"></span>&middot; openWB 2.x als <code>com.victronenergy.evcharger</code> in Venus OS<br>
    Marken &amp; Logos geh&ouml;ren ihren jeweiligen Eigent&uuml;mern.
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
// HTML-Escape gegen XSS aus untrusted MQTT-Payloads / config-Werten
function esc(s){ return String(s==null?"":s).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
// POST mit JSON-Content-Type + eigenem Header (erzwingt CORS-Preflight -> CSRF-Schutz)
async function postJSON(url, body){
  const r = await fetch(url, {method:"POST",
    headers:{"Content-Type":"application/json","X-Requested-With":"dbus-openwb2"},
    body: JSON.stringify(body||{})});
  return r.json();
}
const FIELDS = {
  MQTT: ["broker_address","broker_port","mqtt_root","username"],
  WALLBOX: ["chargepoint_id","max_current","position"],
};
function msg(text, cls){ const m=$("msg"); m.textContent=text;
  m.className=cls; m.style.display="block"; window.scrollTo({top:0,behavior:"smooth"}); }

async function load(){
  const c = await (await fetch("/api/config")).json();
  const g=(s,k,d)=>((c[s]||{})[k]!==undefined?c[s][k]:d);
  for(const k of FIELDS.MQTT) $(k).value=g("MQTT",k,"");
  for(const k of FIELDS.WALLBOX) $(k).value=g("WALLBOX",k,"");
  $("device_name").value=g("DEFAULT","device_name","openWB");
  $("device_instance").value=g("DEFAULT","device_instance","53");
  $("logging").value=g("DEFAULT","logging","WARNING");
  $("control_enabled").checked=g("CONTROL","enabled","0")==="1";
  $("web_username").value=g("WEB","username","admin");
  // MQTT-Passwort wird nie ausgeliefert -> nur Platzhalter, leer = unveraendert
  $("password").value="";
  $("password").placeholder = g("MQTT","password_set",false)
    ? "•••••• (gesetzt · leer = unverändert)" : "";
  const prot=g("WEB","protected",false);
  $("secstate").textContent = prot
    ? "🔒 Passwortschutz ist aktiv."
    : "🔓 Kein Passwortschutz – Interface ist im Netzwerk offen zugänglich.";
  $("secstate").style.color = prot ? "var(--ok)" : "var(--muted)";
  if($("broker_address").value==="IP_ADDR_OR_FQDN") $("broker_address").value="";
  $("mqtt_tls").checked=g("MQTT","tls_enabled","0")==="1";
  $("mqtt_tls_insecure").checked=g("MQTT","tls_insecure","0")==="1";
  tlsChanged(true);
  // HTTP-Transport laden
  $("transport").value=g("SOURCE","transport","mqtt");
  $("http_host").value=g("HTTP","host","");
  $("http_scheme").value=g("HTTP","scheme","http");
  $("http_port").value=g("HTTP","port","");
  $("http_path").value=g("HTTP","path","/openWB/simpleAPI/simpleapi.php");
  $("http_auth_mode").value=g("HTTP","auth_mode","none");
  $("http_username").value=g("HTTP","username","");
  $("http_verify_tls").checked=g("HTTP","verify_tls","1")==="1";
  $("http_password").value=""; $("http_token").value="";
  $("http_password").placeholder=g("HTTP","password_set",false)?"•••••• (gesetzt · leer = unverändert)":"";
  $("http_token").placeholder=g("HTTP","token_set",false)?"•••••• (gesetzt · leer = unverändert)":"";
  transportChanged();
  cpMap();  // VRM-Instanz-Vorschau initial anzeigen
  status();
}
// MQTT-/HTTP-Felder je nach Transport ein-/ausblenden
function transportChanged(){
  const http = $("transport").value==="http";
  $("mqttfields").style.display = http ? "none" : "block";
  $("httpfields").style.display = http ? "block" : "none";
  const mode = $("http_auth_mode").value;
  $("http_userpass").style.display = (mode==="userpass") ? "flex" : "none";
  $("http_tokenrow").style.display = (mode==="token") ? "flex" : "none";
}
// Zusatzoption nur bei aktivem TLS zeigen; beim Einschalten sinnvoll vorbelegen
function tlsChanged(initial){
  const on = $("mqtt_tls").checked;
  $("mqtt_tls_insecure_row").style.display = on ? "flex" : "none";
  if(initial===true) return;
  if(on){ $("mqtt_tls_insecure").checked = true;
          if($("broker_port").value==="1883") $("broker_port").value="8883"; }
  else if($("broker_port").value==="8883") $("broker_port").value="1883";
}
function collect(){
  // Nur Felder senden, die das UI wirklich steuert. Alles andere (timeout,
  // nominal_voltage, port, MQTT-/HTTP-Passwort) bleibt serverseitig erhalten.
  return {
    DEFAULT:{logging:$("logging").value, device_name:$("device_name").value,
      device_instance:$("device_instance").value},
    WALLBOX:{chargepoint_id:$("chargepoint_id").value,
      max_current:$("max_current").value, position:$("position").value},
    CONTROL:{enabled:$("control_enabled").checked?"1":"0"},
    WEB:{username:$("web_username").value,
      new_password:$("web_new_password").value, disable:$("web_disable").checked},
    MQTT:{broker_address:$("broker_address").value, broker_port:$("broker_port").value,
      username:$("username").value, password:$("password").value,
      mqtt_root:$("mqtt_root").value,
      tls_enabled:$("mqtt_tls").checked?"1":"0",
      tls_insecure:$("mqtt_tls_insecure").checked?"1":"0"},
    SOURCE:{transport:$("transport").value},
    HTTP:{host:$("http_host").value, scheme:$("http_scheme").value,
      port:$("http_port").value, path:$("http_path").value,
      auth_mode:$("http_auth_mode").value, username:$("http_username").value,
      password:$("http_password").value, token:$("http_token").value,
      verify_tls:$("http_verify_tls").checked?"1":"0"},
  };
}
async function scan(){
  const http = $("transport").value==="http";
  msg(http?"Scanne openWB per HTTP ...":"Scanne openWB (ca. 4 s) ...","m-info");
  const body = http
    ? {transport:"http", host:$("http_host").value, scheme:$("http_scheme").value,
       port:$("http_port").value, path:$("http_path").value,
       auth_mode:$("http_auth_mode").value, username:$("http_username").value,
       password:$("http_password").value, token:$("http_token").value,
       verify_tls:$("http_verify_tls").checked}
    : {transport:"mqtt", broker_address:$("broker_address").value,
       broker_port:$("broker_port").value, username:$("username").value,
       password:$("password").value, mqtt_root:$("mqtt_root").value,
       tls:$("mqtt_tls").checked, tls_insecure:$("mqtt_tls_insecure").checked};
  try{
    const r = await postJSON("/api/scan", body);
    if(!r.ok){ msg("Scan fehlgeschlagen: "+(r.error||"?"),"m-err");
      $("scanresult").innerHTML=""; return; }
    const isTrue = v => (v==="1"||v==="true"||v===true);
    const cps=r.chargepoints; const ids=Object.keys(cps).sort();
    let h="<p class='note'>Gefundene Ladepunkte (mehrere anklickbar &ndash; jeder wird ein eigener Ladepunkt):</p>";
    for(const id of ids){ const d=cps[id];
      const plug=isTrue(d.plug_state)?"eingesteckt":"frei";
      const chg=isTrue(d.charge_state)?"lädt":"steht";
      const soc = (d.soc!==null&&d.soc!==undefined)?`${Math.round(Number(d.soc)||0)} %`:"kein SoC";
      const pw = Number(d.power)||0, cur = Number(d.evse_current)||0;
      const nm = d.name ? ` <small style="color:var(--muted)">· ${esc(d.name)}</small>` : "";
      h+=`<div class="cp" data-id="${esc(id)}">
        <div><b>Ladepunkt ${esc(id)}</b>${nm}<br>
        <small>${pw} W &middot; ${plug} &middot; ${chg} &middot; Soll ${cur} A &middot; SoC: ${soc}</small></div>
        <small>&rsaquo;</small></div>`; }
    $("scanresult").innerHTML=h;
    $("scanresult").querySelectorAll(".cp").forEach(el =>
      el.addEventListener("click", () => pick(el.dataset.id)));
    syncSel();  // bereits konfigurierte Ladepunkte markieren
    msg("Scan ok: "+ids.length+" Ladepunkt(e) gefunden.","m-ok");
  }catch(e){ msg("Scan-Fehler: "+e,"m-err"); }
}
// Ladepunkt-Liste aus dem Feld lesen / zurueckschreiben (eindeutig, numerisch sortiert)
function cpList(){ return $("chargepoint_id").value.split(",").map(s=>s.trim()).filter(Boolean); }
function setCpList(arr){
  const seen=[]; for(const x of arr){ if(!seen.includes(x)) seen.push(x); }
  seen.sort((a,b)=>(Number(a)||0)-(Number(b)||0));
  $("chargepoint_id").value=seen.join(",");
  cpChanged();
}
// Klick auf einen gescannten Ladepunkt: in die Liste aufnehmen / wieder entfernen
function pick(id){
  const list=cpList(); const i=list.indexOf(String(id));
  if(i>=0){ list.splice(i,1); msg("Ladepunkt "+id+" entfernt.","m-info"); }
  else    { list.push(String(id)); msg("Ladepunkt "+id+" übernommen.","m-info"); }
  setCpList(list);
}
// Scan-Kacheln passend zur aktuellen Liste markieren
function syncSel(){
  const list=cpList();
  document.querySelectorAll("#scanresult .cp").forEach(el=>
    el.classList.toggle("sel", list.includes(el.dataset.id)));
}
// Reagiert auf jede Aenderung der Ladepunkt-Liste (Tippen oder Klick)
function cpChanged(){ syncSel(); cpMap(); }
// Live-Vorschau: welcher Ladepunkt bekommt welche VRM-Instanz?
function cpMap(){
  const el=$("cpmap"); if(!el) return;
  const list=cpList(); const base=parseInt($("device_instance").value,10);
  if(!list.length || isNaN(base)){ el.innerHTML="&nbsp;"; return; }
  if(list.length===1){ el.textContent="1 Ladepunkt → VRM-Instanz "+base+"."; return; }
  const map=list.map((id,i)=>"LP"+id+" → "+(base+i));
  el.innerHTML="<b>"+list.length+" Ladepunkte</b> → VRM-Instanzen: "+esc(map.join(",  "))+".";
}
async function save(){
  msg("Speichere ...","m-info");
  const r = await postJSON("/api/save", collect());
  msg(r.message||"Gespeichert.", r.ok?"m-ok":"m-err"); setTimeout(status,1500);
}
async function restart(){
  const r = await postJSON("/api/restart", {});
  msg(r.message, r.ok?"m-ok":"m-err"); setTimeout(status,1500);
}
async function status(){
  try{ const r=await (await fetch("/api/status")).json();
    $("drvstatus").textContent="Treiber-Status: "+r.driver;
    if(r.version) $("ver").innerHTML="<b>"+esc(r.version)+"</b> &middot; ";
  }catch(e){}
}
function fmt(n){ return (n===null||n===undefined)?"–":n; }
async function pollLive(){
  try{
    const d = await (await fetch("/api/live")).json();
    const cps = d.chargepoints||[];
    if(!cps.length){ $("livecard").style.display="none"; return; }
    $("livecard").style.display="block";
    let h="";
    if(d.stale) h+="<div class='stale'>⚠ Live-Daten veraltet – Treiber getrennt?</div>";
    for(const c of cps){
      const cls = c.charging?"p-charging":(c.plugged?"p-connected":"p-idle");
      const soc = (c.soc!==null&&c.soc!==undefined)?`<div class="metric"><div class="v">${Math.round(Number(c.soc)||0)} %</div><div class="k">Fahrzeug-SoC</div></div>`:"";
      const sess = (c.session_kwh!==null&&c.session_kwh!==undefined)?`<div class="metric"><div class="v">${esc(c.session_kwh)}</div><div class="k">kWh Sitzung</div></div>`:"";
      h+=`<div class="lp">
        <div class="lphead"><span class="lpname">${esc(c.name)} <small style="color:var(--muted)">· LP ${esc(c.id)}</small></span>
          <span class="pill ${cls}">${esc(c.status)}</span></div>
        <div class="metrics">
          <div class="metric"><div class="v">${esc(fmt(c.power))} W</div><div class="k">Leistung</div></div>
          <div class="metric"><div class="v">${esc(fmt(c.set_current))} A</div><div class="k">Sollstrom</div></div>
          <div class="metric"><div class="v">${esc(fmt(c.phases))}</div><div class="k">Phasen</div></div>
          <div class="metric"><div class="v">${esc(fmt(c.energy_kwh))}</div><div class="k">kWh gesamt</div></div>
          ${sess}${soc}
        </div></div>`;
    }
    $("live").innerHTML=h;
  }catch(e){ /* Treiber evtl. aus */ }
}
async function loadLog(){
  $("logbox").textContent="lade …";
  try{ $("logbox").textContent = await (await fetch("/api/log")).text();
    $("logbox").scrollTop = $("logbox").scrollHeight; }
  catch(e){ $("logbox").textContent="Fehler: "+e; }
}
load();
pollLive(); setInterval(pollLive, 3000);
</script>
</body></html>
"""


def main():
    cfg = read_config()
    port = int(cfg.get("WEB", {}).get("port", "8088"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("dbus-openwb2 Web-Interface auf Port %d" % port)
    srv.serve_forever()


if __name__ == "__main__":
    main()
