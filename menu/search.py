from datetime import date

from flask import abort, flash, redirect, render_template, request, session, url_for
from werkzeug.exceptions import BadRequest

from . import admin_only, database, menu, rows, settings


def decode_lane_column(row, index):
    # Some servers report concatenated numbers as binary strings.
    value = row[index]
    if isinstance(value, bytes):
        return (*row[:index], value.decode("ascii"), *row[index + 1:])
    return row


def owners():
    if session["is_admin"]:
        people = rows("SELECT id,first_name,last_name FROM person ORDER BY last_name,first_name DESC")
    else:
        people = rows("""SELECT person.id,person.first_name,person.last_name FROM person,person_permission
                         WHERE person_permission.permission_person_id=%s AND person_permission.owner_person_id=person.id
                         ORDER BY person.last_name,person.first_name DESC""", (session["person_id"],))
    return [(key, f"{first} {last}") for key, first, last in people]


@menu.get("/search")
def search():
    args = request.args
    kind = args.get("kind")
    if kind in ("runs", "people"):
        admin_only()
    users = owners()
    runs = {"Active run types": [], "Retired run types": []}
    if session["is_admin"]:
        for key, name, retired in rows("SELECT id,name,retired FROM run_type ORDER BY name"):
            runs["Retired run types" if retired else "Active run types"].append((key, name))
    choices = dict(users=users, types=rows("SELECT id,name FROM sample_type ORDER BY name"), runs=runs)
    if not kind:
        return render_template("search.html", **choices)
    params = []
    filters = []

    def match(key, column, numeric=False):
        value = args.get(key, "").strip()
        if not value:
            return
        if numeric and not value.isdecimal():
            raise BadRequest("IDs must be numbers.")
        if "*" in value:
            filters.append(column + " LIKE %s")
            params.append(value.replace("%", r"\%").replace("_", r"\_").replace("*", "%"))
        else:
            filters.append(column + "=%s")
            params.append(value)

    if kind == "samples":
        headers = ["ID", "Sample", "Type", "Lanes requested", "Received", "Owner", "Run lane IDs"]
        link = url_for("menu.view_sample") + "?sample_id="
        sql = """SELECT sample.id,sample.users_sample_name,sample_type.name,sample.lanes_required,
                 sample.received_date,concat_ws(' ',person.first_name,person.last_name),
                 (SELECT group_concat(lane.id) FROM lane,flowcell,run WHERE lane.sample_id=sample.id
                  AND lane.flowcell_id=flowcell.id AND flowcell.run_id=run.id)
                 FROM sample LEFT JOIN sample_type ON sample_type.id=sample.sample_type_id
                 JOIN person ON sample.person_id=person.id"""
        if not session["is_admin"]:
            filters.append("person.id IN (SELECT owner_person_id FROM person_permission WHERE permission_person_id=%s)")
            params.append(session["person_id"])
        match("user", "person.id", True)
        match("name", "sample.users_sample_name")
        match("sample_id", "sample.id", True)
        match("sample_type", "sample.sample_type_id", True)
        if args.get("lane_id"):
            if not args["lane_id"].isdecimal():
                raise BadRequest("Lane IDs must be numbers.")
            filters.append("sample.id IN (SELECT sample_id FROM lane WHERE id=%s)")
            params.append(args["lane_id"])
        if args.get("status") in ("Active", "Complete"):
            filters.append("sample.is_complete=%s")
            params.append(int(args["status"] == "Complete"))
        column = {"submitted": "sample.submitted_date", "accepted": "sample.received_date"}.get(args.get("date_type"))
    elif kind == "runs":
        headers = ["Run ID", "Folder", "Date", "Flowcell ID", "Run type", "Instrument"]
        link = url_for("menu.flowcell") + "?flowcell_id="
        sql = """SELECT run.id,run.run_folder_name,run.date,run.flowcell_id,run_type.name,instrument.description
                 FROM run JOIN flowcell ON run.flowcell_id=flowcell.id
                 JOIN run_type ON flowcell.run_type_id=run_type.id JOIN instrument ON run.instrument_id=instrument.id"""
        match("run_id", "run.id", True)
        match("flowcell_id", "run.flowcell_id", True)
        match("run_type", "run_type.id", True)
        match("name", "run.run_folder_name")
        column = "run.date"
    elif kind == "people":
        headers = ["ID", "First name", "Last name", "Email", "Active", "Complete"]
        link = url_for("menu.details") + "?person_id="
        sql = """SELECT id,first_name,last_name,email,
                 (SELECT count(*) FROM sample WHERE person_id=person.id AND is_complete=0),
                 (SELECT count(*) FROM sample WHERE person_id=person.id AND is_complete=1) FROM person"""
        for field in ("first_name", "last_name", "email"):
            match(field, field)
        column = None
    else:
        abort(400)
    if column:
        try:
            start = date.fromisoformat(args["from"]) if args.get("from") else None
            end = date.fromisoformat(args["to"]) if args.get("to") else None
        except ValueError:
            raise BadRequest("Enter a valid date.") from None
        if start and end and start > end:
            raise BadRequest("From date must be on or before To date.")
        if start:
            filters.append(f"{column} >= %s")
            params.append(start)
        if end:
            filters.append(f"{column} < DATE_ADD(%s, INTERVAL 1 DAY)")
            params.append(end)
    if filters:
        sql += " WHERE " + " AND ".join(filters)
    if kind == "people":
        sql += " ORDER BY last_name,first_name"
    results = rows(sql, params)
    if kind == "samples":
        results = [decode_lane_column(row, 6) for row in results]
    return render_template("search.html", headers=headers, results=results, link=link, **choices)


@menu.get("/show_queue")
def queue():
    if not session["is_admin"]:
        if settings.get("PUBLIC_QUEUE") != "1":
            abort(403)
        headers = ["Run type", "Lanes", "Owner", "Submitted", "Received", "Passed QC"]
        data = rows("""SELECT run_type.name,sample.lanes_required,
                     IF(person.anonymous,'[Anonymous user]',concat_ws(' ',person.first_name,person.last_name)),
                     DATE_FORMAT(sample.submitted_date,'%e %b %Y'),
                     DATE_FORMAT(sample.received_date,'%e %b %Y'),
                     DATE_FORMAT(sample.passed_qc_date,'%e %b %Y')
                     FROM sample,person,run_type WHERE sample.is_complete!=1 AND sample.run_type_id=run_type.id
                     AND sample.person_id=person.id ORDER BY run_type.name,sample.submitted_date DESC""")
        return render_template("queue.html", headers=headers, groups={"": data})
    headers = ["ID", "Name", "Run type", "Owner", "Lanes run", "Received", "Individual QC", "Final QC"]
    data = rows("""SELECT sample.id,sample.users_sample_name,run_type.name,concat_ws(' ',person.first_name,person.last_name),
                 CONCAT((SELECT count(*) FROM lane WHERE sample_id=sample.id),'/',sample.lanes_required),
                 DATE_FORMAT(sample.received_date,'%e %b %Y'),
                 DATE_FORMAT(sample.passed_individual_qc_date,'%e %b %Y'),
                 DATE_FORMAT(sample.passed_qc_date,'%e %b %Y')
                 FROM sample,person,run_type WHERE sample.is_complete!=1 AND sample.person_id=person.id
                 AND sample.run_type_id=run_type.id ORDER BY sample.submitted_date""")
    groups = {}
    for row in data:
        row = decode_lane_column(row, 4)
        groups.setdefault(row[2].partition(" ")[0], []).append(row)
    return render_template("queue.html", headers=headers, groups=groups)


@menu.post("/show_queue")
def advance_queue():
    admin_only()
    sample_id = request.form.get("sample_id", type=int)
    action = request.form.get("action")
    if not sample_id or sample_id < 1:
        abort(400)

    # Guard the transition in the UPDATE so a stale form cannot overwrite a date.
    params = (sample_id,)
    if action == "receive_sample":
        sql = """UPDATE sample SET received_date=NOW(),received_by_person_id=%s
                 WHERE id=%s AND is_complete!=1 AND received_date IS NULL"""
        params = (session["person_id"], sample_id)
    elif action == "pass_individual_qc_sample":
        sql = """UPDATE sample SET passed_individual_qc_date=NOW()
                 WHERE id=%s AND is_complete!=1 AND received_date IS NOT NULL
                 AND passed_individual_qc_date IS NULL"""
    elif action == "pass_qc_sample":
        sql = """UPDATE sample SET passed_qc_date=NOW()
                 WHERE id=%s AND is_complete!=1 AND received_date IS NOT NULL
                 AND passed_individual_qc_date IS NOT NULL AND passed_qc_date IS NULL"""
    else:
        abort(400)
    with database().cursor() as cursor:
        cursor.execute(sql, params)
        if not cursor.rowcount:
            flash(f"Sample {sample_id} was unchanged. That action is unavailable.")
    return redirect(url_for("menu.queue", _anchor=f"sample-{sample_id}"))
