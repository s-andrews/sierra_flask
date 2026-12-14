import re
import secrets
import string

from flask import abort, flash, redirect, render_template, request, session
from werkzeug.exceptions import BadRequest

from sierra import check_password, generate_hash
from . import admin_only, flag, menu, one, required, rows, settings, write
from .mail import send_mail


def save_details(person_id):
    first, last = required("first_name"), required("last_name")
    phone = request.form.get("phone", "").strip()
    if session["is_admin"]:
        email = required("email")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
            raise BadRequest("Please enter a valid email address.")
        existing = one("SELECT id FROM person WHERE email=%s", email)
        if existing and existing[0] != person_id:
            raise BadRequest("That email address already has an account.")
        admin = flag("make_admin")
        if not person_id:
            person_id = write("""INSERT INTO person (first_name,last_name,email,phone,is_admin)
                               VALUES (%s,%s,%s,%s,%s)""", first, last, email, phone, admin)
            write("INSERT INTO person_permission (owner_person_id,permission_person_id) VALUES (%s,%s)",
                  person_id, person_id)
            return person_id
        write("""UPDATE person SET first_name=%s,last_name=%s,phone=%s,email=%s,
                 is_admin=%s,anonymous=%s WHERE id=%s""",
              first, last, phone, email, admin, flag("anonymous"), person_id)
        if person_id == session["person_id"]:
            session.update(email=email, is_admin=bool(admin))
    else:
        write("UPDATE person SET first_name=%s,last_name=%s,phone=%s,anonymous=%s WHERE id=%s",
              first, last, phone, flag("anonymous"), person_id)
    if person_id == session["person_id"]:
        session.update(first_name=first, last_name=last)
    return person_id


@menu.route("/new_account", methods=["GET", "POST"])
def new_account():
    admin_only()
    if request.method == "POST":
        person_id = save_details(None)
        flash("User created. The account needs a password reset before first login.")
        return redirect(f"/change_details?person_id={person_id}")
    return render_template("account.html", new=True, person={})


@menu.route("/change_details", methods=["GET", "POST"])
def details():
    person_id = request.args.get("person_id", session["person_id"], type=int)
    if person_id != session["person_id"]:
        admin_only()
    people = rows("SELECT id,first_name,last_name,phone,email,is_admin,anonymous FROM person WHERE id=%s",
                  (person_id,), named=True)
    if not people:
        abort(404)
    if request.method == "POST":
        action = required("action")
        if action == "save":
            save_details(person_id)
        elif action == "password":
            if person_id != session["person_id"]:
                abort(403)
            stored = one("SELECT password FROM person WHERE id=%s", person_id)[0]
            if not check_password(request.form.get("old_password", ""), stored):
                raise BadRequest("Incorrect current password.")
            password = request.form.get("password")
            if not password or password != request.form.get("password2"):
                raise BadRequest("Enter the same new password twice.")
            write("UPDATE person SET password=%s WHERE id=%s", new_hash(password), person_id)
        elif action == "grant":
            target = one("SELECT id FROM person WHERE email=%s", required("email"))
            if not target:
                raise BadRequest("No account found for that email address.")
            if one("SELECT id FROM person_permission WHERE owner_person_id=%s AND permission_person_id=%s",
                   person_id, target[0]):
                raise BadRequest("That user already has access.")
            write("INSERT INTO person_permission (owner_person_id,permission_person_id) VALUES (%s,%s)",
                  person_id, target[0])
        elif action == "revoke":
            write("""DELETE FROM person_permission WHERE id=%s AND owner_person_id=%s
                     AND permission_person_id<>owner_person_id""", required("permission"), person_id)
        else:
            abort(400)
        flash("Account updated.")
        return redirect(f"/change_details?person_id={person_id}")
    outgoing = rows("""SELECT pp.id,p.first_name,p.last_name,p.email FROM person_permission pp
                       JOIN person p ON p.id=pp.permission_person_id
                       WHERE pp.owner_person_id=%s AND p.id<>%s""", (person_id, person_id))
    incoming = rows("""SELECT p.first_name,p.last_name,p.email FROM person_permission pp
                       JOIN person p ON p.id=pp.owner_person_id
                       WHERE pp.permission_person_id=%s AND p.id<>%s""", (person_id, person_id))
    return render_template("account.html", person=people[0], outgoing=outgoing, incoming=incoming)


def new_hash(password):
    salt = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    return generate_hash(password, salt)


@menu.route("/password_reset", methods=["GET", "POST"])
def password_reset():
    if request.method == "GET":
        return render_template("reset.html")
    password = request.form.get("password", "")
    if len(password) < 8 or password != request.form.get("password2"):
        raise BadRequest("Enter the same password of at least eight characters twice.")
    email = required("email")
    person = one("SELECT id,email FROM person WHERE email=%s", email)
    if person and not one("""SELECT id FROM password_reset WHERE person_id=%s
                            AND date > NOW()-INTERVAL 30 MINUTE""", person[0]):
        secret = secrets.token_hex(20)
        write("""INSERT INTO password_reset (person_id,date,secret,password) VALUES (%s,NOW(),%s,%s)
                 ON DUPLICATE KEY UPDATE date=NOW(),secret=VALUES(secret),password=VALUES(password)""",
              person[0], secret, new_hash(password))
        base = settings.get("FLASK_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
        link = f"{base}/reset_password?person_id={person[0]}&secret={secret}"
        try:
            send_mail("Confirm your password", f"Confirm your new Sierra password within 24 hours at {link}\n"
                      "Ignore this email if you did not request a password change.", [person[1]], private=True)
        except (KeyError, OSError, ValueError):
            write("UPDATE password_reset SET date=NULL,secret=NULL,password=NULL WHERE person_id=%s AND secret=%s",
                  person[0], secret)
            return render_template("error.html", message="Email delivery failed. Check the SMTP settings."), 502
    flash("If the account exists, check its email for a confirmation link. Requests are limited to one per 30 minutes.")
    return redirect("/")


@menu.route("/reset_password", methods=["GET", "POST"])
def activate():
    key = request.args.get("person_id", type=int)
    secret = request.args.get("secret", "")
    if not secret or not one("""SELECT id FROM password_reset WHERE person_id=%s AND BINARY secret=%s
                               AND date>NOW()-INTERVAL 1 DAY""", key, secret):
        raise BadRequest("The confirmation link is invalid or expired.")
    if request.method == "GET":
        return render_template("reset.html", confirm=True)
    write("""UPDATE person p JOIN password_reset r ON r.person_id=p.id
             SET p.password=r.password,r.secret=NULL,r.date=NULL
             WHERE p.id=%s AND BINARY r.secret=%s AND r.date>NOW()-INTERVAL 1 DAY""", key, secret)
    session.clear()
    flash("Password activated. Sign in with your new password.")
    return redirect("/")
