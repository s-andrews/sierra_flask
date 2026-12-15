import re
import secrets
import string

from flask import abort, flash, redirect, render_template, request, session, url_for
from werkzeug.exceptions import BadRequest

from sierra import check_password, database, generate_hash
from . import admin_only, flag, menu, one, required, rows, settings, write
from .mail import send_mail


def account_fields():
    first, last = required("first_name"), required("last_name")
    phone = request.form.get("phone", "").strip()
    if max(map(len, (first, last, phone))) > 50:
        raise BadRequest("Names and phone numbers must each fit within 50 characters.")
    return first, last, phone


def account_email(person_id=None):
    email = required("email")
    if len(email) > 100 or not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+", email):
        raise BadRequest("Please enter a valid email address.")
    existing = one("SELECT id FROM person WHERE email=%s", email)
    if existing and existing[0] != person_id:
        raise BadRequest("That email address already has an account. Use the password reset option to sign in.")
    return email


def save_details(person_id):
    first, last, phone = account_fields()
    if session["is_admin"]:
        email = account_email(person_id)
        admin = flag("make_admin")
        # Invalidate links sent to the previous address when correcting an email.
        write("""UPDATE person p LEFT JOIN password_reset r ON r.person_id=p.id AND p.email<>%s
                 SET p.first_name=%s,p.last_name=%s,p.phone=%s,p.email=%s,p.is_admin=%s,p.anonymous=%s,
                     r.secret=NULL,r.date=NULL,r.password=NULL WHERE p.id=%s""",
              email, first, last, phone, email, admin, flag("anonymous"), person_id)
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
    signup = not session.get("person_id")
    if not signup:
        admin_only()
    if request.method == "GET":
        return render_template("account.html", new=True, signup=signup, person={})

    first, last, phone = account_fields()
    email = account_email()
    if signup:
        # Only the first public registration on an empty installation is an admin.
        person_id = write("""INSERT INTO person (first_name,last_name,email,phone,is_admin)
                           SELECT %s,%s,%s,%s,COUNT(*)=0 FROM person""",
                          first, last, email, phone or "[No phone number]")
    else:
        person_id = write("""INSERT INTO person (first_name,last_name,email,phone,is_admin)
                           VALUES (%s,%s,%s,%s,%s)""", first, last, email, phone, flag("make_admin"))
    write("INSERT INTO person_permission (owner_person_id,permission_person_id) VALUES (%s,%s)",
          person_id, person_id)
    if send_password_link(person_id, email, signup=True):
        flash("Check your email to set your password within 24 hours." if signup else
              "User created. A password setup link was emailed to the new user.")
    else:
        flash("Account created, but email delivery failed. Use Set or reset your password to try again.", "error")
    return redirect(url_for("home") if signup else url_for("menu.details", person_id=person_id))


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
            write("""UPDATE person p LEFT JOIN password_reset r ON r.person_id=p.id
                     SET p.password=%s,r.secret=NULL,r.date=NULL,r.password=NULL WHERE p.id=%s""",
                  new_hash(password), person_id)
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
        return redirect(url_for("menu.details", person_id=person_id))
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


def confirmed_password():
    password = request.form.get("password", "")
    if len(password) < 8 or password != request.form.get("password2"):
        raise BadRequest("Enter the same password of at least eight characters twice.")
    return password


def send_password_link(person_id, email, *, signup=False):
    secret = secrets.token_hex(20)
    write("""INSERT INTO password_reset (person_id,date,secret,password) VALUES (%s,NOW(),%s,NULL)
             ON DUPLICATE KEY UPDATE date=NOW(),secret=VALUES(secret),password=NULL""",
          person_id, secret)
    base = settings.get("FLASK_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
    link = f"{base}/reset_password?person_id={person_id}&secret={secret}"
    subject = "Set your new Sierra account password" if signup else "Reset your Sierra password"
    body = (f"{subject} using this link within 24 hours.\n\n{link}\n\n"
            "If you did not expect this email, you can ignore it.")
    try:
        send_mail(subject, body, [email], private=True)
    except (KeyError, OSError, ValueError):
        write("UPDATE password_reset SET date=NULL,secret=NULL,password=NULL WHERE person_id=%s AND secret=%s",
              person_id, secret)
        return False
    return True


@menu.route("/password_reset", methods=["GET", "POST"])
def password_reset():
    if request.method == "GET":
        return render_template("reset.html")
    email = required("email")
    person = one("SELECT id,email FROM person WHERE email=%s", email)
    if person and not one("""SELECT id FROM password_reset WHERE person_id=%s
                            AND date > NOW()-INTERVAL 30 MINUTE""", person[0]):
        if not send_password_link(person[0], person[1]):
            return render_template("error.html", message="Email delivery failed. Check the SMTP settings."), 502
    flash("If the account exists, check your email for a link to set your password. Requests are limited to one per 30 minutes.")
    return redirect(url_for("home"))


@menu.route("/reset_password", methods=["GET", "POST"])
def activate():
    key = request.args.get("person_id", type=int)
    secret = request.args.get("secret", "")
    invalid = "This password link is invalid or expired. Request a new link from the login page."
    if not secret or not one("""SELECT id FROM password_reset WHERE person_id=%s AND BINARY secret=%s
                               AND date>NOW()-INTERVAL 1 DAY""", key, secret):
        raise BadRequest(invalid)
    if request.method == "GET":
        return render_template("reset.html", set_password=True)
    try:
        password = confirmed_password()
    except BadRequest as error:
        return render_template("reset.html", set_password=True, password_error=error.description), 400
    # Consume the link in the same update so only one submission can succeed.
    with database().cursor() as cursor:
        cursor.execute("""UPDATE person p JOIN password_reset r ON r.person_id=p.id
                          SET p.password=%s,r.secret=NULL,r.date=NULL,r.password=NULL
                          WHERE p.id=%s AND BINARY r.secret=%s AND r.date>NOW()-INTERVAL 1 DAY""",
                       (new_hash(password), key, secret))
        if not cursor.rowcount:
            raise BadRequest(invalid)
    session.clear()
    flash("Password saved. Sign in with your new password.")
    return redirect(url_for("home"))
