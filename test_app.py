import unittest
from unittest.mock import patch

import app

# Generated with the original Digest::MD5 and Digest::Bcrypt calls.
HASH = "a" * 32 + "qvt2QrChaZZvU3oTAu9fEVdYD8o2yWo"


class SierraTests(unittest.TestCase):
    def setUp(self):
        self.client = app.app.test_client()

    def test_hash(self):
        self.assertTrue(app.check_password("test", HASH))
        for stored in (None, "", "a" * 22, HASH):
            self.assertFalse(app.check_password("wrong", stored))

    @patch("app.database")
    def test_session(self, database):
        cursor = database.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (1, "Test", "User", HASH, 0)
        data = dict(email="test@example.org", password="test")
        self.assertEqual(self.client.post("/process_login", data=data).status_code, 302)
        cursor.fetchone.return_value = (0,)
        self.assertIn(b"My active samples", self.client.get("/").data)
        self.client.post("/logout")
        self.assertIn(b"Log in to Sierra", self.client.get("/").data)
        cursor.fetchone.return_value = None
        self.assertEqual(self.client.post("/process_login", data=data).status_code, 401)

    @patch("app.database")
    def test_concurrent_browsers(self, database):
        cursor = database.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (1, "Test", "User", HASH, 0)
        other = app.app.test_client()
        other.environ_base["REMOTE_ADDR"] = "192.0.2.2"
        data = dict(email="test@example.org", password="test")
        for browser in (self.client, other):
            self.assertEqual(browser.post("/process_login", data=data).status_code, 302)
        cursor.fetchone.return_value = (0,)
        for browser in (self.client, other, self.client, other):
            self.assertIn(b"My active samples", browser.get("/").data)
        self.client.post("/logout")
        self.assertIn(b"My active samples", other.get("/").data)

    @patch("app.database")
    def test_session_loss_warnings(self, database):
        cursor = database.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (1, "Test", "User", HASH, 0)
        for changed_key in (True, False):
            self.client.post("/process_login", data=dict(email="test@example.org", password="test"))
            with self.assertLogs(app.app.logger, "WARNING") as logs:
                if changed_key:
                    with patch.dict(app.app.config, SECRET_KEY="other-worker"):
                        response = self.client.get("/")
                    reason = "invalid session cookie"
                else:
                    response = self.client.get("/", environ_overrides={"REMOTE_ADDR": "192.0.2.3"})
                    reason = "client IP address changed"
            self.assertIn(b"Log in to Sierra", response.data)
            self.assertIn(reason, logs.output[0])
