"""Outbound email delivery for account verification.

Render free web services block outbound SMTP (ports 25/465/587) since
September 2025, so delivery over an HTTPS API (Resend or Brevo) is the primary
path. Plain SMTP stays available for local development or a paid instance.
"""

import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

import requests
from dotenv import load_dotenv

load_dotenv()

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()

MAIL_FROM_EMAIL = os.getenv("MAIL_FROM_EMAIL", "").strip() or "onboarding@resend.dev"
MAIL_FROM_NAME = os.getenv("MAIL_FROM_NAME", "").strip() or "Apex Invest"

SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587") or 587)
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_STARTTLS = os.getenv("SMTP_STARTTLS", "true").strip().lower() in {"1", "true", "yes", "on"}

RESEND_ENDPOINT = "https://api.resend.com/emails"
BREVO_ENDPOINT = "https://api.brevo.com/v3/smtp/email"
REQUEST_TIMEOUT = 10


def email_configured():
    return bool(RESEND_API_KEY or BREVO_API_KEY or SMTP_HOST)


def active_provider():
    if RESEND_API_KEY:
        return "resend"
    if BREVO_API_KEY:
        return "brevo"
    if SMTP_HOST:
        return "smtp"
    return "none"


def _send_resend(to_email, subject, text, html):
    response = requests.post(
        RESEND_ENDPOINT,
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "from": formataddr((MAIL_FROM_NAME, MAIL_FROM_EMAIL)),
            "to": [to_email],
            "subject": subject,
            "text": text,
            "html": html,
        },
        timeout=REQUEST_TIMEOUT,
    )
    if not response.ok:
        return False, f"resend_http_{response.status_code}"
    return True, ""


def _send_brevo(to_email, subject, text, html):
    response = requests.post(
        BREVO_ENDPOINT,
        headers={
            "api-key": BREVO_API_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        json={
            "sender": {"email": MAIL_FROM_EMAIL, "name": MAIL_FROM_NAME},
            "to": [{"email": to_email}],
            "subject": subject,
            "textContent": text,
            "htmlContent": html,
        },
        timeout=REQUEST_TIMEOUT,
    )
    if not response.ok:
        return False, f"brevo_http_{response.status_code}"
    return True, ""


def _send_smtp(to_email, subject, text, html):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr((MAIL_FROM_NAME, MAIL_FROM_EMAIL))
    message["To"] = to_email
    message.set_content(text)
    message.add_alternative(html, subtype="html")

    context = ssl.create_default_context()
    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=REQUEST_TIMEOUT, context=context) as server:
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(message)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=REQUEST_TIMEOUT) as server:
            if SMTP_STARTTLS:
                server.starttls(context=context)
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(message)
    return True, ""


def send_email(to_email, subject, text, html=None):
    """Deliver one message. Returns (ok, error_code) without raising."""
    if not email_configured():
        return False, "not_configured"

    html_body = html or f"<html><body><pre style=\"font-family:Arial,sans-serif\">{text}</pre></body></html>"
    provider = active_provider()
    try:
        if provider == "resend":
            return _send_resend(to_email, subject, text, html_body)
        if provider == "brevo":
            return _send_brevo(to_email, subject, text, html_body)
        return _send_smtp(to_email, subject, text, html_body)
    except (requests.RequestException, smtplib.SMTPException, OSError, ValueError) as exc:
        return False, f"{provider}_error:{type(exc).__name__}"


def verification_email_content(code, ttl_minutes):
    subject = f"Apex Invest: код подтверждения {code}"
    text = (
        "Подтверждение email — Apex Invest\n\n"
        f"Ваш код: {code}\n\n"
        f"Код действует {ttl_minutes} мин. Не сообщайте его никому.\n"
        "Если вы не регистрировались на сайте, просто проигнорируйте письмо.\n"
    )
    html = f"""\
<html><body style="margin:0;padding:24px;background:#0b0f19;color:#ffffff;font-family:Arial,Helvetica,sans-serif">
  <div style="max-width:520px;margin:0 auto;background:#131b2e;border:1px solid #1f2a44;border-radius:16px;padding:32px">
    <div style="font-size:18px;font-weight:800;letter-spacing:2px;color:#00ff88;margin-bottom:18px">APEX INVEST</div>
    <div style="font-size:20px;font-weight:700;margin-bottom:10px">Подтверждение email</div>
    <p style="color:#94a3b8;font-size:14px;line-height:1.6;margin:0 0 20px">
      Введите этот код на сайте, чтобы подтвердить, что адрес принадлежит вам.
    </p>
    <div style="font-size:34px;font-weight:800;letter-spacing:10px;color:#00ff88;background:#0b0f19;border:1px solid #24314d;border-radius:12px;padding:18px;text-align:center">{code}</div>
    <p style="color:#94a3b8;font-size:13px;line-height:1.6;margin:20px 0 0">
      Код действует {ttl_minutes} мин. Не сообщайте его никому.<br>
      Если вы не регистрировались на сайте, просто проигнорируйте письмо.
    </p>
  </div>
</body></html>"""
    return subject, text, html
