from flask import abort, flash, redirect, render_template, request
from werkzeug.exceptions import BadRequest

from . import admin_only, menu, one, required, rows, write


@menu.route("/new_flowcell", methods=["GET", "POST"])
def flowcell():
    admin_only()
    if "flowcell_id" in request.args:
        return layout(request.args.get("flowcell_id", type=int))
    if request.method == "POST":
        serial = required("serial")
        run_type = request.form.get("run_type", type=int)
        run = one("SELECT lanes FROM run_type WHERE id=%s AND NOT retired", run_type)
        if not run or not run[0]:
            raise BadRequest("Select an active run type.")
        if one("SELECT id FROM flowcell WHERE serial_number=%s", serial):
            raise BadRequest("That serial number is already registered.")
        key = write("INSERT INTO flowcell (serial_number,run_type_id,available_lanes) VALUES (%s,%s,%s)",
                    serial, run_type, run[0])
        flash("Flowcell created.")
        return redirect(f"/new_flowcell?flowcell_id={key}")
    types = rows("""SELECT r.id,r.name,coalesce(sum(s.lanes_required -
                 (SELECT count(*) FROM lane WHERE sample_id=s.id)),0)
                 FROM run_type r LEFT JOIN sample s ON s.run_type_id=r.id AND s.is_complete=0
                 AND s.received_date IS NOT NULL AND s.passed_qc_date IS NOT NULL
                 WHERE NOT r.retired GROUP BY r.id,r.name ORDER BY r.name""")
    pending = rows("""SELECT f.id,f.serial_number,r.name,f.available_lanes FROM flowcell f,run_type r
                    WHERE f.run_type_id=r.id AND f.run_id IS NULL ORDER BY f.id DESC""")
    return render_template("flowcell.html", types=types, pending=pending)


def layout(key):
    cell = one("""SELECT f.serial_number,f.available_lanes,f.run_type_id,r.name,f.run_id
                FROM flowcell f,run_type r WHERE f.id=%s AND f.run_type_id=r.id""", key)
    if not cell:
        abort(404)
    serial, capacity, run_type, title, run_id = cell
    occupied = rows("""SELECT lane.lane_number,lane.id,sample.id,sample.users_sample_name
                     FROM lane,sample WHERE lane.sample_id=sample.id AND lane.flowcell_id=%s
                     ORDER BY lane.lane_number""", (key,))
    free = sorted(set(range(1, capacity + 1)) - {row[0] for row in occupied})
    choices = {}
    if not run_id and free:
        data = rows("""SELECT s.id,s.users_sample_name,p.first_name,p.last_name,r.name,s.lanes_required,
                     (SELECT count(*) FROM lane WHERE sample_id=s.id)
                     FROM sample s JOIN person p ON p.id=s.person_id JOIN run_type r ON r.id=s.run_type_id
                     WHERE s.is_complete!=1 AND s.passed_qc_date IS NOT NULL
                     ORDER BY s.run_type_id=%s DESC,s.id""", (run_type,))
        choices = {sid: f"{sid} · {name} · {first} {last} · {kind} ({used}/{needed})"
                   for sid, name, first, last, kind, needed, used in data if used < needed}
    if request.method == "POST":
        number = request.form.get("lane_number", type=int)
        sample = request.form.get("sample_id", type=int)
        if number not in free or sample not in choices:
            raise BadRequest("That lane or sample is unavailable.")
        write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,%s)", key, sample, number)
        write("""UPDATE sample SET is_complete=1 WHERE id=%s AND lanes_required=
                 (SELECT count(*) FROM lane WHERE sample_id=%s)""", sample, sample)
        return redirect(f"/new_flowcell?flowcell_id={key}")
    return render_template("layout.html", serial=serial, title=title, occupied=occupied, choices=choices, free=free)
