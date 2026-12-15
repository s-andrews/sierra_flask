import calendar
import csv
import io
from datetime import date

from flask import Response, abort, flash, redirect, render_template, request, url_for
from werkzeug.exceptions import BadRequest

from . import admin_only, flag, menu, one, required, rows, write
from .mail import send_mail

AUDIENCES = {
    "Users active in the last year": """SELECT DISTINCT person.email FROM person,sample
        WHERE sample.submitted_date >= NOW()-INTERVAL 365 DAY AND sample.person_id=person.id""",
    "Users with samples in the queue": """SELECT DISTINCT person.email FROM person,sample
        WHERE sample.is_complete=0 AND sample.person_id=person.id""",
    "All users": "SELECT email FROM person",
}


@menu.route("/email_users", methods=["GET", "POST"])
def email_users():
    admin_only()
    if request.method == "POST":
        audience = required("which_users")
        if audience not in AUDIENCES:
            abort(400)
        body = required("message")
        subject = request.form.get("subject", "").strip() or "Message from sierra admin"
        if "\n" in subject or "\r" in subject:
            raise BadRequest("The subject must fit on one line.")
        recipients = [email for email, in rows(AUDIENCES[audience]) if email]
        if not recipients:
            raise BadRequest("No matching recipients.")
        try:
            refused = send_mail(subject, body, recipients)
        except (KeyError, OSError, ValueError):
            return render_template("error.html", message="Email delivery failed. Check the SMTP settings."), 502
        accepted = sum(address not in refused for address in recipients)
        flash(f"Mail server accepted {accepted} of {len(recipients)} recipients.")
        return redirect(url_for("menu.email_users"))
    return render_template("email.html", audiences=AUDIENCES)


# Only these table and column names are used in configuration queries.
CONFIG = {
    "instrument": ("Instruments", ("serial_number", "description", "retired"), "retired,available DESC,id"),
    "run_type": ("Run types", ("name", "lanes", "retired"), "retired,name"),
    "adapter": ("Adapters", ("name", "retired"), "name"),
    "sample_type": ("Sample types", ("name", "description", "retired"), "name"),
    "search_database": ("Search databases", ("species", "assembly", "folder"), "species,assembly"),
}
LINKS = {"instrument": ("run_type", "name"), "run_type": ("instrument", "description")}


@menu.get("/configuration")
def configuration():
    admin_only()
    sections = []
    for table, (title, fields, order) in CONFIG.items():
        columns = ["id", *fields]
        if table == "instrument":
            columns.append("available")
        extra = ""
        headers = ["ID", *(column.replace("_", " ").title() for column in columns[1:])]
        if table in LINKS:
            extra = f", (SELECT count(*) FROM run_type_instrument WHERE {table}_id={table}.id)"
            headers.append(CONFIG[LINKS[table][0]][0])
        data = rows(f"SELECT {','.join(columns)}{extra} FROM {table} ORDER BY {order}")
        active = []
        retired = None
        if "retired" in columns:
            index = columns.index("retired")
            headers.pop(index)
            retired = []
            for row in data:
                target = retired if row[index] else active
                target.append(row[:index] + row[index + 1:])
        else:
            active = data
        sections.append(dict(table=table, title=title, headers=headers, active=active, retired=retired))
    return render_template("configuration.html", sections=sections)


@menu.route("/configuration/<table>", methods=["GET", "POST"])
def configure(table):
    admin_only()
    if table not in CONFIG:
        abort(404)
    title, fields, _ = CONFIG[table]
    key = request.args.get("id", type=int)
    record = {}
    if "id" in request.args:
        records = rows(f"SELECT * FROM {table} WHERE id=%s", (key,), named=True)
        if not records:
            abort(404)
        record = records[0]
    links, selected, label = {}, set(), ""
    if table in LINKS:
        other, column = LINKS[table]
        label = CONFIG[other][0]
        links = dict(rows(f"SELECT id,{column} FROM {other} ORDER BY {column}"))
        if key:
            selected = {x for x, in rows(f"SELECT {other}_id FROM run_type_instrument WHERE {table}_id=%s", (key,))}
    if request.method == "GET":
        return render_template("configure.html", title=title, fields=fields, record=record,
                               links=links, selected=selected, label=label)
    values = {}
    for field in fields:
        if field == "retired":
            values[field] = flag(field)
        elif field in ("serial_number", "folder", "assembly"):
            values[field] = request.form.get(field, "").strip()
        else:
            values[field] = required(field)
    if "lanes" in values and (not values["lanes"].isdecimal() or int(values["lanes"]) < 1):
        raise BadRequest("Enter a positive number of lanes.")
    new_links = set(request.form.getlist("links", type=int))
    if not new_links.issubset(links):
        abort(400)
    if key:
        assignments = ",".join(f"{field}=%s" for field in values)
        write(f"UPDATE {table} SET {assignments} WHERE id=%s", *values.values(), key)
    else:
        if table == "instrument":
            values["available"] = 1
        placeholders = ",".join(["%s"] * len(values))
        key = write(f"INSERT INTO {table} ({','.join(values)}) VALUES ({placeholders})", *values.values())
    if table in LINKS:
        for item in selected - new_links:
            write(f"DELETE FROM run_type_instrument WHERE {table}_id=%s AND {other}_id=%s", key, item)
        for item in new_links - selected:
            write(f"INSERT INTO run_type_instrument ({table}_id,{other}_id) VALUES (%s,%s)", key, item)
    flash("Configuration saved.")
    return redirect(url_for("menu.configuration", _anchor=table))


REPORTS = {
    "Runs": (["Run type", "Count"], """SELECT run_type.name,count(run_type.id) FROM run,flowcell,run_type
              WHERE run.date >= %s AND run.date < %s AND run.flowcell_id=flowcell.id
              AND flowcell.run_type_id=run_type.id GROUP BY run_type.id"""),
    "Instruments": (["Instrument ID", "Instrument name", "Count"], """SELECT instrument.id,instrument.description,
              count(instrument.id) FROM run,instrument WHERE run.date >= %s AND run.date < %s
              AND run.instrument_id=instrument.id GROUP BY instrument.id"""),
}


def usage(period):
    data = rows("""SELECT sample.id,sample.users_sample_name,sample.sample_type_id,run_type.name,
                instrument.description,DATE_FORMAT(sample.submitted_date,'%%e %%b %%Y'),
                DATE_FORMAT(sample.received_date,'%%e %%b %%Y'),
                DATE_FORMAT(sample.passed_individual_qc_date,'%%e %%b %%Y'),
                DATE_FORMAT(sample.passed_qc_date,'%%e %%b %%Y'),
                DATE_FORMAT(run.date,'%%e %%b %%Y'),person.first_name,person.last_name,person.email,sample.budget_code
                FROM run,instrument,flowcell,lane,sample,run_type,person WHERE run.date >= %s AND run.date < %s
                AND run.flowcell_id=flowcell.id AND flowcell.run_type_id=run_type.id AND flowcell.id=lane.flowcell_id
                AND lane.sample_id=sample.id AND sample.person_id=person.id AND instrument.id=run.instrument_id
                ORDER BY sample.id,run.date""", period)
    types = dict(rows("SELECT id,name FROM sample_type"))
    grouped = {}
    for key, name, kind, run, instrument, submitted, received, individual, passed, day, first, last, email, budget in data:
        lower = (name or "").lower()
        if key == 1 or "phix" in lower or "empty lane" in lower or "generic" in (instrument or "").lower():
            continue
        row = grouped.setdefault(key, [f"Sample {key} ({name})", types.get(kind, "Unknown"), run, 0,
                                      submitted, received, individual, passed, day, f"{first} {last}", email, budget])
        row[3] += 1
        row[8] = day
    return list(grouped.values())


def report_month(key, default):
    try:
        if key in request.args:  # Existing bookmarked reports use YYYY-MM.
            return date.fromisoformat(request.args[key] + "-01")
        return date(int(request.args.get(key + "_year", default.year)),
                    int(request.args.get(key + "_month", default.month)), 1)
    except ValueError:
        raise BadRequest("Select a valid month and year.") from None


def csv_cell(value):
    # Keep user-entered text from being interpreted as a spreadsheet formula.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def report_csv(filename, headers, data):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in data:
        writer.writerow(map(csv_cell, row))
    return Response(output.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "private, no-store",
    })


@menu.get("/reports")
def reports():
    admin_only()
    today = date.today().replace(day=1)
    start = report_month("from", today)
    end = report_month("to", today)
    if start > end or end == date.max.replace(day=1):
        raise BadRequest("Select a valid range of months.")
    # Use the first day of the following month as the exclusive upper bound.
    period = (start, date(end.year + (end.month == 12), end.month % 12 + 1, 1))
    kind = request.args.get("report_type")
    headers, data = [], []
    if kind == "Usage":
        headers = ["Sample", "Type", "Run type", "Lanes", "Submitted", "Received", "Individual QC",
                   "Passed QC", "Last run", "Owner", "Email", "Budget"]
        data = usage(period)
    elif kind in REPORTS:
        headers, sql = REPORTS[kind]
        data = rows(sql, period)
    elif kind:
        abort(400)
    if headers and request.args.get("format") == "csv":
        filename = f"sierra-{kind.lower()}-{start:%Y-%m}-to-{end:%Y-%m}.csv"
        return report_csv(filename, headers, data)
    return render_template("reports.html", headers=headers, data=data, start=start, end=end,
                           months=calendar.month_name, years=range(max(today.year, end.year), min(2009, start.year) - 1, -1))
