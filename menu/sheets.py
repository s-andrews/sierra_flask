"""Round-trip CSV sample sheets with metadata keyed by stable barcode IDs."""
import csv
import hashlib
import io
import json
import re
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import NamedTuple

from flask import Response, abort, current_app, render_template, request, session
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import BadRequest

from . import database, one, rows, write
from .flowcells import BarcodeClash, barcode_lock, flowcell_lock, validate_lane_barcodes

HEADER = ["Name", "Barcode1", "Barcode2"]
EXAMPLES = ["Genotype", "Cell_type", "Treatment", "Replicate"]
MAX_BYTES = 2 * 1024 * 1024


class Entry(NamedTuple):
    name: str
    first: str
    second: str
    values: list
    barcode_id: int | None = None

    @property
    def pair(self):
        return self.first.upper(), self.second.upper()


@dataclass
class Sheet:
    columns: list
    entries: list
    revision: int = 0
    updated: str = ""
    author: str = ""

    @property
    def barcoded(self):
        return bool(self.entries and self.entries[0].first)

    @property
    def fingerprint(self):
        data = json.dumps([self.revision, self.columns, self.entries])
        return hashlib.sha256(data.encode()).hexdigest()


def barcode_aliases():
    aliases = {}
    path = Path(current_app.root_path) / "conf/barcode_aliases.txt"
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "\t" in line:
            key, value = line.split("\t", 1)
            aliases[key] = value.strip()
    return aliases


def sequence(value, aliases, line):
    value = value.strip().upper()
    if value and not re.fullmatch("[GATC:]+", value):
        value = aliases.get(value, value).upper()
    if len(value) > 50 or (value and not session["is_admin"] and not re.fullmatch("[GATC:]+", value)):
        raise BadRequest(f"Invalid barcode or alias on line {line}.")
    parts = value.split(":")
    if value and (not all(parts) or len(set(map(len, parts))) != 1):
        raise BadRequest(f"Incomplete or inconsistent barcode alternatives on line {line}.")
    return value


def validate_entries(entries):
    names, pairs = set(), set()
    lengths = None
    for number, entry in enumerate(entries, 1):
        if not entry.name.strip() or len(entry.name) > 200 or entry.name.casefold() in names:
            raise BadRequest(f"Row {number} needs a unique name of 1 to 200 characters.")
        names.add(entry.name.casefold())
        if not entry.first:
            if entry.second or len(entries) != 1:
                raise BadRequest("Leave both barcodes empty only for a single whole-sample row.")
            continue
        try:
            entry.name.encode("cp1252")
        except UnicodeEncodeError:
            raise BadRequest(f"Row {number} has a name outside the legacy barcode table's character set.") from None
        for pair in product(*(v.split(":") for v in entry.pair)):
            sizes = tuple(map(len, pair))
            if lengths is not None and sizes != lengths:
                raise BadRequest(f"Inconsistent barcode lengths on row {number}.")
            if pair in pairs:
                raise BadRequest(f"Duplicate barcode combination on row {number}.")
            lengths = sizes
            pairs.add(pair)


def protect_cell(text):
    # Export formula-like cells as literal text in spreadsheet applications.
    # Escape a leading apostrophe too so Sierra can restore the original value.
    if text.startswith("'") or text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def restore_cell(text):
    if text.startswith("'") and protect_cell(text[1:]) == text:
        return text[1:]
    return text


def parse(upload):
    raw = upload.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise BadRequest("Sample sheets must be at most 2 MiB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BadRequest("Save the sheet as CSV UTF-8 (comma delimited).") from None
    if "\x00" in text:
        raise BadRequest("Invalid text. Save the sheet as CSV UTF-8 (comma delimited).")
    # Recognise old TSV headers and headerless barcode files even when renamed.
    first_line = text.lstrip("\r\n").partition("\n")[0]
    legacy = "\t" in first_line and not re.match(r'^ *"?Name"? *,', first_line, re.I)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter="\t" if legacy else ",", strict=True)
    aliases = barcode_aliases()
    header, entries = None, []
    try:
        for fields in reader:
            line = reader.line_num
            if not fields:
                continue
            fields = [restore_cell(value) for value in fields]
            if header is None:
                header = [x.strip() for x in fields]
                if [x.casefold() for x in header[:3]] == [x.casefold() for x in HEADER]:
                    if any(not x for x in header) or len(set(x.casefold() for x in header)) != len(header):
                        raise BadRequest("Every column needs a unique, non-empty heading.")
                    continue
                if len(fields) not in (2, 3) or any(x.casefold() in ("barcode1", "barcode2") for x in header):
                    raise BadRequest("Start the sheet with Name, Barcode1 and Barcode2, separated by commas.")
                header = []  # Legacy barcode sheets have no header and 2 or 3 columns.
            if header and len(fields) != len(header):
                raise BadRequest(f"Expected {len(header)} columns on line {line}, found {len(fields)}.")
            if not header:
                if len(fields) not in (2, 3) or not fields[1].strip():
                    raise BadRequest(f"Invalid legacy barcode sheet on line {line}. Include a header for metadata.")
                if len(fields) == 2:
                    fields.append("")
                fields[0] = fields[0] or f"Barcode-{len(entries) + 1}"
            name, first, second, *values = fields
            entries.append(Entry(name, sequence(first, aliases, line), sequence(second, aliases, line), values))
            if len(entries) > 10000:
                raise BadRequest("A sample sheet can contain up to 10,000 rows.")
    except csv.Error as error:
        raise BadRequest(f"Invalid sample sheet on line {reader.line_num}: {error}") from None
    if not entries:
        raise BadRequest("Add at least one data row to the sample sheet.")
    validate_entries(entries)
    return Sheet(header[3:], entries)


def download(sheet, filename):
    output = io.StringIO(newline="")
    writer = csv.writer(output, dialect="excel")
    writer.writerow(HEADER + [protect_cell(field) for field in sheet.columns])
    for entry in sheet.entries:
        writer.writerow([protect_cell(cell) for cell in (entry.name, entry.first, entry.second, *entry.values)])
    return Response(output.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def load(key):
    record = one("""SELECT s.metadata,s.revision,DATE_FORMAT(s.updated,'%%e %%b %%Y'),
                    CONCAT_WS(' ',p.first_name,p.last_name) FROM sample_sheet s
                    LEFT JOIN person p ON p.id=s.updated_by WHERE s.sample_id=%s""", key)
    sheet = Sheet([], [])
    ordered = []
    if record:
        data = json.loads(record[0])
        sheet = Sheet(data["columns"], [], *record[1:])
        ordered = data["rows"]
    codes = {bid: Entry(name or f"Barcode-{bid}", first or "", second or "", [""] * len(sheet.columns), bid)
             for bid, name, first, second in rows("""SELECT id,name,5_prime_barcode,3_prime_barcode
                                             FROM barcode WHERE sample_id=%s ORDER BY id""", (key,))}
    for row in ordered:
        bid = row["barcode_id"]
        if bid is None and not codes:
            sheet.entries.append(Entry(row["name"], "", "", row["values"]))
        elif bid in codes:
            sheet.entries.append(codes.pop(bid)._replace(values=row["values"]))
    sheet.entries.extend(codes.values())
    return sheet


def barcodes_locked(key):
    if session["is_admin"]:
        return False
    return bool(one("""SELECT a.id FROM lane a JOIN lane b
                       ON b.flowcell_id=a.flowcell_id AND b.lane_number=a.lane_number
                       JOIN flowcell f ON f.id=a.flowcell_id LEFT JOIN run r ON r.flowcell_id=f.id
                       WHERE a.sample_id=%s AND b.sample_id<>a.sample_id
                       AND (f.run_id IS NOT NULL OR r.id IS NOT NULL) LIMIT 1""", key))


def check_assignments(key, old, new):
    if {e.pair for e in old.entries if e.first} == {e.pair for e in new.entries if e.first}:
        return
    if barcodes_locked(key):
        raise BadRequest("This sample has been run on a shared lane. Keep the existing barcode combinations when editing metadata.")
    others = rows("""SELECT DISTINCT b.flowcell_id,b.lane_number,b.sample_id FROM lane a JOIN lane b
                     ON a.flowcell_id=b.flowcell_id AND a.lane_number=b.lane_number
                     WHERE a.sample_id=%s AND b.sample_id<>a.sample_id""", (key,))
    lanes = {}
    for cell, number, sid in others:
        lanes.setdefault((cell, number), []).append(sid)
    for occupants in lanes.values():
        try:
            validate_lane_barcodes([*occupants, key], replacement=(key, [e.pair for e in new.entries if e.first]))
        except (BadRequest, BarcodeClash) as error:
            if session["is_admin"]:
                raise BadRequest(str(error) if isinstance(error, BarcodeClash) else error.description) from None
            raise BadRequest("These barcodes are incompatible with a shared lane. Contact an administrator.") from None


@contextmanager
def updating(key):
    def cells():
        return rows("SELECT DISTINCT flowcell_id FROM lane WHERE sample_id=%s ORDER BY flowcell_id", (key,))

    with ExitStack() as locks:
        # Match the lock order used during lane assignment and run creation.
        assigned = cells()
        for cell, in assigned:
            locks.enter_context(flowcell_lock(cell))
        locks.enter_context(barcode_lock(key))
        if cells() != assigned:
            abort(409, "Lane assignments changed. Please try again.")
        connection = database()
        connection.begin()
        try:
            yield load(key)
            connection.commit()
        except Exception:
            connection.rollback()
            raise


def save(key, old, new):
    check_assignments(key, old, new)
    existing = {entry.pair: entry for entry in old.entries if entry.first}
    if len(existing) != sum(bool(entry.first) for entry in old.entries):
        raise BadRequest("Duplicate existing barcode combinations need to be resolved before replacing this sheet.")
    metadata = []
    for entry in new.entries:
        row = {"barcode_id": None, "values": entry.values}
        if not entry.first:
            row["name"] = entry.name
        else:
            previous = existing.pop(entry.pair, None)
            if previous:
                bid = previous.barcode_id
                if previous.name != entry.name:
                    write("UPDATE barcode SET name=%s WHERE id=%s AND sample_id=%s", entry.name, bid, key)
            else:
                bid = write("""INSERT INTO barcode (sample_id,5_prime_barcode,3_prime_barcode,name)
                               VALUES (%s,%s,%s,%s)""", key, entry.first, entry.second, entry.name)
            row["barcode_id"] = bid
        metadata.append(row)
    for entry in existing.values():
        write("DELETE FROM barcode WHERE id=%s AND sample_id=%s", entry.barcode_id, key)
    write("""INSERT INTO sample_sheet (sample_id,metadata,updated_by) VALUES (%s,%s,%s)
             ON DUPLICATE KEY UPDATE metadata=VALUES(metadata),revision=revision+1,updated_by=VALUES(updated_by)""",
          key, json.dumps({"columns": new.columns, "rows": metadata}, ensure_ascii=False), session["person_id"])


def changes(old, new):
    before = {entry.pair: entry for entry in old.entries}
    after = {entry.pair: entry for entry in new.entries}
    shared = before.keys() & after.keys()
    changed = 0
    for pair in shared:
        previous = dict(zip(old.columns, before[pair].values))
        changed += sum(previous.get(field, "") != value for field, value in zip(new.columns, after[pair].values))
    return {
        "Barcode combinations retained": sum(bool(pair[0]) for pair in shared),
        "Barcode combinations added": sum(bool(pair[0]) for pair in after.keys() - shared),
        "Barcode combinations removed": sum(bool(pair[0]) for pair in before.keys() - shared),
        "Names changed": sum(before[p].name != after[p].name for p in shared),
        "Metadata fields added": sum(c not in old.columns for c in new.columns),
        "Metadata fields removed": sum(c not in new.columns for c in old.columns),
        "Metadata values changed on retained rows": changed,
    }


def preview_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="sierra-sheet-preview-v1")


def preview(key, upload):
    new = parse(upload)
    old = load(key)
    check_assignments(key, old, new)
    # Keep previews out of cookies and shared disk. Bind them to the sample,
    # originating editor, access level and current sheet revision.
    token = preview_signer().dumps([key, session["person_id"], session["is_admin"], request.endpoint,
                                    old.fingerprint, new.columns, new.entries])
    return render_template("sheet_review.html", key=key, sheet=new, changes=changes(old, new),
                           removed=[c for c in old.columns if c not in new.columns],
                           replacing_whole=old.entries and not old.barcoded and new.barcoded,
                           chunks=[token[i:i+200000] for i in range(0, len(token), 200000)])


def confirm(key, old):
    try:
        data = preview_signer().loads("".join(request.form.getlist("preview")), max_age=1800)
    except BadData:
        raise BadRequest("This preview is invalid or expired. Upload the sheet again.") from None
    if data[:4] != [key, session["person_id"], session["is_admin"], request.endpoint]:
        abort(403)
    if data[4] != old.fingerprint:
        abort(409, "The sample sheet changed after your preview. Download the latest version and try again.")
    save(key, old, Sheet(data[5], [Entry(*row) for row in data[6]]))
