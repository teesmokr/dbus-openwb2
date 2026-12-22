#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dbus-openwb2  --  Integriert eine openWB 2.x (software2) Wallbox als
com.victronenergy.evcharger in Venus OS.

- Liest die openWB-Daten ueber MQTT (Broker laeuft auf der openWB, Port 1883).
- Published sie auf den D-Bus, damit die Wallbox in der Venus-GUI und im VRM
  als Ladestation erscheint.
- Unterstuetzt mehrere Ladepunkte (ein evcharger-Service je Ladepunkt).
- Optionale Steuerung (Start/Stop, Ladestrom, Modus) zurueck in die openWB,
  abschaltbar per config.ini ([CONTROL] enabled = 0/1).
- Schreibt eine status.json fuer die Live-Anzeige im Web-Interface.

Konfiguration bequem ueber das mitgelieferte Web-Interface (webconfig.py).
"""

import os
import ssl
import sys
import json
import threading
import logging
import platform
import configparser
from time import time, sleep
from functools import partial

from gi.repository import GLib  # pyright: ignore[reportMissingImports]

HERE = os.path.dirname(os.path.realpath(__file__))

# paho-mqtt: System bevorzugen, sonst die gebuendelte Kopie unter ext/ nutzen
try:
    import paho.mqtt.client as mqtt
except ImportError:
    sys.path.insert(1, os.path.join(HERE, "ext", "paho-mqtt"))
    import paho.mqtt.client as mqtt

sys.path.insert(1, os.path.join(HERE, "ext", "velib_python"))
import dbus  # noqa: E402
from vedbus import VeDbusService  # noqa: E402
from openwb_logic import (ANY_MODE_TO_MODE, STATUS_TEXT, Session,  # noqa: E402
                          status_code, truthy)


def make_mqtt_client(client_id):
    """Erzeugt einen paho-Client kompatibel zu paho-mqtt 1.x und 2.x."""
    try:
        from paho.mqtt.enums import CallbackAPIVersion  # paho >= 2.0
        return mqtt.Client(CallbackAPIVersion.VERSION1, client_id=client_id)
    except ImportError:
        return mqtt.Client(client_id)


def _status_dir():
    """Verzeichnis fuer status.json — bevorzugt ein tmpfs (RAM), um eMMC-Flash zu schonen."""
    for base in ("/run", "/var/volatile/run", "/var/volatile", "/tmp"):
        if os.path.isdir(base):
            d = os.path.join(base, "dbus-openwb2")
            try:
                os.makedirs(d, exist_ok=True)
                return d
            except OSError:
                continue
    return HERE


# --------------------------------------------------------------------------
# Konfiguration laden
# --------------------------------------------------------------------------
CONFIG_FILE = os.path.join(HERE, "config.ini")
STATUS_FILE = os.path.join(_status_dir(), "status.json")


def _fatal(msg):
    print("ERROR: %s Neustart in 60 s." % msg)
    sleep(60)
    sys.exit(1)


def read_version():
    """Version aus der version-Datei (eine Quelle fuer Treiber, Web-Interface, Release)."""
    try:
        with open(os.path.join(HERE, "version")) as fh:
            return fh.read().strip().lstrip("v") or "?"
    except OSError:
        return "?"


VERSION = read_version()


def load_config():
    if not os.path.exists(CONFIG_FILE):
        _fatal("config.ini nicht gefunden. config.sample.ini kopieren oder das Web-Interface verwenden.")
    cfg = configparser.ConfigParser()
    try:
        cfg.read(CONFIG_FILE)
    except configparser.Error as e:
        _fatal("config.ini ist defekt (%s)." % e)
    transport = (cfg["SOURCE"].get("transport", "mqtt").strip().lower()
                 if cfg.has_section("SOURCE") else "mqtt")
    if transport == "http":
        # Beim HTTP-Transport wird kein MQTT-Broker gebraucht
        if not (cfg.has_section("HTTP") and cfg["HTTP"].get("host", "").strip()):
            _fatal("transport = http, aber [HTTP] host ist nicht gesetzt.")
    else:
        broker = cfg["MQTT"].get("broker_address", "") if cfg.has_section("MQTT") else ""
        if broker in ("", "IP_ADDR_OR_FQDN"):
            _fatal("Broker-Adresse ist noch nicht konfiguriert.")
    return cfg


config = load_config()

_levels = {"ERROR": logging.ERROR, "WARNING": logging.WARNING,
           "INFO": logging.INFO, "DEBUG": logging.DEBUG}
logging.basicConfig(
    level=_levels.get(config["DEFAULT"].get("logging", "WARNING"), logging.WARNING),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("dbus-openwb2")


# --------------------------------------------------------------------------
# Konfig-Werte
# --------------------------------------------------------------------------
try:
    _mqtt = config["MQTT"] if config.has_section("MQTT") else {}
    MQTT_ROOT      = _mqtt.get("mqtt_root", "openWB").rstrip("/")
    BROKER_ADDR    = _mqtt.get("broker_address", "")
    BROKER_PORT    = int(_mqtt.get("broker_port", "1883"))
    MQTT_USER      = _mqtt.get("username", "") or None
    MQTT_PASS      = _mqtt.get("password", "") or None
    TLS_ENABLED    = _mqtt.get("tls_enabled", "0") == "1"
    # Zertifikat nicht pruefen (openWB nutzt ein selbstsigniertes Zertifikat)
    TLS_INSECURE   = _mqtt.get("tls_insecure", "0") == "1"

    # Transport: 'mqtt' (Standard) oder 'http' (optionaler, langsamerer Fallback)
    TRANSPORT = (config["SOURCE"].get("transport", "mqtt").strip().lower()
                 if config.has_section("SOURCE") else "mqtt")
    if TRANSPORT not in ("mqtt", "http"):
        TRANSPORT = "mqtt"
    _http = config["HTTP"] if config.has_section("HTTP") else {}
    HTTP_HOST   = _http.get("host", "").strip()
    HTTP_SCHEME = _http.get("scheme", "http")
    HTTP_PORT   = _http.get("port", "")
    HTTP_PATH   = _http.get("path", "/openWB/simpleAPI/simpleapi.php")
    HTTP_AUTH   = _http.get("auth_mode", "none")
    HTTP_TOKEN  = _http.get("token", "")
    HTTP_USER   = _http.get("username", "")
    HTTP_PASS   = _http.get("password", "")
    HTTP_VERIFY = _http.get("verify_tls", "1") == "1"
    HTTP_POLL   = max(5, int(_http.get("poll_interval", "30") or 30))

    # Ladepunkt-IDs koennen als Liste angegeben werden: "1" oder "1,2"
    CP_IDS = [int(x) for x in str(config["WALLBOX"].get("chargepoint_id", "1")).replace(" ", "").split(",") if x]
    MAX_CURRENT    = int(config["WALLBOX"].get("max_current", "16"))
    POSITION       = int(config["WALLBOX"].get("position", "1"))
    NOM_VOLTAGE    = float(config["WALLBOX"].get("nominal_voltage", "230"))

    DEVICE_NAME    = config["DEFAULT"].get("device_name", "openWB")
    DEVICE_INST    = int(config["DEFAULT"].get("device_instance", "53"))
    TIMEOUT        = int(config["DEFAULT"].get("timeout", "60"))

    CONTROL_ENABLED = config["CONTROL"].get("enabled", "0") == "1" \
        if config.has_section("CONTROL") else False
except (ValueError, KeyError) as e:
    _fatal("config.ini enthaelt ungueltige Werte (%s)." % e)

if not CP_IDS:
    _fatal("Keine gueltige Ladepunkt-ID in [WALLBOX] chargepoint_id.")

if TRANSPORT == "http":
    CONN_STR = "openWB SimpleAPI HTTP %s" % HTTP_HOST
    # Der Watchdog darf beim Polling nicht kuerzer sein als einige Poll-Intervalle
    if TIMEOUT:
        TIMEOUT = max(TIMEOUT, 3 * HTTP_POLL + 30)
else:
    CONN_STR = "openWB SimpleAPI %s:%d" % (BROKER_ADDR, BROKER_PORT)

# formatting callbacks
_kwh = lambda p, v: "%.2f kWh" % v
_a   = lambda p, v: "%.1f A" % v
_w   = lambda p, v: "%.0f W" % v
_v   = lambda p, v: "%.1f V" % v
_hz  = lambda p, v: "%.1f Hz" % v
_pct = lambda p, v: "%.0f %%" % v
_s   = lambda p, v: "%d s" % v
_t   = lambda p, v: str(v)


# --------------------------------------------------------------------------
# Ein Ladepunkt = ein D-Bus evcharger-Service
# --------------------------------------------------------------------------
class ChargePoint:
    def __init__(self, cp_id, instance, name, client, http=None):
        self.id = cp_id
        self.instance = instance
        self.name = name
        self.client = client
        self.http = http

        self.power = 0.0
        self.imported = 0.0
        self.currents = [0.0, 0.0, 0.0]
        self.voltages = [NOM_VOLTAGE] * 3
        self.phases = 1
        self.evse_current = 0.0
        self.plug = 0
        self.charge = 0
        self.chargemode = "stop"
        self.soc = None
        # Ladesitzung seit Anstecken (Energie + reine Ladezeit), siehe openwb_logic
        self.session = Session()
        self.last_msg = 0.0

        self.topics = self._topics_simple(cp_id)
        self.svc = self._build_service()

    def _topics_simple(self, cp_id):
        # stabile openWB-SimpleAPI: openWB/simpleAPI/chargepoint/<id>/<param>
        b = "%s/simpleAPI/chargepoint/%d" % (MQTT_ROOT, cp_id)
        return {
            b + "/power":         self._t_power,
            b + "/imported":      self._t_imported,
            b + "/phases_in_use": self._t_phases,
            b + "/evse_current":  self._t_evse,
            b + "/plug_state":    self._t_plug,
            b + "/charge_state":  self._t_charge,
            b + "/soc":           self._t_soc_plain,
            b + "/chargemode":    self._t_chargemode_simple,
            b + "/currents/1":    partial(self._t_current_phase, 0),
            b + "/currents/2":    partial(self._t_current_phase, 1),
            b + "/currents/3":    partial(self._t_current_phase, 2),
            b + "/voltages/1":    partial(self._t_voltage_phase, 0),
            b + "/voltages/2":    partial(self._t_voltage_phase, 1),
            b + "/voltages/3":    partial(self._t_voltage_phase, 2),
        }

    # ---- Service-Aufbau ----
    def _build_service(self):
        sn = "com.victronenergy.evcharger.openwb2_%d" % self.instance
        # Eigene (private) D-Bus-Verbindung je Ladepunkt: VeDbusService registriert
        # bei jedem Aufruf ein Root-Objekt auf "/". Ohne private=True liefert
        # dbus.SystemBus() dieselbe (gecachte) Verbindung fuer den ganzen Prozess
        # zurueck - beim zweiten/dritten Ladepunkt (mehrere chargepoint_id in der
        # Config) kollidiert das mit "Can't register the object-path handler for
        # '/': there is already a handler" und der Dienst crasht in einer Schleife.
        bus = dbus.SessionBus(private=True) if "DBUS_SESSION_BUS_ADDRESS" in os.environ \
            else dbus.SystemBus(private=True)
        svc = VeDbusService(sn, bus=bus)
        svc.add_path("/Mgmt/ProcessName", __file__)
        svc.add_path("/Mgmt/ProcessVersion", VERSION + " auf Python " + platform.python_version())
        svc.add_path("/Mgmt/Connection", CONN_STR)
        svc.add_path("/DeviceInstance", self.instance)
        svc.add_path("/ProductId", 0xC024)
        svc.add_path("/ProductName", "openWB 2.x")
        svc.add_path("/CustomName", self.name, writeable=True)
        svc.add_path("/FirmwareVersion", VERSION)
        svc.add_path("/HardwareVersion", 2)
        svc.add_path("/Serial", "openwb2-cp%d" % self.id)
        svc.add_path("/Connected", 1)
        svc.add_path("/UpdateIndex", 0)
        svc.add_path("/Status", 0)

        cb = partial(_on_change, self)
        paths = {
            "/Ac/Power":          {"i": 0, "f": _w,   "w": False},
            "/Ac/L1/Power":       {"i": 0, "f": _w,   "w": False},
            "/Ac/L2/Power":       {"i": 0, "f": _w,   "w": False},
            "/Ac/L3/Power":       {"i": 0, "f": _w,   "w": False},
            "/Ac/Energy/Forward": {"i": 0, "f": _kwh, "w": False},
            "/Ac/Voltage":        {"i": 0, "f": _v,   "w": False},
            "/Current":           {"i": 0, "f": _a,   "w": False},
            "/ChargingTime":      {"i": 0, "f": _s,   "w": False},
            "/Session/Energy":    {"i": 0, "f": _kwh, "w": False},
            "/Session/Time":      {"i": 0, "f": _s,   "w": False},
            "/NrOfPhases":        {"i": 1, "f": _t,   "w": False},
            "/Soc":               {"i": 0, "f": _pct, "w": False},
            "/Position":          {"i": POSITION,    "f": _t, "w": True},
            "/MaxCurrent":        {"i": MAX_CURRENT, "f": _a, "w": True},
            "/SetCurrent":        {"i": 0, "f": _a,   "w": True},
            "/Mode":              {"i": 0, "f": _t,   "w": True},
            "/StartStop":         {"i": 0, "f": _t,   "w": True},
        }
        for path, s in paths.items():
            svc.add_path(path, s["i"], gettextcallback=s["f"], writeable=s["w"],
                         onchangecallback=(cb if s["w"] else None))
        return svc

    # ---- Message-Handler ----
    def handle(self, topic, payload):
        fn = self.topics.get(topic)
        if fn:
            self.last_msg = time()
            fn(payload)

    def _t_power(self, p):
        self.power = _f(p)
        self.svc["/Ac/Power"] = round(self.power, 1)
        self._phase_powers()

    def _t_imported(self, p):
        self.imported = _f(p)
        self.svc["/Ac/Energy/Forward"] = round(self.imported / 1000.0, 3)
        self._update_session()

    def _t_phases(self, p):
        self.phases = max(1, int(_f(p, 1)))
        self.svc["/NrOfPhases"] = self.phases

    def _t_evse(self, p):
        self.evse_current = _f(p)
        self.svc["/SetCurrent"] = round(self.evse_current, 1)

    def _t_plug(self, p):
        self.plug = 1 if truthy(p) else 0
        self._status()

    def _t_charge(self, p):
        self.charge = 1 if truthy(p) else 0
        self._status()

    def _t_soc_plain(self, p):
        # SimpleAPI liefert den SoC direkt als Zahl
        self.soc = _f(p)
        self.svc["/Soc"] = round(self.soc, 0)

    def _t_chargemode_simple(self, p):
        # SimpleAPI liefert den Lesewert im internen Vokabular (z. B. "pv_charging")
        mode = p.decode("utf-8", "ignore").strip().lower()
        if mode:
            self.chargemode = mode
            self.svc["/Mode"] = ANY_MODE_TO_MODE.get(mode, 0)
            self._status()

    def _t_current_phase(self, idx, p):
        self.currents[idx] = _f(p)
        self.svc["/Current"] = round(max(self.currents), 1)
        self._phase_powers()

    def _t_voltage_phase(self, idx, p):
        self.voltages[idx] = _f(p)
        self.svc["/Ac/Voltage"] = round(sum(self.voltages) / 3.0, 1)

    # ---- HTTP-Transport: normalisiertes Dict (aus openwb_http.read_chargepoint) ----
    def update_from_http(self, d):
        if not d:
            return
        self.last_msg = time()
        if d.get("power") is not None:
            self.power = _f(d["power"])
            self.svc["/Ac/Power"] = round(self.power, 1)
        cur = d.get("currents")
        if isinstance(cur, (list, tuple)):
            for i in range(min(3, len(cur))):
                self.currents[i] = _f(cur[i])
            self.svc["/Current"] = round(max(self.currents), 1)
        volt = d.get("voltages")
        if isinstance(volt, (list, tuple)):
            for i in range(min(3, len(volt))):
                self.voltages[i] = _f(volt[i])
            self.svc["/Ac/Voltage"] = round(sum(self.voltages) / 3.0, 1)
        self._phase_powers()
        if d.get("imported") is not None:
            self.imported = _f(d["imported"])
            self.svc["/Ac/Energy/Forward"] = round(self.imported / 1000.0, 3)
        if d.get("phases_in_use") is not None:
            self.phases = max(1, int(_f(d["phases_in_use"], 1)))
            self.svc["/NrOfPhases"] = self.phases
        if d.get("evse_current") is not None:
            self.evse_current = _f(d["evse_current"])
            self.svc["/SetCurrent"] = round(self.evse_current, 1)
        if d.get("soc") is not None:
            self.soc = _f(d["soc"])
            self.svc["/Soc"] = round(self.soc, 0)
        if d.get("plug_state") is not None:
            self.plug = 1 if truthy(d["plug_state"]) else 0
        if d.get("charge_state") is not None:
            self.charge = 1 if truthy(d["charge_state"]) else 0
        if d.get("chargemode"):
            self.chargemode = str(d["chargemode"]).strip().lower()
            self.svc["/Mode"] = ANY_MODE_TO_MODE.get(self.chargemode, 0)
        self._status()

    def _phase_powers(self):
        pw = [self.currents[i] * self.voltages[i] for i in range(3)]
        self.svc["/Ac/L1/Power"] = round(pw[0], 1)
        self.svc["/Ac/L2/Power"] = round(pw[1], 1)
        self.svc["/Ac/L3/Power"] = round(pw[2], 1)

    def _status(self):
        self.svc["/Status"] = status_code(self.plug, self.charge, self.chargemode)
        self.svc["/StartStop"] = 1 if self.charge else 0
        self._update_session()

    def _update_session(self):
        """Speist /Session/Energy, /Session/Time und /ChargingTime.

        Die Venus-EVCS-Anzeige ("Ladezeit") liest /Session/Time (gui-v2), daher
        kommt dort die reine Ladezeit hinein. Nicht angesteckt -> None ("--").
        """
        kwh, secs = self.session.update(self.plug, self.charge, self.imported)
        self.svc["/Session/Energy"] = kwh
        self.svc["/Session/Time"] = secs
        self.svc["/ChargingTime"] = secs or 0

    def tick(self):
        idx = (self.svc["/UpdateIndex"] + 1) % 256
        self.svc["/UpdateIndex"] = idx
        self._update_session()

    def snapshot(self):
        st = STATUS_TEXT.get(self.svc["/Status"], "?")
        sess = self.svc["/Session/Energy"]
        return {
            "id": self.id, "instance": self.instance, "name": self.name,
            "power": round(self.power, 1),
            "energy_kwh": round(self.imported / 1000.0, 2),
            "session_kwh": round(sess, 2) if sess is not None else None,
            "set_current": round(self.evse_current, 1),
            "phases": self.phases, "soc": self.soc,
            "status": st, "charging": bool(self.charge),
            "plugged": bool(self.plug), "chargemode": self.chargemode,
            "age": round(time() - self.last_msg, 1) if self.last_msg else None,
        }

    # ---- Steuerung (Venus -> openWB) ueber die SimpleAPI-Set-Topics ----
    def _clamp_current(self, amp):
        return max(6, min(int(round(float(amp))), MAX_CURRENT))

    def cmd_startstop(self, value):
        self._set_chargemode("instant" if value == 1 else "stop")

    def cmd_mode(self, value):
        self._set_chargemode({0: "instant", 1: "pv", 2: "target"}.get(value, "instant"))

    def cmd_setcurrent(self, value):
        amp = self._clamp_current(value)
        if self.http is not None:
            self._http_async("chargecurrent = %s" % amp, self.http.set_current, self.id, amp)
        else:
            self._pub("%s/simpleAPI/set/chargepoint/%d/chargecurrent" % (MQTT_ROOT, self.id), str(amp))

    def _set_chargemode(self, mode):
        if self.http is not None:
            self._http_async("chargemode = %s" % mode, self.http.set_chargemode, self.id, mode)
        else:
            self._pub("%s/simpleAPI/set/chargepoint/%d/chargemode" % (MQTT_ROOT, self.id), mode)

    def _http_async(self, what, fn, *args):
        """HTTP-Befehl im eigenen Thread: eine Abfrage dauert bis zu einigen
        Sekunden und darf die D-Bus-Hauptschleife nicht anhalten."""
        def run():
            try:
                fn(*args)
                log.info("STEUERUNG LP%d -> HTTP %s", self.id, what)
            except Exception as e:  # noqa: BLE001
                log.error("STEUERUNG LP%d -> HTTP %s fehlgeschlagen: %s", self.id, what, e)
        threading.Thread(target=run, daemon=True).start()

    def _pub(self, topic, payload):
        self.client.publish(topic, payload, qos=0, retain=False)
        log.info("STEUERUNG LP%d -> %s = %s", self.id, topic, payload)


# --------------------------------------------------------------------------
# Hilfsfunktionen / globale MQTT-Callbacks
# --------------------------------------------------------------------------
def _f(payload, default=0.0):
    try:
        return float(payload)
    except (ValueError, TypeError):
        return default


chargepoints = {}   # cp_id -> ChargePoint
topic_index = {}    # topic -> ChargePoint
client = None
http = None         # OpenWBHttp-Instanz, wenn TRANSPORT == 'http'
START_TS = 0.0      # Startzeitpunkt fuer den Watchdog


def _on_change(cp, path, value):
    if not CONTROL_ENABLED:
        log.warning("Steuerung deaktiviert - ignoriere %s=%s (LP%d)", path, value, cp.id)
        return True
    try:
        if path == "/StartStop":
            cp.cmd_startstop(value)
        elif path == "/SetCurrent":
            cp.cmd_setcurrent(value)
        elif path == "/MaxCurrent":
            pass  # nur lokales Limit, kein openWB-Ladebefehl
        elif path == "/Mode":
            cp.cmd_mode(value)
    except Exception:  # noqa: BLE001
        et, eo, tb = sys.exc_info()
        log.error("Fehler in _on_change: %r (Zeile %s)", eo, tb.tb_lineno)
    return True


def on_connect(cli, userdata, flags, rc):
    if rc == 0:
        log.info("MQTT verbunden mit %s:%d", BROKER_ADDR, BROKER_PORT)
        cli.subscribe([(t, 0) for t in topic_index])
        log.info("Abonniert: %d Ladepunkt(e), %d Topics", len(chargepoints), len(topic_index))
    else:
        log.error("MQTT-Anmeldung abgelehnt (rc=%s%s)", rc,
                  " - Benutzer/Passwort oder Berechtigung pruefen" if rc in (4, 5) else "")


def on_disconnect(cli, userdata, rc):
    log.warning("MQTT getrennt (rc=%s), automatischer Reconnect laeuft.", rc)


def on_message(cli, userdata, msg):
    cp = topic_index.get(msg.topic)
    if cp is None:
        return
    try:
        cp.handle(msg.topic, msg.payload)
    except Exception:  # noqa: BLE001
        et, eo, tb = sys.exc_info()
        log.error("Fehler in on_message: %r (Zeile %s)", eo, tb.tb_lineno)


# --------------------------------------------------------------------------
# Periodische Aufgaben: UpdateIndex, Watchdog, status.json
# --------------------------------------------------------------------------
def write_status():
    try:
        data = {
            "updated": int(time()),
            "control_enabled": CONTROL_ENABLED,
            "broker": CONN_STR,
            "transport": TRANSPORT,
            "chargepoints": [cp.snapshot() for cp in chargepoints.values()],
        }
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, STATUS_FILE)
    except Exception as e:  # noqa: BLE001
        log.debug("status.json konnte nicht geschrieben werden: %s", e)


def http_poll_loop():
    """HTTP-Transport: pollt alle Ladepunkte in einem eigenen Thread.

    Die Abfragen dauern (v. a. bei aelteren openWB) jeweils Sekunden und duerfen
    die D-Bus-Hauptschleife nicht anhalten. Die Werte werden per GLib.idle_add in
    die Hauptschleife gereicht; nur dort wird auf den D-Bus geschrieben.
    """
    last_error = {}
    while True:
        for cp in list(chargepoints.values()):
            try:
                d = http.read_chargepoint(cp.id)
                if d is None:
                    raise ValueError("Antwort enthaelt keine Daten fuer diesen Ladepunkt")
                if not d.get("exists") and last_error.get(cp.id) != "unknown":
                    log.warning("HTTP: die openWB kennt keinen Ladepunkt %d "
                                "(Ladepunkt-ID in der Konfiguration pruefen).", cp.id)
                    last_error[cp.id] = "unknown"
                elif d.get("exists"):
                    last_error.pop(cp.id, None)
                GLib.idle_add(_apply_http, cp, d)
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if last_error.get(cp.id) != msg:   # nicht bei jedem Poll erneut loggen
                    log.warning("HTTP-Poll LP%d fehlgeschlagen: %s", cp.id, msg)
                    last_error[cp.id] = msg
        sleep(HTTP_POLL)


def _apply_http(cp, d):
    try:
        cp.update_from_http(d)
    except Exception:  # noqa: BLE001
        et, eo, tb = sys.exc_info()
        log.error("Fehler beim Uebernehmen der HTTP-Daten: %r (Zeile %s)", eo, tb.tb_lineno)
    return False  # idle-Callback nur einmal ausfuehren


def periodic():
    try:
        newest = max((cp.last_msg for cp in chargepoints.values()), default=0)
        ref = newest if newest else START_TS
        if TIMEOUT != 0 and ref and (time() - ref) > TIMEOUT:
            log.error("Timeout: seit %d s keine SimpleAPI-Daten empfangen. "
                      "Ist die openWB erreichbar und aktuell genug? Die SimpleAPI "
                      "(openWB/simpleAPI/...) ist ab aktuellen openWB-2-Versionen "
                      "immer aktiv. Beende (Neustart durch Dienst).", TIMEOUT)
            os._exit(1)  # zuverlaessiger Prozess-Abbruch aus dem GLib-Callback
        for cp in chargepoints.values():
            cp.tick()
        write_status()
    except Exception:  # noqa: BLE001
        et, eo, tb = sys.exc_info()
        log.error("Fehler in periodic(): %r (Zeile %s)", eo, tb.tb_lineno)
    return True  # Timer bleibt in jedem Fall aktiv


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main():
    global client, http, START_TS
    START_TS = time()

    from dbus.mainloop.glib import DBusGMainLoop  # pyright: ignore[reportMissingImports]
    DBusGMainLoop(set_as_default=True)

    if TRANSPORT == "http":
        from openwb_http import OpenWBHttp
        http = OpenWBHttp(host=HTTP_HOST, scheme=HTTP_SCHEME, port=HTTP_PORT,
                          path=HTTP_PATH, auth_mode=HTTP_AUTH, token=HTTP_TOKEN,
                          username=HTTP_USER, password=HTTP_PASS,
                          verify_tls=HTTP_VERIFY)
        log.info("Transport: HTTP-SimpleAPI %s", CONN_STR)
    else:
        client = make_mqtt_client("dbus-openwb2-%d" % DEVICE_INST)
        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        if MQTT_USER:
            client.username_pw_set(MQTT_USER, MQTT_PASS)
        if TLS_ENABLED:
            if TLS_INSECURE:
                client.tls_set(cert_reqs=ssl.CERT_NONE)
                client.tls_insecure_set(True)
            else:
                client.tls_set()
        log.info("Transport: MQTT %s:%d%s", BROKER_ADDR, BROKER_PORT,
                 " (TLS)" if TLS_ENABLED else "")

    # Ladepunkte anlegen (ein Service je ID, Instanz fortlaufend)
    for i, cp_id in enumerate(CP_IDS):
        inst = DEVICE_INST + i
        name = DEVICE_NAME if len(CP_IDS) == 1 else "%s LP%d" % (DEVICE_NAME, cp_id)
        cp = ChargePoint(cp_id, inst, name, client, http=http)
        chargepoints[cp_id] = cp
        for t in cp.topics:
            topic_index[t] = cp
        log.info("Ladepunkt %d -> Service openwb2_%d (%s)", cp_id, inst, name)

    log.info("openWB SimpleAPI | Steuerung: %s", "AN" if CONTROL_ENABLED else "AUS")

    if TRANSPORT == "http":
        threading.Thread(target=http_poll_loop, daemon=True).start()
    else:
        # connect_async + loop_start: paho verbindet selbststaendig mit Backoff und
        # blockiert/craeshet nicht, wenn die openWB beim Start (noch) nicht erreichbar ist
        try:
            client.reconnect_delay_set(min_delay=1, max_delay=60)
        except Exception:  # noqa: BLE001 (aeltere paho-Versionen)
            pass
        client.connect_async(BROKER_ADDR, BROKER_PORT, keepalive=60)
        client.loop_start()

    GLib.timeout_add_seconds(2, periodic)
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
