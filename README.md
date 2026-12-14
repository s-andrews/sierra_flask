# sierra_flask
A port of the original sierra LIMS to flask

## Local development

The first Flask routes cover login, logout and the home page. The dashboard
uses the existing Sierra schema and requires only the main database.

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

Run `venv/bin/python -m unittest -v` for the password and session tests.
These tests mock database access and require no live MySQL connection.
