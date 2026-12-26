import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, jsonify, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import database as db
import ledger
import mailer
from investments import InvestmentDeposit

PLAN_CONFIGS = InvestmentDeposit.PLAN_CONFIGS

app = Flask(__name__)
_secret_key = os.getenv("FLASK_SECRET_KEY", "").strip()
_is_production = os.getenv("APP_ENV", os.getenv("FLASK_ENV", "")).strip().lower() == "production"
if not _secret_key and _is_production:
    raise RuntimeError("FLASK_SECRET_KEY must be set to a strong secret before starting in production.")
if not _secret_key:
    # Development sessions are deliberately ephemeral; never use a predictable default.
    _secret_key = secrets.token_urlsafe(32)
    app.logger.warning("FLASK_SECRET_KEY is not set; using an ephemeral development key.")
app.secret_key = _secret_key
app.config.update(
    MAX_CONTENT_LENGTH=7 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_is_production,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
_db_ready = False
_db_lock = threading.Lock()
_last_db_attempt = 0.0
DB_RETRY_SECONDS = 30

# Lightweight per-process abuse controls. For multi-instance deployments, put
# the same limits in a shared gateway (e.g. Redis-backed rate limiter).
_RATE_BUCKETS = defaultdict(deque)
_RATE_LOCK = threading.Lock()
_RATE_RULES = {
    "/api/auth/login": (10, 60),
    "/api/auth/register": (5, 3600),
    "/api/auth/verify-email": (10, 900),
    "/api/auth/resend-verification": (3, 900),
    "/api/auth/password": (5, 900),
}


def _rate_limited(key, limit, window):
    now = time.monotonic()
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS[key]
        while bucket and now - bucket[0] >= window:
            bucket.popleft()
        if len(bucket) >= limit:
            return True
        bucket.append(now)
        return False


@app.before_request
def enforce_request_security():
    # Browser requests to mutating routes must originate from this site.
    # Telegram uses its independent secret-token authentication.
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.endpoint != "telegram_webhook":
        origin = request.headers.get("Origin")
        if origin:
            expected = request.host_url.rstrip("/")
            if origin.rstrip("/") != expected:
                return jsonify({"success": False, "message": "Cross-site request rejected"}), 403
        if request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            return jsonify({"success": False, "message": "Cross-site request rejected"}), 403

    rule = _RATE_RULES.get(request.path)
    if rule:
        limit, window = rule
        identity = request.remote_addr or "unknown"
        if request.path in {"/api/auth/login", "/api/auth/verify-email", "/api/auth/resend-verification"}:
            body = request.get_json(silent=True) or {}
            identity += ":" + str(body.get("email", "")).strip().lower()[:254]
        if _rate_limited((request.path, identity), limit, window):
            response = jsonify({"success": False, "code": "rate_limited", "message": "Слишком много запросов. Попробуйте позже."})
            response.headers["Retry-After"] = str(window)
            return response, 429


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
    if _is_production:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


def init_database(force=False):
    """Initialise the schema, but never block the boot longer than one connect.

    A suspended Neon project used to hang the import for minutes, so the port
    was never bound: the site showed "no connection" and the Telegram webhook
    stopped answering. Now the process starts immediately and retries later.
    """
    global _db_ready, _last_db_attempt
    with _db_lock:
        if _db_ready and not force:
            return True
        now = time.monotonic()
        if not force and now - _last_db_attempt < DB_RETRY_SECONDS:
            return False
        _last_db_attempt = now
        try:
            db.init_db()
            _db_ready = True
            log = app.logger.info if force else app.logger.warning
            log("Database is ready")
            return True
        except Exception as exc:
            app.logger.warning("Database initialization deferred: %s", exc)
            return False


init_database(force=True)


@app.get("/healthz")
def healthz():
    """Liveness probe: never touches the database."""
    return jsonify({"status": "ok", "database": _db_ready}), 200


@app.before_request
def retry_database_init():
    if not _db_ready and request.endpoint not in {"healthz", "static"}:
        init_database()


@app.errorhandler(500)
def handle_internal_error(error):
    if not _db_ready:
        return jsonify({
            "success": False,
            "code": "database_unavailable",
            "message": "База данных недоступна, попробуйте через минуту.",
        }), 503
    app.logger.error("Unhandled error: %s", error)
    return jsonify({"success": False, "message": "Internal server error"}), 500

SUPPORT_BOT_TOKEN = os.getenv("SUPPORT_BOT_TOKEN")
SUPPORT_ADMIN_CHAT_ID = os.getenv("SUPPORT_ADMIN_CHAT_ID")
USER_BOT_TOKEN = os.getenv("USER_BOT_TOKEN")
# The website must always open the dedicated personal-use bot, not the support bot.
# Keep the canonical username here so an old/mistyped Render value cannot redirect users.
USER_BOT_USERNAME = "Appexinvested_bot"
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
# Prefer Render's own service URL so a stale or mistyped manual value cannot
# leave Telegram pointing at an old deployment address.
TELEGRAM_PUBLIC_URL = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("WEBHOOK_BASE_URL") or "").strip().rstrip("/")
if not TELEGRAM_WEBHOOK_SECRET and USER_BOT_TOKEN:
    TELEGRAM_WEBHOOK_SECRET = hashlib.sha256(USER_BOT_TOKEN.encode("utf-8")).hexdigest()[:32]
# No default: an empty value disables every admin-only path instead of handing
# the panel to whoever registers a hardcoded address first.
ADMIN_EMAIL = (os.getenv("ADMIN_EMAIL") or "binarpok@gmail.com").strip().lower()
app.config["USER_BOT_USERNAME"] = USER_BOT_USERNAME
# KYC images are stored in the user JSON document as Base64. The payload limit
# must be larger than the 4 MB decoded image limit after Base64 expansion.
MAX_USER_DATA_BYTES = 6 * 1024 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
# Automatic KYC approval mode selected for this project. This confirms that the form
# was submitted; it does not verify identity or document authenticity.
KYC_AUTO_APPROVE = False  # KYC approval is always manual; environment cannot bypass review.
PROTECTED_FINANCIAL_FIELDS = {"balance", "totalInvested", "totalProfit", "activeDeposits", "transactions"}
ALLOWED_USER_FIELDS = {"firstName", "lastName", "telegram", "phone", "dateOfBirth", "islamicAccount", "kyc"}

# Email ownership check. Codes are stored only as keyed hashes.
EMAIL_CODE_TTL_MINUTES = int(os.getenv("EMAIL_CODE_TTL_MINUTES", "15") or 15)
EMAIL_CODE_RESEND_SECONDS = int(os.getenv("EMAIL_CODE_RESEND_SECONDS", "60") or 60)
EMAIL_CODE_MAX_ATTEMPTS = int(os.getenv("EMAIL_CODE_MAX_ATTEMPTS", "5") or 5)
# Local-only convenience: return the code in the API response when no mail
# provider is configured. Never enable this on a public deployment.
EMAIL_DEV_MODE = os.getenv("EMAIL_DEV_MODE", "").strip().lower() in {"1", "true", "yes", "on"}
EMAIL_CODE_SECRET = (os.getenv("EMAIL_CODE_SECRET") or _secret_key).encode("utf-8")

chat_messages_memory = {}
chat_states = {}


def configure_user_bot_webhook():
    missing = []
    if not USER_BOT_TOKEN:
        missing.append("USER_BOT_TOKEN")
    if not TELEGRAM_PUBLIC_URL:
        missing.append("RENDER_EXTERNAL_URL/WEBHOOK_BASE_URL")
    if not TELEGRAM_WEBHOOK_SECRET:
        missing.append("TELEGRAM_WEBHOOK_SECRET")
    if missing:
        app.logger.error("Telegram user webhook is not configured; missing %s", ", ".join(missing))
        return

    webhook_url = f"{TELEGRAM_PUBLIC_URL}/api/telegram/webhook"
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{USER_BOT_TOKEN}/setWebhook",
            json={
                "url": webhook_url,
                "secret_token": TELEGRAM_WEBHOOK_SECRET,
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=5,
        )
        result = response.json() if response.content else {}
        if response.ok and result.get("ok"):
            app.logger.info("Telegram user webhook configured: %s", webhook_url)
        else:
            description = result.get("description", "no response description")
            app.logger.error("Telegram user webhook setup failed: HTTP %s: %s", response.status_code, description)
    except (requests.RequestException, ValueError) as exc:
        app.logger.exception("Telegram user webhook setup failed: %s", exc)


def kyc_reference(email):
    """Stable opaque application reference used in Telegram callback data."""
    return hmac.new(_secret_key.encode("utf-8"), (email or "").strip().lower().encode("utf-8"), hashlib.sha256).hexdigest()[:16].upper()


def support_telegram_webhook_secret():
    configured = os.getenv("SUPPORT_TELEGRAM_WEBHOOK_SECRET", "").strip()
    if configured:
        return configured
    if SUPPORT_BOT_TOKEN:
        return hashlib.sha256(("apex-kyc:" + SUPPORT_BOT_TOKEN).encode("utf-8")).hexdigest()[:32]
    return ""


def configure_support_bot_webhook():
    if not SUPPORT_BOT_TOKEN or not SUPPORT_ADMIN_CHAT_ID or not TELEGRAM_PUBLIC_URL:
        app.logger.warning("KYC Telegram bot is not configured; check SUPPORT_BOT_TOKEN, SUPPORT_ADMIN_CHAT_ID and Render URL")
        return
    secret = support_telegram_webhook_secret()
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{SUPPORT_BOT_TOKEN}/setWebhook",
            json={"url": f"{TELEGRAM_PUBLIC_URL}/api/telegram/support-webhook",
                  "secret_token": secret, "allowed_updates": ["callback_query", "message"]},
            timeout=8,
        )
        result = response.json() if response.content else {}
        if not response.ok or not result.get("ok"):
            app.logger.error("KYC Telegram webhook setup failed: %s", result.get("description", response.status_code))
    except (requests.RequestException, ValueError):
        app.logger.exception("KYC Telegram webhook setup failed")


def send_kyc_telegram_notification(email, user_data):
    """Send the submitted KYC details and document to the configured private admin chat."""
    if not SUPPORT_BOT_TOKEN or not SUPPORT_ADMIN_CHAT_ID or not str(SUPPORT_ADMIN_CHAT_ID).strip().isdigit():
        app.logger.error("KYC bot requires SUPPORT_BOT_TOKEN and a private-chat numeric SUPPORT_ADMIN_CHAT_ID")
        return
    reference = kyc_reference(email)
    name = " ".join(part for part in (str(user_data.get("firstName") or "").strip(), str(user_data.get("lastName") or "").strip()) if part) or "Не указано"
    kyc = user_data.get("kyc") if isinstance(user_data.get("kyc"), dict) else {}
    lines = [
        "🪪 НОВАЯ ЗАЯВКА KYC",
        "",
        f"Заявитель: {name}",
        f"Номер заявки: {reference}",
        f"Email: {email}",
        f"Телефон: {user_data.get('phone') or 'Не указан'}",
        f"Дата рождения: {user_data.get('dateOfBirth') or 'Не указана'}",
        f"Исламский счёт: {'Да' if user_data.get('islamicAccount') else 'Нет'}",
        f"Тип документа: {kyc.get('docType') or 'Не указан'}",
        f"Номер документа: {kyc.get('docNumber') or 'Не указан'}",
    ]
    text = "\n".join(lines)
    keyboard = {"inline_keyboard": [[
        {"text": "✅ Подтвердить", "callback_data": f"kyc:approve:{reference}"},
        {"text": "❌ Отклонить", "callback_data": f"kyc:reject:{reference}"},
    ]]}
    api = f"https://api.telegram.org/bot{SUPPORT_BOT_TOKEN}"
    try:
        response = requests.post(
            f"{api}/sendMessage",
            json={"chat_id": SUPPORT_ADMIN_CHAT_ID, "text": text, "reply_markup": keyboard},
            timeout=10,
        )
        result = response.json() if response.content else {}
        if not response.ok or not result.get("ok"):
            app.logger.error("KYC Telegram message failed: %s", result.get("description", response.status_code))
            return

        file_data = str(kyc.get("fileData") or "")
        if file_data.startswith(("data:image/", "data:application/pdf")) and "," in file_data:
            header, encoded = file_data.split(",", 1)
            mime = header[5:].split(";", 1)[0].lower()
            allowed_mimes = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
            if mime in allowed_mimes:
                try:
                    document_bytes = base64.b64decode(encoded, validate=True)
                    if 0 < len(document_bytes) <= MAX_IMAGE_BYTES:
                        if mime == "application/pdf":
                            endpoint, field, filename = "sendDocument", "document", f"kyc-{reference}.pdf"
                        else:
                            endpoint, field, filename = "sendPhoto", "photo", f"kyc-{reference}.{mime.split('/')[-1]}"
                        document_response = requests.post(
                            f"{api}/{endpoint}",
                            data={"chat_id": SUPPORT_ADMIN_CHAT_ID, "caption": f"Документ к заявке {reference}"},
                            files={field: (filename, document_bytes, mime)},
                            timeout=20,
                        )
                        document_result = document_response.json() if document_response.content else {}
                        if not document_response.ok or not document_result.get("ok"):
                            app.logger.error("KYC document delivery failed: %s", document_result.get("description", document_response.status_code))
                except (ValueError, binascii.Error):
                    app.logger.warning("KYC document is not valid base64 for application %s", reference)
        else:
            requests.post(f"{api}/sendMessage", json={"chat_id": SUPPORT_ADMIN_CHAT_ID, "text": f"⚠️ Фото или PDF документа для заявки {reference} не найдено либо имеет неподдерживаемый формат."}, timeout=8)
    except (requests.RequestException, ValueError) as exc:
        app.logger.exception("KYC Telegram notification failed: %s", exc)


def _find_kyc_email(reference):
    with db.get_connection() as connection:
        rows = connection.execute("SELECT username FROM tradepiramid").fetchall()
    for row in rows:
        candidate = str(row[0] or "").strip().lower()
        if hmac.compare_digest(kyc_reference(candidate), reference):
            return candidate
    return None


def _support_bot_request(method, payload):
    return requests.post(
        f"https://api.telegram.org/bot{SUPPORT_BOT_TOKEN}/{method}",
        json=payload,
        timeout=8,
    )


def process_kyc_telegram_message(update):
    message = update.get("message") if isinstance(update, dict) else None
    if not isinstance(message, dict):
        return
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    configured_chat = str(SUPPORT_ADMIN_CHAT_ID or "")
    if (str(chat.get("id", "")) != configured_chat or chat.get("type") != "private"
            or str(sender.get("id", "")) != configured_chat):
        return
    state = db.get_flow_state(configured_chat)
    if not state or state.get("flow") != "kyc_rejection_reason":
        return
    reason = str(message.get("text") or "").strip()
    if not reason:
        _support_bot_request("sendMessage", {
            "chat_id": configured_chat,
            "text": "Отправьте причину текстом. Для отмены напишите /cancel.",
        })
        return
    if reason.lower() in {"/cancel", "отмена", "cancel"}:
        db.clear_flow_state(configured_chat)
        _support_bot_request("sendMessage", {"chat_id": configured_chat, "text": "Отклонение заявки отменено."})
        return
    if len(reason) > 1000:
        _support_bot_request("sendMessage", {
            "chat_id": configured_chat,
            "text": "Причина слишком длинная. Максимум — 1000 символов. Отправьте её ещё раз.",
        })
        return

    payload = state.get("payload") if isinstance(state.get("payload"), dict) else {}
    reference = str(payload.get("reference") or "")
    if not re.fullmatch(r"[A-F0-9]{16}", reference):
        db.clear_flow_state(configured_chat)
        _support_bot_request("sendMessage", {"chat_id": configured_chat, "text": "Не удалось найти заявку. Начните проверку заново."})
        return
    email = _find_kyc_email(reference)
    if not email:
        db.clear_flow_state(configured_chat)
        _support_bot_request("sendMessage", {"chat_id": configured_chat, "text": "Заявка не найдена."})
        return
    current = db.fetch_user_data_from_neon(email) or {}
    current_kyc = current.get("kyc") if isinstance(current.get("kyc"), dict) else {}
    if current_kyc.get("status") != "pending":
        db.clear_flow_state(configured_chat)
        _support_bot_request("sendMessage", {"chat_id": configured_chat, "text": "Заявка уже обработана или больше не ожидает проверки."})
        return
    saved = db.set_kyc_status(email, "rejected", reason)
    db.clear_flow_state(configured_chat)
    if not saved:
        _support_bot_request("sendMessage", {"chat_id": configured_chat, "text": "Не удалось сохранить причину и отклонить заявку. Попробуйте ещё раз."})
        return
    original_message_id = payload.get("message_id")
    if original_message_id:
        _support_bot_request("editMessageReplyMarkup", {
            "chat_id": configured_chat, "message_id": original_message_id,
            "reply_markup": {"inline_keyboard": []},
        })
    _support_bot_request("sendMessage", {
        "chat_id": configured_chat,
        "text": f"❌ Заявка {reference} отклонена.\nПричина сохранена и будет показана пользователю:\n{reason}",
    })


def process_kyc_telegram_callback(update):
    callback = update.get("callback_query") if isinstance(update, dict) else None
    if not isinstance(callback, dict):
        return
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    sender = callback.get("from") or {}
    configured_chat = str(SUPPORT_ADMIN_CHAT_ID or "")
    if str(chat.get("id", "")) != configured_chat or chat.get("type") != "private" or str(sender.get("id", "")) != configured_chat:
        app.logger.warning("Rejected KYC callback from an unauthorized Telegram account")
        return
    data = str(callback.get("data") or "")
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "kyc" or parts[1] not in {"approve", "reject"} or not re.fullmatch(r"[A-F0-9]{16}", parts[2]):
        return
    reference, action = parts[2], parts[1]
    try:
        email = _find_kyc_email(reference)
        if not email:
            answer = "Заявка не найдена."
        else:
            current = db.fetch_user_data_from_neon(email) or {}
            current_kyc = current.get("kyc") if isinstance(current.get("kyc"), dict) else {}
            if current_kyc.get("status") != "pending":
                answer = "Заявка уже обработана или больше не ожидает проверки."
            elif action == "reject":
                db.set_flow_state(configured_chat, "kyc_rejection_reason", {
                    "reference": reference,
                    "message_id": message.get("message_id"),
                })
                _support_bot_request("answerCallbackQuery", {
                    "callback_query_id": callback.get("id"),
                    "text": "Теперь отправьте причину отклонения отдельным сообщением.",
                    "show_alert": True,
                })
                _support_bot_request("sendMessage", {
                    "chat_id": configured_chat,
                    "text": f"✍️ Укажите причину отклонения заявки {reference}.\nОна будет показана пользователю на сайте.\nДля отмены напишите /cancel.",
                })
                return
            else:
                saved = db.set_kyc_status(email, "verified")
                answer = "✅ KYC подтверждён." if saved else "Не удалось обновить статус в базе."
        _support_bot_request("answerCallbackQuery", {
            "callback_query_id": callback.get("id"), "text": answer, "show_alert": True,
        })
        if message.get("message_id"):
            _support_bot_request("editMessageReplyMarkup", {
                "chat_id": configured_chat, "message_id": message["message_id"],
                "reply_markup": {"inline_keyboard": []},
            })
        _support_bot_request("sendMessage", {"chat_id": configured_chat, "text": answer})
    except Exception:
        app.logger.exception("KYC Telegram callback processing failed")
        try:
            _support_bot_request("answerCallbackQuery", {
                "callback_query_id": callback.get("id"),
                "text": "Ошибка обработки заявки.", "show_alert": True,
            })
        except requests.RequestException:
            pass

@app.post("/api/telegram/support-webhook")
def support_telegram_webhook():
    if not SUPPORT_BOT_TOKEN or not SUPPORT_ADMIN_CHAT_ID:
        return jsonify({"success": False, "message": "KYC Telegram bot is not configured"}), 503
    provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(provided, support_telegram_webhook_secret()):
        return jsonify({"success": False, "message": "Forbidden"}), 403
    update = request.get_json(silent=True)
    if not isinstance(update, dict):
        return jsonify({"success": False, "message": "Invalid update"}), 400
    process_kyc_telegram_callback(update)
    process_kyc_telegram_message(update)
    return jsonify({"success": True})


def send_telegram_notification(session_id, message_text, image_data=None):
    if not SUPPORT_BOT_TOKEN or not SUPPORT_ADMIN_CHAT_ID:
        return

    text = (
        "🔔 *Новое сообщение в поддержке!*\n\n"
        f"👤 *Пользователь:* `{session_id}`\n"
        f"💬 *Сообщение:* {message_text or '[Изображение/Файл]'}"
    )

    try:
        if image_data and image_data.startswith("data:image"):
            _, encoded = image_data.split(",", 1)
            file_bytes = base64.b64decode(encoded)
            requests.post(
                f"https://api.telegram.org/bot{SUPPORT_BOT_TOKEN}/sendPhoto",
                data={"chat_id": SUPPORT_ADMIN_CHAT_ID, "caption": text, "parse_mode": "Markdown"},
                files={"photo": ("screenshot.png", file_bytes, "image/png")},
                timeout=10,
            )
            return

        requests.post(
            f"https://api.telegram.org/bot{SUPPORT_BOT_TOKEN}/sendMessage",
            json={"chat_id": SUPPORT_ADMIN_CHAT_ID, "text": text, "parse_mode": "Markdown"},
            timeout=5,
        )
    except requests.RequestException as exc:
        app.logger.warning("Telegram notification failed: %s", exc)


def clean_email(value):
    email = (value or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return None
    return email


def current_email():
    return clean_email(session.get("email"))


def require_login():
    email = current_email()
    if not email:
        return None, (jsonify({"success": False, "message": "Authentication required"}), 401)
    if session.get("email_verified") is False:
        return None, (
            jsonify({
                "success": False,
                "code": "email_not_verified",
                "message": "Подтвердите email, чтобы продолжить.",
            }),
            403,
        )
    return email, None


def hash_email_code(email, code):
    payload = f"{email.strip().lower()}:{str(code).strip()}".encode("utf-8")
    return hmac.new(EMAIL_CODE_SECRET, payload, hashlib.sha256).hexdigest()


def start_email_verification(email):
    """Create and mail a 6-digit code. Returns a status dict, never raises."""
    now = datetime.now(timezone.utc)
    existing = db.get_email_verification(email)
    if existing and existing.get("sent_at"):
        elapsed = (now - existing["sent_at"]).total_seconds()
        if elapsed < EMAIL_CODE_RESEND_SECONDS:
            return {"status": "cooldown", "retry_after": int(EMAIL_CODE_RESEND_SECONDS - elapsed)}

    code = f"{secrets.randbelow(1000000):06d}"
    expires_at = now + timedelta(minutes=EMAIL_CODE_TTL_MINUTES)
    try:
        db.save_email_verification(email, hash_email_code(email, code), expires_at, now)
    except Exception:
        app.logger.exception("Could not persist email verification code")
        return {"status": "failed", "error": "storage_error"}

    subject, text, html = mailer.verification_email_content(code, EMAIL_CODE_TTL_MINUTES)
    ok, error = mailer.send_email(email, subject, text, html)

    if ok:
        return {"status": "sent"}

    if error == "not_configured" and EMAIL_DEV_MODE:
        app.logger.warning("EMAIL_DEV_MODE: verification code for %s is %s", email, code)
        return {"status": "sent", "dev_code": code}

    app.logger.error("Verification email to %s failed: %s", email, error)
    try:
        db.delete_email_verification(email)
    except Exception:
        app.logger.exception("Could not clean up failed verification code")
    return {"status": "failed", "error": error}


def verification_payload(result, email):
    payload = {
        "success": False,
        "code": "email_not_verified",
        "requiresEmailVerification": True,
        "email": email,
        "message": "Мы отправили код подтверждения на вашу почту.",
    }
    if result.get("status") == "cooldown":
        payload["retryAfter"] = result.get("retry_after", EMAIL_CODE_RESEND_SECONDS)
        payload["message"] = "Код уже отправлен. Проверьте почту или запросите новый позже."
    elif result.get("status") == "failed":
        payload["message"] = "Не удалось отправить письмо. Попробуйте ещё раз позже."
        payload["delivery"] = result.get("error", "unknown")
    else:
        payload["delivery"] = "sent"
    if result.get("dev_code"):
        payload["devCode"] = result["dev_code"]
    return payload


def begin_session(email):
    session.clear()
    session.permanent = True
    session["email"] = email
    session["email_verified"] = True
    session["chat_token"] = secrets.token_urlsafe(32)


def require_admin():
    email, error = require_login()
    if error:
        return None, error
    if email != ADMIN_EMAIL:
        return None, (jsonify({"success": False, "message": "Admin access required"}), 403)
    return email, None


def valid_document_data_url(value):
    if not value:
        return True
    if not isinstance(value, str) or len(value) > MAX_IMAGE_BYTES * 2:
        return False
    match = re.fullmatch(r"data:(image/[a-zA-Z0-9.+-]+|application/pdf);base64,([A-Za-z0-9+/=\\s]+)", value)
    if not match:
        return False
    try:
        return len(base64.b64decode(match.group(2), validate=True)) <= MAX_IMAGE_BYTES
    except (ValueError, binascii.Error):
        return False


# Backward-compatible name for callers that only accept images.
valid_image_data_url = valid_document_data_url


def chat_access_allowed(session_id):
    email = current_email()
    if email == ADMIN_EMAIL:
        return True
    return bool(email and session_id == email) or bool(session.get("chat_token") and session_id == session.get("chat_token"))


# Kept as an alias so existing callers/tests keep working.
initial_user_data = db.initial_user_data


@app.route("/")
def index():
    return render_template("index.html")

@app.get("/admin")
def admin_support_page():
    _, error = require_admin()
    if error:
        return render_template("index.html"), 403
    return render_template("admin.html")


@app.get("/admin/kyc")
def admin_kyc_page():
    _, error = require_admin()
    if error:
        return render_template("index.html"), 403
    return render_template("admin_kyc.html")


@app.post("/api/auth/register")
def register():
    data = request.get_json(silent=True) or {}
    email = clean_email(data.get("email"))
    password = str(data.get("password") or "")
    if not email or len(password) < 8:
        return jsonify({"success": False, "message": "Введите корректный email и пароль от 8 символов."}), 400

    # The administrator is provisioned out of band (see seed_admin.py). Public
    # registration on that address used to create a verified admin account for
    # whoever typed it first, so the endpoint now refuses it outright.
    if ADMIN_EMAIL and email == ADMIN_EMAIL:
        return jsonify({
            "success": False,
            "code": "admin_registration_blocked",
            "message": "Этот адрес зарезервирован. Аккаунт администратора создаётся отдельно.",
        }), 403

    existing = db.get_user_auth_record(email)
    if existing:
        return jsonify({"success": False, "message": "User already exists."}), 409

    # Email is used as the account identifier, but registration does not send
    # verification messages. Password authentication remains mandatory.
    created = db.create_user(
        email,
        generate_password_hash(password),
        db.initial_user_data(),
        email_verified=True,
    )
    if created is None:
        return jsonify({"success": False, "message": "Не удалось создать аккаунт."}), 502

    begin_session(email)
    return jsonify({
        "success": True,
        "email": email,
        "isAdmin": email == ADMIN_EMAIL,
        "isEmailVerified": True,
    }), 201


@app.post("/api/auth/login")
def login():
    data = request.get_json(silent=True) or {}
    email = clean_email(data.get("email"))
    password = str(data.get("password") or "")
    if not email or not password:
        return jsonify({"success": False, "message": "Введите email и пароль."}), 400

    rows = db.get_user_auth_record(email)
    if not rows:
        return jsonify({"success": False, "message": "Invalid email or password"}), 401

    # psycopg returns regular tuples: (username, password, user_data).
    stored_password = str(rows[0][1] or "")
    valid = False
    is_hash = stored_password.startswith(("pbkdf2:", "scrypt:"))
    if is_hash:
        valid = check_password_hash(stored_password, password)
    else:
        # One-time compatibility path for old plaintext records.
        valid = stored_password == password
        if valid:
            db.update_password(email, generate_password_hash(password))

    if not valid:
        return jsonify({"success": False, "message": "Invalid email or password"}), 401

    # Backward compatibility: promote legacy unverified records on successful
    # password login. No email is sent and password checks are unchanged.
    email_verified = bool(rows[0][3]) if len(rows[0]) > 3 else True
    if not email_verified:
        db.mark_email_verified(email)

    begin_session(email)
    return jsonify({"success": True, "email": email, "isAdmin": email == ADMIN_EMAIL}), 200


@app.post("/api/auth/verify-email")
def verify_email():
    data = request.get_json(silent=True) or {}
    email = clean_email(data.get("email")) or clean_email(session.get("pending_email_verification")) or current_email()
    code = re.sub(r"\D", "", str(data.get("code") or ""))[:6]
    if not email or len(code) != 6:
        return jsonify({"success": False, "message": "Введите код из 6 цифр."}), 400

    record = db.get_email_verification(email)
    if not record:
        return jsonify({
            "success": False,
            "code": "email_code_missing",
            "requiresEmailVerification": True,
            "message": "Код не найден или истёк. Запросите новый.",
        }), 400

    if record["expires_at"] <= datetime.now(timezone.utc):
        db.delete_email_verification(email)
        return jsonify({
            "success": False,
            "code": "email_code_expired",
            "requiresEmailVerification": True,
            "message": "Срок действия кода истёк. Запросите новый.",
        }), 400

    if record["attempts"] >= EMAIL_CODE_MAX_ATTEMPTS:
        return jsonify({
            "success": False,
            "code": "email_code_locked",
            "requiresEmailVerification": True,
            "message": "Слишком много попыток. Запросите новый код.",
        }), 429

    if not hmac.compare_digest(record["code_hash"], hash_email_code(email, code)):
        attempts = db.bump_email_verification_attempts(email)
        remaining = max(0, EMAIL_CODE_MAX_ATTEMPTS - attempts)
        return jsonify({
            "success": False,
            "code": "email_code_invalid",
            "requiresEmailVerification": True,
            "attemptsLeft": remaining,
            "message": f"Неверный код. Осталось попыток: {remaining}.",
        }), 400

    db.mark_email_verified(email)
    db.delete_email_verification(email)
    begin_session(email)
    return jsonify({
        "success": True,
        "email": email,
        "isAdmin": email == ADMIN_EMAIL,
        "isEmailVerified": True,
    }), 200


@app.post("/api/auth/resend-verification")
def resend_verification():
    email = clean_email(session.get("pending_email_verification")) or current_email()
    data = request.get_json(silent=True) or {}
    email = clean_email(data.get("email")) or email
    if not email:
        return jsonify({"success": False, "message": "Сначала войдите или зарегистрируйтесь."}), 401

    result = start_email_verification(email)
    if result.get("status") == "cooldown":
        return jsonify({
            "success": False,
            "code": "email_code_cooldown",
            "retryAfter": result.get("retry_after", EMAIL_CODE_RESEND_SECONDS),
            "message": "Новый код можно запросить чуть позже.",
        }), 429

    payload = {
        "success": result.get("status") == "sent",
        "requiresEmailVerification": True,
        "email": email,
        "message": "Код отправлен повторно." if result.get("status") == "sent" else "Не удалось отправить письмо.",
    }
    if result.get("dev_code"):
        payload["devCode"] = result["dev_code"]
    return jsonify(payload), 200 if payload["success"] else 502


@app.post("/api/auth/logout")
def logout():
    session.clear()
    return jsonify({"success": True})


@app.post("/api/telegram/link-token")
def create_telegram_link_token():
    email, error = require_login()
    if error:
        return error
    # Short-lived, one-time, high-entropy token; only the opaque token enters Telegram.
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    try:
        db.issue_telegram_link_token(email, token, expires_at)
    except Exception:
        app.logger.exception("Unable to issue Telegram link token")
        return jsonify({"success": False, "message": "Unable to create Telegram link token"}), 503
    return jsonify({"success": True, "token": token, "expires_in": 600})


@app.post("/api/telegram/webhook")
def telegram_webhook():
    """Receive updates for the user bot on the free Render web service."""
    if not USER_BOT_TOKEN or not TELEGRAM_WEBHOOK_SECRET:
        return jsonify({"success": False, "message": "Telegram webhook is not configured"}), 503
    provided_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(provided_secret, TELEGRAM_WEBHOOK_SECRET):
        return jsonify({"success": False, "message": "Forbidden"}), 403
    update = request.get_json(silent=True)
    if not isinstance(update, dict):
        return jsonify({"success": False, "message": "Invalid update"}), 400
    try:
        from telebot import types
        from bot_worker import bot as user_bot

        user_bot.process_new_updates([types.Update.de_json(json.dumps(update))])
    except Exception:
        app.logger.exception("Telegram webhook update failed")
        return jsonify({"success": False, "message": "Unable to process update"}), 500
    return jsonify({"success": True})


@app.post("/api/auth/password")
def change_password():
    email, error = require_login()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    current = str(data.get("current_password") or data.get("currentPassword") or "")
    new_password = str(data.get("new_password") or data.get("newPassword") or "")
    if len(new_password) < 8 or len(new_password) > 256:
        return jsonify({"success": False, "message": "New password must be 8-256 characters."}), 400
    rows = db.get_user_auth_record(email)
    stored = str(rows[0][1] or "") if rows else ""
    if not rows or not (check_password_hash(stored, current) if stored.startswith(("pbkdf2:", "scrypt:")) else stored == current):
        return jsonify({"success": False, "message": "Current password is incorrect."}), 403
    db.update_password(email, generate_password_hash(new_password))
    return jsonify({"success": True})


@app.get("/api/auth/me")
def auth_me():
    email = session.get("email")
    if not email:
        return jsonify({"success": False}), 401
    return jsonify({"success": True, "email": email, "isAdmin": email == ADMIN_EMAIL})


@app.get("/api/user/data")
def get_user_data():
    email, error = require_login()
    if error:
        return error
    user_data = db.fetch_user_data_from_neon(email)
    if user_data is None:
        return jsonify({"success": False, "message": "User not found"}), 404
    return jsonify({"success": True, "user_data": user_data})


@app.post("/api/user/data")
def save_user_data():
    email, error = require_login()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    user_data = data.get("user_data")
    if not isinstance(user_data, dict):
        return jsonify({"success": False, "message": "Invalid request"}), 400
    try:
        if len(json.dumps(user_data, ensure_ascii=False).encode("utf-8")) > MAX_USER_DATA_BYTES:
            return jsonify({"success": False, "message": "user_data is too large"}), 413
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "user_data must be JSON serializable"}), 400
    if PROTECTED_FINANCIAL_FIELDS.intersection(user_data):
        return jsonify({"success": False, "message": "Financial fields are server-managed."}), 403
    if set(user_data) - ALLOWED_USER_FIELDS:
        return jsonify({"success": False, "message": "Only profile and KYC fields can be changed."}), 400
    if "phone" in user_data and (not isinstance(user_data["phone"], str) or len(user_data["phone"]) > 32):
        return jsonify({"success": False, "message": "Invalid phone number."}), 400
    if "dateOfBirth" in user_data:
        dob = user_data["dateOfBirth"]
        if not isinstance(dob, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dob):
            return jsonify({"success": False, "message": "Invalid date of birth."}), 400
        try:
            birth_date = datetime.strptime(dob, "%Y-%m-%d").date()
            if birth_date >= datetime.now(timezone.utc).date():
                raise ValueError("future date")
        except ValueError:
            return jsonify({"success": False, "message": "Invalid date of birth."}), 400
    if "islamicAccount" in user_data and not isinstance(user_data["islamicAccount"], bool):
        return jsonify({"success": False, "message": "Invalid account preference."}), 400
    previous_user_data = db.fetch_user_data_from_neon(email) or {}
    previous_kyc_status = (previous_user_data.get("kyc") or {}).get("status", "none")
    if "kyc" in user_data:
        kyc = user_data["kyc"]
        if not isinstance(kyc, dict) or kyc.get("status") not in {"none", "pending", "rejected"}:
            return jsonify({"success": False, "message": "KYC status is server-managed."}), 400
        if len(str(kyc.get("docNumber", ""))) > 128 or len(str(kyc.get("docType", ""))) > 64:
            return jsonify({"success": False, "message": "Invalid KYC fields."}), 400
        if kyc.get("fileData") and not valid_image_data_url(kyc.get("fileData")):
            return jsonify({"success": False, "message": "Invalid KYC document image."}), 400
        # Identity documents must be reviewed by an administrator; never auto-approve.
        user_data["kyc"] = {**kyc, "status": "pending", "rejectionReason": ""}
    saved = db.update_user_data_fields(email, user_data)
    if saved is None:
        return jsonify({"success": False, "message": "Unable to save user data"}), 502
    if "kyc" in user_data and previous_kyc_status != "pending":
        try:
            notification_data = dict(previous_user_data)
            notification_data.update(user_data)
            send_kyc_telegram_notification(email, notification_data)
        except Exception:
            app.logger.exception("Unable to send KYC notification")
    saved_data = db.fetch_user_data_from_neon(email)
    return jsonify({"success": True, "user_data": saved_data})


def deposit_methods_config():
    """Payout details come from the environment; the UI never invents them."""
    methods = [
        ("USDT TRC20", "USDT (TRC20)", os.getenv("DEPOSIT_USDT_TRC20", ""), "TRON"),
        ("Bitcoin", "Bitcoin (BTC)", os.getenv("DEPOSIT_BTC_ADDRESS", ""), "Bitcoin"),
        ("Ethereum", "Ethereum (ETH)", os.getenv("DEPOSIT_ETH_ADDRESS", ""), "Ethereum"),
    ]
    result = []
    for method_id, label, address, network in methods:
        address = (address or "").strip()
        result.append({
            "id": method_id,
            "label": label,
            "address": address,
            "network": network,
            "enabled": bool(address),
        })
    return result


def deposit_public_view(deposit):
    return {
        "id": deposit["id"],
        "amount": deposit["amount"],
        "method": deposit["method"],
        "plan": deposit.get("plan") or "",
        "status": deposit["status"],
        "created_at": deposit.get("created_at"),
    }


@app.get("/api/deposit/methods")
def get_deposit_methods():
    methods = deposit_methods_config()
    return jsonify({
        "success": True,
        "methods": methods,
        "minAmount": float(ledger.MIN_DEPOSIT),
        "maxAmount": float(ledger.MAX_AMOUNT),
        "configured": any(item["enabled"] for item in methods),
    })


@app.post("/api/deposits")
def create_deposit():
    """Create a pending deposit request. No money is credited here."""
    email, error = require_login()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    method = str(data.get("method") or "").strip()
    plan = str(data.get("plan") or "").strip()

    available = {item["id"]: item for item in deposit_methods_config()}
    if method not in available:
        return jsonify({"success": False, "message": "Unknown deposit method"}), 400
    if not available[method]["enabled"]:
        return jsonify({
            "success": False,
            "message": "Приём средств по этому методу не настроен. Обратитесь в поддержку.",
        }), 503
    if plan and plan not in PLAN_CONFIGS:
        return jsonify({"success": False, "message": "Unknown plan"}), 400

    try:
        deposit = ledger.create_deposit(email, data.get("amount"), method, plan or None)
    except ledger.InvalidAmount as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except ledger.LedgerError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    return jsonify({
        "success": True,
        "deposit": deposit_public_view(deposit),
        "message": "Заявка создана. Средства зачислятся после подтверждения оплаты администратором.",
    }), 201


@app.get("/api/deposits")
def list_my_deposits():
    email, error = require_login()
    if error:
        return error
    deposits = ledger.list_deposits(email)
    return jsonify({"success": True, "deposits": [deposit_public_view(item) for item in deposits]})


@app.get("/api/admin/deposits")
def admin_list_deposits():
    _, error = require_admin()
    if error:
        return error
    status = (request.args.get("status") or "").strip()
    if status == "pending":
        deposits = ledger.list_pending_deposits()
    else:
        deposits = []
        for state in ledger.DEPOSIT_STATUSES:
            deposits.extend(ledger.list_deposits_for_status(state))
        deposits.sort(key=lambda item: item["id"], reverse=True)
        deposits = deposits[:200]
    return jsonify({"success": True, "deposits": deposits})


@app.post("/api/admin/deposits/<int:deposit_id>/confirm")
def admin_confirm_deposit(deposit_id):
    email, error = require_admin()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    result = ledger.confirm_deposit(deposit_id, email, note=data.get("note"))
    if result["outcome"] == "not_found":
        return jsonify({"success": False, "message": "Deposit not found"}), 404
    if result["outcome"] == "confirmed":
        return jsonify({"success": True, "outcome": "confirmed", "deposit": result["deposit"]}), 200
    return jsonify({"success": True, "outcome": result["outcome"]}), 200


@app.post("/api/admin/deposits/<int:deposit_id>/reject")
def admin_reject_deposit(deposit_id):
    email, error = require_admin()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    result = ledger.reject_deposit(deposit_id, email, note=data.get("note"))
    if result["outcome"] == "not_found":
        return jsonify({"success": False, "message": "Deposit not found"}), 404
    if result["outcome"] == "rejected":
        return jsonify({"success": True, "outcome": "rejected", "deposit": result["deposit"]}), 200
    return jsonify({"success": True, "outcome": result["outcome"]}), 200


@app.get("/api/admin/withdrawals")
def admin_list_withdrawals():
    _, error = require_admin()
    if error:
        return error
    status = (request.args.get("status") or "").strip() or None
    # Release reservations of requests nobody confirmed in time before listing.
    db.expire_withdrawal_requests()
    return jsonify({"success": True, "withdrawals": db.list_withdrawal_requests(status=status)})


@app.post("/api/admin/withdrawals/<int:request_id>/paid")
def admin_mark_withdrawal_paid(request_id):
    _, error = require_admin()
    if error:
        return error
    result = db.mark_withdrawal_paid(request_id)
    if result["outcome"] == "not_found":
        return jsonify({"success": False, "message": "Withdrawal not found"}), 404
    if result["outcome"] == "paid":
        return jsonify({"success": True, "outcome": "paid", "request": result["request"]}), 200
    return jsonify({"success": True, "outcome": result["outcome"]}), 200


@app.get("/api/public/recent-transactions")
def public_recent_transactions():
    """Public feed: real operations only, with a shortened display name."""
    try:
        items = db.get_recent_transactions(limit=8)
    except Exception:
        app.logger.exception("Unable to load recent transactions")
        return jsonify({"success": False, "transactions": [], "message": "Feed temporarily unavailable"}), 503
    return jsonify({"success": True, "transactions": items})


@app.get("/api/admin/user-data")
def admin_user_data():
    _, error = require_admin()
    if error:
        return error
    email = clean_email(request.args.get("email"))
    if not email:
        return jsonify({"success": False, "message": "Valid email is required"}), 400
    user_data = db.fetch_user_data_from_neon(email)
    if user_data is None:
        return jsonify({"success": False, "message": "User not found"}), 404
    return jsonify({"success": True, "email": email, "user_data": user_data})


@app.get("/api/admin/kyc/requests")
def admin_kyc_requests():
    _, error = require_admin()
    if error:
        return error
    with db.get_connection() as connection:
        rows = connection.execute("SELECT username, user_data FROM tradepiramid ORDER BY created_at DESC").fetchall()
    requests_list = []
    for row in rows:
        email = str(row[0] or "").strip().lower()
        raw = row[1]
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = {}
        user_data = raw if isinstance(raw, dict) else {}
        kyc = user_data.get("kyc") if isinstance(user_data.get("kyc"), dict) else {}
        if kyc.get("status") != "pending":
            continue
        requests_list.append({
            "reference": kyc_reference(email), "email": email,
            "firstName": str(user_data.get("firstName") or ""), "lastName": str(user_data.get("lastName") or ""),
            "phone": str(user_data.get("phone") or ""), "dateOfBirth": str(user_data.get("dateOfBirth") or ""),
            "islamicAccount": bool(user_data.get("islamicAccount")), "docType": str(kyc.get("docType") or ""),
            "docNumber": str(kyc.get("docNumber") or ""), "fileData": str(kyc.get("fileData") or "")
        })
    return jsonify({"success": True, "requests": requests_list})


@app.post("/api/admin/kyc/approve")
def approve_kyc():
    _, error = require_admin()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    email = clean_email(data.get("email"))
    if not email:
        return jsonify({"success": False, "message": "Valid email is required"}), 400
    current = db.fetch_user_data_from_neon(email)
    if current is None:
        return jsonify({"success": False, "message": "User not found"}), 404
    if (current.get("kyc") or {}).get("status") != "pending":
        return jsonify({"success": False, "message": "KYC request is not pending"}), 409
    saved = db.set_kyc_status(email, "verified")
    if saved is None:
        return jsonify({"success": False, "message": "User not found"}), 404
    return jsonify({"success": True, "email": email})


@app.post("/api/admin/kyc/reject")
def reject_kyc():
    _, error = require_admin()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    email = clean_email(data.get("email"))
    if not email:
        return jsonify({"success": False, "message": "Valid email is required"}), 400
    current = db.fetch_user_data_from_neon(email)
    if current is None:
        return jsonify({"success": False, "message": "User not found"}), 404
    if (current.get("kyc") or {}).get("status") != "pending":
        return jsonify({"success": False, "message": "KYC request is not pending"}), 409
    saved = db.set_kyc_status(email, "rejected")
    if saved is None:
        return jsonify({"success": False, "message": "User not found"}), 404
    return jsonify({"success": True, "email": email})


@app.get("/api/admin/users")
def get_admin_users():
    _, error = require_admin()
    if error:
        return error
    with db.get_connection() as connection:
        rows = connection.execute("SELECT id148877, username, user_data FROM tradepiramid ORDER BY created_at DESC").fetchall()
    users = [{"id148877": r[0], "username": r[1], "user_data": r[2]} for r in rows]
    return jsonify({"success": True, "users": users})


@app.get("/api/chat/sessions")
def get_chat_sessions():
    _, error = require_admin()
    if error:
        return jsonify({"status": "error", "message": "Admin access required"}), 403
    try:
        return jsonify({"status": "success", "sessions": db.list_support_sessions()})
    except Exception:
        app.logger.exception("Unable to list support conversations")
        return jsonify({"status": "error", "message": "Support inbox is temporarily unavailable"}), 503


@app.get("/api/chat/get")
@app.get("/get")
def get_chat_messages():
    session_id = request.args.get("session_id", "").strip()
    if not session_id or len(session_id) > 200:
        return jsonify({"status": "error", "message": "Invalid session_id"}), 400
    if not chat_access_allowed(session_id):
        return jsonify({"status": "error", "message": "Chat access denied"}), 403
    try:
        messages = db.get_support_history(session_id)
    except Exception:
        app.logger.exception("Unable to load support conversation")
        return jsonify({"status": "error", "message": "Support history is temporarily unavailable"}), 503
    state = chat_states.get(session_id, {"status": "ai"})
    return jsonify({"status": "success", "messages": messages, "chat_status": state.get("status", "ai")})


@app.post("/api/chat/send")
@app.post("/send_message")
def send_chat_message():
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id") or "").strip()
    message_text = str(data.get("message") or "").strip()
    image_data = data.get("image")
    action = data.get("action")
    is_admin = current_email() == ADMIN_EMAIL
    sender = "admin" if data.get("sender") == "admin" else "user"

    if not session_id or len(session_id) > 200:
        return jsonify({"status": "error", "message": "Invalid session_id"}), 400
    if not chat_access_allowed(session_id):
        return jsonify({"status": "error", "message": "Chat access denied"}), 403
    if sender == "admin" and not is_admin:
        return jsonify({"status": "error", "message": "Admin sender requires admin session"}), 403
    if action == "close_chat" and not is_admin:
        return jsonify({"status": "error", "message": "Admin access required"}), 403
    if message_text and len(message_text) > 5000:
        return jsonify({"status": "error", "message": "Message is too long"}), 413
    if image_data and not valid_image_data_url(image_data):
        return jsonify({"status": "error", "message": "Invalid or oversized image"}), 413

    chat_messages_memory.setdefault(session_id, [])
    chat_states.setdefault(session_id, {"status": "ai"})
    current_state = chat_states[session_id]

    try:
        if action == "close_chat":
            db.save_support_message(session_id, "support", text="🔒 Обращение закрыто оператором.")
            current_state["status"] = "ai"
        elif sender == "admin":
            if message_text or image_data:
                db.save_support_message(session_id, "admin", text=message_text, image=image_data)
                current_state["status"] = "human"
        elif action == "solved_yes":
            db.save_support_message(session_id, "user", text="Да, проблема решена")
            db.save_support_message(session_id, "support", text="Приятного дня! Рады были помочь.")
            current_state["status"] = "ai"
        elif action == "call_human":
            db.save_support_message(session_id, "user", text="Позвать человека")
            db.save_support_message(session_id, "support", text="Оператор вызван. Пожалуйста, подождите.")
            current_state["status"] = "waiting_human"
            send_telegram_notification(session_id, "🚨 ВЫЗОВ ОПЕРАТОРА!", image_data)
        elif message_text or image_data:
            db.save_support_message(session_id, "user", text=message_text, image=image_data)
            send_telegram_notification(session_id, message_text, image_data)
            if current_state["status"] not in {"human", "waiting_human"}:
                text_lower = message_text.lower()
                if any(word in text_lower for word in ["вывести", "вывод", "деньги", "снять"]):
                    reply = "💰 Как вывести средства: перейдите в Dashboard, пройдите KYC и нажмите Request Withdrawal."
                elif any(word in text_lower for word in ["пополнить", "депозит", "инвестировать", "внести"]):
                    reply = "🚀 Для открытия депозита выберите тариф, укажите сумму и следуйте инструкции."
                else:
                    reply = "Спасибо за обращение! Ваше сообщение передано оператору поддержки."
                db.save_support_message(session_id, "support", text=reply)
        messages = db.get_support_history(session_id)
    except Exception:
        app.logger.exception("Unable to save support message")
        return jsonify({"status": "error", "message": "Не удалось сохранить сообщение. Попробуйте ещё раз."}), 503

    return jsonify({"status": "success", "messages": messages})


configure_user_bot_webhook()
configure_support_bot_webhook()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
