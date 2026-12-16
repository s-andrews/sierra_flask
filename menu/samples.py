import re
import secrets
import time
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path

from flask import abort, current_app, flash, redirect, render_template, request, send_file, session, url_for
from werkzeug.exceptions import BadRequest

from . import menu, one, required, rows, settings, write


def budgets():
    if not settings.get("BUDGET_DB_NAME"):
        return {}
    sql = "SELECT code,description FROM budget_codes"
    args = ()
    if not session["is_admin"]:
        email, first, last = one("SELECT email,first_name,last_name FROM person WHERE id=%s", session["person_id"])
        if re.fullmatch(r"[^.]+@babraham\.ac\.uk", email):
            email = re.sub("[ ']", "", f"{first}.{last}@babraham.ac.uk")
        sql += " WHERE email=%s"
        args = (email,)
    codes = {}
    for code, description in rows(sql, args, budget=True):
        codes.setdefault(code, f"{code} ({description})")
    return codes


def barcode_aliases():
    aliases = {}
    path = Path(current_app.root_path) / "conf/barcode_aliases.txt"
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "\t" in line:
            key, value = line.split("\t", 1)
            aliases[key] = value.strip()
    return aliases


def barcode_sheet(upload):
    if not upload:
        return []
    aliases = barcode_aliases()
    try:
        lines = upload.read().decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        raise BadRequest("Please upload a UTF-8 tab-separated file.") from None
    result, names, pairs = [], set(), set()
    lengths = None
    unnamed = 0
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        name, first, second = (line.split("\t") + ["", ""])[:3]
        if not name:
            unnamed += 1
            name = f"Barcode-{unnamed}"
        pair = tuple(aliases.get(s.strip().upper(), s.strip().upper()) for s in (first, second))
        sizes = tuple(map(len, pair))
        if not pair[0] or max(sizes) > 50 or len(name) > 200:
            raise BadRequest(f"Invalid barcode entry on line {number}.")
        if not session["is_admin"] and not re.fullmatch("[GATC:]+", "".join(pair)):
            raise BadRequest(f"Unknown barcode on line {number}.")
        if lengths and sizes != lengths:
            raise BadRequest(f"Inconsistent barcode lengths on line {number}.")
        if pair in pairs or name in names:
            raise BadRequest(f"Duplicate barcode or name on line {number}.")
        lengths = sizes
        names.add(name)
        pairs.add(pair)
        result.append((*pair, name))
    return result


def sample_record(key, edit=False):
    records = rows("SELECT * FROM sample WHERE id=%s", (key,), named=True)
    if not records:
        abort(404)
    record = records[0]
    token = request.args.get("authkey")
    if not edit and token and one("SELECT id FROM sample_auth_key WHERE sample_id=%s AND BINARY authkey=%s", key, token):
        return record
    if not session.get("person_id"):
        abort(403)
    if not session["is_admin"] and record["person_id"] != session["person_id"]:
        if edit or not one("""SELECT id FROM person_permission WHERE owner_person_id=%s
                               AND permission_person_id=%s""", record["person_id"], session["person_id"]):
            abort(403)
    return record


def options(table, current=None):
    return {key: ("[Retired] " if retired else "") + name
            for key, name, retired in rows(f"SELECT id,name,retired FROM {table} ORDER BY retired,name")
            if not retired or session["is_admin"] or key == current}


def choice(key, choices, optional=False):
    raw = request.form.get(key)
    if optional and raw in (None, "", "0"):
        return None
    value = request.form.get(key, type=int)
    if value not in choices:
        raise BadRequest(f"Invalid selection for {key}.")
    return value


@menu.route("/edit_sample", methods=["GET", "POST"])
def edit_sample():
    editing = "sample_id" in request.args
    key = request.args.get("sample_id" if editing else "last_sample_id", type=int)
    if editing and not key:
        abort(400)
    sample = sample_record(key, edit=True) if key else {}
    assigned = one("SELECT count(*) FROM lane WHERE sample_id=%s", key)[0] if editing else 0
    runs = options("run_type", sample.get("run_type_id") if editing else None)
    types = options("sample_type", sample.get("sample_type_id") if editing else None)
    adapters = options("adapter", sample.get("adapter_id") if editing else None)
    databases = rows("""SELECT id,species,assembly,retired FROM search_database
                        WHERE retired=0 OR %s ORDER BY retired,species,assembly DESC""", (session["is_admin"],))
    database_ids = {row[0] for row in databases}
    current = sample.get("search_database_id")
    keep_mapping = editing and current and current not in database_ids
    users = {}
    if session["is_admin"]:
        people = rows("SELECT id,first_name,last_name,email FROM person ORDER BY first_name,last_name,email")
        users = {person_id: f"{first} {last} ({email})" for person_id, first, last, email in people}
    codes = budgets()
    if editing and sample["budget_code"]:
        code = sample["budget_code"]
        codes.setdefault(code, f"{code} (existing code)")
    if request.method == "GET":
        requested = sample.get("lanes_required") or 1
        if not editing and sample.get("run_qc_lane"):
            requested = max(1, requested - 1)
        groups = {}
        for db_id, species, assembly, retired in databases:
            species = species or "Unknown species"
            group = species
            if session["is_admin"]:
                group = "Retired search databases" if retired else "Active search databases"
            label = f"{species} · {assembly}" if assembly else species
            groups.setdefault(group, []).append((db_id, label))
        return render_template("sample.html", requested=requested, sample=sample, runs=runs, types=types, adapters=adapters,
                               databases=groups, keep_mapping=keep_mapping, users=users, codes=codes, editing=editing, assigned=assigned)
    name = required("name")
    if len(name) > 50:
        raise BadRequest("Sample names can contain at most 50 characters.")
    owner = session["person_id"]
    lanes = sample["lanes_required"] if editing else 1
    if session["is_admin"]:
        owner = choice("user", users)
        lanes = request.form.get("lanes_required", type=int)
        if lanes is None or not 1 <= lanes <= 20:
            raise BadRequest("Enter between 1 and 20 lanes.")
    if editing and (lanes or 0) < assigned:
        raise BadRequest("The requested lane count cannot be less than the number already assigned.")
    budget = request.form.get("budget", sample.get("budget_code") if editing else "")
    if budget and budget not in codes:
        raise BadRequest("Invalid budget code.")
    run = sample["run_type_id"] if assigned else choice("type", runs)
    sample_type = choice("sample_type", types, True)
    adapter = choice("adapter", adapters, True)
    if keep_mapping and request.form.get("database") in (None, "keep"):
        mapping = current
    else:
        mapping = choice("database", database_ids, True)
    barcodes = barcode_sheet(request.files.get("barcode_file"))
    if editing:
        sample_id = key
        complete = sample["is_complete"] if lanes == sample["lanes_required"] else int(lanes == assigned)
        write("""UPDATE sample SET person_id=%s,users_sample_name=%s,sample_type_id=%s,
                 lanes_required=%s,adapter_id=%s,budget_code=%s,search_database_id=%s,
                 run_type_id=%s,is_complete=%s WHERE id=%s""",
              owner, name, sample_type, lanes, adapter, budget, mapping, run, complete, sample_id)
    else:
        sample_id = write("""INSERT INTO sample (person_id,users_sample_name,is_hidden,sample_type_id,
                           lanes_required,adapter_id,budget_code,search_database_id,is_complete,run_qc_lane,
                           submitted_date,run_type_id) VALUES (%s,%s,0,%s,%s,%s,%s,%s,0,0,NOW(),%s)""",
                          owner, name, sample_type, lanes, adapter, budget, mapping, run)
    if barcodes:
        with barcode_lock(sample_id):
            if editing:
                write("DELETE FROM barcode WHERE sample_id=%s", sample_id)
            for first, second, label in barcodes:
                insert_barcode(sample_id, first, second, label)
    notes = [request.form.get("note", "").strip()]
    if not editing and owner != session["person_id"]:
        notes.insert(0, f"Sample created by Admin {session['first_name']} {session['last_name']}")
    for note in filter(None, notes):
        write("INSERT INTO sample_note (sample_id,person_id,date,note) VALUES (%s,%s,NOW(),%s)",
              sample_id, session["person_id"], note)
    if editing:
        flash(f"Sample {sample_id} updated.")
        return redirect(url_for("menu.view_sample", sample_id=sample_id))
    flash(f"Sample {sample_id} registered.")
    return redirect(url_for("menu.edit_sample", last_sample_id=sample_id))


@menu.get("/view_sample")
def view_sample():
    key = request.args.get("sample_id", type=int)
    return sample_page(key)


def sample_page(key, barcode_error=None):
    sample = sample_record(key)
    details = rows("""SELECT concat_ws(' ',p.first_name,p.last_name) AS owner,t.name AS sample_type,
                    r.name AS run_type,a.name AS adapter,db.species,db.assembly,
                    DATE_FORMAT(s.submitted_date,'%%e %%b %%Y') AS submitted,
                    DATE_FORMAT(s.received_date,'%%e %%b %%Y') AS received,
                    DATE_FORMAT(s.passed_qc_date,'%%e %%b %%Y') AS passed
                    FROM sample s LEFT JOIN person p ON p.id=s.person_id
                    LEFT JOIN sample_type t ON t.id=s.sample_type_id
                    LEFT JOIN run_type r ON r.id=s.run_type_id LEFT JOIN adapter a ON a.id=s.adapter_id
                    LEFT JOIN search_database db ON db.id=s.search_database_id WHERE s.id=%s""",
                   (key,), named=True)[0]
    status = "Completed" if sample["is_complete"] else "In progress" if sample["received_date"] else "Not received"
    notes = rows("""SELECT n.id,DATE_FORMAT(n.date,'%%e %%b %%Y') AS created,
                  concat_ws(' ',p.first_name,p.last_name) AS author,n.note,n.filename
                  FROM sample_note n LEFT JOIN person p ON p.id=n.person_id
                  WHERE n.sample_id=%s ORDER BY n.date,n.id""", (key,), named=True)
    for note in notes:
        if note["filename"]:
            note["display_name"] = original_name(note["filename"])
            note["available"] = attachment_path(key, note["filename"]) is not None
    codes = rows("SELECT id,name,5_prime_barcode,3_prime_barcode FROM barcode WHERE sample_id=%s ORDER BY id", (key,))
    lanes = rows("""SELECT lane.id,lane.flowcell_id,lane.lane_number FROM lane
                  JOIN run ON run.flowcell_id=lane.flowcell_id WHERE lane.sample_id=%s
                  ORDER BY run.date,lane.lane_number""", (key,))
    can_edit = session.get("person_id") and (session.get("is_admin") or sample["person_id"] == session["person_id"])
    links = []
    if can_edit:
        links = rows("""SELECT id,authkey,message FROM sample_auth_key
                      WHERE sample_id=%s ORDER BY id DESC""", (key,), named=True)
    return render_template("view_sample.html", sample=sample, details=details, notes=notes, codes=codes, links=links,
                           lanes=lanes, status=status, can_edit=can_edit, barcode_error=barcode_error)


def original_name(filename):
    return re.sub(r"^\d+_", "", filename)


def attachment_folder(key):
    root = Path(settings.get("FILES_DIR") or "instance/sierra_files").expanduser()
    folder = Path(current_app.root_path) / root / f"Sample{key}"
    if folder.is_symlink():
        abort(403)
    return folder


def attachment_path(key, filename):
    if not re.fullmatch(r"[\w. -]+", filename):
        return None
    path = attachment_folder(key) / filename
    return path if not path.is_symlink() and path.is_file() else None


@menu.post("/add_note")
def add_note():
    key = request.form.get("sample_id", type=int)
    sample_record(key, edit=True)
    text = required("note")
    if len(text.encode()) > 65535:
        raise BadRequest("The note is too long.")
    upload = request.files.get("attachment")
    filename = None
    saved = None
    try:
        if upload:
            filename = f"{time.time_ns()}_{upload.filename}"
            if len(filename.encode()) > 200 or not re.fullmatch(r"[\w. -]+", upload.filename):
                raise BadRequest("Use a shorter filename containing only letters, numbers, spaces, dots, underscores or dashes.")
            folder = attachment_folder(key)
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = folder / filename
            with path.open("xb") as output:
                saved = path
                upload.save(output)
        write("""INSERT INTO sample_note (sample_id,person_id,date,note,filename)
                 VALUES (%s,%s,NOW(),%s,%s)""", key, session["person_id"], text, filename)
    except Exception as error:
        if saved:
            saved.unlink(missing_ok=True)
        if isinstance(error, OSError):
            return render_template("error.html", message="Unable to save the attachment. Check FILES_DIR permissions."), 503
        raise
    return redirect(url_for("menu.view_sample", sample_id=key, _anchor="notes"))


@menu.get("/show_note_file/<int:note_id>")
def note_file(note_id):
    note = one("SELECT sample_id,filename FROM sample_note WHERE id=%s", note_id)
    if not note or not note[1]:
        abort(404)
    key, filename = note
    sample_record(key)
    path = attachment_path(key, filename)
    if path is None:
        abort(404)
    response = send_file(path, as_attachment=True, download_name=original_name(filename),
                         mimetype="application/octet-stream")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


@contextmanager
def barcode_lock(key):
    # The legacy schema has no unique constraint on sample barcode pairs.
    lock = f"sierra.barcode.{key}"
    if one("SELECT GET_LOCK(%s,5)", lock) != (1,):
        abort(409, "Barcodes are being updated. Please try again.")
    try:
        yield
    finally:
        one("SELECT RELEASE_LOCK(%s)", lock)


def insert_barcode(key, first, second, name):
    write("""INSERT INTO barcode (sample_id,5_prime_barcode,3_prime_barcode,name)
             VALUES (%s,%s,%s,%s)""", key, first, second, name)


def single_barcode(key):
    aliases = barcode_aliases()

    def sequence(field):
        value = re.sub(r"\s+", "", request.form.get(field, "")).upper()
        if value and not re.fullmatch("[GATC:]+", value):
            value = aliases.get(value, value)
        if len(value) > 50:
            raise BadRequest(f"{field.title()} must be at most 50 characters.")
        if value and not session["is_admin"] and not re.fullmatch("[GATC:]+", value):
            raise BadRequest(f"Unknown barcode or alias in {field.title()}.")
        return value

    first, second = sequence("first"), sequence("second")
    if not first:
        raise BadRequest("Enter a First barcode.")
    existing = one("""SELECT 5_prime_barcode,3_prime_barcode FROM barcode
                      WHERE sample_id=%s ORDER BY id LIMIT 1""", key)
    if existing:
        for field, value, previous in zip(("First", "Second"), (first, second), existing):
            size = len(previous or "")
            if not size and value:
                raise BadRequest(f"Leave {field} blank to match the existing barcodes.")
            if len(value) != size:
                raise BadRequest(f"{field} must contain {size} characters to match the existing barcodes.")
    if one("""SELECT id FROM barcode WHERE sample_id=%s AND 5_prime_barcode=%s
              AND COALESCE(3_prime_barcode,'')=%s""", key, first, second):
        raise BadRequest("This barcode combination already exists on this sample.")

    name = request.form.get("name", "").strip()
    if len(name) > 200:
        raise BadRequest("Barcode names must be at most 200 characters.")
    if name:
        if one("SELECT id FROM barcode WHERE sample_id=%s AND name=%s", key, name):
            raise BadRequest("This barcode name already exists on this sample.")
    else:
        names = {label.casefold() for label, in rows("SELECT name FROM barcode WHERE sample_id=%s", (key,)) if label}
        number = 1
        while f"barcode-{number}" in names:
            number += 1
        name = f"Barcode-{number}"
    return first, second, name


@menu.post("/add_barcode")
def add_barcode():
    key = request.form.get("sample_id", type=int)
    sample_record(key, edit=True)
    try:
        with barcode_lock(key):
            insert_barcode(key, *single_barcode(key))
    except BadRequest as error:
        return sample_page(key, error.description), 400
    return redirect(url_for("menu.view_sample", sample_id=key, show_barcodes=1, _anchor="barcodes"))


@menu.post("/remove_barcode")
def remove_barcode():
    key = request.form.get("sample_id", type=int)
    sample_record(key, edit=True)
    barcode_id = request.form.get("barcode_id", type=int)
    if not barcode_id or request.form.get("confirmed") != "yes":
        raise BadRequest("Confirm the barcode deletion first.")
    with barcode_lock(key):
        if not one("SELECT id FROM barcode WHERE sample_id=%s AND id=%s", key, barcode_id):
            abort(404)
        write("DELETE FROM barcode WHERE sample_id=%s AND id=%s", key, barcode_id)
    return redirect(url_for("menu.view_sample", sample_id=key, show_barcodes=1, _anchor="barcodes"))


@menu.post("/add_authkey")
def add_authkey():
    key = request.form.get("sample_id", type=int)
    sample_record(key, edit=True)
    message = request.form.get("message", "").strip() or datetime.now().strftime("Created on %d %b %Y at %H:%M")
    if len(message) > 200:
        raise BadRequest("The reason for a link can contain up to 200 characters.")
    write("""INSERT INTO sample_auth_key (sample_id,person_id,authkey,message)
             VALUES (%s,%s,%s,%s)""", key, session["person_id"], secrets.token_urlsafe(37), message)
    return redirect(url_for("menu.view_sample", sample_id=key, _anchor="sharing"))


@menu.post("/remove_authkey")
def remove_authkey():
    key = request.form.get("sample_id", type=int)
    sample_record(key, edit=True)
    link_id = request.form.get("authkey_id", type=int)
    if not link_id or not one("SELECT id FROM sample_auth_key WHERE sample_id=%s AND id=%s", key, link_id):
        abort(404)
    write("DELETE FROM sample_auth_key WHERE sample_id=%s AND id=%s", key, link_id)
    return redirect(url_for("menu.view_sample", sample_id=key, _anchor="sharing"))
