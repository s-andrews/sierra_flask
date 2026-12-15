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
