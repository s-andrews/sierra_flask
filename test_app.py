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
        self.assertIn(b"Your active samples", self.client.get("/").data)
        self.client.post("/logout")
        self.assertIn(b"Log in to Sierra", self.client.get("/").data)
        cursor.fetchone.return_value = None
        self.assertEqual(self.client.post("/process_login", data=data).status_code, 401)
