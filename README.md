# sierra_flask
A port of the original sierra LIMS to flask

## Local development

The signed-in menu covers sample registration, sample summaries, account details,
sharing, search and queue visibility. Administrators can create users, email user
groups, register flowcells, assign lanes, create runs, edit configuration and run reports.
Sample owners and administrators can edit sample details and add notes with optional attachments. Click a lane ID on the dashboard,
sample, search or flowcell page to view its files.

From the project root, run the following commands using the existing virtual
environment. The copy command preserves an existing local configuration.

```sh
venv/bin/python -m pip install -r requirements.txt
mkdir -p conf
cp -n ../sierra/conf/sierra.conf conf/sierra.conf
venv/bin/python -m flask --app app run
```

Open http://127.0.0.1:5000/ and use an existing Sierra account.
If the Perl checkout is unavailable, copy `conf/sierra.conf.example` instead
and fill in the database settings. Keep `conf/sierra.conf` private.
The host `localhost` uses `/run/mysqld/mysqld.sock`. Use `127.0.0.1` for TCP.

Set `SIERRA_SECRET_KEY` to a private random value for persistent sessions.
Otherwise each process generates its own key and restarting signs users out.

## Configuration

The main account needs the existing Sierra table privileges. In particular,
revoking access requires DELETE on person_permission and removing instrument
mappings requires DELETE on run_type_instrument. The application does not
modify grants or the schema. Sample entry uses BUDGET_DB_* to read budget_codes.
Set PUBLIC_QUEUE to 1 to allow regular users to see the public queue.

Configure SMTP_SERVER, MAILS_FROM_ADDRESS and optional SMTP_USERNAME and
SMTP_PASSWORD before sending mail. Set FLASK_BASE_URL to the externally
reachable Flask URL for password setup links. It defaults to
http://127.0.0.1:5000. All new accounts, including those created by administrators,
receive a single-use email link to set a password. Links expire after 24 hours.
Users can request a fresh link from “Set or reset your password” on the login
page once every 30 minutes. Existing passwords remain valid until replaced.

## Sample attachments

Set `FILES_DIR` to a private writable directory outside the static directory.
Relative paths resolve from the application root. The local example uses
`instance/sierra_files`. Each sample has a `Sample<ID>` subdirectory, matching
the Perl layout. Existing attachments require access to the original files.
Readers with sample access can download attachments through the sample page.

## Lane results

Set `DATA_FOLDER` to the directory containing the run folders, for example
`/home/ubuntu/data`. Restart Flask after changing the configuration.
Sierra finds files under `*ligned/Project_*/Sample_*` and legacy GERALD folders
with Summary.xml. Missing folders leave lane metadata available.
Symlinks to result files and directories are excluded. Reports open in a
sandbox with scripts disabled. Other data files download as attachments.
File access follows sample permissions, including existing sample access keys.
Only administrators can retrieve files for hidden samples.

## Tests

Run `venv/bin/python -m unittest -v`. Menu integration tests require
mariadbd, mariadb-install-db, the mariadb client and the original SQL
files in ../sierra/SQL. They use a temporary socket-only server, synthetic
records and mocked SMTP. They skip if those tools or the SQL directory
are missing. No development data or grants are changed.

## Creating a run

After assigning at least one sample, choose **Create a Run from this Flowcell**.
The suggested run folder is editable. Saving sends each owner a private list
of their samples. Repeat `NOTIFY_ABOUT_RUNS` in the configuration for each
address that should receive the complete list.
