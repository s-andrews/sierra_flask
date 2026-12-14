import re
from pathlib import Path

from flask import abort, current_app, flash, redirect, render_template, request, session
from werkzeug.exceptions import BadRequest

from . import menu, one, required, rows, settings, write
from .search import owners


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


def barcode_sheet(upload):
    if not upload:
        return []
    aliases = {}
    path = Path(current_app.root_path) / "conf/barcode_aliases.txt"
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "\t" in line:
            key, value = line.split("\t", 1)
            aliases[key] = value.strip()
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


def options(table):
    return {key: ("[Retired] " if retired else "") + name
            for key, name, retired in rows(f"SELECT id,name,retired FROM {table} ORDER BY retired,name")
            if not retired or session["is_admin"]}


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
    previous = request.args.get("last_sample_id", type=int)
    sample = sample_record(previous, edit=True) if previous else {}
    runs = options("run_type")
    types = options("sample_type")
    adapters = options("adapter")
    databases = {key: f"{species} {assembly or ''}" for key, species, assembly in
                 rows("SELECT id,species,assembly FROM search_database ORDER BY species,assembly DESC")}
    users = dict(owners()) if session["is_admin"] else {}
    codes = budgets()
    if request.method == "GET":
        return render_template("sample.html", sample=sample, runs=runs, types=types, adapters=adapters,
                               databases=databases, users=users, codes=codes)
    name = required("name")
    if len(name) > 50:
        raise BadRequest("Sample names can contain at most 50 characters.")
    owner = session["person_id"]
    lanes = 1
    if session["is_admin"]:
        owner = choice("user", users)
        lanes = request.form.get("lanes_required", type=int)
        if lanes is None or not 1 <= lanes <= 20:
            raise BadRequest("Enter between 1 and 20 lanes.")
    budget = request.form.get("budget", "")
    if budget and budget not in codes:
        raise BadRequest("Invalid budget code.")
    run = choice("type", runs)
    sample_type = choice("sample_type", types, True)
    adapter = choice("adapter", adapters, True)
    mapping = choice("database", databases, True)
    barcodes = barcode_sheet(request.files.get("barcode_file"))
    sample_id = write("""INSERT INTO sample (person_id,users_sample_name,is_hidden,sample_type_id,
                       lanes_required,adapter_id,budget_code,search_database_id,is_complete,run_qc_lane,
                       submitted_date,run_type_id) VALUES (%s,%s,0,%s,%s,%s,%s,%s,0,0,NOW(),%s)""",
                      owner, name, sample_type, lanes, adapter, budget, mapping, run)
    for first, second, label in barcodes:
        write("""INSERT INTO barcode (sample_id,5_prime_barcode,3_prime_barcode,name)
                 VALUES (%s,%s,%s,%s)""", sample_id, first, second, label)
    notes = [request.form.get("note", "").strip()]
    if owner != session["person_id"]:
        notes.insert(0, f"Sample created by Admin {session['first_name']} {session['last_name']}")
    for note in filter(None, notes):
        write("INSERT INTO sample_note (sample_id,person_id,date,note) VALUES (%s,%s,NOW(),%s)",
              sample_id, session["person_id"], note)
    flash(f"Sample {sample_id} registered.")
    return redirect(f"/edit_sample?last_sample_id={sample_id}")


@menu.get("/view_sample")
def view_sample():
    key = request.args.get("sample_id", type=int)
    sample = sample_record(key)
    details = rows("""SELECT concat_ws(' ',p.first_name,p.last_name),t.name,r.name,a.name,s.lanes_required,
                    DATE_FORMAT(s.submitted_date,'%%e %%b %%Y'),DATE_FORMAT(s.received_date,'%%e %%b %%Y'),
                    DATE_FORMAT(s.passed_qc_date,'%%e %%b %%Y')
                    FROM sample s JOIN person p ON p.id=s.person_id LEFT JOIN sample_type t ON t.id=s.sample_type_id
                    LEFT JOIN run_type r ON r.id=s.run_type_id LEFT JOIN adapter a ON a.id=s.adapter_id WHERE s.id=%s""", (key,))
    notes = rows("SELECT DATE_FORMAT(date,'%%e %%b %%Y'),note FROM sample_note WHERE sample_id=%s ORDER BY date", (key,))
    codes = rows("SELECT name,5_prime_barcode,3_prime_barcode FROM barcode WHERE sample_id=%s", (key,))
    lanes = rows("SELECT id,flowcell_id,lane_number FROM lane WHERE sample_id=%s", (key,))
    return render_template("view_sample.html", sample=sample, details=details, notes=notes, codes=codes, lanes=lanes)
