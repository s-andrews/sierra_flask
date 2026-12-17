"""Exercise the menu on a private, socket-only MariaDB with synthetic records."""
import csv
import html
import io
from datetime import date, timedelta
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pymysql

from app import app, configure_proxy, settings
from menu import one, rows, write

SQL = Path(__file__).resolve().parent.parent / "sierra/SQL"
AVAILABLE = all(shutil.which(cmd) for cmd in ("mariadbd", "mariadb-install-db", "mariadb"))


@unittest.skipUnless(AVAILABLE and SQL.is_dir(), "Requires local MariaDB tools and Sierra schema")
class MenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        socket = directory.name + "/test.sock"
        base = ["--no-defaults", "--datadir=" + directory.name]
        subprocess.run(["mariadb-install-db", *base, "--auth-root-authentication-method=normal"],
                       check=True, stdout=subprocess.DEVNULL)
        server = subprocess.Popen(["mariadbd", *base, "--skip-networking", "--socket=" + socket,
                                   "--log-error=" + directory.name + "/log", "--default-storage-engine=MyISAM"])
        cls.addClassCleanup(server.wait, timeout=15)
        cls.addClassCleanup(server.terminate)
        for _ in range(150):
            if Path(socket).exists():
                break
            time.sleep(.1)
        else:
            raise RuntimeError(Path(directory.name + "/log").read_text())
        schema = ""
        for name in ("sierra", "budget"):
            schema += (SQL / (name + "_database.sql")).read_text().split("-- We should")[0]
        # The live schema has an additional field compared with the legacy SQL file.
        schema = schema.replace("is_suitable_control", "run_qc_lane")
        if "retired" not in schema.split("CREATE TABLE search_database (")[1].split(");")[0]:
            schema = schema.replace("CREATE TABLE search_database (",
                                    "CREATE TABLE search_database (retired TINYINT(1) NOT NULL DEFAULT 0,")
        # The production barcode and sheet tables are transactional.
        schema += "\nUSE sierra; ALTER TABLE barcode ENGINE=InnoDB;\n"
        if "CREATE TABLE sample_sheet (" not in schema:
            schema += """CREATE TABLE sample_sheet (
                sample_id INT PRIMARY KEY, metadata LONGTEXT NOT NULL CHECK (JSON_VALID(metadata)),
                revision INT UNSIGNED NOT NULL DEFAULT 1,
                updated DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                updated_by INT) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;"""
        subprocess.run(["mariadb", "--no-defaults", "--protocol=socket", "-uroot", "-S", socket],
                       input=schema, text=True, check=True)
        connect = pymysql.connect

        def isolated(**kwargs):
            db = {"sierra": "sierra", "sierra_budget": "sierra_budget"}[kwargs["database"]]
            return connect(user="root", database=db, unix_socket=socket, autocommit=True)

        for mock in (patch("sierra.pymysql.connect", isolated),
                     patch.dict(settings, DB_NAME="sierra", BUDGET_DB_NAME="sierra_budget",
                                SMTP_SERVER="localhost", MAILS_FROM_ADDRESS="test@example.org",
                                SMTP_USERNAME="", PUBLIC_QUEUE="0"),
                     patch.dict(app.config, TESTING=True, APPLICATION_ROOT="/", TRUSTED_HOSTS=None,
                                SESSION_COOKIE_SECURE=False),
                     patch.object(app, "wsgi_app", type(app).wsgi_app.__get__(app))):
            mock.start()
            cls.addClassCleanup(mock.stop)
        with app.app_context():
            for role in (1, 0):
                key = write("INSERT INTO person (email,is_admin,first_name,last_name) VALUES (%s,%s,'Test','User')",
                            f"user{role}@example.org", role)
                write("INSERT INTO person_permission (owner_person_id,permission_person_id) VALUES (%s,%s)", key, key)
            write("INSERT INTO run_type (name,lanes,retired) VALUES ('Test',2,0)")
            write("INSERT INTO sierra_budget.budget_codes (email,code,description) VALUES ('user0@example.org','AB','Demo')")

    def setUp(self):
        self.client = app.test_client()
        self.sign_in(1)

    def sign_in(self, key):
        with self.client.session_transaction() as state:
            state.clear()
            state.update(person_id=key, address="127.0.0.1", is_admin=key == 1,
                         first_name="Test", last_name="User", csrf="test")

    def submit(self, url, **data):
        with self.client.session_transaction() as state:
            data["csrf"] = state["csrf"]
        response = self.client.post(url, data=data)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[-300:])
        return response.location

    def test_apache_prefix(self):
        headers = {"Host": "example.com", "X-Forwarded-Proto": "https",
                   "X-Forwarded-Prefix": "/sierra", "X-Forwarded-For": "192.0.2.10"}
        client = app.test_client(use_cookies=False)
        self.assertIn(b'action="/process_login"', client.get("/", headers=headers).data)
        with patch.dict(app.config), patch.object(app, "wsgi_app", app.wsgi_app):
            configure_proxy(app, "https://example.com/sierra/")
            legacy = client.get("/sierra.pl?action=view_sample&sample_id=6522", headers=headers)
            self.assertEqual(legacy.location, "/sierra/view_sample?sample_id=6522")
            page = client.get("/", headers=headers)
            self.assertIn(b'action="/sierra/process_login"', page.data)
            self.assertIn(b'href="/sierra/static/style.css"', page.data)
            self.assertIn("Path=/sierra", page.headers["Set-Cookie"])
            self.assertIn("Secure", page.headers["Set-Cookie"])
            with patch("app.check_password", return_value=True):
                login = client.post("/process_login", headers=headers, data={"email": "user1@example.org"})
            self.assertEqual(login.location, "/sierra/")
            headers["Cookie"] = login.headers["Set-Cookie"].split(";")[0]
            home = client.get("/", headers=headers)
            self.assertIn(b'href="/sierra/new_flowcell"', home.data)
            self.assertIn(b'action="/sierra/logout"', home.data)
            self.assertNotRegex(home.data, rb'(?:href|src|action)="/(?!sierra/)')
            self.assertEqual(client.post("/logout", headers=headers).location, "/sierra/")

    def test_legacy_bookmarks(self):
        guest = app.test_client()
        base = "/sierra.pl?action="
        self.assertEqual(guest.get(base + "edit_sample&sample_id=2").status_code, 404)
        for key in ("", "0", "-1", "abc", "1.5"):
            self.assertEqual(guest.get(base + "view_lane&lane_id=" + key).status_code, 400)
        sample = base + "view_sample&sample_id=6522&next=https://example.org"
        self.assertEqual(self.client.get(sample).location, "/view_sample?sample_id=6522")
        lane = base + "view_lane&lane_id=12&barcode=2&filetype=FastQC"
        response = guest.get(lane)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/view_lane?lane_id=12&barcode=2&filetype=FastQC")
        self.assertEqual(guest.get(response.location).location, "/")
        with patch("app.check_password", side_effect=[False, True]):
            data = {"email": "user1@example.org", "next": "https://example.org"}
            self.assertEqual(guest.post("/process_login", data=data).status_code, 401)
            login = guest.post("/process_login", data=data)
        self.assertEqual(login.location.split("?")[0], "/view_lane")
        self.assertCountEqual(login.location.split("?")[1].split("&"), ["lane_id=12", "barcode=2", "filetype=FastQC"])

    def test_queue_menu(self):
        for public in ("0", "1"):
            for user in (1, 2):
                with self.subTest(public=public, user=user), patch.dict(settings, PUBLIC_QUEUE=public):
                    self.sign_in(user)
                    nav = self.client.get("/").data.split(b"<nav>")[1].split(b"</nav>")[0]
                    self.assertIn(b'change_details">Change My Details</a>', nav)
                    self.assertEqual(nav.count(b"Show Queue"), int(user == 1 or public == "1"))
                    if user == 1:
                        self.assertLess(nav.index(b"Administration"), nav.index(b"Show Queue"))
                    else:
                        self.assertNotIn(b"Administration", nav)

    def test_access(self):
        self.sign_in(2)
        with self.client.session_transaction() as state:
            state["is_admin"] = True
        self.assertNotIn(b"Administration", self.client.get("/").data)
        for page in ("new_account", "configuration", "reports", "email_users", "new_flowcell",
                     "show_queue", "change_details?person_id=1", "search?kind=people", "search?kind=runs"):
            self.assertEqual(self.client.get("/" + page).status_code, 403)
        self.assertEqual(self.client.post("/change_details").status_code, 403)
        with patch.dict(settings, PUBLIC_QUEUE="1"):
            self.assertEqual(self.client.get("/show_queue").status_code, 200)

    @patch("menu.mail.smtplib.SMTP")
    def test_account(self, smtp):
        self.submit("/new_account", first_name="New", last_name="User", email="new@example.org")
        self.client.post("/logout")
        server = smtp.return_value.__enter__.return_value

        def emailed_link():
            message = server.send_message.call_args.args[0]
            self.assertEqual(message["To"], "new@example.org")
            return re.search(r"/reset_password\?\S+", message.get_content())[0]

        setup = emailed_link()
        self.assertIn(b'name="password2"', self.client.get(setup).data)
        self.submit(setup, password="original", password2="original")
        self.assertEqual(self.client.get(setup).status_code, 400)
        self.assertNotIn(b'type="password"', self.client.get("/password_reset").data)
        self.submit("/password_reset", email="new@example.org")
        url = emailed_link()
        self.assertNotEqual(url, setup)
        self.submit("/password_reset", email="new@example.org")
        self.assertEqual(server.send_message.call_count, 2)
        with app.app_context():
            stored, pending = one("""SELECT p.password,r.password FROM person p JOIN password_reset r
                                     ON r.person_id=p.id WHERE p.email='new@example.org'""")
            self.assertTrue(stored)
            self.assertIsNone(pending)
        old = dict(email="new@example.org", password="original")
        self.assertEqual(app.test_client().post("/process_login", data=old).status_code, 302)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.submit(url, password="password1", password2="password1")
        self.assertEqual(self.client.get(url).status_code, 400)
        self.assertEqual(self.client.post("/process_login", data=old).status_code, 401)
        response = self.client.post("/process_login", data=dict(email="new@example.org", password="password1"))
        self.assertEqual(response.status_code, 302)
        self.client.get("/change_details")
        self.submit("/change_details", action="password", old_password="password1", password="password2", password2="password2")

    @patch("menu.accounts.send_mail")
    def test_correct_account_email(self, mail):
        details = dict(first_name="New", last_name="User", email="typo@example.org")
        edit = self.submit("/new_account", **details)
        link = re.search(r"/reset_password\?\S+", mail.call_args.args[1])[0]
        self.submit(edit, action="save", **details)
        self.assertEqual(self.client.get(link).status_code, 200)
        details["email"] = "corrected@example.org"
        self.submit(edit, action="save", **details)
        self.assertEqual(self.client.get(link).status_code, 400)

    def test_config(self):
        self.submit("/configuration/instrument", description="Example", links="1")
        with app.app_context():
            key = one("SELECT instrument_id FROM run_type_instrument")[0]
        page = self.client.get("/configuration").get_data(as_text=True)
        self.assertIn('<a class="id-button" href="#instrument">Instruments</a>', page)
        self.assertIn('<a class="id-button" href="/configuration/run_type">Add new run type</a>', page)
        self.assertIn(f'<a class="id-button" href="/configuration/instrument?id={key}">Instrument {key}</a>', page)
        self.assertIn('<a class="id-button" href="/configuration/run_type?id=1">Run type 1</a>', page)
        self.submit(f"/configuration/instrument?id={key}", description="Updated")
        with app.app_context():
            self.assertIsNone(one("SELECT id FROM run_type_instrument WHERE instrument_id=%s", key))
        for table, fields in (("sample_type", dict(name="Example", description="Test")),
                              ("adapter", dict(name="Example")), ("search_database", dict(species="Example")),
                              ("run_type", dict(name="Example", lanes="2"))):
            self.submit("/configuration/" + table, **fields)
        with app.app_context():
            write("UPDATE instrument SET retired=1 WHERE id=%s", key)
        page = self.client.get("/configuration").get_data(as_text=True)
        instruments = page.split('id="instrument">')[1].split("</section>")[0]
        active, retired = instruments.split("<details")
        self.assertNotIn(f"Instrument {key}</a>", active)
        self.assertIn(f"Instrument {key}</a>", retired)
        self.assertIn("Retired instruments (", retired)
        self.assertEqual(page.count("<summary>Retired "), 5)
        self.assertEqual(page.count("<th>ID</th>"), 10)
        self.assertIn("<details", page.split('id="search_database">')[1].split("</section>")[0])

    def test_new_sample_type_groups(self):
        with app.app_context():
            write("INSERT INTO sample_type (name,retired) VALUES ('New specimen',0),('Old specimen',1)")
            write("INSERT INTO run_type (name,lanes,retired) VALUES ('New protocol',2,0),('Old protocol',2,1)")
        page = self.client.get("/edit_sample").get_data(as_text=True)
        self.assertIn('Species and Assembly<select name="database">', page)
        self.assertIn('for="sheet-file">Barcodes and Metadata</label>', page)
        for key, label, name in (("sample_type", "sample types", "specimen"), ("type", "run types", "protocol")):
            options = page.split(f'<select name="{key}">')[1].split("</select>")[0]
            active, retired = options.split(f'<optgroup label="Retired {label}">')
            self.assertIn(f'<optgroup label="Active {label}">', active)
            self.assertIn(f">New {name}</option>", active)
            self.assertIn(f">Old {name}</option>", retired)
            self.assertNotIn("[Retired]", options)
        self.sign_in(2)
        page = self.client.get("/edit_sample").data
        self.assertNotIn(b"Old specimen", page)
        self.assertNotIn(b"Old protocol", page)

    def test_retired_search_databases(self):
        config = "/configuration/search_database"
        self.assertIn(b'name="retired"', self.client.get(config).data)
        self.submit(config, species="DemoSpecies", assembly="OldBuild", retired=1)
        with app.app_context():
            old = one("SELECT id FROM search_database WHERE assembly='OldBuild'")[0]
            active = write("INSERT INTO search_database (species,assembly) VALUES ('DemoSpecies','NewBuild')")
        section = self.client.get("/configuration").data.split(b'id="search_database">')[1]
        self.assertNotIn(b"<th>Retired</th>", section)
        main, retired = section.split(b"<details", 1)
        self.assertIn(b"NewBuild", main)
        self.assertNotIn(b"OldBuild", main)
        self.assertIn(b"OldBuild", retired)
        self.assertIn(b'name="retired" value="1" checked', self.client.get(f"{config}?id={old}").data)
        form = "/edit_sample"
        page = self.client.get(form).get_data(as_text=True)
        main, retired = page.split('<optgroup label="Retired search databases">')
        self.assertIn('label="Active search databases"', main)
        self.assertIn("DemoSpecies · NewBuild", main)
        self.assertIn("DemoSpecies · OldBuild", retired)
        url = self.submit(form, user=2, name="Mapped", type=1, database=old, lanes_required=1)
        key = int(url.split("=")[-1])
        edit = f"{form}?sample_id={key}"
        self.assertIn(f'value="{old}" selected>DemoSpecies'.encode(), self.client.get(edit).data)
        self.sign_in(2)
        for route in (form, edit):
            page = self.client.get(route).data
            self.assertNotIn(b"OldBuild", page)
            self.assertIn(b"NewBuild", page)
            response = self.client.post(route, data=dict(csrf="test", name="Mapped", type=1, database=old))
            self.assertEqual(response.status_code, 400)
        self.assertIn(b'Keep current mapping', page)
        for value, expected in (("keep", old), (active, active), ("", None)):
            self.submit(edit, name="Mapped", type=1, database=value)
            with app.app_context():
                self.assertEqual(one("SELECT search_database_id FROM sample WHERE id=%s", key), (expected,))
        self.sign_in(1)
        self.submit(f"{config}?id={old}", species="DemoSpecies", assembly="OldBuild")
        self.sign_in(2)
        self.assertIn(b"OldBuild", self.client.get(form).data)

    @patch("menu.mail.smtplib.SMTP")
    def test_email(self, smtp):
        server = smtp.return_value.__enter__.return_value
        server.send_message.return_value = {}
        self.submit("/email_users", which_users="All users", message="Test")
        call = server.send_message.call_args
        self.assertIn("user0@example.org", call.kwargs["to_addrs"])
        self.assertNotIn("user0@example.org", str(call.args[0]))

    def test_registration(self):
        self.sign_in(2)
        self.assertIn(b"AB (Demo)", self.client.get("/edit_sample").data)
        self.assertEqual(self.client.post("/edit_sample", data=dict(csrf="test", name="X", type=1, budget="XX")).status_code, 400)
        url = self.submit("/edit_sample", name="Example", type=1, budget="AB", note="Test",
                          barcode_file=(io.BytesIO(b"test\tACGT\n"), "test.tsv"))
        self.assertEqual(self.client.get(url).status_code, 200)
        key = int(url.split("=")[-1])
        with app.app_context():
            write("UPDATE sample SET submitted_date='2026-12-14 10:15:00' WHERE id=%s", key)
            write("UPDATE sample_note SET date='2026-12-15 11:30:00' WHERE sample_id=%s", key)
        page = self.client.get(f"/view_sample?sample_id={key}").data
        self.assertIn(b"14 Dec 2026", page)
        self.assertIn(b"15 Dec 2026", page)
        self.assertNotIn(b"10:15:00", page)
        self.assertNotIn(b"11:30:00", page)
        self.assertIn(b'<h2 id="barcodes">Barcodes and Metadata</h2>', page)
        self.assertNotIn(b"/add_barcode", page)
        self.assertNotIn(b"Download template", page)
        self.assertNotIn(b"Format details", page)
        self.assertNotIn(b'id="barcode-format"', page)
        self.assertIn(b'<button>Upload</button>', page)
        self.assertIn(b'name="sample_sheet"', page)
        self.assertIn(b"ACGT", page)
        self.assertIn(b"Example", self.client.get("/search?kind=samples&name=amp").data)
        self.submit("/change_details", action="grant", email="user1@example.org")
        with app.app_context():
            permission = one("SELECT id FROM person_permission WHERE owner_person_id=2 AND permission_person_id=1")[0]
            write("UPDATE sample SET received_date=NOW(),passed_qc_date=NOW() WHERE id=%s", key)
        self.submit("/change_details", action="revoke", permission=permission)
        self.sign_in(1)
        url = self.submit("/new_flowcell", serial="Test", run_type=1)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.submit(url, lane_number=1, sample_id=key)
        with app.app_context():
            self.assertEqual(one("SELECT is_complete FROM sample WHERE id=%s", key), (1,))

    def test_remove_lane(self):
        with app.app_context():
            sample = write("""INSERT INTO sample (person_id,run_type_id,users_sample_name,lanes_required,
                           passed_qc_date) VALUES (2,1,'Shared lanes',2,NOW())""")
        layout = self.submit("/new_flowcell", serial="RemoveTest", run_type=1)
        other = self.submit("/new_flowcell", serial="OtherCell", run_type=1)
        for number in (1, 2):
            self.submit(layout, lane_number=number, sample_id=sample)
        with app.app_context():
            lane = one("SELECT id FROM lane WHERE sample_id=%s AND lane_number=1", sample)[0]
            self.assertEqual(one("SELECT is_complete FROM sample WHERE id=%s", sample), (1,))
        self.assertEqual(self.client.get(layout).data.count(b'name="remove_lane"'), 2)
        data = dict(csrf="test", remove_lane=lane)
        self.assertEqual(self.client.post(other, data=data).status_code, 400)
        self.sign_in(2)
        self.assertEqual(self.client.post(layout, data=data).status_code, 403)
        self.sign_in(1)
        self.assertEqual(self.submit(layout, remove_lane=lane), layout)
        self.assertEqual(self.client.post(layout, data=data).status_code, 400)
        with app.app_context():
            self.assertEqual(one("SELECT is_complete FROM sample WHERE id=%s", sample), (0,))
            self.assertEqual(one("SELECT lane_number FROM lane WHERE sample_id=%s", sample), (2,))
        self.submit(layout, lane_number=1, sample_id=sample)

    def test_lane_files(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(settings, DATA_FOLDER=root):
            folder = Path(root) / "example/Unaligned/Project_Test/Sample_lane1"
            folder.mkdir(parents=True)
            (folder / "test_AAAA_L001_R1.fastq.gz").write_bytes(b"example data")
            (folder / "test_BBBB_L001_R1.fastq.gz").write_bytes(b"second")
            reports = ("test_AAAA_L001_fastqc.html", "test_L001_multiqc_report.html",
                       "test_L001_web_summary.html", "test_L001_custom.htm")
            for report_name in reports:
                (folder / report_name).write_bytes(b"<!doctype html><html><head><script>document.title = 'Ready'</script>"
                                                   + b" " * 70000 + b"</head></html>")
            (folder / "test_L002_other.txt").write_text("other lane")
            (folder / "test_L001_link.txt").symlink_to(folder / "test_L002_other.txt")
            (folder / "test_L001_finished.txt").touch()
            with app.app_context():
                sample = write("INSERT INTO sample (person_id,users_sample_name) VALUES (1,'Lane test')")
                cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (1,2)")
                write("INSERT INTO run (flowcell_id,run_folder_name,date) VALUES (%s,'/example',NOW())", cell)
                lane = write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,1)", cell, sample)
                barcode = write("INSERT INTO barcode (sample_id,5_prime_barcode,name) VALUES (%s,'CCCC:AAAA','Test')", sample)
                write("INSERT INTO sample_auth_key (sample_id,authkey) VALUES (%s,'ExampleKey')", sample)
            page = f"/view_lane?lane_id={lane}"
            base = f"/send_file/{lane}/Unaligned/Project_Test/Sample_lane1/"
            url = base + "test_AAAA_L001_R1.fastq.gz"
            data = self.client.get(page).data
            self.assertIn(url.encode(), data)
            self.assertIn(b"test_BBBB", data)
            for name in ("test_L002_other.txt", "test_L001_link.txt", "test_L001_finished.txt"):
                self.assertNotIn(name.encode(), data)
                self.assertEqual(self.client.get(base + name).status_code, 404)
            filtered = self.client.get(page + f"&barcode={barcode}&filetype=FastQ+sequence+file").data
            self.assertIn(url.encode(), filtered)
            self.assertNotIn(b"test_BBBB", filtered)
            self.assertNotIn(b"test_AAAA_L001_fastqc.html", filtered)
            with self.client.get(url) as response:
                self.assertEqual(response.data, b"example data")
                self.assertIn("attachment", response.headers["Content-Disposition"])
                self.assertNotIn("allow-scripts", response.headers["Content-Security-Policy"])
            for report_name in reports:
                with self.client.get(base + report_name) as response:
                    self.assertEqual(response.mimetype, "text/html")
                    original = (folder / report_name).read_bytes()
                    self.assertTrue(response.data.startswith(b"<!doctype html><html><head>"))
                    self.assertLess(response.data.index(b"localStorage"), response.data.index(b"document.title"))
                    self.assertIn(b"sessionStorage", response.data)
                    self.assertIn(b"Object.defineProperty(document, 'cookie'", response.data)
                    self.assertTrue(response.data.endswith(original[original.index(b"<script>"):]))
                    self.assertNotIn(b"localStorage", original)
                    policy = response.headers["Content-Security-Policy"].split("; ")
                    self.assertIn("sandbox allow-scripts", policy)
                    self.assertIn("script-src 'unsafe-inline'", policy)
                    self.assertIn("default-src 'none'", policy)
                    self.assertNotIn("allow-same-origin", response.headers["Content-Security-Policy"])
            self.sign_in(2)
            self.assertEqual(self.client.get(page).status_code, 403)
            self.assertEqual(self.client.get(url).status_code, 403)
            with app.app_context():
                permission = write("INSERT INTO person_permission (owner_person_id,permission_person_id) VALUES (1,2)")
            self.assertIn(url.encode(), self.client.get(page).data)
            with app.app_context():
                write("DELETE FROM person_permission WHERE id=%s", permission)
            self.assertEqual(self.client.get(url).status_code, 403)
            report = folder / "test_L001_fastqc"
            (report / "Images").mkdir(parents=True)
            (report / "Images/plot.png").write_bytes(b"image data")
            (report / "fastqc_report.html").write_text('<img src="Images/plot.png">')
            guest = app.test_client()
            self.assertEqual(guest.get(page + "&authkey=wrong").status_code, 403)
            self.assertIn(b"authkey=ExampleKey", guest.get(page + "&authkey=ExampleKey").data)
            legacy = f"/sierra.pl?action=view_lane&lane_id={lane}&authkey=ExampleKey"
            self.assertIn(b"authkey=ExampleKey", guest.get(legacy, follow_redirects=True).data)
            report_url = base + "test_L001_fastqc/"
            with guest.get(report_url + "fastqc_report.html?authkey=ExampleKey") as response:
                self.assertIn(b"Images/plot.png?authkey=ExampleKey", response.data)
            with guest.get(report_url + "Images/plot.png?authkey=ExampleKey") as response:
                self.assertEqual(response.data, b"image data")
            with guest.get(url + "?authkey=ExampleKey") as response:
                self.assertEqual(response.data, b"example data")
            with app.app_context():
                write("UPDATE sample SET is_hidden=1 WHERE id=%s", sample)
            self.assertEqual(guest.get(url + "?authkey=ExampleKey").status_code, 403)
            self.sign_in(1)
            with patch.dict(settings, DATA_FOLDER=str(Path(root) / "missing")):
                self.assertIn(b"run folder is missing", self.client.get(page).data)
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_bulk_downloads(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(settings, DATA_FOLDER=root):
            folder = Path(root) / "bulk/Unaligned/Project_Test/Sample_lane1"
            folder.mkdir(parents=True)
            name = "test_AAAA_L001_R1.fastq.gz"
            (folder / name).write_bytes(b"example data")
            (folder / "test_AAAA_L001_fastqc.html").touch()
            (folder / "test_BBBB_L001_R1.fastq.gz").touch()
            with app.app_context():
                sample = write("INSERT INTO sample (person_id,users_sample_name) VALUES (2,'Bulk test')")
                cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (1,2)")
                write("INSERT INTO run (flowcell_id,run_folder_name,date) VALUES (%s,'bulk',NOW())", cell)
                lane = write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,1)", cell, sample)
                barcode = write("INSERT INTO barcode (sample_id,5_prime_barcode,name) VALUES (%s,'AAAA','Test')", sample)
                share = write("INSERT INTO sample_auth_key (sample_id,authkey) VALUES (%s,'BulkKey')", sample)
            self.sign_in(2)
            page = f"/view_lane?lane_id={lane}&barcode={barcode}&filetype=FastQ+sequence+file"
            view = self.client.get(page).get_data(as_text=True)
            self.assertIn("Bulk Downloads", view)
            for mode in ("folder", "manifest"):
                review = html.unescape(re.search(r'href="([^"]*bulk=' + mode + ')"', view)[1])
                response = self.client.get(review)
                self.assertTrue(response.cache_control.no_store)
                content = response.get_data(as_text=True)
                self.assertNotIn("test_BBBB", content)
                self.assertNotIn("fastqc.html", content)
                urls = re.findall(r'data-url="([^"]+)"', content)
                self.assertEqual(len(urls), 1)
                self.assertTrue(urls[0].endswith("/" + name))
            url = urls[0]
            cli = app.test_client()
            with cli.get(url, headers={"Range": "bytes=8-"}) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.headers["Content-Range"], "bytes 8-11/12")
                self.assertEqual(response.data, b"data")
            with cli.head(url) as response:
                self.assertEqual(response.content_length, 12)
                self.assertEqual(response.headers["Accept-Ranges"], "bytes")
            self.assertEqual(cli.get(url, headers={"Range": "bytes=20-"}).status_code, 416)
            self.assertEqual(cli.get(url + ".other").status_code, 404)
            self.assertEqual(cli.get(url.replace("/bulk_file/", "/bulk_file/x")).status_code, 403)
            with patch("itsdangerous.timed.time.time", return_value=time.time() + 86410):
                self.assertEqual(cli.get(url).status_code, 403)
            guest = cli.get(review + "&authkey=BulkKey").get_data(as_text=True)
            shared = re.search(r'data-url="([^"]+)"', guest)[1]
            self.assertNotIn("BulkKey", shared)
            with cli.get(shared) as response:
                self.assertEqual(response.data, b"example data")
            with app.app_context():
                write("DELETE FROM sample_auth_key WHERE id=%s", share)
            self.sign_in(1)
            self.assertEqual(self.client.get(shared).status_code, 403)
            with app.app_context():
                write("UPDATE sample SET is_hidden=1 WHERE id=%s", sample)
            self.assertEqual(self.client.get(url).status_code, 403)
            with app.app_context():
                write("UPDATE sample SET is_hidden=0 WHERE id=%s", sample)
            (folder / name).write_bytes(b"changed")
            self.assertEqual(cli.get(url, headers={"Range": "bytes=2-"}).status_code, 409)
            second = folder.parent / "Sample_second"
            second.mkdir()
            (second / name).touch()
            duplicate = self.client.get(review).get_data(as_text=True)
            names = re.findall(r'data-url="[^"]+/([^/"]+)"', duplicate)
            self.assertEqual(len(set(names)), 2)

    def test_shared_lane_files(self):
        with app.app_context():
            sample = write("INSERT INTO sample (person_id,users_sample_name) VALUES (2,'Shared lane')")
            other = write("INSERT INTO sample (person_id,users_sample_name) VALUES (1,'Other sample')")
            cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (1,2)")
            write("INSERT INTO run (flowcell_id,run_folder_name,date) VALUES (%s,'shared',NOW())", cell)
            lane = write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,1)", cell, sample)
            write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,2)", cell, other)
            write("INSERT INTO barcode (sample_id,5_prime_barcode,3_prime_barcode,name) VALUES (%s,'AAAA:TTTT','CCCC','A')", sample)
            write("INSERT INTO barcode (sample_id,5_prime_barcode,3_prime_barcode,name) VALUES (%s,'AAAA','GGGG','B')", other)
            write("INSERT INTO sample_auth_key (sample_id,authkey) VALUES (%s,'SharedKey')", sample)
        with tempfile.TemporaryDirectory() as root, patch.dict(settings, DATA_FOLDER=root):
            folder = Path(root) / "shared/Unaligned/Project_Test/Sample_lane1"
            folder.mkdir(parents=True)
            page = f"/view_lane?lane_id={lane}"
            base = f"/send_file/{lane}/Unaligned/Project_Test/Sample_lane1/"
            allowed = ["lane1_AAAA_CCCC_L001_R1.fastq.gz", "lane1_TTTT_CCCC_L001_R2.fastq.gz"]
            excluded = ["lane1_AAAA_GGGG_L001_R1.fastq.gz", "lane1_L001_other.bam",
                        "lane1_TAAAA_CCCC_L001_R1.fastq.gz", "lane1_CCCC_AAAA_L001_R1.fastq.gz"]
            for name in allowed + excluded:
                (folder / name).write_bytes(b"data")
            self.sign_in(2)
            self.assertIn(b"lane1_L001_other.bam", self.client.get(page).data)
            with app.app_context():
                write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,1)", cell, other)
            for client, query in [(self.client, ""), (app.test_client(), "authkey=SharedKey")]:
                data = client.get(page + "&" + query).data
                review = client.get(page + "&bulk=manifest&" + query).get_data(as_text=True)
                links = re.findall(r'data-url="([^"]+)"', review)
                self.assertEqual(sorted(link.split("/")[-1] for link in links), sorted(allowed))
                with app.test_client().get(links[0]) as download:
                    self.assertEqual(download.data, b"data")
                self.assertNotIn(b"BAM format mapped reads", data)
                for name in allowed + excluded:
                    visible = name in allowed
                    self.assertEqual(name.encode() in data, visible, name)
                    with client.get(base + name + "?" + query) as response:
                        self.assertEqual(response.status_code, 200 if visible else 404, name)
            self.sign_in(1)
            data = self.client.get(page).data
            for name in allowed + excluded:
                self.assertIn(name.encode(), data)
            with self.client.get(base + excluded[1]) as response:
                self.assertEqual(response.status_code, 200)

    def test_search_binary_lane_ids(self):
        row = (1, "Sample", "Type", 2, None, "Owner", b"12,34")
        with patch("menu.search.rows", side_effect=[[], [], [], [row]]):
            page = self.client.get("/search?kind=samples")
        self.assertIn(b">Lane 12</a>", page.data)
        self.assertIn(b">Lane 34</a>", page.data)

    def test_queue_binary_lane_count(self):
        row = (1, "Sample", "Run type", "Owner", b"0/1", None, None, None)
        with patch("menu.search.rows", return_value=[row]):
            page = self.client.get("/show_queue")
        self.assertIn(b"<td>0/1</td>", page.data)

    def test_queue_actions(self):
        with app.app_context():
            key = write("INSERT INTO sample (person_id,run_type_id,users_sample_name,lanes_required) VALUES (2,1,'Queue test',1)")

        def cleanup():
            with app.app_context():
                write("DELETE FROM sample WHERE id=%s", key)

        self.addCleanup(cleanup)

        def buttons(status):
            html = self.client.get("/show_queue").get_data(as_text=True)
            row = html.split(f'<tr id="sample-{key}"')[1].split("</tr>")[0]
            self.assertIn(f'class="queue-{status}"', row)
            self.assertIn("<th>Lanes run</th>", html)
            self.assertNotIn("<th>Requested</th>", html)
            self.assertNotIn("<th>QC lane</th>", html)
            self.assertEqual(row.count("<td>"), 8)
            self.assertIn("<td>0/1</td>", row)
            return re.findall(r'<button name="action" value="([^"]+)">([^<]+)</button>', row)

        def state():
            with app.app_context():
                return one("""SELECT received_by_person_id,received_date,passed_individual_qc_date,
                            passed_qc_date FROM sample WHERE id=%s""", key)

        receive, individual, final = "receive_sample", "pass_individual_qc_sample", "pass_qc_sample"
        self.sign_in(2)
        with patch.dict(settings, PUBLIC_QUEUE="1"):
            public = self.client.get("/show_queue").data
            self.assertNotIn(b'name="action"', public)
            self.assertNotIn(b'class="queue-', public)
            response = self.client.post("/show_queue", data=dict(csrf="test", action=receive, sample_id=key))
            self.assertEqual(response.status_code, 403)
        self.sign_in(1)
        self.submit("/show_queue", action=individual, sample_id=key)
        self.assertEqual(state(), (None, None, None, None))
        self.assertEqual(buttons("not-received"), [(receive, "Receive sample")])
        self.submit("/show_queue", action=receive, sample_id=key)
        self.assertEqual(state()[0], 1)
        self.assertIsNotNone(state()[1])
        self.submit("/show_queue", action=final, sample_id=key)
        self.assertIsNone(state()[3])
        self.assertEqual(buttons("received"), [(individual, "Pass Individual QC")])
        self.submit("/show_queue", action=individual, sample_id=key)
        self.assertEqual(buttons("individual-qc"), [(final, "Pass Final QC")])
        self.submit("/show_queue", action=final, sample_id=key)
        self.assertTrue(all(state()))
        self.assertEqual(buttons("final-qc"), [])
        with app.app_context():
            write("""UPDATE sample SET submitted_date='2026-12-03 09:15:14', received_date='2026-12-14 11:12:13',
                     passed_individual_qc_date='2026-12-15 12:34:56', passed_qc_date='2026-12-16 13:14:15'
                     WHERE id=%s""", key)
        admin = self.client.get("/show_queue").data
        self.assertIn(b"15 Dec 2026", admin)
        self.sign_in(2)
        with patch.dict(settings, PUBLIC_QUEUE="1"):
            public = self.client.get("/show_queue").data
        self.assertIn(b"3 Dec 2026", public)
        for page in (admin, public):
            self.assertIn(b"14 Dec 2026", page)
            self.assertIn(b"16 Dec 2026", page)
            self.assertNotIn(b"11:12:13", page)
        self.assertEqual(str(state()[1]), "2026-12-14 11:12:13")

    @patch.dict(settings, NOTIFY_ABOUT_RUNS=["observer@example.org", "second@example.org"])
    @patch("menu.flowcells.send_mail", return_value={})
    def test_run_creation(self, mail):
        with app.app_context():
            kind = write("INSERT INTO run_type (name,lanes,retired) VALUES ('Run test',3,0)")
            cell = write("INSERT INTO flowcell (serial_number,run_type_id,available_lanes) VALUES ('FC99',%s,3)", kind)
        layout = f"/new_flowcell?flowcell_id={cell}"
        homepage = self.client.get("/").data
        self.assertIn(b"Pending Flowcells", homepage)
        self.assertIn(b"FC99", homepage)
        self.assertIn(layout.encode(), homepage)
        form = f"/create_run?flowcell_id={cell}"
        button = b"Create a Run from this Flowcell"
        empty = b'<td class="empty-lane" colspan="4">Empty</td>'
        editor = self.client.get(layout).data
        self.assertNotIn(button, editor)
        self.assertEqual(editor.count(empty), 3)
        self.assertEqual(self.client.get(form).status_code, 400)
        for owner, name in enumerate(("Alpha", "Beta"), 1):
            with app.app_context():
                sample = write("""INSERT INTO sample (person_id,users_sample_name,run_type_id,lanes_required,
                               passed_qc_date) VALUES (%s,%s,%s,1,NOW())""", owner, name, kind)
            self.submit(layout, sample_id=sample, lane_number=owner)
            editor = self.client.get(layout).data
            self.assertIn(button, editor)
            self.assertEqual(editor.count(empty), 3 - owner)
            self.assertIn(b"<td>3</td>" + empty, editor)
        self.assertIn(b"No active instruments", self.client.get(form).data)
        with app.app_context():
            for serial, available, retired in (("Offline", 0, 0), ("Retired", 1, 1), ("M01", 1, 0)):
                machine = write("""INSERT INTO instrument (serial_number,description,available,retired)
                                VALUES (%s,'Machine',%s,%s)""", serial, available, retired)
                write("INSERT INTO run_type_instrument (run_type_id,instrument_id) VALUES (%s,%s)", kind, machine)
        page = self.client.get(form).data
        self.assertIn(f"{date.today():%y%m%d}_M01_0001_FC99".encode(), page)
        self.assertNotIn(b"Offline", page)
        self.assertNotIn(b"Retired", page)
        data = dict(flowcell_id=cell, machine_id=machine, run_folder="custom", date=date.today().isoformat())
        self.sign_in(2)
        homepage = self.client.get("/").data
        self.assertNotIn(b"Pending Flowcells", homepage)
        active = homepage.split(b"My Active Samples")[1].split(b"</table>")[0]
        self.assertIn(b"<td>Beta</td>", active)
        self.assertNotIn(b"<td>Alpha</td>", active)
        self.assertIn(b"<td>0 / 1</td>", active.split(b"<td>Beta</td>")[1].split(b"</tr>")[0])
        self.assertEqual(self.client.get(form).status_code, 403)
        self.assertEqual(self.client.post("/create_run", data=dict(data, csrf="test")).status_code, 403)
        self.sign_in(1)
        for change in (dict(machine_id=0), dict(run_folder=""), dict(date="invalid"),
                       dict(date=(date.today() + timedelta(days=2)).isoformat())):
            response = self.client.post("/create_run", data=dict(data, csrf="test") | change)
            self.assertEqual(response.status_code, 400)
        mail.assert_not_called()
        self.assertEqual(self.submit("/create_run", **data), "/")
        homepage = self.client.get("/").data
        self.assertNotIn(layout.encode(), homepage)
        active = homepage.split(b"My Active Samples")[1].split(b"</table>")[0]
        self.assertNotIn(b"<td>Alpha</td>", active)
        self.assertIn(b"<td>Alpha</td>", homepage.split(b"Recent Results")[1])
        with app.app_context():
            self.assertEqual(one("""SELECT run.instrument_id,run.run_folder_name FROM run JOIN flowcell
                                ON flowcell.run_id=run.id WHERE flowcell.id=%s AND run.flowcell_id=%s""",
                                 cell, cell), (machine, "custom"))
        self.assertNotIn(button, self.client.get(layout).data)
        self.assertIn(b"custom", self.client.get(layout).data)
        self.assertNotIn(b'name="remove_lane"', self.client.get(layout).data)
        with app.app_context():
            lane = one("SELECT id FROM lane WHERE flowcell_id=%s", cell)[0]
        self.assertEqual(self.client.post(layout, data=dict(csrf="test", remove_lane=lane)).status_code, 400)
        with app.app_context():
            self.assertEqual(one("SELECT count(*) FROM lane WHERE flowcell_id=%s", cell), (2,))
        self.assertEqual(self.client.post("/create_run", data=dict(data, csrf="test")).status_code, 400)
        self.assertEqual(mail.call_count, 4)
        messages = {call.args[2][0]: call.args[1] for call in mail.call_args_list}
        self.assertIn("Alpha", messages["user1@example.org"])
        self.assertNotIn("Beta", messages["user1@example.org"])
        self.assertIn("Beta", messages["user0@example.org"])
        self.assertNotIn("Alpha", messages["user0@example.org"])
        for observer in settings["NOTIFY_ABOUT_RUNS"]:
            self.assertIn("Alpha", messages[observer])
            self.assertIn("Beta", messages[observer])

    def test_new_sample_flags(self):
        page = self.client.get("/edit_sample").data
        self.assertNotIn(b'name="sample_hidden"', page)
        self.assertNotIn(b'name="qclane"', page)
        url = self.submit("/edit_sample", name="Default flags", user=1, lanes_required=2,
                          type=1, sample_hidden=1, qclane=1)
        key = int(url.split("=")[-1])
        with app.app_context():
            self.assertEqual(one("SELECT is_hidden,run_qc_lane,lanes_required FROM sample WHERE id=%s", key),
                             (0, 0, 2))

    @patch("menu.accounts.send_mail")
    def test_public_signup(self, mail):
        self.client = app.test_client()
        login = self.client.get("/").data
        self.assertNotIn(b"<nav>", login)
        self.assertIn(b'new_account">Create New Account', login)
        form = self.client.get("/new_account").data
        self.assertNotIn(b"make_admin", form)
        self.assertNotIn(b'type="password"', form)
        email = "signup@example.org"
        data = dict(email=email, first_name="Test", last_name="Signup", make_admin="1")
        with self.client.session_transaction() as state:
            token = state["csrf"]
        self.submit("/new_account", **data)
        mail.assert_called_once()
        self.assertEqual(mail.call_args.args[2], [email])
        with app.app_context():
            key, admin, password = one("SELECT id,is_admin,password FROM person WHERE email=%s", email)
            self.assertEqual(admin, 0)
            self.assertIsNone(password)
            self.assertTrue(one("SELECT id FROM person_permission WHERE owner_person_id=%s AND permission_person_id=%s", key, key))
        self.assertEqual(self.client.post("/new_account", data=dict(data, csrf=token)).status_code, 400)
        credentials = dict(email=email, password="password1")
        self.assertEqual(self.client.post("/process_login", data=credentials).status_code, 401)
        link = re.search(r"/reset_password\?\S+", mail.call_args.args[1])[0]
        page = self.client.get(link)
        self.assertTrue(page.cache_control.no_store)
        self.assertIn(b'name="password2"', page.data)
        for password, repeat in (("short", "short"), ("password1", "different")):
            result = self.client.post(link, data=dict(csrf=token, password=password, password2=repeat))
            self.assertEqual(result.status_code, 400)
            self.assertIn(b'name="password2"', result.data)
        with app.app_context():
            self.assertEqual(one("SELECT password FROM password_reset WHERE person_id=%s", key), (None,))
        self.submit(link, password="password1", password2="password1")
        self.assertEqual(self.client.post("/process_login", data=credentials).status_code, 302)
        self.assertIn(b"<nav>", self.client.get("/").data)

    @patch("menu.accounts.send_mail")
    def test_expired_password_link(self, mail):
        self.client = app.test_client()
        self.client.get("/password_reset")
        with app.app_context():
            email = one("SELECT email FROM person WHERE id=2")[0]
        self.submit("/password_reset", email=email)
        link = re.search(r"/reset_password\?\S+", mail.call_args.args[1])[0]
        with app.app_context():
            write("UPDATE password_reset SET date=NOW()-INTERVAL 25 HOUR WHERE person_id=2")
        self.assertEqual(self.client.get(link).status_code, 400)
        with self.client.session_transaction() as state:
            data = dict(csrf=state["csrf"], password="password1", password2="password1")
        self.assertEqual(self.client.post(link, data=data).status_code, 400)

    def test_run_type_groups(self):
        with app.app_context():
            active, retired, waiting = [
                write("INSERT INTO run_type (name,lanes,retired) VALUES (%s,2,%s)", name, flag)
                for name, flag in (("Active", 0), ("Retired", 1), ("Waiting", 1))
            ]
            for kind in (active, waiting):
                sample = write("""INSERT INTO sample (person_id,run_type_id,lanes_required,received_date,passed_qc_date)
                                VALUES (2,%s,%s,NOW(),NOW())""", kind, 1 if kind == active else 2)
                write("INSERT INTO lane (sample_id,lane_number) VALUES (%s,1)", sample)
        html = self.client.get("/new_flowcell").get_data(as_text=True)
        groups = re.findall(r'<optgroup label="([^"]+)">(.*?)</optgroup>', html, re.S)
        self.assertEqual([label for label, _ in groups],
                         ["Waiting samples", "Other active run types", "Other retired run types"])
        for (_, options), kind in zip(groups, (waiting, active, retired)):
            self.assertIn(f'value="{kind}"', options)
            self.assertEqual(html.count(f'<option value="{kind}"'), 1)
        self.assertIn("Waiting (1 pending lane) [Retired]", groups[0][1])
        self.submit("/new_flowcell", serial="RetiredCell", run_type=retired)

    def test_sample_details_edit_and_notes(self):
        with app.app_context():
            mapping = write("INSERT INTO search_database (species,assembly) VALUES ('Demo','Build 1')")
            key = write("""INSERT INTO sample (person_id,users_sample_name,run_type_id,lanes_required,
                        search_database_id,submitted_date,budget_code) VALUES (2,'Original',1,2,%s,NOW(),'Old')""", mapping)
            write("INSERT INTO barcode (sample_id,name) VALUES (%s,'Keep me')", key)
            write("INSERT INTO sample_auth_key (sample_id,authkey) VALUES (%s,'ReadOnly')", key)
        view = f"/view_sample?sample_id={key}"
        edit = f"/edit_sample?sample_id={key}"
        self.sign_in(2)
        page = self.client.get(view).get_data(as_text=True)
        self.assertIn("<th>Lanes</th><td>0/2</td>", page)
        self.assertIn("Not received", page)
        self.assertIn("Demo · Build 1", page)
        self.assertIn(edit, page)
        form = self.client.get(edit).data
        self.assertIn(b'value="Original"', form)
        self.assertIn(b'value="Old" selected', form)
        self.assertEqual(self.submit(edit, name="Updated", type=1, database=mapping, user=1, lanes_required=5), view)
        with app.app_context():
            self.assertEqual(one("""SELECT users_sample_name,person_id,lanes_required,budget_code
                                 FROM sample WHERE id=%s""", key), ("Updated", 2, 2, "Old"))
            write("UPDATE sample SET received_date=NOW() WHERE id=%s", key)
            cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (1,2)")
            write("INSERT INTO lane (sample_id,flowcell_id,lane_number) VALUES (%s,%s,1)", key, cell)
        page = self.client.get(view).data
        self.assertIn(b"Keep me", page)
        self.assertIn(b"In progress", page)
        self.assertIn(b"0/2", page)
        self.assertNotIn(b'name="type"', self.client.get(edit).data)
        with app.app_context():
            write("INSERT INTO run (flowcell_id,date) VALUES (%s,'2026-11-24 15:45:00')", cell)
        lanes = self.client.get(view).data.split(b"<h2>Sequencing Lanes Run</h2>")[1].split(b"</table>")[0]
        self.assertIn(b"<th>Date Run</th>", lanes)
        self.assertIn(b"24 Nov 2026", lanes)
        self.assertNotIn(b"15:45:00", lanes)
        self.assertIn(b"1/2", self.client.get(view).data)
        with tempfile.TemporaryDirectory() as root, patch.dict(settings, FILES_DIR=root):
            self.assertEqual(self.client.post("/add_note", data=dict(csrf="test", sample_id=key, note="bad",
                             attachment=(io.BytesIO(b"x"), "../bad"))).status_code, 400)
            self.submit("/add_note", sample_id=key, note="Owner note",
                        attachment=(io.BytesIO(b"attachment bytes"), "Test file.txt"))
            page = self.client.get(view).data
            self.assertIn(b"Owner note", page)
            self.assertIn(b"Test file.txt", page)
            link = re.search(rb'/show_note_file/\d+', page)[0].decode()
            with self.client.get(link) as response:
                self.assertEqual(response.data, b"attachment bytes")
                self.assertIn("Test file.txt", response.headers["Content-Disposition"])
            guest = app.test_client()
            page = guest.get(view + "&authkey=ReadOnly").data
            self.assertNotIn(b"Edit sample", page)
            self.assertNotIn(b"Add note", page)
            self.assertEqual(guest.get(link + "?authkey=invalid").status_code, 403)
            with guest.get(link + "?authkey=ReadOnly") as response:
                self.assertEqual(response.data, b"attachment bytes")
            self.sign_in(1)
            self.submit(edit, name="Admin edit", user=2, lanes_required=1, database=mapping)
            self.submit("/add_note", sample_id=key, note="Admin note")
            page = self.client.get(view).data
            self.assertIn(b"Admin note", page)
            self.assertIn(b"Completed", page)
            with app.app_context():
                reader = write("INSERT INTO person (email,is_admin) VALUES ('reader@example.org',0)")
                write("INSERT INTO person_permission (owner_person_id,permission_person_id) VALUES (2,%s)", reader)
            self.sign_in(reader)
            self.assertNotIn(b"Edit sample", self.client.get(view).data)
            self.assertEqual(self.client.get(edit).status_code, 403)
            self.assertEqual(self.client.post("/add_note", data=dict(csrf="test", sample_id=key, note="denied")).status_code, 403)

    def create_sheet_sample(self, content):
        self.sign_in(2)
        url = self.submit("/edit_sample", name="Sheet test", type=1, budget="AB",
                          sample_sheet=(io.BytesIO(content), "test.csv"))
        return int(url.split("=")[-1])

    def sheet_preview(self, path, sheet, status=200, **fields):
        response = self.client.post(path, data=dict(csrf="test", sample_sheet=(io.BytesIO(sheet), "data.csv"),
                                                   **fields))
        self.assertEqual(response.status_code, status, response.data[:500])
        if status == 200:
            self.assertIn(b"Confirm replacement", response.data)
            return re.findall(r'name="preview" value="([^"]+)"', response.get_data(as_text=True))

    def test_sheet_round_trip(self):
        form = self.client.get("/edit_sample").data
        self.assertIn(b"/sample_sheet/template", form)
        template = self.client.get("/sample_sheet/template")
        self.assertEqual(template.mimetype, "text/csv")
        self.assertIn("Sierra_sample_sheet.csv", template.headers["Content-Disposition"])
        self.assertTrue(template.data.startswith(b"\xef\xbb\xbfName,Barcode1,Barcode2,Genotype"))
        content = ('Name,Barcode1,Barcode2,Cell type,ID\r\n'
                   'First,N701,CC,"T cell, ""α""",001\r\nSecond,N702,TT,,002\r\n').encode()
        key = self.create_sheet_sample(b"\xef\xbb\xbf" + content)
        path = f"/sample_sheet/{key}"
        original = b"\xef\xbb\xbf" + content.replace(b"N701", b"TAAGGCGA").replace(b"N702", b"CGTACTAG")
        self.assertEqual(self.client.get(path).data, original)
        with app.app_context():
            ids = dict(rows("SELECT name,id FROM barcode WHERE sample_id=%s", (key,)))
        replacement = (b"Name,Barcode1,Barcode2,Condition\n"
                       b"Second,N702,TT,Control\nRenamed,N701,CC,Treated\n")
        preview = self.sheet_preview(path, replacement)
        self.assertEqual(self.client.get(path).data, original)
        self.assertEqual(self.client.post(path, data=dict(csrf="test", preview="invalid")).status_code, 400)
        self.submit(path, preview=preview)
        self.assertEqual(self.client.post(path, data=dict(csrf="test", preview=preview)).status_code, 409)
        with app.app_context():
            self.assertEqual(one("SELECT revision,updated_by FROM sample_sheet WHERE sample_id=%s", key), (2, 2))
            self.assertEqual(one("SELECT id FROM barcode WHERE sample_id=%s AND name='Renamed'", key), (ids["First"],))
        saved = self.client.get(path).data
        self.assertIn(b"Second,CGTACTAG,TT,Control\r\nRenamed", saved)
        self.submit(path, preview=self.sheet_preview(path, saved + b"Third,N703,CC,\r\n"))
        self.assertIn(b"Third,AGGCAGAA,CC,\r\n", self.client.get(path).data)
        reduced = self.client.get(path).data.replace(b"Second,CGTACTAG,TT,Control\r\n", b"")
        self.submit(path, preview=self.sheet_preview(path, reduced))
        result = self.client.get(path).data
        self.assertNotIn(b"Control", result)
        self.assertIn(b"Treated", result)

    def test_sheet_legacy_and_text_export(self):
        with app.app_context():
            key = write("INSERT INTO sample (person_id,users_sample_name) VALUES (2,'Legacy sheet')")
            bid = write("INSERT INTO barcode (sample_id,name,5_prime_barcode) VALUES (%s,'Old','TT')", key)
        self.sign_in(2)
        path = f"/sample_sheet/{key}"
        self.assertEqual(self.client.get(path).data, b"\xef\xbb\xbfName,Barcode1,Barcode2\r\nOld,TT,\r\n")
        text = b"Name,Barcode1,Barcode2,Value,Code\nOld,TT,,=1+1,'abc\nNew,AA,,<script>,003\n"
        self.submit(path, preview=self.sheet_preview(path, text.replace(b",", b"\t")))
        exported = self.client.get(path).data
        self.assertIn(b",'=1+1,''abc", exported)
        self.submit(path, preview=self.sheet_preview(path, exported))
        self.assertEqual(self.client.get(path).data, exported)
        view = self.client.get(f"/view_sample?sample_id={key}").data
        self.assertIn(b"<td>=1+1</td>", view)
        self.assertIn(b"&lt;script&gt;", view)
        with app.app_context():
            self.assertEqual(one("SELECT id FROM barcode WHERE sample_id=%s AND name='Old'", key), (bid,))
        self.submit(path, preview=self.sheet_preview(path, b"Legacy,TT\n"))
        self.assertEqual(self.client.get(path).data, b"\xef\xbb\xbfName,Barcode1,Barcode2\r\nLegacy,TT,\r\n")

    def test_whole_sample_sheet(self):
        content = b"\xef\xbb\xbfName,Barcode1,Barcode2,Tissue\r\nWhole,,,Liver\r\n"
        key = self.create_sheet_sample(content)
        path = f"/sample_sheet/{key}"
        view = f"/view_sample?sample_id={key}"
        with app.app_context():
            self.assertIsNone(one("SELECT id FROM barcode WHERE sample_id=%s", key))
            write("INSERT INTO sample_auth_key (sample_id,authkey) VALUES (%s,'SheetRead')", key)
        page = self.client.get(view).data
        self.assertIn(b"<td>Liver</td>", page)
        self.assertNotIn(b"<th>Barcode1</th>", page)
        self.assertNotIn(b"/add_barcode", page)
        guest = app.test_client()
        self.assertEqual(guest.get(path + "?authkey=wrong").status_code, 403)
        self.assertEqual(guest.get(path + "?authkey=SheetRead").data, content)
        self.assertNotIn(b"Upload replacement", guest.get(view + "&authkey=SheetRead").data)
        edit = f"/edit_sample?sample_id={key}"
        fields = dict(name="Updated sheet test", type=1, budget="AB")
        changed = content.replace(b"Liver", b"Brain")
        token = self.sheet_preview(edit, changed, **fields)
        self.assertEqual(self.client.get(path).data, content)
        self.assertEqual(self.client.post(path, data=dict(csrf="test", preview=token)).status_code, 403)
        self.submit(edit, preview=token, **fields)
        self.assertEqual(self.client.get(path).data, changed)
        self.assertIn(b"Updated sheet test", self.client.get(view).data)
        with app.app_context():
            reader = write("INSERT INTO person (email,is_admin) VALUES ('sheet-reader@example.org',0)")
            write("INSERT INTO person_permission (owner_person_id,permission_person_id) VALUES (2,%s)", reader)
        self.sign_in(reader)
        self.assertEqual(self.client.get(path).data, changed)
        self.sheet_preview(path, content, status=403)
        self.sign_in(1)
        self.submit(path, preview=self.sheet_preview(path, content))
        self.assertEqual(self.client.get(path).data, content)

    def test_invalid_sheets(self):
        self.sign_in(2)
        header = b"Name,Barcode1,Barcode2,Group\n"
        for content in (b"", header, b"Name,Barcode1,Barcode2,group,GROUP\nOne,A,C,1,2",
                        b"Name,Barcode1,Barcode2,\nA,A,C,1", header + b"Row,A,C",
                        header + b"A,,,1\nB,C,T,2", header + b"A,,A,1",
                        header + b"A,AA,CC,1\nB,A,CC,2",
                        header + b"A,AA:GG,CC,1\nB,GG,CC,2",
                        header + b"A,AA,CC,1\na,GG,CC,2",
                        header + b"A,AA,CC,1\nB,GG,,2"):
            with self.subTest(content=content):
                self.sheet_preview("/edit_sample", content, status=400, name="Invalid CSV", type=1)
        with app.app_context():
            self.assertIsNone(one("SELECT id FROM sample WHERE users_sample_name='Invalid CSV'"))

    def test_sheet_lane_protection_and_rollback(self):
        header = b"\xef\xbb\xbfName,Barcode1,Barcode2,Group\r\n"
        original = header + b"A,AC,,Control\r\n"
        key = self.create_sheet_sample(original)
        path = f"/sample_sheet/{key}"
        changed = original.replace(b"AC", b"TT")
        token = self.sheet_preview(path, changed)
        from menu import sheets
        def fail_metadata(sql, *args):
            if "INSERT INTO sample_sheet" in sql:
                raise pymysql.OperationalError(1, "Injected failure")
            return write(sql, *args)
        with patch.object(sheets, "write", side_effect=fail_metadata):
            self.assertEqual(self.client.post(path, data=dict(csrf="test", preview=token)).status_code, 503)
        self.assertEqual(self.client.get(path).data, original)
        with app.app_context():
            other = write("INSERT INTO sample (person_id,users_sample_name) VALUES (1,'Other occupant')")
            write("INSERT INTO barcode (sample_id,name,5_prime_barcode) VALUES (%s,'X','TT')", other)
            cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (1,1)")
            for sid in (key, other):
                write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,1)", cell, sid)
        self.assertEqual(self.client.post(path, data=dict(csrf="test", preview=token)).status_code, 400)
        self.sheet_preview(path, changed, status=400)
        self.sheet_preview(path, original.replace(b"AC", b""), status=400)
        allowed = original.replace(b"AC", b"GG")
        token = self.sheet_preview(path, allowed)
        with app.app_context():
            write("INSERT INTO run (flowcell_id,run_folder_name,date) VALUES (%s,'sheet',NOW())", cell)
        self.assertEqual(self.client.post(path, data=dict(csrf="test", preview=token)).status_code, 400)
        self.assertEqual(self.client.get(path).data, original)
        metadata = original.replace(b"Control", b"Treated")
        self.submit(path, preview=self.sheet_preview(path, metadata))
        self.assertEqual(self.client.get(path).data, metadata)

        view = f"/view_sample?sample_id={key}"
        self.assertIn(b"run on a shared lane", self.client.get(view).data)
        self.sign_in(1)
        self.assertNotIn(b"run on a shared lane", self.client.get(view).data)
        self.sheet_preview(path, changed, status=400)
        self.sheet_preview(path, allowed.replace(b"GG", b"GGG"), status=400)
        self.assertEqual(self.client.get(path).data, metadata)
        self.submit(path, preview=self.sheet_preview(path, allowed))
        self.assertEqual(self.client.get(path).data, allowed)
        self.submit(path, preview=self.sheet_preview(path, allowed + b"B,CC,,Control\r\n"))
        self.submit(path, preview=self.sheet_preview(path, allowed))
        self.assertEqual(self.client.get(path).data, allowed)

    def test_owner_edits_after_single_sample_run(self):
        key = self.create_sheet_sample(b"Name,Barcode1,Barcode2\nOne,AA,\n")
        with app.app_context():
            cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (1,2)")
            write("INSERT INTO run (flowcell_id,run_folder_name,date) VALUES (%s,'single',NOW())", cell)
            write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,1)", cell, key)
            other = write("INSERT INTO sample (person_id,users_sample_name) VALUES (1,'Different lane')")
            write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,2)", cell, other)
        page = self.client.get(f"/view_sample?sample_id={key}").data
        self.assertNotIn(b"/add_barcode", page)
        self.assertNotIn(b"/remove_barcode", page)
        path = f"/sample_sheet/{key}"
        sheet = b"Name,Barcode1,Barcode2,Group\nOne,GG,,New\n"
        self.submit(path, preview=self.sheet_preview(path, sheet))
        result = self.client.get(path)
        self.assertIn(f"Sierra_sample_{key}.csv", result.headers["Content-Disposition"])
        self.assertIn(b"One,GG,,New", result.data)

    def test_sheet_only_barcode_changes(self):
        key = self.create_sheet_sample(b"Name,Barcode1,Barcode2\nOne,AA,CCC\nTwo,AA,GGG\n")
        for endpoint in ("/add_barcode", "/remove_barcode"):
            self.assertEqual(self.client.post(endpoint, data=dict(csrf="test", sample_id=key)).status_code, 404)
        for user in (1, 2):
            self.sign_in(user)
            page = self.client.get(f"/view_sample?sample_id={key}").data
            self.assertNotIn(b"sheet-scroll", page)
            self.assertIn(b"<th>Barcode1</th><th>Barcode2</th>", page)
            self.assertIn(b'<td class="sequence">AA</td><td class="sequence">CCC</td>', page)
            self.assertNotIn(b"/remove_barcode", page)
            self.assertNotIn(b"Delete barcode", page)

    def test_search_sections_and_literal_text(self):
        with app.app_context():
            write("INSERT INTO sample_type (name,retired) VALUES ('LiveType',0),('HistoricType',1)")
            write("INSERT INTO sample (person_id,users_sample_name) VALUES (2,%s),(2,%s)",
                  "Before*%_After", "Before123After")
            write("INSERT INTO person (first_name,last_name,email) VALUES ('Alexandra','Anderson','special@example.org')")
        page = self.client.get("/search").data
        self.assertEqual(page.count(b'<details name="search-sections">'), 3)
        self.assertNotIn(b'Use *', page)
        self.assertIn(b"Alexandra Anderson (special@example.org)", page)
        groups = dict(re.findall(rb'<optgroup label="([^"]+)">(.*?)</optgroup>', page, re.S))
        self.assertIn(b'>LiveType</option>', groups[b"Active sample types"])
        self.assertIn(b'>HistoricType</option>', groups[b"Retired sample types"])
        for text in ("*", "%", "_", "ore*%_A"):
            result = self.client.get("/search", query_string=dict(kind="samples", name=text)).data
            self.assertIn(b"Before*%_After", result)
            self.assertNotIn(b"Before123After", result)
            self.assertEqual(result.count(b'<details name="search-sections" open>'), 1)
        for field, value in (("first_name", "exan"), ("last_name", "ders"), ("email", "cial@exa")):
            result = self.client.get("/search", query_string={"kind": "people", field: value}).data
            self.assertIn(b"special@example.org", result.split(b"<tbody>")[1])

    def test_subsample_search(self):
        key = self.create_sheet_sample(b"Name,Barcode1,Barcode2\nFind*One,AA,\nFind*Two,TT,\nOther,GG,\n")
        with app.app_context():
            other = write("INSERT INTO sample (person_id,users_sample_name) VALUES (1,'Private parent')")
            write("INSERT INTO barcode (sample_id,name,5_prime_barcode) VALUES (%s,'Find*Private','CC')", other)
            cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (1,1)")
            run = write("INSERT INTO run (flowcell_id,date) VALUES (%s,NOW())", cell)
            write("UPDATE flowcell SET run_id=%s WHERE id=%s", run, cell)
            lane = write("INSERT INTO lane (flowcell_id,sample_id,lane_number) VALUES (%s,%s,1)", cell, key)
        def search(**args):
            return self.client.get("/search", query_string=dict(kind="samples", **args)).get_data(as_text=True)
        normal = search(name="ind*")
        self.assertNotIn("<th>Subsample</th>", normal)
        self.assertIn("Test User (user0@example.org)", normal)
        self.assertIn("Results (0)", normal)
        page = search(name="ind*", include_subsamples=1)
        self.assertIn("<th>Subsample</th>", page)
        self.assertIn('name="include_subsamples" value="1" checked', page)
        self.assertIn("Find*One", page)
        self.assertIn("Find*Two", page)
        self.assertNotIn("Find*Private", page)
        self.assertEqual(page.count(f'href="/view_sample?sample_id={key}"'), 2)
        self.assertEqual(page.count(f'href="/view_lane?lane_id={lane}"'), 2)
        parent = search(name="Sheet test", include_subsamples=1, sample_id=key)
        self.assertEqual(parent.count(f'href="/view_sample?sample_id={key}"'), 1)
        self.assertNotIn("Find*One", parent)
        self.assertIn("Results (0)", search(name="ind*", include_subsamples=1, sample_id=other))

    def test_search_dates_and_run_types(self):
        with app.app_context():
            kind = write("INSERT INTO run_type (name,lanes,retired) VALUES ('Past type',1,1)")
            machine = write("INSERT INTO instrument (description) VALUES ('Search test')")
            cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (%s,1)", kind)
            run = write("""INSERT INTO run (flowcell_id,instrument_id,date,run_folder_name)
                        VALUES (%s,%s,'2026-12-14 23:59:59','DateTestFolder')""", cell, machine)
            write("UPDATE flowcell SET run_id=%s WHERE id=%s", run, cell)
            sample = write("""INSERT INTO sample (person_id,users_sample_name,submitted_date,received_date)
                           VALUES (2,'DateTestSample','2026-12-14 23:59:59','2026-12-14 23:59:59')""")
        page = self.client.get("/search").data
        self.assertEqual(page.count(b'<input type="date"'), 4)
        self.assertIn(b"DateTestFolder", self.client.get("/search?kind=runs&name=TestFol").data)
        active, retired = re.findall(rb'<optgroup label="[^"]+ run types">(.*?)</optgroup>', page, re.S)
        self.assertIn(b'>Test</option>', active)
        self.assertIn(b'>Past type</option>', retired)
        for query, label in [(f"kind=runs&run_type={kind}", b"DateTestFolder"),
                             (f"kind=samples&sample_id={sample}&date_type=submitted", b"DateTestSample")]:
            url = "/search?" + query
            results = self.client.get(url).data.split(b'<section class="search-results">')[1]
            self.assertIn(b"14 Dec 2026", results)
            self.assertNotIn(b"23:59:59", results)
            for dates in ("&from=&to=", "&from=2026-12-14", "&to=2026-12-14", "&from=2026-12-14&to=2026-12-14"):
                self.assertIn(label, self.client.get(url + dates).data)
            for dates in ("&from=2026-12-15", "&to=2026-12-13"):
                self.assertNotIn(label, self.client.get(url + dates).data)
            self.assertEqual(self.client.get(url + "&from=2026-12-15&to=2026-12-14").status_code, 400)

    def test_sample_sharing_links(self):
        with app.app_context():
            key = write("INSERT INTO sample (person_id,users_sample_name) VALUES (2,'Share test')")
            other = write("INSERT INTO sample (person_id,users_sample_name) VALUES (2,'Other')")
            reader = write("INSERT INTO person (email,is_admin) VALUES ('link-reader@example.org',0)")
            write("INSERT INTO person_permission (owner_person_id,permission_person_id) VALUES (2,%s)", reader)
        self.sign_in(2)
        url = f"/view_sample?sample_id={key}"
        page = self.client.get(url).data
        for title in ("Upload replacement sheet", "Add a note", "Create a new sharing link"):
            self.assertIn(f'<details>\n<summary>{title}</summary>'.encode(), page)
        self.assertIn(b"No sharing links", page)
        self.assertNotIn(b'class="copy-link"', page)
        self.assertEqual(self.submit("/add_authkey", sample_id=key, message="Review"), url + "#sharing")
        with app.app_context():
            link_id, token, author = one("SELECT id,authkey,person_id FROM sample_auth_key WHERE sample_id=%s", key)
        self.assertEqual(author, 2)
        shared = f"{url}&authkey={token}"
        response = self.client.get(url)
        self.assertIn(b"Review", response.data)
        self.assertIn(b'class="copy-link" aria-label="Copy sharing link"', response.data)
        self.assertIn(token.encode(), response.data)
        self.assertTrue(response.cache_control.no_store)
        guest = app.test_client()
        legacy = f"/sierra.pl?action=view_sample&sample_id={key}&authkey={token}"
        redir = guest.get(legacy)
        self.assertEqual(redir.location, shared)
        self.assertTrue(redir.cache_control.no_store)
        self.assertEqual(redir.headers["Referrer-Policy"], "no-referrer")
        page = guest.get(shared)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b"Sharing links", page.data)
        self.assertNotIn(b"Add a note", page.data)
        self.assertEqual(guest.get(f"/view_sample?sample_id={other}&authkey={token}").status_code, 403)
        data = dict(sample_id=key, authkey_id=link_id, csrf="test")
        self.assertEqual(self.client.post("/remove_authkey", data=dict(data,sample_id=other)).status_code, 404)
        self.sign_in(reader)
        self.assertNotIn(token.encode(), self.client.get(url).data)
        for path in ("/add_authkey", "/remove_authkey"):
            self.assertEqual(self.client.post(path, data=data).status_code, 403)
        self.sign_in(1)
        self.submit("/add_authkey", sample_id=key)
        self.assertIn(b"Created on", self.client.get(url).data)
        self.submit("/remove_authkey", **data)
        self.assertEqual(guest.get(legacy, follow_redirects=True).status_code, 403)
        self.assertEqual(guest.get(shared).status_code, 403)
        self.assertNotIn(token.encode(), self.client.get(url).data)

    def test_report_month_selectors(self):
        with patch("menu.admin.date", wraps=date) as clock:
            clock.today.return_value = date(2024, 2, 29)
            clock.max = date.max
            page = self.client.get("/reports").data
        self.assertIn(b"From month", page)
        self.assertIn(b"To month", page)
        self.assertEqual(page.count(b'value="2" selected>February'), 2)
        self.assertEqual(page.count(b'value="2024" selected>'), 2)
        with patch("menu.admin.usage", return_value=[]) as usage:
            page = self.client.get("/reports?report_type=Usage&from_month=11&from_year=2024&to_month=12&to_year=2024")
            usage.assert_called_once_with((date(2024, 11, 1), date(2025, 1, 1)))
            self.assertIn(b'value="12" selected>December', page.data)
            self.assertEqual(self.client.get("/reports?report_type=Usage&from=2024-12&to=2024-11").status_code, 400)

    def test_report_csv(self):
        with app.app_context():
            instrument = write("INSERT INTO instrument (description) VALUES ('Test, instrument')")
            cell = write("INSERT INTO flowcell (run_type_id,available_lanes) VALUES (1,2)")
            run = write("INSERT INTO run (flowcell_id,instrument_id,date) VALUES (%s,%s,'2026-12-14 15:45:00')",
                        cell, instrument)
            write("UPDATE flowcell SET run_id=%s WHERE id=%s", run, cell)
            for name in ("Control", "Report, test"):
                sample = write("""INSERT INTO sample (person_id,users_sample_name,submitted_date,received_date,
                               passed_individual_qc_date,passed_qc_date) VALUES (2,%s,'2026-12-01 01:23:45',
                               '2026-12-02','2026-12-03','2026-12-04')""", name)
                write("INSERT INTO lane (flowcell_id,sample_id) VALUES (%s,%s)", cell, sample)
        self.assertNotIn(b"Download CSV", self.client.get("/reports").data)
        for kind in ("Usage", "Runs", "Instruments"):
            page = self.client.get(f"/reports?report_type={kind}&from=2026-12&to=2026-12").get_data(as_text=True)
            link = html.unescape(re.search(r'href="([^"]+)">Download CSV', page)[1])
            response = self.client.get(link)
            self.assertEqual(response.mimetype, "text/csv")
            self.assertIn(f"{kind.lower()}-2026-12-to-2026-12.csv", response.headers["Content-Disposition"])
            records = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
            self.assertEqual(len(records), page.count("<tr>"))
            if kind == "Usage":
                dates = ["1 Dec 2026", "2 Dec 2026", "3 Dec 2026", "4 Dec 2026", "14 Dec 2026"]
                self.assertEqual(next(row for row in records if "Report, test" in row[0])[4:9], dates)
                for day in dates:
                    self.assertIn(day, page)
                self.assertNotIn("15:45:00", page)
        self.sign_in(2)
        self.assertEqual(self.client.get(link).status_code, 403)

    def test_people_sample_counts(self):
        with app.app_context():
            owner = write("INSERT INTO person (email,is_admin) VALUES ('counts@example.org',0)")
            for complete, name in enumerate(("PendingExample", "FinishedExample")):
                write("INSERT INTO sample (person_id,users_sample_name,is_complete) VALUES (%s,%s,%s)",
                      owner, name, complete)
            write("INSERT INTO sample (person_id,users_sample_name) VALUES (2,'DifferentOwner')")
        page = self.client.get("/search?kind=people&email=counts@example.org").get_data(as_text=True)
        for status, included, excluded in (("Active", "PendingExample", "FinishedExample"),
                                           ("Complete", "FinishedExample", "PendingExample")):
            link = f"/search?kind=samples&user={owner}&status={status}"
            self.assertIn(f'href="{html.escape(link)}"', page)
            results = self.client.get(link).get_data(as_text=True)
            self.assertIn(f'value="{owner}" selected', results)
            self.assertIn(f'value="{status}" selected', results)
            self.assertIn(included, results)
            self.assertNotIn(excluded, results)
            self.assertNotIn("DifferentOwner", results)

    def test_shared_lane(self):
        def make_sample(label, pairs):
            with app.app_context():
                key = write("""INSERT INTO sample (person_id,users_sample_name,run_type_id,lanes_required,
                            passed_qc_date) VALUES (2,%s,1,1,NOW())""", label)
                for first, second in pairs:
                    write("""INSERT INTO barcode (sample_id,5_prime_barcode,3_prime_barcode)
                             VALUES (%s,%s,%s)""", key, first, second)
                return key

        first = make_sample("Primary", [("AA", "CC")])
        second = make_sample("Additional", [("AA", "GG")])
        third = make_sample("Third", [("TT", "GG"), ("CC", "TT")])
        other = make_sample("Other lane", [])
        layout = self.submit("/new_flowcell", serial="SharedTest", run_type=1)
        cell = int(layout.split("=")[1])

        def assignments():
            with app.app_context():
                return list(rows("SELECT id,sample_id FROM lane WHERE flowcell_id=%s AND lane_number=1 ORDER BY id", (cell,)))

        def rejected(key, message, confirmed, *, clash=False):
            before = assignments()
            response = self.client.post(layout, data=dict(lane_number=1, sample_id=key, csrf="test",
                                                          confirmed_assignments=confirmed))
            self.assertEqual(response.location, layout)
            response = self.client.get(layout)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'role="alert"', response.data)
            self.assertIn(b'id="assign-sample"', response.data)
            self.assertNotIn(b'role="alert"', self.client.get(layout).data)
            if clash:
                self.assertIn(b'Barcode clash on lane 1', response.data)
            else:
                self.assertIn(f"Sample {key} was not added to lane 1.", response.get_data(as_text=True))
            self.assertIn(message, response.get_data(as_text=True))
            self.assertEqual(assignments(), before)
            with app.app_context():
                self.assertEqual(one("SELECT is_complete FROM sample WHERE id=%s", key), (0,))

        self.submit(layout, lane_number=1, sample_id=first)
        page = self.client.get(layout).get_data(as_text=True)
        self.assertIn('value="2" data-assignments="" selected', page)
        self.submit(layout, lane_number=2, sample_id=other)
        lane_id = assignments()[0][0]
        page = self.client.get(layout).get_data(as_text=True)
        self.assertIn(f'value="1" data-assignments="{lane_id}" selected', page)
        self.assertNotIn("All lanes assigned", page)
        rejected(second, "Confirm", "")
        self.submit(layout, lane_number=1, sample_id=second, confirmed_assignments=lane_id)
        rejected(third, "Confirm", lane_id)
        current = ",".join(str(key) for key, _ in assignments())
        for label, pairs, message in [
            ("None", [], "no barcodes"),
            ("First length", [("G", "GG")], "First barcode length in the lane is 2 bp"),
            ("Second length", [("GG", "C")], "Second barcode length in the lane is 2 bp"),
            ("Single", [("GG", None)], "Single and double barcodes"),
        ]:
            rejected(make_sample(label, pairs), message, current)
        for pair, sequence in [(("aa", "cc"), "AA / CC"), (("AA", "GG"), "AA / GG"),
                               (("TT:AA", "GG"), "AA / GG")]:
            rejected(make_sample("Conflict", [pair]), sequence, current, clash=True)
        self.submit(layout, lane_number=1, sample_id=third, confirmed_assignments=current)
        self.assertEqual([sid for _, sid in assignments()], [first, second, third])
        self.submit(layout, remove_lane=lane_id)
        self.assertEqual([sid for _, sid in assignments()], [second, third])
        with app.app_context():
            self.assertEqual(one("SELECT is_complete FROM sample WHERE id=%s", first), (0,))

    def test_single_barcode_lengths_with_different_row_counts(self):
        with app.app_context():
            cell = write("INSERT INTO flowcell (serial_number,run_type_id,available_lanes) VALUES ('Lengths',1,1)")
            ids = []
            for codes in (["AAAA","CCCC"], ["GGGGGG"], ["TTTT"]):
                sid = write("""INSERT INTO sample (person_id,users_sample_name,run_type_id,lanes_required,
                            passed_qc_date) VALUES (2,'Lengths',1,1,NOW())""")
                ids.append(sid)
                for code in codes:
                    write("INSERT INTO barcode (sample_id,5_prime_barcode) VALUES (%s,%s)", sid, code)
        layout = f"/new_flowcell?flowcell_id={cell}"
        self.submit(layout, lane_number=1, sample_id=ids[0])
        with app.app_context():
            lane = one("SELECT id FROM lane WHERE flowcell_id=%s", cell)[0]
        self.submit(layout, lane_number=1, sample_id=ids[1], confirmed_assignments=lane)
        page = self.client.get(layout).get_data(as_text=True)
        self.assertIn("Samples sharing a lane must have barcode sequences of the same length.", page)
        self.assertIn("First barcode length in the lane is 4 bp.", page)
        self.assertIn(f"Sample {ids[1]} has 6 bp", page)
        self.submit(layout, lane_number=1, sample_id=ids[2], confirmed_assignments=lane)
        with app.app_context():
            assigned = rows("SELECT sample_id FROM lane WHERE flowcell_id=%s ORDER BY id", (cell,))
            self.assertEqual([sid for sid, in assigned], [ids[0], ids[2]])
