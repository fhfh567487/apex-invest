import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, jsonify, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import database as db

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
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_is_production,
)
try:
    db.init_db()
except Exception as exc:
    app.logger.warning("Database initialization deferred: %s", exc)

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
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "binarpok@gmail.com").strip().lower()
app.config["USER_BOT_USERNAME"] = USER_BOT_USERNAME
# KYC images are stored in the demo JSON document as Base64. The payload limit
# must be larger than the 4 MB decoded image limit after Base64 expansion.
MAX_USER_DATA_BYTES = 6 * 1024 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
# Demo-only KYC mode selected for this project. This confirms that the form
# was submitted; it does not verify identity or document authenticity.
KYC_AUTO_APPROVE = os.getenv("KYC_AUTO_APPROVE", "true").strip().lower() in {"1", "true", "yes", "on"}
PROTECTED_FINANCIAL_FIELDS = {"balance", "totalInvested", "totalProfit", "activeDeposits", "transactions"}
ALLOWED_USER_FIELDS = {"firstName", "lastName", "telegram", "kyc"}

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
            timeout=10,
        )
        result = response.json() if response.content else {}
        if response.ok and result.get("ok"):
            app.logger.info("Telegram user webhook configured: %s", webhook_url)
        else:
            description = result.get("description", "no response description")
            app.logger.error("Telegram user webhook setup failed: HTTP %s: %s", response.status_code, description)
    except (requests.RequestException, ValueError) as exc:
        app.logger.exception("Telegram user webhook setup failed: %s", exc)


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
    return email, None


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


def initial_user_data():
    return {
        "balance": 0,
        "totalInvested": 0,
        "totalProfit": 0,
        "activeDeposits": 0,
        "transactions": [],
        "firstName": "",
        "lastName": "",
        "telegram": "",
        "kyc": {"status": "none", "docType": "", "docNumber": "", "fileData": ""},
    }


@app.route("/")
def index():
    return render_template("index.html")


@app.post("/api/auth/register")
def register():
    data = request.get_json(silent=True) or {}
    email = clean_email(data.get("email"))
    password = str(data.get("password") or "")
    if not email or len(password) < 8:
        return jsonify({"success": False, "message": "Введите корректный email и пароль от 8 символов."}), 400

    existing = db.get_user_auth_record(email)
    if existing:
        return jsonify({"success": False, "message": "User already exists."}), 409

    # Keep the existing schema compatible, but never send the password from the browser.
    # New accounts store a Werkzeug hash; legacy accounts are migrated after successful login.
    created = db.create_user(email, generate_password_hash(password), initial_user_data())
    if created is None:
        return jsonify({"success": False, "message": "Не удалось создать аккаунт."}), 502
    session.clear()
    session["email"] = email
    session["chat_token"] = secrets.token_urlsafe(32)
    return jsonify({"success": True, "email": email, "isAdmin": email == ADMIN_EMAIL}), 201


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
    session.clear()
    session["email"] = email
    session["chat_token"] = secrets.token_urlsafe(32)
    return jsonify({"success": True, "email": email, "isAdmin": email == ADMIN_EMAIL}), 200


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
    email = session.get("email")
    if not email:
        return jsonify({"success": False, "message": "Authentication required"}), 401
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
    if "kyc" in user_data:
        kyc = user_data["kyc"]
        if not isinstance(kyc, dict) or kyc.get("status") not in {"none", "pending"}:
            return jsonify({"success": False, "message": "KYC status is server-managed."}), 400
        if len(str(kyc.get("docNumber", ""))) > 128 or len(str(kyc.get("docType", ""))) > 64:
            return jsonify({"success": False, "message": "Invalid KYC fields."}), 400
        if kyc.get("fileData") and not valid_image_data_url(kyc.get("fileData")):
            return jsonify({"success": False, "message": "Invalid KYC document image."}), 400
        if KYC_AUTO_APPROVE:
            # Explicitly mark this as demo auto-approval after validation.
            user_data["kyc"] = {**kyc, "status": "verified", "demoAutoApproved": True}
    saved = db.update_user_data_fields(email, user_data)
    if saved is None:
        return jsonify({"success": False, "message": "Unable to save user data"}), 502
    saved_data = db.fetch_user_data_from_neon(email)
    return jsonify({"success": True, "user_data": saved_data})


DEPOSIT_PLANS = {
    "Novice": (Decimal("10"), Decimal("99")),
    "Pro": (Decimal("100"), Decimal("499")),
    "Master": (Decimal("500"), Decimal("10000")),
}
DEPOSIT_METHODS = {"USDT", "BTC", "ETH", "CARD"}


@app.post("/api/deposit-requests")
def create_deposit_request():
    email, error = require_login()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    plan = str(data.get("plan") or "").strip()
    method = str(data.get("method") or "").strip().upper()
    try:
        amount = Decimal(str(data.get("amount") or "0"))
    except (InvalidOperation, ValueError):
        return jsonify({"success": False, "message": "Invalid amount"}), 400
    if plan not in DEPOSIT_PLANS or method not in DEPOSIT_METHODS:
        return jsonify({"success": False, "message": "Invalid plan or payment method"}), 400
    minimum, maximum = DEPOSIT_PLANS[plan]
    if amount < minimum or amount > maximum or amount.as_tuple().exponent < -2:
        return jsonify({"success": False, "message": "Amount is outside the plan limits"}), 400
    try:
        row = db.create_deposit_request(email, amount, plan, method, str(data.get("payment_details") or "")[:256])
    except Exception:
        app.logger.exception("Unable to create deposit request")
        return jsonify({"success": False, "message": "Unable to save deposit request"}), 503
    return jsonify({"success": True, "request": {"id": row[0], "status": row[1], "created_at": row[2].isoformat()}}), 201


@app.get("/api/deposit-requests")
def list_my_deposit_requests():
    email, error = require_login()
    if error:
        return error
    try:
        return jsonify({"success": True, "requests": db.get_deposit_requests(username=email, limit=50)})
    except Exception:
        app.logger.exception("Unable to load deposit requests")
        return jsonify({"success": False, "message": "Unable to load deposit requests"}), 503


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


@app.post("/api/admin/kyc/approve")
def approve_kyc():
    _, error = require_admin()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    email = clean_email(data.get("email"))
    if not email:
        return jsonify({"success": False, "message": "Valid email is required"}), 400
    saved = db.set_kyc_status(email, "verified")
    if saved is None:
        return jsonify({"success": False, "message": "User not found"}), 404
    return jsonify({"success": True, "email": email})


@app.get("/api/admin/users")
def get_admin_users():
    if session.get("email") != ADMIN_EMAIL:
        return jsonify({"success": False, "message": "Admin access required"}), 403
    with db.get_connection() as connection:
        rows = connection.execute("SELECT id148877, username, user_data, created_at FROM tradepiramid ORDER BY created_at DESC").fetchall()
    users = [{"id148877": r[0], "username": r[1], "user_data": r[2], "created_at": r[3].isoformat()} for r in rows]
    return jsonify({"success": True, "users": users})


@app.get("/api/admin/deposit-requests")
def admin_deposit_requests():
    _, error = require_admin()
    if error:
        return error
    try:
        return jsonify({"success": True, "requests": db.get_deposit_requests(status="pending", limit=100)})
    except Exception:
        app.logger.exception("Unable to load admin deposit requests")
        return jsonify({"success": False, "message": "Unable to load deposit requests"}), 503


@app.post("/api/admin/deposit-requests/<int:request_id>/approve")
def admin_approve_deposit(request_id):
    _, error = require_admin()
    if error:
        return error
    try:
        result = db.approve_deposit_request(request_id)
    except Exception:
        app.logger.exception("Unable to approve deposit request")
        return jsonify({"success": False, "message": "Unable to approve deposit request"}), 503
    if not result:
        return jsonify({"success": False, "message": "Request not found or already processed"}), 409
    return jsonify({"success": True, "request": result})


@app.post("/api/admin/deposit-requests/<int:request_id>/reject")
def admin_reject_deposit(request_id):
    _, error = require_admin()
    if error:
        return error
    try:
        row = db.reject_deposit_request(request_id)
    except Exception:
        app.logger.exception("Unable to reject deposit request")
        return jsonify({"success": False, "message": "Unable to reject deposit request"}), 503
    if not row:
        return jsonify({"success": False, "message": "Request not found or already processed"}), 409
    return jsonify({"success": True, "request_id": row[0], "status": "rejected"})


@app.get("/api/chat/sessions")
def get_chat_sessions():
    _, error = require_admin()
    if error:
        return jsonify({"status": "error", "message": "Admin access required"}), 403
    return jsonify({"status": "success", "sessions": list(chat_messages_memory.keys())})


@app.get("/api/chat/get")
@app.get("/get")
def get_chat_messages():
    session_id = request.args.get("session_id", "").strip()
    if not session_id or len(session_id) > 200:
        return jsonify({"status": "error", "message": "Invalid session_id"}), 400
    if not chat_access_allowed(session_id):
        return jsonify({"status": "error", "message": "Chat access denied"}), 403
    messages = chat_messages_memory.get(session_id, [])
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

    if action == "close_chat":
        chat_messages_memory[session_id].append({"sender": "support", "text": "🔒 Обращение закрыто оператором."})
        current_state["status"] = "ai"
    elif sender == "admin":
        if message_text or image_data:
            chat_messages_memory[session_id].append({"sender": "admin", "text": message_text, "image": image_data})
            current_state["status"] = "human"
    elif action == "solved_yes":
        chat_messages_memory[session_id].extend([
            {"sender": "user", "text": "Да, проблема решена"},
            {"sender": "support", "text": "Приятного дня! Рады были помочь."},
        ])
        current_state["status"] = "ai"
    elif action == "call_human":
        chat_messages_memory[session_id].extend([
            {"sender": "user", "text": "Позвать человека"},
            {"sender": "support", "text": "Оператор вызван. Пожалуйста, подождите."},
        ])
        current_state["status"] = "waiting_human"
        send_telegram_notification(session_id, "🚨 ВЫЗОВ ОПЕРАТОРА!", image_data)
    elif message_text or image_data:
        chat_messages_memory[session_id].append({"sender": "user", "text": message_text, "image": image_data})
        send_telegram_notification(session_id, message_text, image_data)
        if current_state["status"] not in {"human", "waiting_human"}:
            text_lower = message_text.lower()
            if any(word in text_lower for word in ["вывести", "вывод", "деньги", "снять"]):
                reply = "💰 Как вывести средства: перейдите в Dashboard, пройдите KYC и нажмите Request Withdrawal."
            elif any(word in text_lower for word in ["пополнить", "депозит", "инвестировать", "внести"]):
                reply = "🚀 Для открытия депозита выберите тариф, укажите сумму и следуйте инструкции."
            else:
                reply = "Спасибо за обращение! Ваше сообщение передано оператору поддержки."
            chat_messages_memory[session_id].append({"sender": "support", "text": reply, "show_buttons": True})

    return jsonify({"status": "success", "messages": chat_messages_memory[session_id]})


configure_user_bot_webhook()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
