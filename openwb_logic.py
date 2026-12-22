#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
openwb_logic.py  --  Reine Logik des Treibers (ohne D-Bus/MQTT), damit sie
automatisch getestet werden kann (siehe tests/).
"""

from time import time

# chargemode  ->  Venus /Mode  (0=Manuell, 1=Auto, 2=Zeitplan).
# Die SimpleAPI reicht den chargemode-Lesewert unveraendert durch (internes
# Vokabular, z. B. "pv_charging"); die Set-Topics akzeptieren zusaetzlich die
# Kurzform (instant/pv/eco/stop/target). Beide Vokabeln abdecken:
ANY_MODE_TO_MODE = {
    "instant_charging": 0, "stop": 0, "standby": 0,
    "pv_charging": 1, "eco_charging": 1,
    "scheduled_charging": 2, "time_charging": 2,
    "instant": 0, "pv": 1, "eco": 1, "target": 2,
}
# chargemodes, bei denen auf PV-Ueberschuss gewartet wird (Status "Warte auf Sonne")
PV_MODES = ("pv_charging", "eco_charging", "pv", "eco")

STATUS_TEXT = {0: "Getrennt", 1: "Verbunden", 2: "Laedt", 4: "Warte auf Sonne"}


def status_code(plug, charge, chargemode):
    """Venus EVCS /Status: 0=getrennt, 1=verbunden, 2=laedt, 4=Warte auf Sonne."""
    if not plug:
        return 0
    if charge:
        return 2
    if chargemode in PV_MODES:
        return 4
    return 1


def truthy(v):
    """Wahrheitswert aus bool/int/float/str/bytes."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, bytes):
        v = v.decode("utf-8", "ignore")
    return str(v).strip().lower() in ("1", "true", "on", "yes")


class Session:
    """Ladesitzung seit dem Anstecken.

    Die Venus-Anzeige ("Ladezeit") liest /Session/Time. Die Zeit laeuft deshalb
    nur, waehrend wirklich geladen wird (angesteckt UND charge_state), bleibt in
    Ladepausen stehen und beginnt nach dem Abstecken neu. Die Energie ist die
    Zaehlerdifferenz seit dem Anstecken.
    """

    def __init__(self, clock=time):
        self._clock = clock
        self._base_imported = None
        self._seconds = 0.0
        self._since = None

    def update(self, plug, charge, imported_wh):
        """Liefert (energie_kwh, sekunden); (None, None) wenn nichts angesteckt ist."""
        if not plug:
            self._base_imported = None
            self._seconds = 0.0
            self._since = None
            return None, None
        if self._base_imported is None:
            self._base_imported = imported_wh
        now = self._clock()
        if charge and self._since is None:
            self._since = now
        elif not charge and self._since is not None:
            self._seconds += now - self._since
            self._since = None
        running = (now - self._since) if self._since is not None else 0.0
        kwh = max(0.0, imported_wh - self._base_imported) / 1000.0
        return round(kwh, 3), int(self._seconds + running)
