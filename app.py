import base64
import os
import re

import requests
from flask import Flask, jsonify, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import database as db

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "change-this-secret-in-production")
try:
    db.init_db()
except Exception as exc:
    app.logger.warning("Database initialization deferred: %s", exc)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "binarpok@gmail.com").strip().lower()

chat_messages_memory = {}
chat_states = {}


def send_telegram_notification(session_id, message_text, image_data=None):
    if not TELEGRAM_BOT_TOKEN or not ADMIN_CHAT_ID:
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
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
                data={"chat_id": ADMIN_CHAT_ID, "caption": text, "parse_mode": "Markdown"},
                files={"photo": ("screenshot.png", file_bytes, "image/png")},
                timeout=10,
            )
            return

        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": ADMIN_CHAT_ID, "text": text, "parse_mode": "Markdown"},
            timeout=5,
        )
    except requests.RequestException as exc:
        app.logger.warning("Telegram notification failed: %s", exc)


def clean_email(value):
    email = (value or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return None
    return email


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
    return jsonify({"success": True, "email": email}), 201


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
    session["email"] = email
    return jsonify({"success": True, "email": email, "isAdmin": email == ADMIN_EMAIL}), 200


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
    email = session.get("email")
    data = request.get_json(silent=True) or {}
    user_data = data.get("user_data")
    if not email or not isinstance(user_data, dict):
        return jsonify({"success": False, "message": "Invalid request"}), 400
    saved = db.update_user_data(email, user_data)
    if saved is None:
        return jsonify({"success": False, "message": "Unable to save user data"}), 502
    return jsonify({"success": True})


@app.get("/api/admin/users")
def get_admin_users():
    if session.get("email") != ADMIN_EMAIL:
        return jsonify({"success": False, "message": "Admin access required"}), 403
    with db.get_connection() as connection:
        rows = connection.execute("SELECT id148877, username, user_data FROM tradepiramid ORDER BY created_at DESC").fetchall()
    users = [{"id148877": r[0], "username": r[1], "user_data": r[2]} for r in rows]
    return jsonify({"success": True, "users": users})


@app.get("/api/chat/sessions")
def get_chat_sessions():
    return jsonify({"status": "success", "sessions": list(chat_messages_memory.keys())})


@app.get("/api/chat/get")
@app.get("/get")
def get_chat_messages():
    session_id = request.args.get("session_id", "").strip()
    if not session_id or len(session_id) > 200:
        return jsonify({"status": "error", "message": "Invalid session_id"}), 400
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
    sender = "admin" if data.get("sender") == "admin" else "user"

    if not session_id or len(session_id) > 200:
        return jsonify({"status": "error", "message": "Invalid session_id"}), 400
    if message_text and len(message_text) > 5000:
        return jsonify({"status": "error", "message": "Message is too long"}), 413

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


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
