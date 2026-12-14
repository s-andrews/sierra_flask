import re
from collections import defaultdict
from urllib.parse import urlencode

from flask import Response, abort, render_template, request, send_file, session

from . import menu, one, rows
from .results import regular, results, run_folder
from .samples import sample_record


def lane_details(key):
    data = rows("""SELECT run.run_folder_name,lane.lane_number,lane.sample_id,sample.users_sample_name,
                sample.is_hidden,run_type.name AS run_type,DATE_FORMAT(run.date,'%%e %%b %%Y') AS date_run,
                sample.search_database_id,run.id AS run_id,run.flowcell_id
                FROM lane,flowcell,run,run_type,sample WHERE lane.id=%s AND lane.flowcell_id=run.flowcell_id
                AND lane.flowcell_id=flowcell.id AND lane.sample_id=sample.id AND flowcell.run_type_id=run_type.id""",
                (key,), named=True)
    if not data:
        abort(404)
    lane = data[0]
    sample_record(lane["sample_id"])
    return lane


@menu.get("/view_lane")
def view_lane():
    key = request.args.get("lane_id", type=int)
    if not key:
        abort(400)
    lane = lane_details(key)
    mapping = None
    if lane["search_database_id"]:
        mapping = one("SELECT species,assembly FROM search_database WHERE id=%s", lane["search_database_id"])
    hidden = lane["is_hidden"] and not session.get("is_admin")
    folder = None if hidden else run_folder(lane["run_folder_name"])
    codes = {}
    for code_id, first, second, name in rows(
            "SELECT id,5_prime_barcode,3_prime_barcode,name FROM barcode WHERE sample_id=%s", (lane["sample_id"],)):
        sequences = [min(seq.split(":")) for seq in (first, second) if seq]
        codes[code_id] = (sequences, " ".join([*sequences, name or ""]))
    selected = request.args.get("barcode", "0") or "0"
    if not selected.isdecimal() or len(selected) > 10 or (int(selected) and int(selected) not in codes):
        abort(400)
    sequences = codes.get(int(selected), ([], ""))[0]
    kind = request.args.get("filetype", "")
    groups = defaultdict(list)
    types = set()
    for item in results(folder, lane["lane_number"]):
        types.add(item.kind)
        if (kind in ("", "0") or kind == item.kind) and item.matches(sequences):
            groups[item.kind].append(item)
    return render_template("lane.html", lane=lane, key=key, mapping=mapping, hidden=hidden, folder=folder,
                           barcodes=[(k, label) for k, (_, label) in codes.items()], selected=selected,
                           kinds=sorted(types), groups=groups, authkey=request.args.get("authkey"))


@menu.get("/send_file/<int:lane_id>/<path:filename>")
def download(lane_id, filename):
    lane = lane_details(lane_id)
    if lane["is_hidden"] and not session.get("is_admin"):
        abort(403)
    folder = run_folder(lane["run_folder_name"])
    for item in results(folder, lane["lane_number"]):
        if item.relative == filename:
            return deliver(item.path, item.mime)
        # FastQC reports reference sibling PNGs. Never expose arbitrary files
        # from the report directory or include these assets in the results table.
        if item.path.name == "fastqc_report.html":
            base = item.relative.removesuffix("fastqc_report.html")
            if filename.startswith(base):
                parts = filename[len(base):].split("/")
                if len(parts) == 2 and parts[0] in ("Images", "Icons") and parts[1].endswith(".png"):
                    asset = item.path.parent.joinpath(*parts)
                    if not asset.parent.is_symlink() and regular(asset):
                        return deliver(asset, "image/png")
    abort(404)


def deliver(path, mime):
    try:
        if path.name == "fastqc_report.html" and request.args.get("authkey"):
            # Relative image URLs do not inherit the report's query string.
            query = urlencode({"authkey": request.args["authkey"]}).encode("ascii")
            html = re.sub(rb"""(src=["'](?:Images|Icons)/[\w.-]+\.png)(["'])""",
                          lambda match: match[1] + b"?" + query + match[2], path.read_bytes())
            response = Response(html, mimetype="text/html")
        else:
            response = send_file(path, mimetype=mime or "application/octet-stream", as_attachment=not mime)
    except OSError:
        abort(404)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "private, no-store"
    return response
