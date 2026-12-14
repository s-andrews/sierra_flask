import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

import bcrypt
import pymysql
from flask import Flask, g, redirect, render_template, request, session, url_for

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SIERRA_SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_NAME="sierra_flask",
)


def read_config(path):
    settings = {}
    for line in path.read_text().splitlines():
        fields = line.split(None, 1)
        if fields and not fields[0].startswith("#"):
            settings[fields[0]] = fields[1].strip() if len(fields) > 1 else ""
    return settings


settings = read_config(Path(app.root_path) / "conf/sierra.conf")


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


@app.teardown_appcontext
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


@app.before_request
def check_address():
    if session.get("person_id") and session.get("address") != request.remote_addr:
        session.clear()


@app.post("/process_login")
def login():
    email = request.form.get("email", "")
    with database().cursor() as cursor:
        cursor.execute("SELECT id,first_name,last_name,password,is_admin FROM person where email=%s", (email,))
        person = cursor.fetchone()
    if not person or not check_password(request.form.get("password", ""), person[3]):
        return render_template("login.html", error="Incorrect email or password."), 401
    session.clear()
    session.update(person_id=person[0], first_name=person[1], last_name=person[2],
                   is_admin=bool(person[4]), email=email, address=request.remote_addr)
    return redirect(url_for("home"))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


def queue_summary(cursor):
    cursor.execute(QUEUE_SQL)
    counts = {}
    for name, received, passed in cursor.fetchall():
        row = counts.setdefault(name, [0, 0, 0])
        row[0] += 1
        row[1] += bool(received)
        row[2] += bool(passed)
    return sorted(counts.items(), key=lambda item: item[1][0], reverse=True)


@app.get("/")
def home():
    if not session.get("person_id"):
        return render_template("login.html")
    owner = (session["person_id"],)
    with database().cursor() as cursor:
        queue = None
        if session["is_admin"] or settings.get("PUBLIC_QUEUE") == "1":
            queue = queue_summary(cursor)
        cursor.execute(ACTIVE_SQL, owner)
        samples = []
        for sample in cursor.fetchall():
            cursor.execute("SELECT count(*) FROM lane WHERE sample_id=%s", (sample[0],))
            samples.append((*sample, cursor.fetchone()[0]))
        if session["is_admin"]:
            cursor.execute(ADMIN_RESULTS_SQL)
        else:
            cursor.execute(RESULTS_SQL, owner)
        results = cursor.fetchall()
    return render_template("home.html", samples=samples, results=results, queue=queue)


QUEUE_SQL = """
SELECT run_type.name, sample.received_date,passed_qc_date
FROM sample,run_type
WHERE sample.is_complete != 1 and sample.run_type_id=run_type.id
"""

ACTIVE_SQL = """
SELECT sample.id,sample.users_sample_name,sample.lanes_required,DATE_FORMAT(sample.received_date,'%%e %%b %%Y'),DATE_FORMAT(sample.passed_qc_date,'%%e %%b %%Y'),run_type.name
FROM sample,run_type
WHERE sample.person_id=%s
AND sample.run_type_id=run_type.id
AND sample.is_complete != 1
ORDER BY submitted_date DESC
"""

ADMIN_RESULTS_SQL = """
SELECT sample.id,lane.id,sample.users_sample_name,person.first_name,person.last_name
FROM sample,lane,flowcell,run,person
WHERE lane.sample_id=sample.id
AND flowcell.id=lane.flowcell_id
AND run.flowcell_id=lane.flowcell_id
AND sample.person_id=person.id
ORDER BY run.date DESC
LIMIT 16
"""

RESULTS_SQL = """
SELECT sample.id,lane.id,sample.users_sample_name
FROM sample,lane,flowcell,run
WHERE sample.person_id=%s
AND lane.sample_id=sample.id
AND flowcell.id=lane.flowcell_id
AND run.flowcell_id=lane.flowcell_id
ORDER BY run.date DESC
LIMIT 16
"""
