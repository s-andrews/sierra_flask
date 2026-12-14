import base64
import hashlib
import hmac
from pathlib import Path

import bcrypt
import pymysql
from flask import g

def read_config(path):
    settings = {}
    for line in path.read_text().splitlines():
        fields = line.split(None, 1)
        if fields and not fields[0].startswith("#"):
            key = fields[0]
            value = fields[1].strip() if len(fields) > 1 else ""
            if key == "NOTIFY_ABOUT_RUNS":
                if value:
                    settings.setdefault(key, []).append(value)
            else:
                settings[key] = value
    return settings


settings = read_config(Path(__file__).parent / "conf/sierra.conf")


def database(budget=False):
    key = "BUDGET_DB_" if budget else "DB_"
    if key not in g:
        host = settings[key + "SERVER"]
        g.setdefault(key, pymysql.connect(
            host=host, user=settings[key + "USERNAME"],
            password=settings[key + "PASSWORD"], database=settings[key + "NAME"],
            unix_socket="/run/mysqld/mysqld.sock" if host == "localhost" else None,
            autocommit=True,
        ))
    return g.get(key)


def disconnect(error):
    for key in ("DB_", "BUDGET_DB_"):
        connection = g.pop(key, None)
        if connection:
            connection.close()


# Digest::Bcrypt uses bcrypt base64 for its salt and standard base64 for b64digest.
STANDARD = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
BCRYPT = b"./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
FIXED_SALT = base64.b64encode(b"0" * 16).rstrip(b"=").translate(
    bytes.maketrans(STANDARD, BCRYPT)
)


def generate_hash(password, salt):
    digest = hashlib.md5((salt + password).encode()).digest()
    intermediate = base64.b64encode(digest).rstrip(b"=")
    result = bcrypt.hashpw(intermediate, b"$2a$12$" + FIXED_SALT)
    return salt + result[29:].translate(bytes.maketrans(BCRYPT, STANDARD)).decode()


def check_password(password, stored):
    return bool(stored and len(stored) == 63 and stored.isascii() and
                hmac.compare_digest(generate_hash(password, stored[:32]), stored))
