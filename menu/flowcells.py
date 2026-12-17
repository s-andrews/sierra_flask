from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import date, timedelta
from itertools import product

from flask import abort, flash, redirect, render_template, request, url_for
from werkzeug.exceptions import BadRequest

from . import admin_only, menu, one, required, rows, settings, write
from .mail import send_mail


@menu.route("/new_flowcell", methods=["GET", "POST"])
def flowcell():
    admin_only()
    if "flowcell_id" in request.args:
        key = request.args.get("flowcell_id", type=int)
        if not key:
            abort(400)
        with flowcell_lock(key):
            return layout(key)
    if request.method == "POST":
        serial = required("serial")
        run_type = request.form.get("run_type", type=int)
        run = one("SELECT lanes FROM run_type WHERE id=%s", run_type)
        if not run or not run[0] or run[0] < 1:
            raise BadRequest("Select a valid run type with at least one lane.")
        if one("SELECT id FROM flowcell WHERE serial_number=%s", serial):
            raise BadRequest("That serial number is already registered.")
        key = write("INSERT INTO flowcell (serial_number,run_type_id,available_lanes) VALUES (%s,%s,%s)",
                    serial, run_type, run[0])
        flash("Flowcell created.")
        return redirect(url_for("menu.flowcell", flowcell_id=key))
    types = rows("""SELECT r.id,r.name,r.retired,coalesce(sum(greatest(0,s.lanes_required -
                 (SELECT count(*) FROM lane WHERE sample_id=s.id))),0)
                 FROM run_type r LEFT JOIN sample s ON s.run_type_id=r.id AND s.is_complete=0
                 AND s.received_date IS NOT NULL AND s.passed_qc_date IS NOT NULL
                 GROUP BY r.id,r.name,r.retired ORDER BY r.name""")
    groups = {"Waiting samples": [], "Other active run types": [], "Other retired run types": []}
    for type_id, name, retired, count in types:
        group = "Waiting samples" if count else "Other retired run types" if retired else "Other active run types"
        groups[group].append((type_id, name, retired, count))
    pending = rows("""SELECT f.id,f.serial_number,r.name,f.available_lanes FROM flowcell f,run_type r
                    WHERE f.run_type_id=r.id AND f.run_id IS NULL ORDER BY f.id DESC""")
    return render_template("flowcell.html", groups=groups, pending=pending)


class BarcodeClash(ValueError):
    """A barcode combination is already in use on the selected lane."""


def layout(key):
    cell = one("""SELECT f.serial_number,f.available_lanes,f.run_type_id,r.name,f.run_id
                FROM flowcell f,run_type r WHERE f.id=%s AND f.run_type_id=r.id""", key)
    if not cell:
        abort(404)
    serial, capacity, run_type, title, run_id = cell
    run = one("""SELECT run.id,run.date,run.run_folder_name,instrument.description
                 FROM run LEFT JOIN instrument ON run.instrument_id=instrument.id
                 WHERE run.flowcell_id=%s""", key)
    occupied = rows("""SELECT lane.lane_number,lane.id,sample.id,sample.users_sample_name
                     FROM lane,sample WHERE lane.sample_id=sample.id AND lane.flowcell_id=%s
                     ORDER BY lane.lane_number,lane.id""", (key,))
    if request.method == "POST" and "remove_lane" in request.form:
        if run_id or run:
            raise BadRequest("Samples cannot be removed after a run has been created.")
        lane_id = request.form.get("remove_lane", type=int)
        sample_id = next((row[2] for row in occupied if row[1] == lane_id), None)
        if sample_id is None:
            raise BadRequest("That lane is no longer assigned to this flowcell.")
        write("DELETE FROM lane WHERE id=%s AND flowcell_id=%s", lane_id, key)
        write("UPDATE sample SET is_complete=0 WHERE id=%s", sample_id)
        flash(f"Sample {sample_id} removed from flowcell {serial}.")
        return redirect(url_for("menu.flowcell", flowcell_id=key))
    assignments = {number: [] for number in range(1, capacity + 1)}
    for number, lane_id, sample_id, name in occupied:
        if number in assignments:
            assignments[number].append((lane_id, sample_id, name))
    default_lane = next((number for number, entries in assignments.items() if not entries), 1)
    choices = {}
    if not run_id and not run:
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
        try:
            if number not in assignments or sample not in choices:
                raise BadRequest("That lane or sample is unavailable.")
            entries = assignments[number]
            if entries:
                snapshot = ",".join(str(lane_id) for lane_id, _, _ in entries)
                if request.form.get("confirmed_assignments") != snapshot:
                    raise BadRequest("Confirm the current lane assignments before adding another sample.")
            assign_sample(key, number, sample, [sid for _, sid, _ in entries])
        except BarcodeClash as error:
            flash(f"Barcode clash on lane {number}. {error} Sample {sample} was not added.", "error")
        except BadRequest as error:
            subject = f"Sample {sample}" if sample else "The sample"
            destination = f" to lane {number}" if number else ""
            flash(f"{subject} was not added{destination}. {error.description}", "error")
        return redirect(url_for("menu.flowcell", flowcell_id=key))
    return render_template("layout.html", title=title, occupied=occupied, choices=choices,
                           assignments=assignments, default_lane=default_lane, key=key, run=run, run_id=run_id)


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


def assign_sample(key, number, sample, occupants):
    if sample in occupants:
        raise BadRequest("This sample is already assigned to that lane.")
    sample_ids = [*occupants, sample]
    with ExitStack() as locks:
        # Keep barcode edits and sheet replacements out of the check/insert window.
        for sid in sorted(sample_ids):
            locks.enter_context(barcode_lock(sid))
        if occupants:
            validate_lane_barcodes(sample_ids)
        write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,%s)", key, sample, number)
        write("""UPDATE sample SET is_complete=1 WHERE id=%s AND lanes_required=
                 (SELECT count(*) FROM lane WHERE sample_id=%s)""", sample, sample)


def validate_lane_barcodes(sample_ids, replacement=None):
    placeholders = ",".join(["%s"] * len(sample_ids))
    data = rows(f"""SELECT sample_id,5_prime_barcode,3_prime_barcode FROM barcode
                    WHERE sample_id IN ({placeholders})""", sample_ids)
    codes = defaultdict(list)
    for sid, first, second in data:
        codes[sid].append((first, second))

    if replacement is not None:
        sid, proposed = replacement
        codes[sid] = proposed
    lengths = None
    seen = {}
    for sid in sample_ids:
        if not codes[sid]:
            raise BadRequest(f"Sample {sid} has no barcodes. A shared lane requires barcodes for every sample.")
        for first, second in codes[sid]:
            # A colon separates alternatives in the same barcode field.
            left = (first or "").strip().upper().split(":")
            right = (second or "").strip().upper().split(":")
            if not all(left) or (len(right) > 1 and not all(right)):
                raise BadRequest(f"Sample {sid} has an incomplete barcode entry.")
            for pair in product(left, right):
                sizes = tuple(map(len, pair))
                if lengths is None:
                    lengths = sizes
                elif bool(sizes[1]) != bool(lengths[1]):
                    existing, incoming = ("double", "single") if lengths[1] else ("single", "double")
                    raise BadRequest(
                        "Single and double barcodes cannot share a lane. "
                        f"The lane uses {existing} barcodes and sample {sid} uses {incoming} barcodes."
                    )
                elif sizes != lengths:
                    differences = [
                        f"{field} barcode length in the lane is {lengths[i]} bp. "
                        f"Sample {sid} has {sizes[i]} bp ({pair[i]})."
                        for i, field in enumerate(("First", "Second")) if sizes[i] != lengths[i]
                    ]
                    raise BadRequest("Samples sharing a lane must have barcode sequences of the same length. "
                                     + " ".join(differences))
                if pair in seen and seen[pair] != sid:
                    sequence = " / ".join(filter(None, pair))
                    raise BarcodeClash(f"Samples {seen[pair]} and {sid} both use {sequence}.")
                seen[pair] = sid


@contextmanager
def flowcell_lock(key):
    # The legacy MyISAM tables have no row locks or unique run.flowcell_id.
    # Serialize lane assignment and run creation for this flowcell only.
    if request.method != "POST":
        yield
        return
    name = f"sierra.flowcell.{key}"
    if one("SELECT GET_LOCK(%s,5)", name) != (1,):
        abort(409, "This flowcell is being updated. Please try again.")
    try:
        yield
    finally:
        one("SELECT RELEASE_LOCK(%s)", name)


@menu.route("/create_run", methods=["GET", "POST"])
def create_run():
    admin_only()
    key = request.values.get("flowcell_id", type=int)
    if not key or key < 1:
        abort(400)
    with flowcell_lock(key):
        cell = one("""SELECT flowcell.serial_number,flowcell.available_lanes,run_type.name,
                    run_type.id,flowcell.run_id FROM flowcell,run_type
                    WHERE flowcell.id=%s AND flowcell.run_type_id=run_type.id""", key)
        if not cell:
            abort(404)
        serial, capacity, title, run_type, run_id = cell
        if run_id or one("SELECT id FROM run WHERE flowcell_id=%s", key):
            raise BadRequest("This flowcell already has a run.")
        samples = rows("""SELECT sample_id,sample.users_sample_name,person.email,person.first_name,person.last_name,lane.lane_number
                        FROM lane,sample,person WHERE lane.flowcell_id=%s AND lane.sample_id=sample.id
                        AND sample.person_id=person.id ORDER BY lane.lane_number,lane.id""", (key,))
        if not samples:
            raise BadRequest("Assign at least one sample before creating a run.")
        machines = rows("""SELECT instrument.id,instrument.serial_number,instrument.description
                         FROM run_type_instrument,instrument WHERE run_type_instrument.run_type_id=%s
                         AND run_type_instrument.instrument_id=instrument.id AND instrument.retired!=1
                         AND instrument.available=1""", (run_type,))
        today = date.today()
        tomorrow = today + timedelta(days=1)
        if request.method == "GET":
            options = [(mid, f"{desc} ({code})" if desc and code else desc or code or mid)
                       for mid, code, desc in machines]
            first = machines[0][1] if machines else ""
            folder = f"{today:%y%m%d}_{first or ''}_0001_{serial}"
            return render_template("new_run.html", key=key, serial=serial, capacity=capacity,
                                   assigned=len({row[5] for row in samples}), title=title, machines=options,
                                   today=today, tomorrow=tomorrow, folder=folder)

        machine = request.form.get("machine_id", type=int)
        if machine not in {row[0] for row in machines}:
            raise BadRequest("Choose an available instrument for this run type.")
        try:
            day = date.fromisoformat(request.form.get("date", ""))
        except ValueError:
            raise BadRequest("Enter a valid run date.") from None
        if day.year < 2009 or day > tomorrow:
            raise BadRequest("The run date must be between 1 January 2009 and tomorrow.")
        folder = required("run_folder").strip("/")
        if not folder or len(folder) > 100 or folder in (".", "..") or "/" in folder or "\x00" in folder:
            raise BadRequest("Enter a single run folder name of up to 100 characters.")
        run_id = write("""INSERT INTO run (flowcell_id,instrument_id,date,run_folder_name)
                        VALUES (%s,%s,%s,%s)""", key, machine, day, folder)
        write("UPDATE flowcell SET run_id=%s WHERE id=%s", run_id, key)

    flash(f"Run {run_id} created for flowcell {serial}.")
    notify_run(key, title, samples)
    return redirect(url_for("home"))


def notify_run(key, title, samples):
    observers = set(settings.get("NOTIFY_ABOUT_RUNS", []))
    grouped = defaultdict(list)
    for sample_id, name, email, first, last, _ in samples:
        label = f"Sample {sample_id} {name}"
        if email and email not in observers:
            grouped[email].append(label)
        for address in observers:
            grouped[address].append(f"{label} ({first} {last})")
    failed = 0
    for address, labels in grouped.items():
        body = render_template("new_run_email.txt", key=key, title=title, samples=labels)
        try:
            refused = send_mail("New Sequencing Run Started", body, [address], private=True)
            if refused:
                failed += 1
        except (KeyError, OSError, ValueError):
            failed += 1
    if failed:
        flash(f"Delivery failed for {failed} run notification(s). The run is saved.")
