import smtplib
from email.message import EmailMessage

from . import settings


def send_mail(subject, body, recipients, *, private=False):
    sender = settings["MAILS_FROM_ADDRESS"]
    message = EmailMessage()
    message["From"] = f"Sierra LIMS System <{sender}>"
    message["To"] = recipients[0] if private else sender
    message["Subject"] = f"[Sierra] {subject}"
    message.set_content(body)
    with smtplib.SMTP(settings["SMTP_SERVER"], timeout=30) as smtp:
        if settings.get("SMTP_USERNAME"):
            smtp.login(settings["SMTP_USERNAME"], settings["SMTP_PASSWORD"])
        return smtp.send_message(message, from_addr=sender, to_addrs=recipients if private else [sender, *recipients])
