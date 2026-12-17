import os
import secrets
from urllib.parse import urlsplit

from flask import Flask, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from menu import menu
from sierra import check_password, database, disconnect, generate_hash, settings

app = Flask(__name__)
secret_key = os.environ.get("SIERRA_SECRET_KEY")
if not secret_key:
    app.logger.warning(
        "SIERRA_SECRET_KEY is unset. The temporary session key will differ "
        "between independently started workers and after restarts."
    )
    secret_key = secrets.token_hex(32)
app.config.update(
    SECRET_KEY=secret_key,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_NAME="sierra_flask",
)


def configure_proxy(application, base_url):
    public = urlsplit(base_url)
    if public.scheme not in ("http", "https") or not public.hostname or public.query or public.fragment:
        raise ValueError("Set FLASK_BASE_URL to Sierra's public URL when BEHIND_PROXY is enabled.")
    application.config.update(
        APPLICATION_ROOT=public.path.rstrip("/") or "/",
        SESSION_COOKIE_SECURE=public.scheme == "https",
        TRUSTED_HOSTS=[public.hostname],
    )
    # Apache preserves Host, strips the mount path and sets the forwarded headers.
    application.wsgi_app = ProxyFix(application.wsgi_app, x_for=1, x_proto=1, x_prefix=1)


if settings.get("BEHIND_PROXY") == "1":
    configure_proxy(app, settings.get("FLASK_BASE_URL", ""))


app.teardown_appcontext(disconnect)
app.register_blueprint(menu)


@app.before_request
def check_address():
    if not session and request.cookies.get(app.config["SESSION_COOKIE_NAME"]):
        app.logger.warning("Worker %s received an expired or invalid session cookie", os.getpid())
    if session.get("person_id") and session.get("address") != request.remote_addr:
        app.logger.warning("Session cleared because the client IP address changed")
        session.clear()


@app.post("/process_login")
def login():
    email = request.form.get("email", "")
    with database().cursor() as cursor:
        cursor.execute("SELECT id,first_name,last_name,password,is_admin FROM person where email=%s", (email,))
        person = cursor.fetchone()
    if not person or not check_password(request.form.get("password", ""), person[3]):
        return render_template("login.html", error="Incorrect email or password."), 401
    bookmark = session.get("bookmark")
    session.clear()
    session.update(person_id=person[0], first_name=person[1], last_name=person[2],
                   is_admin=bool(person[4]), email=email, address=request.remote_addr)
    if bookmark:
        endpoint, args = bookmark
        return redirect(url_for(endpoint, **args))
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
        cursor.execute("SELECT is_admin FROM person WHERE id=%s", owner)
        person = cursor.fetchone()
        if not person:
            session.clear()
            return redirect(url_for("home"))
        session["is_admin"] = bool(person[0])
        queue = None
        if session["is_admin"] or settings.get("PUBLIC_QUEUE") == "1":
            queue = queue_summary(cursor)
        cursor.execute(ACTIVE_SQL, owner)
        samples = cursor.fetchall()
        if session["is_admin"]:
            cursor.execute(ADMIN_RESULTS_SQL)
        else:
            cursor.execute(RESULTS_SQL, owner)
        results = cursor.fetchall()
        pending = None
        if session["is_admin"]:
            cursor.execute(PENDING_FLOWCELLS_SQL)
            pending = cursor.fetchall()
    return render_template("home.html", samples=samples, results=results, queue=queue,
                           pending_flowcells=pending)


PENDING_FLOWCELLS_SQL = """
SELECT flowcell.id,flowcell.serial_number,run_type.name
FROM flowcell,run_type
WHERE flowcell.run_id IS NULL AND flowcell.run_type_id=run_type.id
ORDER BY flowcell.id
"""


QUEUE_SQL = """
SELECT run_type.name, sample.received_date,passed_qc_date
FROM sample,run_type
WHERE sample.is_complete != 1 and sample.run_type_id=run_type.id
"""

ACTIVE_SQL = """
SELECT sample.id, sample.users_sample_name, sample.lanes_required,
       DATE_FORMAT(sample.received_date,'%%e %%b %%Y'), DATE_FORMAT(sample.passed_qc_date,'%%e %%b %%Y'),
       run_type.name, COUNT(flowcell.run_id)
FROM sample
JOIN run_type ON sample.run_type_id=run_type.id
LEFT JOIN lane ON lane.sample_id=sample.id
LEFT JOIN flowcell ON flowcell.id=lane.flowcell_id
WHERE sample.person_id=%s
GROUP BY sample.id, sample.users_sample_name, sample.lanes_required, sample.received_date,
         sample.passed_qc_date, run_type.name, sample.is_complete, sample.submitted_date
HAVING sample.is_complete != 1 OR COUNT(lane.id) > COUNT(flowcell.run_id)
ORDER BY sample.submitted_date DESC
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
