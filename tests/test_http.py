"""Tests fuer den HTTP-Transport gegen eine nachgebaute openWB-SimpleAPI.

Die Testserver-Antworten folgen dem Format von openWB/core (simpleAPI):
get_chargepoint_all liefert fuer JEDE ID ein vollstaendiges Objekt mit
Standardwerten - auch fuer Ladepunkte, die es nicht gibt.
"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from openwb_http import (OpenWBHttp, OpenWBHttpError, parse_chargepoint,  # noqa: E402
                         parse_component_ids)

REAL = {3: {"power": 7360.0, "voltages": [230, 231, 229], "currents": [10.6, 10.7, 10.6],
            "state_str": "Ladevorgang aktiv", "imported": 727360.0, "phases_in_use": 3,
            "plug_state": True, "charge_state": True, "evse_current": 11.0,
            "config_name": "Carport", "soc": 64.0, "chargemode": "instant_charging"}}


def default_cp():
    return {"power": 0, "voltages": [0, 0, 0], "currents": [0, 0, 0],
            "state_str": "Unbekannt", "imported": 0, "phases_in_use": 1,
            "plug_state": False, "charge_state": False, "evse_current": 0,
            "config_name": None, "soc": 0, "chargemode": "stop"}


class FakeOpenWB(BaseHTTPRequestHandler):
    with_list = True          # neuere openWB: list_components vorhanden
    need_auth = False         # Benutzerverwaltung aktiv
    post_reads = True         # beantwortet Leseabfragen auch per POST
    seen = []                 # (Methode, Parameter ohne Passwort, Passwort in URL?)
    writes = []

    def log_message(self, *a):
        pass

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method, params, in_url):
        cls = type(self)
        cls.seen.append((method, sorted(k for k in params if k != "password"), in_url))
        if cls.need_auth and (params.get("username"), params.get("password")) != ("kai", "geheim"):
            return self._reply(401, {"success": False, "message": "Authentication failed"})
        if "set_chargemode" in params or "chargecurrent" in params:
            cls.writes.append(params)
            return self._reply(200, {"success": True, "message": "ok"})
        if method == "POST" and cls.post_reads is None:
            return self._reply(405, {"success": False})
        if method == "POST" and not cls.post_reads:
            return self._reply(200, {"success": False, "message": "No valid parameters"})
        if "list_components" in params:
            if not cls.with_list:
                return self._reply(200, {"success": False, "message": "No valid parameters"})
            return self._reply(200, {"chargepoint": sorted(REAL), "counter": [0]})
        if "get_chargepoint_all" in params:
            cp_id = int(params["get_chargepoint_all"])
            data = dict(default_cp())
            data.update(REAL.get(cp_id, {}))
            return self._reply(200, {"chargepoint_%d" % cp_id: data})
        return self._reply(200, {"success": False, "message": "No valid parameters"})

    def do_GET(self):
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query, keep_blank_values=True).items()}
        self._handle("GET", q, "password" in q)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        q = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode(), keep_blank_values=True).items()}
        self._handle("POST", q, "password" in urlsplit(self.path).query)


class HttpTransportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenWB)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        FakeOpenWB.with_list = True
        FakeOpenWB.need_auth = False
        FakeOpenWB.post_reads = True
        FakeOpenWB.seen = []
        FakeOpenWB.writes = []

    def client(self, **kw):
        return OpenWBHttp("127.0.0.1", port=self.srv.server_address[1], **kw)

    def test_read_existing_chargepoint_in_one_request(self):
        d = self.client().read_chargepoint(3)
        self.assertTrue(d["exists"])
        self.assertTrue(d["plug_state"])
        self.assertEqual(d["power"], 7360.0)
        self.assertEqual(d["currents"], [10.6, 10.7, 10.6])
        self.assertEqual(d["soc"], 64.0)
        self.assertEqual(len(FakeOpenWB.seen), 1)

    def test_unknown_id_is_not_reported_as_existing(self):
        d = self.client().read_chargepoint(7)
        self.assertIsNotNone(d)
        self.assertFalse(d["exists"])

    def test_scan_uses_list_components(self):
        found = self.client().scan()
        self.assertEqual(list(found), ["3"])
        self.assertEqual(found["3"]["name"], "Carport")
        self.assertEqual(len(FakeOpenWB.seen), 2)       # Liste + ein Ladepunkt

    def test_scan_without_list_finds_no_phantom_chargepoints(self):
        # Issue #11: 8 Ladepunkte in der Liste, obwohl es nur einen gibt
        FakeOpenWB.with_list = False
        found = self.client().scan()
        self.assertEqual(list(found), ["3"])

    def test_wrong_credentials_give_a_clear_error(self):
        FakeOpenWB.need_auth = True
        with self.assertRaises(OpenWBHttpError) as ctx:
            self.client(auth_mode="userpass", username="kai", password="falsch").scan()
        self.assertIn("401", str(ctx.exception))

    def test_password_is_sent_in_the_body_not_in_the_url(self):
        FakeOpenWB.need_auth = True
        c = self.client(auth_mode="userpass", username="kai", password="geheim")
        self.assertTrue(c.read_chargepoint(3)["exists"])
        self.assertTrue(all(m == "POST" and not in_url for m, _, in_url in FakeOpenWB.seen))

    def test_falls_back_to_get_when_post_reads_are_not_answered(self):
        FakeOpenWB.need_auth = True
        FakeOpenWB.post_reads = False
        c = self.client(auth_mode="userpass", username="kai", password="geheim")
        self.assertTrue(c.read_chargepoint(3)["exists"])
        self.assertTrue(c.read_chargepoint(3)["exists"])
        self.assertEqual([m for m, _, _ in FakeOpenWB.seen], ["POST", "GET", "GET"])

    def test_falls_back_to_get_when_post_is_rejected(self):
        FakeOpenWB.need_auth = True
        FakeOpenWB.post_reads = None      # Server lehnt POST-Lesen mit HTTP 405 ab
        c = self.client(auth_mode="userpass", username="kai", password="geheim")
        self.assertTrue(c.read_chargepoint(3)["exists"])

    def test_writes(self):
        c = self.client()
        c.set_chargemode(3, "stop")
        c.set_current(3, 10)
        self.assertEqual(FakeOpenWB.writes[0]["set_chargemode"], "stop")
        self.assertEqual(FakeOpenWB.writes[0]["chargepoint_nr"], "3")
        self.assertEqual(FakeOpenWB.writes[1]["chargecurrent"], "10")

    def test_unreachable_host_gives_a_clear_error(self):
        with self.assertRaises(OpenWBHttpError):
            OpenWBHttp("127.0.0.1", port=1, timeout=1).read_chargepoint(1)


class ParseTest(unittest.TestCase):
    def test_parse_rejects_garbage(self):
        self.assertIsNone(parse_chargepoint("0", 1))
        self.assertIsNone(parse_chargepoint({"success": False}, 1))
        self.assertIsNone(parse_chargepoint({"chargepoint_2": {}}, 1))

    def test_component_ids(self):
        self.assertEqual(parse_component_ids({"chargepoint": [5, "3", 3]}), [3, 5])
        self.assertIsNone(parse_component_ids({"success": False}))


if __name__ == "__main__":
    unittest.main()
