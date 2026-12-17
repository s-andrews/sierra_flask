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

## Production with Gunicorn and systemd

The supplied [systemd unit](deploy/sierra.service) runs Sierra as `ubuntu:ubuntu`
from `/home/ubuntu/sierra_flask` on `127.0.0.1:6060`. Apache terminates HTTPS and
proxies `/sierra2/` to that listener. If your production checkout or service
account differs, update User, Group, WorkingDirectory and ExecStart in the
unit before installing. The service account needs access to the MySQL socket,
read access to the configuration and run data, and write access to `FILES_DIR`.

### 1. Install the production dependencies

Run as the application owner using the existing virtual environment.

```sh
cd /home/ubuntu/sierra_flask
venv/bin/python -m pip install -r requirements-production.txt
venv/bin/python -m gunicorn --version
```

For the Babraham deployment set these lines in `conf/sierra.conf`. Sierra uses
whitespace between each key and value.

```text
BEHIND_PROXY 1
FLASK_BASE_URL https://www.bioinformatics.babraham.ac.uk/sierra2/
```

Keep Apache's existing `/sierra2/` mapping to `http://127.0.0.1:6060/` and
`X-Forwarded-Prefix` set to `/sierra2`. The following Apache section uses
a different example domain, prefix and port.

### 2. Set a persistent signing key

If you already use a persistent `SIERRA_SECRET_KEY`, put that same value in
`/etc/sierra.env` as `SIERRA_SECRET_KEY=value`, owned by root with mode 0600.
Otherwise generate it once with the following command. The command refuses
to overwrite an existing file.

```sh
sudo sh -c 'set -eC; umask 077; key=$(openssl rand -hex 32); echo "SIERRA_SECRET_KEY=$key" > /etc/sierra.env'
```

Keep this file private and outside the repository. All workers must share the
key. Replacing it invalidates sessions and signed bulk download URLs.

### 3. Install and enable the service

Stop the development server with Ctrl+C in its terminal to free port 6060.
Run the following from the project directory.

```sh
sudo install -m 0644 deploy/sierra.service /etc/systemd/system/sierra.service
sudo systemctl daemon-reload
sudo systemctl enable --now sierra.service
sudo systemctl status sierra.service --no-pager
curl -fsSI https://www.bioinformatics.babraham.ac.uk/sierra2/
```

The unit starts at boot and restarts on failure. It runs the Flask object
`app` in `app.py` as `app:app` with three threaded workers and four threads per
worker. These are initial values to tune for concurrent downloads, database
connections and available memory. See [Gunicorn settings](https://gunicorn.org/reference/settings/).

### 4. Operations

```sh
sudo journalctl -u sierra.service -n 100 --no-pager
sudo journalctl -u sierra.service -f
sudo systemctl reload sierra.service
sudo systemctl restart sierra.service
sudo systemctl stop sierra.service
sudo systemctl start sierra.service
```

Use reload for application code or `conf/sierra.conf` changes. Old workers get
up to 120 seconds to finish active requests. Longer transfers may need to resume.
Restart after changing the environment file or installed dependencies.
After editing the unit, reinstall it, run `sudo systemctl daemon-reload` and
restart the service. If startup fails, check the journal and confirm port 6060
is free with `sudo ss -ltnp 'sport = :6060'`.

## Apache reverse proxy under a subdirectory

For `https://example.com/sierra/`, run the WSGI server on a private listener
such as `127.0.0.1:5000` with the Flask routes at its root. Set the following
in `conf/sierra.conf` and restart the application workers.

```text
BEHIND_PROXY 1
FLASK_BASE_URL https://example.com/sierra/
```

Enable Apache modules `proxy`, `proxy_http`, `headers` and `alias`. Add these
directives to the HTTPS virtual host, before any broader ProxyPass rule.
Replace the host, port and prefix consistently for other deployments.

```apache
ProxyRequests Off
ProxyPreserveHost On
RedirectMatch 308 "^/sierra$" "https://example.com/sierra/"
ProxyPass        /sierra/ http://127.0.0.1:5000/
ProxyPassReverse /sierra/ http://127.0.0.1:5000/

<Location "/sierra/">
    RequestHeader set X-Forwarded-Proto "https"
    RequestHeader set X-Forwarded-Prefix "/sierra"
</Location>
```

Apache strips the prefix and preserves the public host. Werkzeug ProxyFix
sets the WSGI script name, scheme and client address from one trusted proxy.
Apache must overwrite the prefix and scheme and append the client address
to X-Forwarded-For (the default with ProxyAddHeaders On). Keep direct access
to the backend blocked. The public URL sets the allowed hostname, session
cookie scope and email link base. Keep `BEHIND_PROXY` off for direct access.
Use the same `SIERRA_SECRET_KEY` for all workers.

Check the Apache configuration with `apachectl configtest`, reload Apache,
then verify login, links and downloads from the public URL.

## Legacy Perl bookmarks

When Flask replaces Perl at the same public URL, existing sample and lane
links work through the same Apache proxy. For example,
`/sierra/sierra.pl?action=view_sample&sample_id=6522` redirects with HTTP 302
to `/sierra/view_sample?sample_id=6522`. The `view_lane` action accepts
`lane_id` and preserves the optional `barcode` and `filetype` filters.

Both views honour existing `authkey` sharing links using the same Sierra
database. Private bookmarks return to the requested view after login.
Other Perl actions, including direct file downloads, are unsupported.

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

## Sample sheets

Download the template from **Add New Sample** or **Edit sample**. Save it as
CSV UTF-8 (comma delimited). Import spreadsheet columns as text to retain identifiers
such as 001. The first three headers are required and the remaining headers
are your choice. For example, the following fields are separated by commas.

```text
Name,Barcode1,Barcode2,Genotype,Treatment,Replicate
Control_1,ACGT,TGCA,WT,Control,001
Treated_1,TGCA,ACGT,KO,Treated,001
```

Use one format per sheet. For single barcodes leave Barcode2 empty, retaining
the comma separator. For whole-sample metadata use one row with both barcode
fields empty. Give each row and column a unique name. Barcode combinations must
be unique with consistent lengths. Aliases are expanded on import. The upload
limit is 2 MiB and 10,000 data rows. Earlier TSV sheets are accepted.
Legacy two- or three-column headerless barcode files remain supported and contain no metadata.

Download the current sheet under **Barcodes and Metadata** on the sample page.
The CSV uses a UTF-8 byte order mark for Excel and follows the displayed row
and column order. Sierra prefixes formula-like
cells and leading apostrophes with an apostrophe on export and reverses that
escaping on import. To add, change or remove barcodes or metadata, expand **Upload replacement sheet**,
choose a file and click **Upload**. Review the changes and confirm within 30 minutes. Omitted columns and rows will be removed. Previews
are rejected if the stored sheet changes before confirmation. The revision
tracks changes since preview, without storing past versions.

Owners and administrators can replace sheets. Read-only users and people with
a sample sharing link can see and download the metadata. Review existing
sharing links before adding sensitive material.

Owners can edit barcodes unless the sample has run on a lane shared with
another sample. On a shared run they can still change names, metadata and
row order. Administrators can edit barcodes after any run. All barcode
changes must remain compatible with every shared lane, pending or run.

### Database requirements

The existing `barcode` table remains the source of sequences and names. The
`sample_sheet` table stores the ordered column names and row values in a JSON
document, referencing the corresponding barcode IDs. A whole-sample row has
a null barcode ID and its own name. Existing samples need no backfill.

For installations without the table, run the following once in the Sierra
database. The explicit JSON validity constraint supports MariaDB 10.3.

```sql
CREATE TABLE sample_sheet (
    sample_id INT NOT NULL PRIMARY KEY,
    metadata LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    revision INT UNSIGNED NOT NULL DEFAULT 1,
    updated DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    updated_by INT DEFAULT NULL,
    KEY updated_by (updated_by),
    CONSTRAINT valid_sample_sheet_json CHECK (JSON_VALID(metadata))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

Both `barcode` and `sample_sheet` must use InnoDB for transactional sheet
replacement. The application account needs SELECT, INSERT, UPDATE and DELETE
on both tables. Older installations may lack UPDATE on `barcode`. With a
MyISAM `sample` table, Sierra also uses DELETE on `sample` to clean up a newly
registered sample if initial sheet storage fails. Check these permissions for
the actual application account and host.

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
Symlinks to result files and directories are excluded. HTML lane reports can run embedded JavaScript
in a sandbox isolated from Sierra's origin. Sierra inserts a small inline script from
`menu/report_storage.js` before the report scripts. Each page gets private
in-memory localStorage and sessionStorage that reset on reload. Cookie reads
return an empty string and writes are ignored. External scripts and network
requests via fetch are blocked. Source files and bulk downloads remain unchanged. Other data files download as attachments.
File access follows sample permissions, including existing sample access keys.
Only administrators can retrieve files for hidden samples.

## Bulk Downloads

Apply the barcode and file type filters on a lane, choose either bulk option,
and uncheck unwanted files on the review page. Both options use the same list.
Sierra streams individual files without building an archive. The review shows
the local filename and original path. Duplicate filenames get a unique prefix.
For older folder-based FastQC reports only the listed HTML file is included.

**Download to folder** uses desktop Chromium's directory picker over HTTPS
or localhost. The browser transfers two files at a time. Pause individual files
or the whole queue and wait for **Paused** before leaving. A pause or a network
interruption commits the written bytes to the selected directory. Partial files
have their final names, so wait for **Complete** before using them. A crash or
forced tab closure can lose work since the last pause. To resume after reopening
the page, select the same files and directory in the same browser profile.
Sierra checks the source version, local file handle, size and modification time
against checkpoints in IndexedDB. Clearing browser data removes these checkpoints.
A resumed write may require temporary disk space for a copy of the partial file.

**Download manifest** saves one signed URL per selected file. Keep this file
private. Use one of the following examples in an empty directory, replacing 123
with the lane ID. Rerun the same command in that directory to resume the same
files. Terminal downloads show progress in the terminal.

```bash
wget -c -i sierra-lane-123.txt

while IFS= read -r url; do
  curl --fail --retry 3 -C - -O "$url" || break
done < sierra-lane-123.txt

aria2c -c -j 2 -i sierra-lane-123.txt
```

Links expire 24 hours after opening the review. Refresh to generate a new set.
Anyone with a URL can fetch that specific file without logging in while the
original account or sharing link retains access. Each request checks permissions,
shared-lane restrictions and source metadata. Use a consistent private
`SIERRA_SECRET_KEY` across workers and restarts. Serve over HTTPS, keep signed
URLs out of access logs, and ensure proxies preserve Range, Content-Range and
ETag headers without recompressing the response.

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
