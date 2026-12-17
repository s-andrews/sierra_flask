import re
import secrets
import time
from datetime import datetime
from contextlib import nullcontext
from pathlib import Path

from flask import abort, current_app, flash, redirect, render_template, request, send_file, session, url_for
from werkzeug.exceptions import BadRequest

from . import sheets, menu, one, required, rows, settings, write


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
    upload = request.files.get("sample_sheet") or request.files.get("barcode_file")
    if editing and upload:
        return sheets.preview(key, upload)
    if editing:
        confirming = "preview" in request.form
        with sheets.updating(key) if confirming else nullcontext() as old:
            if confirming:
                sheets.confirm(key, old)
            sample_id = key
            complete = sample["is_complete"] if lanes == sample["lanes_required"] else int(lanes == assigned)
            write("""UPDATE sample SET person_id=%s,users_sample_name=%s,sample_type_id=%s,
                     lanes_required=%s,adapter_id=%s,budget_code=%s,search_database_id=%s,
                     run_type_id=%s,is_complete=%s WHERE id=%s""",
                  owner, name, sample_type, lanes, adapter, budget, mapping, run, complete, sample_id)
    else:
        new_sheet = sheets.parse(upload) if upload else None
        sample_id = write("""INSERT INTO sample (person_id,users_sample_name,is_hidden,sample_type_id,
                           lanes_required,adapter_id,budget_code,search_database_id,is_complete,run_qc_lane,
                           submitted_date,run_type_id) VALUES (%s,%s,0,%s,%s,%s,%s,%s,0,0,NOW(),%s)""",
                          owner, name, sample_type, lanes, adapter, budget, mapping, run)
        if new_sheet:
            try:
                with sheets.updating(sample_id) as old:
                    sheets.save(sample_id, old, new_sheet)
            except Exception:
                # The legacy sample table uses MyISAM and cannot roll back.
                write("DELETE FROM sample WHERE id=%s", sample_id)
                raise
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
    sheet = sheets.load(key)
    lanes = rows("""SELECT lane.id,lane.flowcell_id,lane.lane_number FROM lane
                  JOIN run ON run.flowcell_id=lane.flowcell_id WHERE lane.sample_id=%s
                  ORDER BY run.date,lane.lane_number""", (key,))
    can_edit = session.get("person_id") and (session.get("is_admin") or sample["person_id"] == session["person_id"])
    links = []
    if can_edit:
        links = rows("""SELECT id,authkey,message FROM sample_auth_key
                      WHERE sample_id=%s ORDER BY id DESC""", (key,), named=True)
    return render_template("view_sample.html", sample=sample, details=details, notes=notes, sheet=sheet, links=links,
                           lanes=lanes, status=status, can_edit=can_edit, barcode_error=barcode_error,
                           barcodes_locked=can_edit and sheets.barcodes_locked(key))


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


@menu.get("/sample_sheet/template")
def sheet_template():
    return sheets.download(sheets.Sheet(sheets.EXAMPLES, []), "Sierra_sample_sheet.csv")


@menu.get("/sample_sheet/<int:key>")
def download_sheet(key):
    sample = sample_record(key)
    sheet = sheets.load(key)
    if not sheet.entries:
        sheet.entries.append(sheets.Entry(sample["users_sample_name"] or f"Sample-{key}", "", "",
                                          [""] * len(sheet.columns)))
    return sheets.download(sheet, f"Sierra_sample_{key}.csv")


@menu.post("/sample_sheet/<int:key>")
def replace_sheet(key):
    sample_record(key, edit=True)
    if "preview" not in request.form:
        upload = request.files.get("sample_sheet")
        if not upload:
            raise BadRequest("Choose a sample sheet to upload.")
        return sheets.preview(key, upload)
    with sheets.updating(key) as old:
        sheets.confirm(key, old)
    flash("Sample sheet updated.")
    return redirect(url_for("menu.view_sample", sample_id=key, show_barcodes=1, _anchor="barcodes"))


@menu.post("/add_barcode")
def add_barcode():
    key = request.form.get("sample_id", type=int)
    sample_record(key, edit=True)
    try:
        with sheets.updating(key) as old:
            if old.entries and not old.barcoded:
                raise BadRequest("Upload a replacement sheet to convert whole-sample metadata into barcoded rows.")
            aliases = sheets.barcode_aliases()
            first, second = [sheets.sequence(re.sub(r"\s+", "", request.form.get(field, "")), aliases, 1)
                             for field in ("first", "second")]
            if not first:
                raise BadRequest("Enter a First barcode.")
            name = request.form.get("name", "").strip()
            if not name:
                names = {e.name.casefold() for e in old.entries}
                number = 1
                while f"barcode-{number}" in names:
                    number += 1
                name = f"Barcode-{number}"
            entry = sheets.Entry(name, first, second, [""] * len(old.columns))
            new = sheets.Sheet(old.columns, [*old.entries, entry])
            sheets.validate_entries(new.entries)
            sheets.save(key, old, new)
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
    with sheets.updating(key) as old:
        remaining = [e for e in old.entries if e.barcode_id != barcode_id]
        if len(remaining) == len(old.entries):
            abort(404)
        sheets.save(key, old, sheets.Sheet(old.columns, remaining))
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
