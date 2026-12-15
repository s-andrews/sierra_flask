"""Short-lived, file-specific downloads for browsers and command-line clients."""
import hashlib
import re
from collections import Counter

from flask import abort, current_app, render_template, request, send_file, session, url_for
from itsdangerous import BadData, URLSafeTimedSerializer

from . import menu, one
from .lanes import lane_record, visible_results
from .results import run_folder

LINK_LIFETIME = 24 * 60 * 60


def signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="sierra-lane-download-v1")


def version(item):
    try:
        stat = item.path.stat()
    except OSError:
        abort(404)
    if stat.st_size != item.size:
        abort(409)
    identity = (str(item.path), stat.st_ino, stat.st_size, stat.st_mtime_ns)
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def destination(item):
    # Folder-based FastQC reports otherwise all have the same basename.
    name = item.name if item.name == item.path.name else item.name + ".html"
    return re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".-") or "result"


def review(key, lane, groups, selected, kind):
    if not groups:
        abort(404)
    sample = lane["sample_id"]
    user = session.get("person_id")
    share = None
    token = request.args.get("authkey")
    if token and not session.get("is_admin"):
        # Never embed the reusable sample key in the manifest.
        row = one("SELECT id FROM sample_auth_key WHERE sample_id=%s AND BINARY authkey=%s", sample, token)
        if row:
            share = row[0]
            user = None
    if not user and not share:
        abort(403)
    files = [item for group in sorted(groups) for item in groups[group]]
    names = Counter(destination(item).casefold() for item in files)
    downloads = []
    tickets = signer()
    for item in files:
        name = destination(item)
        stamp = version(item)
        if names[name.casefold()] > 1 or len(name) > 230:
            name = stamp[:16] + "-" + name[-210:]
        ticket = tickets.dumps([key, sample, user, share, item.relative, stamp, name])
        downloads.append(dict(item=item, name=name, stamp=stamp,
                              url=url_for("menu.bulk_file", ticket=ticket, name=name)))
    back = url_for("menu.view_lane", lane_id=key, barcode=selected, filetype=kind, authkey=token, _anchor="results")
    return render_template("bulk.html", downloads=downloads, key=key, back=back, mode=request.args["bulk"])


@menu.get("/bulk_file/<ticket>/<name>")
def bulk_file(ticket, name):
    try:
        key, sample, user, share, relative, stamp, filename = signer().loads(ticket, max_age=LINK_LIFETIME)
    except BadData:
        abort(403)
    if name != filename:
        abort(404)
    # Authorize as the original recipient, never as the browser presenting the URL.
    lane = lane_record(key)
    if lane["sample_id"] != sample:
        abort(403)
    admin = False
    if share:
        if not one("SELECT id FROM sample_auth_key WHERE id=%s AND sample_id=%s", share, sample):
            abort(403)
    else:
        person = one("""SELECT p.is_admin FROM person p JOIN sample s ON s.id=%s
                        WHERE p.id=%s AND (p.is_admin=1 OR p.id=s.person_id OR EXISTS
                        (SELECT 1 FROM person_permission pp WHERE pp.owner_person_id=s.person_id
                         AND pp.permission_person_id=p.id))""", sample, user)
        if not person:
            abort(403)
        admin = bool(person[0])
    if lane["is_hidden"] and not admin:
        abort(403)
    folder = run_folder(lane["run_folder_name"])
    for item in visible_results(lane, folder, admin=admin):
        if item.relative != relative:
            continue
        if version(item) != stamp:
            abort(409)
        try:
            response = send_file(item.path, mimetype="application/octet-stream", as_attachment=True,
                                 download_name=name, conditional=True, etag=stamp)
        except OSError:
            abort(404)
        response.headers["Accept-Ranges"] = "bytes"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "private, no-store, no-transform"
        return response
    abort(404)
