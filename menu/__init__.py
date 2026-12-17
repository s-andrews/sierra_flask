import hmac
import secrets

from flask import Blueprint, abort, redirect, render_template, request, session, url_for
from pymysql import MySQLError
from pymysql.cursors import DictCursor
from werkzeug.exceptions import BadRequest

from sierra import database, settings

menu = Blueprint("menu", __name__)


def rows(sql, args=(), *, budget=False, named=False):
    with database(budget).cursor(DictCursor if named else None) as cursor:
        cursor.execute(sql, args or None)
        return cursor.fetchall()


def one(sql, *args):
    result = rows(sql, args)
    return result[0] if result else None


def write(sql, *args):
    with database().cursor() as cursor:
        cursor.execute(sql, args)
        return cursor.lastrowid


def required(key):
    value = request.form.get(key, "").strip()
    if not value:
        raise BadRequest(f"Please supply {key.replace('_', ' ')}.")
    return value


def flag(key):
    return int(bool(request.form.get(key)))


def admin_only():
    if not session["is_admin"]:
        abort(403)


@menu.app_context_processor
def navigation():
    public = settings.get("PUBLIC_QUEUE") == "1"
    token = session.setdefault("csrf", secrets.token_urlsafe())
    return dict(public_queue=public, csrf=token)


BOOKMARK_FIELDS = {
    "menu.view_sample": ("sample_id",),
    "menu.view_lane": ("lane_id", "barcode", "filetype"),
}


def bookmark_args(endpoint):
    return {field: request.args[field] for field in BOOKMARK_FIELDS[endpoint] if field in request.args}


@menu.get("/sierra.pl")
def legacy_bookmark():
    endpoint = "menu." + request.args.get("action", "")
    if endpoint not in BOOKMARK_FIELDS:
        abort(404)
    args = bookmark_args(endpoint)
    key = args.get(BOOKMARK_FIELDS[endpoint][0], "")
    if not (key.isascii() and key.isdecimal() and len(key) <= 10 and int(key) > 0):
        abort(400)
    if request.args.get("authkey"):
        args["authkey"] = request.args["authkey"]
    return redirect(url_for(endpoint, **args))


@menu.before_request
def authorize():
    if request.method == "POST":
        token = request.form.get("csrf", "")
        if not token or not hmac.compare_digest(token.encode(), session.get("csrf", "").encode()):
            abort(403)
    if request.endpoint in ("menu.legacy_bookmark", "menu.password_reset", "menu.activate", "menu.bulk_file"):
        return
    if (request.endpoint in ("menu.view_lane", "menu.download", "menu.download_sheet", "menu.view_sample", "menu.note_file")
            and request.args.get("authkey") and not session.get("person_id")):
        # These handlers check the sample-specific key before returning data.
        return
    if not session.get("person_id"):
        if request.endpoint == "menu.new_account":
            return
        if request.endpoint in BOOKMARK_FIELDS:
            # Only save known view arguments. Shared links bypass login above.
            session["bookmark"] = (request.endpoint, bookmark_args(request.endpoint))
        return redirect(url_for("home"))
    person = one("SELECT is_admin FROM person WHERE id=%s", session["person_id"])
    if not person:
        session.clear()
        return redirect(url_for("home"))
    session["is_admin"] = bool(person[0])


@menu.after_request
def protect_shared_links(response):
    if (request.args.get("authkey") or request.args.get("bulk")
            or request.endpoint in ("menu.view_sample", "menu.activate", "menu.replace_sheet", "menu.edit_sample")):
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "private, no-store"
    return response


@menu.errorhandler(BadRequest)
def invalid(error):
    return render_template("error.html", message=error.description), 400


@menu.errorhandler(MySQLError)
def unavailable(error):
    return render_template("error.html", message=f"Database error {error.args[0]}. Check the record before retrying."), 503


from . import accounts, admin, flowcells, lanes, samples, search, bulk
