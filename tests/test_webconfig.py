"""Tests fuer Passwort-Hash und Anmelde-Bremse des Web-Interface."""
import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import webconfig  # noqa: E402


class PasswordTest(unittest.TestCase):
    def test_hash_is_salted_and_verifies(self):
        a, b = webconfig.hash_pw("geheim123"), webconfig.hash_pw("geheim123")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("pbkdf2$"))
        self.assertTrue(webconfig.verify_pw("geheim123", a))
        self.assertFalse(webconfig.verify_pw("falsch", a))

    def test_old_sha256_hashes_still_work(self):
        old = hashlib.sha256(b"geheim123").hexdigest()
        self.assertTrue(webconfig.verify_pw("geheim123", old))
        self.assertFalse(webconfig.verify_pw("falsch", old))

    def test_broken_hash_never_verifies(self):
        self.assertFalse(webconfig.verify_pw("x", "pbkdf2$kaputt"))


class LoginBrakeTest(unittest.TestCase):
    def setUp(self):
        webconfig._auth_fail.clear()

    def test_blocks_after_too_many_failures_and_unblocks_on_success(self):
        ip = "192.0.2.1"
        for _ in range(webconfig.MAX_FAILS - 1):
            webconfig.login_failed(ip)
        self.assertFalse(webconfig.login_blocked(ip))
        webconfig.login_failed(ip)
        self.assertTrue(webconfig.login_blocked(ip))
        self.assertFalse(webconfig.login_blocked("192.0.2.2"))
        webconfig.login_ok(ip)
        self.assertFalse(webconfig.login_blocked(ip))


class MqttScanTest(unittest.TestCase):
    def test_refused_port_gives_a_clear_message(self):
        res = webconfig.scan_openwb("127.0.0.1", 1, "", "", "openWB", duration=0.1)
        self.assertFalse(res["ok"])
        self.assertNotIn("openWB aktualisieren", res["error"])


if __name__ == "__main__":
    unittest.main()
