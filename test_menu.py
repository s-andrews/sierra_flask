"""Exercise the menu on a private, socket-only MariaDB with synthetic records."""
import io
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pymysql

from app import app, settings
from menu import one, write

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
                     patch.dict(app.config, TESTING=True)):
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
        self.client.get("/password_reset")
        self.submit("/password_reset", email="new@example.org", password="password1", password2="password1")
        message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        url = re.search(r"/reset_password\?\S+", message.get_content())[0]
        self.assertEqual(self.client.get(url).status_code, 200)
        self.submit(url)
        self.assertEqual(self.client.get(url).status_code, 400)
        response = self.client.post("/process_login", data=dict(email="new@example.org", password="password1"))
        self.assertEqual(response.status_code, 302)
        self.client.get("/change_details")
        self.submit("/change_details", action="password", old_password="password1", password="password2", password2="password2")

    def test_config(self):
        self.submit("/configuration/instrument", description="Example", links="1")
        with app.app_context():
            key = one("SELECT instrument_id FROM run_type_instrument")[0]
        self.submit(f"/configuration/instrument?id={key}", description="Updated")
        with app.app_context():
            self.assertIsNone(one("SELECT id FROM run_type_instrument WHERE instrument_id=%s", key))
        for table, fields in (("sample_type", dict(name="Example", description="Test")),
                              ("adapter", dict(name="Example")), ("search_database", dict(species="Example")),
                              ("run_type", dict(name="Example", lanes="2"))):
            self.submit("/configuration/" + table, **fields)
        self.assertEqual(self.client.get("/configuration").status_code, 200)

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
        self.assertIn(b"ACGT", self.client.get(f"/view_sample?sample_id={key}").data)
        self.assertIn(b"Example", self.client.get("/search?kind=samples&name=Ex*").data)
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

    def test_lane_files(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(settings, DATA_FOLDER=root):
            folder = Path(root) / "example/Unaligned/Project_Test/Sample_lane1"
            folder.mkdir(parents=True)
            (folder / "test_AAAA_L001_R1.fastq.gz").write_bytes(b"example data")
            (folder / "test_BBBB_L001_R1.fastq.gz").write_bytes(b"second")
            (folder / "test_AAAA_L001_fastqc.html").write_text("<p>Report</p>")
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
            with self.client.get(base + "test_AAAA_L001_fastqc.html") as response:
                self.assertEqual(response.mimetype, "text/html")
                self.assertIn("sandbox", response.headers["Content-Security-Policy"])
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

    def test_queue_actions(self):
        with app.app_context():
            key = write("INSERT INTO sample (person_id,run_type_id,users_sample_name,lanes_required) VALUES (2,1,'Queue test',1)")

        def cleanup():
            with app.app_context():
                write("DELETE FROM sample WHERE id=%s", key)

        self.addCleanup(cleanup)

        def buttons():
            html = self.client.get("/show_queue").get_data(as_text=True)
            row = html.split(f'<tr id="sample-{key}">')[1].split("</tr>")[0]
            return re.findall(r'<button name="action" value="([^"]+)">([^<]+)</button>', row)

        def state():
            with app.app_context():
                return one("""SELECT received_by_person_id,received_date,passed_individual_qc_date,
                            passed_qc_date FROM sample WHERE id=%s""", key)

        receive, individual, final = "receive_sample", "pass_individual_qc_sample", "pass_qc_sample"
        self.sign_in(2)
        with patch.dict(settings, PUBLIC_QUEUE="1"):
            self.assertNotIn(b'name="action"', self.client.get("/show_queue").data)
            response = self.client.post("/show_queue", data=dict(csrf="test", action=receive, sample_id=key))
            self.assertEqual(response.status_code, 403)
        self.sign_in(1)
        self.submit("/show_queue", action=individual, sample_id=key)
        self.assertEqual(state(), (None, None, None, None))
        self.assertEqual(buttons(), [(receive, "Receive sample")])
        self.submit("/show_queue", action=receive, sample_id=key)
        self.assertEqual(state()[0], 1)
        self.assertIsNotNone(state()[1])
        self.submit("/show_queue", action=final, sample_id=key)
        self.assertIsNone(state()[3])
        self.assertEqual(buttons(), [(individual, "Pass Individual QC")])
        self.submit("/show_queue", action=individual, sample_id=key)
        self.assertEqual(buttons(), [(final, "Pass Final QC")])
        self.submit("/show_queue", action=final, sample_id=key)
        self.assertTrue(all(state()))
        self.assertEqual(buttons(), [])
