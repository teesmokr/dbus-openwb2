#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
openwb_http.py  --  Optionaler HTTP-Transport fuer die openWB-SimpleAPI.

Der Standard-Transport dieses Treibers ist MQTT. Die openWB bietet dieselbe
SimpleAPI zusaetzlich ueber HTTP an; dieser Transport ist ein langsamerer
Fallback (Polling statt Push).

Nur Python-Standardbibliothek (urllib/ssl/json) -> keine zusaetzliche Abhaengigkeit.

Schnittstelle (gegen openWB/core, Verzeichnis simpleAPI, geprueft):
  http(s)://<ip>/openWB/simpleAPI/simpleapi.php
  Lesen : ?get_chargepoint_all=<id>  -> {"chargepoint_<id>": {...alle Felder...}}
          ?list_components           -> {"chargepoint": [ids], ...} (neuere openWB)
  Setzen: set_chargemode=<mode>&chargepoint_nr=<id>
          chargecurrent=<A>&chargepoint_nr=<id>
  Auth  : Parameter username/password = normale openWB-Zugangsdaten
          (bei aktiver Benutzerverwaltung; dann leitet die openWB HTTP auf HTTPS um).
          Bearer-Token gab es nur in aelteren openWB-Versionen und wird von
          neueren ignoriert.

Wichtig: get_chargepoint_all liefert fuer JEDE ID ein vollstaendiges Objekt mit
Standardwerten (Leistung 0, state_str "Unbekannt" ...), auch wenn es den
Ladepunkt gar nicht gibt. Ob ein Ladepunkt existiert, erkennt man daher nur an
config_name (bzw. list_components) -- nicht daran, dass "irgendetwas" zurueckkommt.
"""

import ssl
import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

DEFAULT_PATH = "/openWB/simpleAPI/simpleapi.php"
PROBE_IDS = tuple(range(0, 9))   # Fallback-Suche, wenn list_components fehlt

# Felder, die der Treiber aus get_chargepoint_all uebernimmt
_FIELDS = ("power", "imported", "currents", "voltages", "soc", "plug_state",
           "charge_state", "phases_in_use", "evse_current", "chargemode",
           "state_str", "config_name")


class OpenWBHttpError(Exception):
    """Verstaendliche Fehlermeldung fuer Log und Web-Interface."""

    def __init__(self, msg, denied=False):
        super().__init__(msg)
        self.denied = denied   # True: openWB hat Anmeldung/Berechtigung abgelehnt


def _num(v, default=None):
    try:
        if isinstance(v, bool):
            return 1.0 if v else 0.0
        return float(v)
    except (ValueError, TypeError):
        return default


def truthy(v):
    """Robuste Wahrheitswert-Erkennung fuer bool/int/str aus der HTTP-API."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("1", "true", "on", "yes")


def parse_chargepoint(data, cp_id):
    """Macht aus der Antwort auf get_chargepoint_all ein normalisiertes Dict.

    Liefert None, wenn die Antwort kein Ladepunkt-Objekt enthaelt. Das Feld
    'exists' sagt, ob die openWB diesen Ladepunkt wirklich kennt.
    """
    if not isinstance(data, dict):
        return None
    inner = data.get("chargepoint_%s" % cp_id)
    if not isinstance(inner, dict):
        return None
    out = {k: inner.get(k) for k in _FIELDS}
    state = str(inner.get("state_str") or "").strip()
    out["exists"] = bool(inner.get("config_name")) or state not in ("", "Unbekannt")
    return out


def parse_component_ids(data):
    """Ladepunkt-IDs aus der Antwort auf list_components (oder None)."""
    if not isinstance(data, dict):
        return None
    for key, val in data.items():
        if "chargepoint" in str(key).lower() and isinstance(val, list):
            ids = []
            for x in val:
                try:
                    ids.append(int(x))
                except (ValueError, TypeError):
                    pass
            return sorted(set(ids))
    return None


class OpenWBHttp:
    def __init__(self, host, scheme="http", port=None, path=DEFAULT_PATH,
                 auth_mode="none", token="", username="", password="",
                 verify_tls=True, timeout=8.0):
        self.scheme = (scheme or "http").strip().lower()
        self.host = (host or "").strip().rstrip("/")
        # host darf bereits ein voller URL sein ("http://1.2.3.4") -> tolerieren
        for pre in ("https://", "http://"):
            if self.host.startswith(pre):
                self.scheme = pre[:-3]
                self.host = self.host[len(pre):].rstrip("/")
        self.port = int(port) if str(port or "").strip() else None
        self.path = path or DEFAULT_PATH
        if not self.path.startswith("/"):
            self.path = "/" + self.path
        self.auth_mode = (auth_mode or "none").strip().lower()
        self.token = token or ""
        self.username = username or ""
        self.password = password or ""
        self.verify_tls = bool(verify_tls)
        self.timeout = float(timeout)
        # Zugangsdaten bevorzugt im POST-Body senden (nicht in der URL, die in
        # Server-Logs landet). Nimmt die openWB das nicht an, wird einmalig auf
        # GET umgestellt.
        self._post_reads = True

    # ---- URL / HTTP ----
    def _base(self):
        netloc = self.host
        if self.port:
            netloc = "%s:%d" % (self.host, self.port)
        return "%s://%s%s" % (self.scheme, netloc, self.path)

    def _ctx(self):
        if self.scheme != "https":
            return None
        ctx = ssl.create_default_context()
        if not self.verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _auth_headers(self):
        if self.auth_mode == "token" and self.token:
            return {"Authorization": "Bearer %s" % self.token}
        return {}

    def _auth_params(self):
        if self.auth_mode == "userpass" and (self.username or self.password):
            return {"username": self.username, "password": self.password}
        return {}

    def _open(self, req):
        try:
            with urlopen(req, timeout=self.timeout, context=self._ctx()) as r:
                return r.read().decode("utf-8", "ignore")
        except HTTPError as e:
            if e.code == 401:
                raise OpenWBHttpError("Anmeldung abgelehnt (HTTP 401) - Benutzer/Passwort pruefen.",
                                      denied=True)
            if e.code == 403:
                raise OpenWBHttpError("Zugriff verweigert (HTTP 403) - dem openWB-Benutzer "
                                      "fehlt die Berechtigung fuer diesen Ladepunkt.", denied=True)
            raise OpenWBHttpError("openWB antwortet mit HTTP %d." % e.code)
        except ssl.SSLError as e:
            raise OpenWBHttpError("TLS-Fehler (%s) - bei selbstsigniertem Zertifikat "
                                  "'TLS-Zertifikat pruefen' abschalten." % e)
        except URLError as e:
            if isinstance(e.reason, ssl.SSLError):
                raise OpenWBHttpError("TLS-Fehler (%s) - bei selbstsigniertem Zertifikat "
                                      "'TLS-Zertifikat pruefen' abschalten." % e.reason)
            raise OpenWBHttpError("openWB nicht erreichbar (%s)." % e.reason)
        except OSError as e:   # Timeout u. a.
            raise OpenWBHttpError("openWB nicht erreichbar (%s)." % e)

    def _get(self, params):
        url = self._base() + "?" + urlencode(params)
        return self._open(Request(url, headers=self._auth_headers(), method="GET"))

    def _post(self, data):
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        headers.update(self._auth_headers())
        return self._open(Request(self._base(), data=urlencode(data).encode("utf-8"),
                                  headers=headers, method="POST"))

    def _read(self, params, parse):
        """Leseabfrage; 'parse' macht aus dem JSON das Ergebnis (None = unbrauchbar).

        Mit Zugangsdaten zuerst per POST (Passwort nicht in der URL). Liefert die
        openWB darauf nichts Brauchbares, wird dauerhaft auf GET umgestellt.
        """
        q = dict(params)
        q.update(self._auth_params())
        if self._auth_params() and self._post_reads:
            try:
                res = parse(json.loads(self._post(q)))
            except ValueError:
                res = None
            except OpenWBHttpError as e:
                if e.denied:
                    raise
                res = None   # z. B. POST nicht unterstuetzt -> GET versuchen
            if res is not None:
                return res
            self._post_reads = False
        txt = self._get(q)
        try:
            return parse(json.loads(txt))
        except ValueError:
            raise OpenWBHttpError("Unerwartete Antwort der openWB (kein JSON): %r" % txt[:80])

    # ---- Lesen ----
    def read_chargepoint(self, cp_id):
        """Liest einen Ladepunkt mit EINER Abfrage. Normalisiertes Dict oder None."""
        return self._read({"get_chargepoint_all": cp_id},
                          lambda data: parse_chargepoint(data, cp_id))

    def list_ids(self):
        """Ladepunkt-IDs ueber list_components (neuere openWB); None wenn unbekannt."""
        try:
            return self._read({"list_components": "1"}, parse_component_ids)
        except OpenWBHttpError:
            return None

    def scan(self, probe_ids=PROBE_IDS):
        """Sucht die vorhandenen Ladepunkte.

        Bevorzugt list_components. Aeltere openWB kennen das nicht; dann werden
        wenige IDs parallel probiert und nur die uebernommen, die die openWB
        wirklich kennt (config_name gesetzt).
        """
        ids = self.list_ids()
        only_existing = ids is None
        if ids is None:
            ids = list(probe_ids)
        if not ids:
            return {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self._safe_read, ids))
        errors = [r for r in results if isinstance(r, OpenWBHttpError)]
        if errors and len(errors) == len(results):
            raise errors[0]   # nichts lesbar -> echte Ursache melden
        found = {}
        for cp_id, d in zip(ids, results):
            if not isinstance(d, dict) or (only_existing and not d.get("exists")):
                continue
            found[str(cp_id)] = {
                "power": d.get("power"),
                "imported": d.get("imported"),
                "plug_state": d.get("plug_state"),
                "charge_state": d.get("charge_state"),
                "evse_current": d.get("evse_current"),
                "phases_in_use": d.get("phases_in_use"),
                "chargemode": d.get("chargemode"),
                "soc": _num(d.get("soc")),
                "name": d.get("config_name"),
            }
        return found

    def _safe_read(self, cp_id):
        try:
            return self.read_chargepoint(cp_id)
        except OpenWBHttpError as e:
            return e

    # ---- Schreiben (Steuerung) ----
    def _write(self, data):
        d = dict(data)
        d.update(self._auth_params())
        txt = self._post(d)
        try:
            res = json.loads(txt)
        except ValueError:
            return txt
        if isinstance(res, dict) and res.get("success") is False:
            raise OpenWBHttpError("openWB lehnt den Befehl ab: %s" % res.get("message"))
        return res

    def set_chargemode(self, cp_id, mode):
        return self._write({"set_chargemode": mode, "chargepoint_nr": cp_id})

    def set_current(self, cp_id, amps):
        return self._write({"chargecurrent": amps, "chargepoint_nr": cp_id})
