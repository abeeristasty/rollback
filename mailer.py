"""Sends the app's emails (only the sign-up verification link for now) over an HTTPS email API.

Railway's Free, Trial and Hobby plans block outbound SMTP, so this talks to an email
service's HTTPS API instead. Set ONE of:

- RESEND_API_KEY  (https://resend.com, 3,000 emails/month free)
- BREVO_API_KEY   (https://www.brevo.com)

and EMAIL_FROM, the sender, e.g. "Rollback <verify@yourdomain.com>". The sender has to be
one the service lets you send from (a verified domain or address).

EMAIL_BACKEND=console prints emails to the log instead of sending them (for local testing).
With none of these set, email is off and sign-ups don't need verifying.
"""

import json
import logging
import os
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
EMAIL_FROM = os.environ.get("EMAIL_FROM", "").strip()
CONSOLE = os.environ.get("EMAIL_BACKEND", "").strip().lower() == "console"


class MailError(Exception):
    pass


def provider() -> str | None:
    if CONSOLE:
        return "console"
    if EMAIL_FROM and RESEND_API_KEY:
        return "resend"
    if EMAIL_FROM and BREVO_API_KEY:
        return "brevo"
    return None


def enabled() -> bool:
    return provider() is not None


def _split_from(sender: str) -> tuple[str, str]:
    """'Name <a@b.c>' -> ('Name', 'a@b.c')."""
    if "<" in sender and sender.endswith(">"):
        name, addr = sender[:-1].split("<", 1)
        return name.strip().strip('"'), addr.strip()
    return "", sender


def _post(url: str, headers: dict, body: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": "Rollback/1.0", **headers})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        log.warning("email API %s answered %s: %s", url, e.code, detail)
        raise MailError(f"The email service refused the message ({e.code}).") from e
    except Exception as e:
        raise MailError(f"Couldn't reach the email service ({e.__class__.__name__}).") from e


def send(to: str, subject: str, text: str, html: str) -> None:
    p = provider()
    if p is None:
        raise MailError("Email isn't set up on this server.")
    if p == "console":
        print(f"[email] to={to} subject={subject!r}\n{text}", flush=True)
        return
    if p == "resend":
        _post("https://api.resend.com/emails", {"Authorization": f"Bearer {RESEND_API_KEY}"},
              {"from": EMAIL_FROM, "to": [to], "subject": subject, "text": text, "html": html})
    else:
        name, addr = _split_from(EMAIL_FROM)
        _post("https://api.brevo.com/v3/smtp/email", {"api-key": BREVO_API_KEY},
              {"sender": {"name": name or "Rollback", "email": addr}, "to": [{"email": to}],
               "subject": subject, "textContent": text, "htmlContent": html})
