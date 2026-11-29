import hashlib
import math
import os
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import telebot
from telebot import types
from dotenv import load_dotenv
import database as db

load_dotenv()

BOT_TOKEN = os.getenv("USER_BOT_TOKEN")
BOT_USERNAME = os.getenv("USER_BOT_USERNAME", "").strip().lstrip("@")
ADMIN_CHAT_ID = str(os.getenv("SUPPORT_ADMIN_CHAT_ID") or "").strip()
ADMIN_DEMO_TARGET = "Binarpok"
USER_2FA_TTL_SECONDS = 300
ADMIN_MAX_CREDIT = Decimal("999999999999.99999999")

# User 2FA state is short-lived and kept in memory; financial data remains server-side.
_user_2fa_sessions = {}
_user_verified_until = {}
_admin_flows = {}

# Legacy password-over-Telegram login flow is deprecated and intentionally not used by new buttons.
# Keep only for existing deployments until migrated to web-auth token linking.
DEPRECATED_LOGIN_FLOW = True

# Конфигурация планов прибыли
PLAN_CONFIGS = {
    "Novice": {"days": 1, "daily_pct": 0.12},
    "Pro": {"days": 10, "daily_pct": 0.25},
    "Master": {"days": 30, "daily_pct": 0.15},
}
MIN_WITHDRAWAL_AMOUNT = Decimal("10")
MAX_WITHDRAWAL_AMOUNT = Decimal("999999999999.99999999")


def parse_withdrawal_amount(value):
    try:
        amount = Decimal(str(value).strip())
    except (ArithmeticError, ValueError, TypeError):
        return None
    if not amount.is_finite() or amount < MIN_WITHDRAWAL_AMOUNT or amount > MAX_WITHDRAWAL_AMOUNT:
        return None
    if amount.as_tuple().exponent < -8:
        return None
    return amount


def parse_admin_credit_amount(value):
    try:
        amount = Decimal(str(value).strip())
    except (ArithmeticError, ValueError, TypeError):
        return None
    if not amount.is_finite() or amount <= 0 or amount > ADMIN_MAX_CREDIT:
        return None
    if amount.as_tuple().exponent < -8:
        return None
    return amount


if not BOT_TOKEN:
    print("❌ USER_BOT_TOKEN not set")
    sys.exit(1)

bot = telebot.TeleBot(BOT_TOKEN)

# --- Вспомогательные функции ---

def calc_today_profit(user_data):
    if not user_data: return 0.0
    transactions = user_data.get("transactions") or []
    today_profit = 0.0
    for tx in transactions:
        if tx.get("type") != "DEPOSIT": continue
        if tx.get("status") in ("Completed", "Paid") or tx.get("payoutProcessed"): continue
        plan = tx.get("plan") or "Novice"
        config = PLAN_CONFIGS.get(plan, {"daily_pct": 0.12})
        daily_pct = tx.get("dailyPct") or config["daily_pct"]
        amount = float(tx.get("amount") or 0)
        today_profit += amount * daily_pct
    return today_profit

def format_balance_message(email, user_data):
    if not isinstance(user_data, dict): user_data = {}
    balance = float(user_data.get("balance") or 0)
    total_profit = float(user_data.get("totalProfit") or 0)
    total_invested = float(user_data.get("totalInvested") or 0)
    active = int(user_data.get("activeDeposits") or 0)
    today = calc_today_profit(user_data)

    name = ""
    if user_data.get("firstName") or user_data.get("lastName"):
        name = f"{user_data.get('firstName', '')} {user_data.get('lastName', '')}".strip()

    lines = []
    if name: lines.append(f"👤 {name}")
    lines.append(f"📧 {email}")
    lines.append("")
    lines.append(f"💰 Баланс: ${balance:.2f}")
    lines.append(f"📈 Всего заработано: ${total_profit:.2f}")
    lines.append(f"📅 За сегодня: ${today:.2f}")
    lines.append(f"📦 Вложено: ${total_invested:.2f}")
    lines.append(f"🟢 Активных депозитов: {active}")
    return "\n".join(lines)

def main_keyboard():
    kb = types.ReplyKeyboardMarkup(
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
    )
    kb.row("💰 Баланс", "📈 Заработок")
    kb.row("👤 Профиль", "📜 История")
    kb.row("🪪 KYC", "💸 Вывод средств")
    kb.row("💬 Поддержка", "📖 Помощь")
    kb.row("🔗 Привязать аккаунт", "🚪 Отвязать")
    return kb

def cancel_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("❌ Отмена")
    return kb


def safe_admin_chat_id():
    return ADMIN_CHAT_ID if ADMIN_CHAT_ID and ADMIN_CHAT_ID.lstrip("-").isdigit() else None


def is_admin_chat(chat_id):
    admin_id = safe_admin_chat_id()
    return bool(admin_id and str(chat_id) == admin_id)


def admin_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=False, is_persistent=True)
    kb.row("👥 Пользователи", "💸 Выдать деньги")
    kb.row("🛡️ Безопасность", "📊 Сводка")
    kb.row("⬅️ Выйти из админки")
    return kb


def admin_user_label(user):
    name = f"{user.get('firstName', '')} {user.get('lastName', '')}".strip()
    return f"{name or user['username']} — ${float(user.get('balance') or 0):.2f}"[:60]


def admin_users_keyboard(users):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=False)
    for user in users[:30]:
        kb.row(f"👤 {user['id']} | {admin_user_label(user)}")
    kb.row("⬅️ Назад в админку")
    return kb


def admin_panel_text():
    return (
        "🛠 Админ-панель\n\n"
        f"Пользователь: {ADMIN_DEMO_TARGET}\n"
        "Режим: DEMO / только визуально\n\n"
        "Выберите раздел:\n"
        "• 👥 Пользователи — карточка пользователя\n"
        "• 💸 Выдать деньги — предпросмотр начисления\n"
        "• 🛡️ Безопасность — доступ и режимы\n"
        "• 📊 Сводка — общая статистика"
    )


def user_2fa_is_verified(chat_id):
    return _user_verified_until.get(str(chat_id), 0) > time.time()


def begin_user_2fa(chat_id):
    code = f"{secrets.randbelow(1000000):06d}"
    _user_2fa_sessions[str(chat_id)] = {"code": code, "expires": time.time() + USER_2FA_TTL_SECONDS}
    return code


def verify_user_2fa(chat_id, code):
    state = _user_2fa_sessions.get(str(chat_id))
    if not state or state["expires"] <= time.time() or not secrets.compare_digest(state["code"], str(code).strip()):
        return False
    _user_2fa_sessions.pop(str(chat_id), None)
    _user_verified_until[str(chat_id)] = time.time() + USER_2FA_TTL_SECONDS
    return True


def linked_user(chat_id):
    try:
        return db.get_user_by_chat_id(str(chat_id))
    except Exception:
        return None


def request_user_2fa(chat_id):
    existing = _user_2fa_sessions.get(str(chat_id))
    if existing and existing["expires"] > time.time():
        return False
    code = begin_user_2fa(chat_id)
    bot.send_message(
        chat_id,
        "🔐 Для доступа к аккаунту нужен код подтверждения.\n\n"
        f"Ваш код: `{code}`\nКод действует 5 минут.",
        parse_mode="Markdown",
        reply_markup=cancel_keyboard(),
    )
    return True


def require_linked(message):
    user = linked_user(message.chat.id)
    if not user:
        bot.reply_to(message, "❌ Сначала привяжите аккаунт через веб-сайт.", reply_markup=main_keyboard())
        return None
    if not is_admin_chat(message.chat.id) and not user_2fa_is_verified(message.chat.id):
        request_user_2fa(message.chat.id)
        return None
    return user


def callback_keyboard(request_id, token):
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("✅ Подтвердить", callback_data=f"wd:confirm:{request_id}:{token}"),
           types.InlineKeyboardButton("❌ Отменить", callback_data=f"wd:cancel:{request_id}:{token}"))
    return kb


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

def verify_login_neon(email, password):
    from werkzeug.security import check_password_hash
    email = email.strip().lower()
    rows = db.get_user_auth_record(email)
    if not rows:
        return {"error": "not_found"}
    row = rows[0]
    stored = str(row[1] or "")
    valid = check_password_hash(stored, password) if stored.startswith(("pbkdf2:", "scrypt:")) else stored == password
    if not valid:
        return {"error": "bad_password"}
    return {"ok": True, "username": row[0], "user_data": row[2]}

# --- Handlers ---

@bot.message_handler(commands=["start"])
def handle_start(message):
    chat_id = message.chat.id
    db.clear_link_state(chat_id)

    linked = db.get_user_by_chat_id(chat_id)
    if linked:
        email = linked['username']
        bot.send_message(chat_id, f"👋 Снова здравствуйте!\n\nАккаунт: `{email}`\n\nПодтвердите вход кодом из Telegram.",
                         parse_mode="Markdown", reply_markup=main_keyboard())
        if is_admin_chat(chat_id):
            user_data = db.fetch_user_data_from_neon(email) or {}
            bot.send_message(chat_id, format_balance_message(email, user_data), reply_markup=main_keyboard())
        else:
            request_user_2fa(chat_id)
        return

    args = message.text.split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else ""

    if payload:
        # Only opaque, short-lived web-issued tokens are accepted in /start payloads.
        # Email/password payloads and the legacy `link` payload are never accepted.
        if len(payload) <= 128:
            token_user = db.consume_telegram_link_token(payload, chat_id)
            if token_user:
                email = token_user['username']
                user_data = db.fetch_user_data_from_neon(email) or {}
                bot.send_message(chat_id, f"✅ Аккаунт привязан!\n\nEmail: `{email}`", parse_mode="Markdown", reply_markup=main_keyboard())
                if is_admin_chat(chat_id):
                    bot.send_message(chat_id, format_balance_message(email, user_data), reply_markup=main_keyboard())
                else:
                    request_user_2fa(chat_id)
                return
        bot.reply_to(message, "❌ Ссылка привязки недействительна или истекла. Откройте сайт и создайте новую ссылку.", reply_markup=main_keyboard())
        return

    bot.reply_to(message, "👋 Добро пожаловать в Apex Invest Bot!\n\nПривяжите аккаунт, чтобы смотреть баланс.", reply_markup=main_keyboard())

@bot.message_handler(commands=["menu", "buttons"])
def handle_menu(message):
    bot.send_message(message.chat.id, "📋 Меню восстановлено. Выберите действие:", reply_markup=main_keyboard())


@bot.message_handler(commands=["admin"])
def handle_admin_command(message):
    if not is_admin_chat(message.chat.id):
        return
    bot.send_message(message.chat.id, admin_panel_text(), reply_markup=admin_keyboard())


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and m.text == "⬅️ Выйти из админки")
def handle_admin_exit(message):
    _admin_flows.pop(str(message.chat.id), None)
    bot.send_message(message.chat.id, "✅ Вы вышли из админ-панели.", reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and m.text == "👥 Пользователи")
def handle_admin_users(message):
    try:
        users = db.list_admin_users()
    except Exception:
        bot.send_message(message.chat.id, "⚠️ Не удалось загрузить пользователей.", reply_markup=admin_keyboard())
        return
    if not users:
        bot.send_message(message.chat.id, "👥 Пользователей пока нет.", reply_markup=admin_keyboard())
        return
    bot.send_message(
        message.chat.id,
        "👥 Выберите пользователя для просмотра или начисления:",
        reply_markup=admin_users_keyboard(users),
    )


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and m.text == "💸 Выдать деньги")
def handle_admin_grant_start(message):
    handle_admin_users(message)


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and str(m.text or '').startswith("👤 "))
def handle_admin_user_selected(message):
    try:
        user_id = str(message.text.split("|", 1)[0].replace("👤", "").strip())
        username = db.get_username_by_id(int(user_id))
    except (ValueError, TypeError, IndexError):
        username = None
    if not username:
        bot.send_message(message.chat.id, "❌ Пользователь не найден.", reply_markup=admin_keyboard())
        return
    _admin_flows[str(message.chat.id)] = {"step": "credit_amount", "username": username}
    bot.send_message(
        message.chat.id,
        f"👤 Выбран пользователь: {username}\n\nВведите сумму начисления в USD (больше 0):",
        reply_markup=cancel_keyboard(),
    )


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and m.text == "⬅️ Назад в админку")
def handle_admin_back(message):
    _admin_flows.pop(str(message.chat.id), None)
    bot.send_message(message.chat.id, admin_panel_text(), reply_markup=admin_keyboard())


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and m.text == "🛡️ Безопасность")
def handle_admin_security(message):
    bot.send_message(
        message.chat.id,
        "🛡️ Безопасность\n\n"
        "2FA для админки: отключена\n"
        "Доступ: только SUPPORT_ADMIN_CHAT_ID\n"
        "Режим выдачи: серверный\n"
        "Подтверждение начисления: обязательно",
        reply_markup=admin_keyboard(),
    )


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and m.text == "📊 Сводка")
def handle_admin_summary(message):
    bot.send_message(
        message.chat.id,
        "📊 Сводка\n\n"
        "Пользователей в демо-карточке: 1\n"
        "Ожидающих начислений: 0\n"
        "Последнее действие: отсутствует\n"
        "Режим: DEMO",
        reply_markup=admin_keyboard(),
    )


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and _admin_flows.get(str(m.chat.id), {}).get("step") == "credit_amount")
def handle_admin_credit_amount(message):
    amount = parse_admin_credit_amount(message.text)
    if amount is None or amount > ADMIN_MAX_CREDIT:
        bot.send_message(message.chat.id, "❌ Введите положительную сумму до 999999999999.99999999 USD.", reply_markup=cancel_keyboard())
        return
    flow = _admin_flows[str(message.chat.id)]
    flow.update({"step": "credit_confirm", "amount": str(amount)})
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("✅ Подтвердить начисление", "❌ Отмена")
    bot.send_message(
        message.chat.id,
        f"Проверьте начисление:\n\nПользователь: {flow['username']}\nСумма: ${amount:.2f}\n\nПодтвердить?",
        reply_markup=kb,
    )


@bot.message_handler(func=lambda m: is_admin_chat(m.chat.id) and _admin_flows.get(str(m.chat.id), {}).get("step") == "credit_confirm" and m.text == "✅ Подтвердить начисление")
def handle_admin_credit_confirm(message):
    flow = _admin_flows.get(str(message.chat.id))
    if not flow:
        bot.send_message(message.chat.id, "❌ Сессия начисления истекла.", reply_markup=admin_keyboard())
        return
    try:
        result = db.credit_user_balance(flow["username"], flow["amount"])
    except (ValueError, ArithmeticError):
        result = None
    _admin_flows.pop(str(message.chat.id), None)
    if not result:
        bot.send_message(message.chat.id, "❌ Не удалось начислить средства.", reply_markup=admin_keyboard())
        return
    target_chat_id = db.get_telegram_chat_id(result["username"])
    if target_chat_id:
        try:
            bot.send_message(target_chat_id, f"✅ На ваш аккаунт зачислено ${result['amount']:.2f}.\nБаланс: ${result['balance']:.2f}")
        except Exception:
            pass
    bot.send_message(
        message.chat.id,
        f"✅ Начисление выполнено.\nПользователь: {result['username']}\nСумма: ${result['amount']:.2f}\nНовый баланс: ${result['balance']:.2f}",
        reply_markup=admin_keyboard(),
    )


@bot.message_handler(func=lambda m: not is_admin_chat(m.chat.id) and str(m.text or '').strip().isdigit())
def handle_user_2fa_code(message):
    if verify_user_2fa(message.chat.id, message.text):
        user = linked_user(message.chat.id)
        bot.send_message(message.chat.id, "✅ 2FA подтверждена. Доступ к аккаунту открыт на 5 минут.", reply_markup=main_keyboard())
        if user:
            data = db.fetch_user_data_from_neon(user["username"]) or {}
            bot.send_message(message.chat.id, format_balance_message(user["username"], data), reply_markup=main_keyboard())
    else:
        bot.send_message(message.chat.id, "❌ Неверный или просроченный код. Отправьте /start, чтобы получить новый.", reply_markup=cancel_keyboard())


@bot.message_handler(func=lambda m: m.text in ("💰 Баланс", "Баланс"))
def handle_balance(message):
    chat_id = message.chat.id
    if db.get_link_state(chat_id): return

    user = require_linked(message)
    if not user:
        return

    email = user['username']
    user_data = db.fetch_user_data_from_neon(email)
    if user_data is None:
        bot.reply_to(message, "⚠️ Ошибка загрузки данных.", reply_markup=main_keyboard())
        return

    bot.reply_to(message, format_balance_message(email, user_data), reply_markup=main_keyboard())

@bot.message_handler(commands=["earn", "profit", "today"])
@bot.message_handler(func=lambda m: m.text in ("📈 Заработок", "Заработок"))
def handle_earnings(message):
    chat_id = message.chat.id
    if db.get_link_state(chat_id): return

    user = db.get_user_by_chat_id(chat_id)
    if not user:
        bot.reply_to(message, "❌ Аккаунт не привязан.", reply_markup=main_keyboard())
        return

    email = user['username']
    user_data = db.fetch_user_data_from_neon(email)
    if user_data is None:
        bot.reply_to(message, "⚠️ Ошибка загрузки данных.", reply_markup=main_keyboard())
        return

    total_profit = float(user_data.get("totalProfit") or 0)
    today = calc_today_profit(user_data)
    balance = float(user_data.get("balance") or 0)

    text = f"📈 Заработок\n\n📅 За сегодня: ${today:.2f}\n💎 Всего: ${total_profit:.2f}\n💰 Баланс: ${balance:.2f}"
    bot.reply_to(message, text, reply_markup=main_keyboard())

@bot.message_handler(commands=["link", "login"])
@bot.message_handler(func=lambda m: m.text in ("🔗 Привязать аккаунт", "Привязать аккаунт"))
def start_link(message):
    # Linking is initiated only from the authenticated website; never collect credentials in Telegram.
    db.clear_link_state(message.chat.id)
    bot.reply_to(message, "🔗 Для безопасной привязки откройте сайт, войдите в аккаунт и нажмите кнопку Telegram. Пароль в Telegram не запрашивается.", reply_markup=main_keyboard())

@bot.message_handler(func=lambda m: m.text in ("❌ Отмена", "Отмена"))
def cancel_link(message):
    db.clear_link_state(message.chat.id)
    bot.reply_to(message, "Отменено.", reply_markup=main_keyboard())

@bot.message_handler(commands=["unlink"])
@bot.message_handler(func=lambda m: m.text in ("🚪 Отвязать", "Отвязать"))
def unlink_account(message):
    chat_id = message.chat.id
    db.clear_link_state(chat_id)
    with db.get_connection() as connection:
        connection.execute("UPDATE telegram_users SET telegram_chat_id = NULL WHERE telegram_chat_id = %s", (str(chat_id),))
        connection.commit()
    bot.reply_to(message, "✅ Telegram отвязан.", reply_markup=main_keyboard())

@bot.message_handler(func=lambda m: db.get_link_state(m.chat.id) is not None)
def handle_login_flow(message):
    chat_id = message.chat.id
    state = db.get_link_state(chat_id)
    text = (message.text or "").strip()

    if state["step"] == "support":
        if text in ("❌ Отмена", "Отмена", "/cancel"):
            db.clear_link_state(chat_id)
            bot.reply_to(message, "Отменено.", reply_markup=main_keyboard())
            return
        db.clear_link_state(chat_id)
        user = db.get_user_by_chat_id(chat_id)
        email = user['username'] if user else "не привязан"
        admin_text = f"💬 Support\nОт: {message.from_user.first_name} (@{message.from_user.username})\nEmail: {email}\n\n{text}"
        if ADMIN_CHAT_ID:
            bot.send_message(ADMIN_CHAT_ID, admin_text)
        bot.reply_to(message, "✅ Сообщение отправлено.", reply_markup=main_keyboard())
        return

    if state["step"] in {"email", "password"}:
        # Legacy password linking is disabled. Existing stale states cannot collect credentials.
        db.clear_link_state(chat_id)
        bot.send_message(chat_id, "🔗 Этот способ привязки устарел. Откройте сайт, войдите в аккаунт и нажмите кнопку Telegram.", reply_markup=main_keyboard())
        return

# --- Новая функция для ответов администратора ---

@bot.callback_query_handler(func=lambda call: call.data.startswith("wd:"))
def handle_withdrawal_callback(call):
    try:
        _, action, request_id, token = call.data.split(":", 3)
        if action not in {"confirm", "cancel"} or not request_id.isdigit() or len(token) > 128:
            raise ValueError("invalid callback")
        token_digest = token_hash(token)
        if action == "confirm":
            row = db.confirm_withdrawal_request(int(request_id), call.message.chat.id, token_digest)
            if row:
                bot.answer_callback_query(call.id, "Заявка подтверждена")
                bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
                bot.send_message(call.message.chat.id, f"✅ Заявка #{row[0]} подтверждена. Выплата не производится автоматически.", reply_markup=main_keyboard())
                admin_id = safe_admin_chat_id()
                if admin_id:
                    try: bot.send_message(admin_id, f"💸 Новая заявка #{row[0]}\nПользователь: {row[1]}\nСумма: {row[2]}\nМетод: {row[4]}\nРеквизит: {row[3]}\nСтатус: confirmed")
                    except Exception: pass
            else:
                bot.answer_callback_query(call.id, "Заявка недействительна или истекла", show_alert=True)
        else:
            row = db.cancel_withdrawal_request(int(request_id), call.message.chat.id, token_digest)
            bot.answer_callback_query(call.id, "Заявка отменена" if row else "Заявка недействительна или истекла", show_alert=not bool(row))
            if row:
                bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    except Exception:
        try: bot.answer_callback_query(call.id, "Не удалось обработать заявку", show_alert=True)
        except Exception: pass


@bot.message_handler(commands=["withdrawal", "last_withdrawal"])
def handle_latest_withdrawal(message):
    user = require_linked(message)
    if not user: return
    row = db.get_latest_withdrawal(user["username"], message.chat.id)
    if not row:
        bot.reply_to(message, "Заявок на вывод пока нет.", reply_markup=main_keyboard())
        return
    bot.reply_to(message, f"💸 Последняя заявка #{row[0]}\nСумма: ${row[1]}\nМетод: {row[3]}\nСтатус: {row[4]}", reply_markup=main_keyboard())


@bot.message_handler(commands=["reply"])
def handle_admin_reply(message):
    if not safe_admin_chat_id() or str(message.chat.id) != safe_admin_chat_id():
        return

    text = message.text
    # Ожидаем формат: /reply session_id текст_ответа
    try:
        parts = text.split(maxsplit=2)
        if len(parts) < 3:
            bot.reply_to(message, "❌ Формат: `/reply session_id текст`\nПример: `/reply abc-123 Здравствуйте!`", parse_mode="Markdown")
            return

        session_id = parts[1]
        reply_text = parts[2]

        db.save_support_message(session_id, 'admin', text=reply_text)
        bot.reply_to(message, f"✅ Ответ отправлен в сессию `{session_id}`", parse_mode="Markdown")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}")

@bot.message_handler(func=lambda m: m.text in ("👤 Профиль", "Профиль"))
def handle_profile(message):
    user = require_linked(message)
    if not user: return
    data = db.fetch_user_data_from_neon(user["username"]) or {}
    name = f"{data.get('firstName', '')} {data.get('lastName', '')}".strip() or "Не указано"
    kyc = (data.get("kyc") or {}).get("status", "none")
    bot.reply_to(message, f"👤 Профиль\nИмя: {name}\nEmail: {user['username']}\nKYC: {kyc}", reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: m.text in ("📜 История", "История"))
def handle_history(message):
    user = require_linked(message)
    if not user: return
    data = db.fetch_user_data_from_neon(user["username"]) or {}
    transactions = data.get("transactions") if isinstance(data.get("transactions"), list) else []
    lines = ["📜 Последние операции:"]
    for tx in transactions[-10:][::-1]:
        lines.append(f"• {tx.get('type', 'операция')}: ${float(tx.get('amount') or 0):.2f} ({tx.get('status', '—')})")
    bot.reply_to(message, "\n".join(lines), reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: m.text in ("🪪 KYC", "KYC"))
def handle_kyc(message):
    user = require_linked(message)
    if not user: return
    data = db.fetch_user_data_from_neon(user["username"]) or {}
    status = (data.get("kyc") or {}).get("status", "none")
    bot.reply_to(message, f"🪪 KYC status: {status}", reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: m.text in ("📖 Помощь", "Помощь"))
def handle_help(message):
    bot.reply_to(message, "📖 Помощь\nВыберите действие на клавиатуре. Вывод требует подтверждённого KYC и ручной обработки оператором. Реальные выплаты бот не выполняет.", reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: m.text in ("💬 Поддержка", "Поддержка"))
def handle_support_start(message):
    if not require_linked(message): return
    db.set_flow_state(message.chat.id, "support")
    bot.reply_to(message, "💬 Напишите сообщение поддержки или нажмите ❌ Отмена.", reply_markup=cancel_keyboard())


@bot.message_handler(func=lambda m: m.text in ("💸 Вывод средств", "Вывод средств"))
def start_withdrawal(message):
    user = require_linked(message)
    if not user: return
    data = db.fetch_user_data_from_neon(user["username"]) or {}
    if (data.get("kyc") or {}).get("status") != "verified":
        bot.reply_to(message, "❌ Для вывода необходим подтверждённый KYC.", reply_markup=main_keyboard())
        return
    db.set_flow_state(message.chat.id, "withdraw_amount", {"username": user["username"]})
    bot.reply_to(message, "Введите сумму вывода (минимум $10):", reply_markup=cancel_keyboard())


@bot.message_handler(func=lambda m: db.get_flow_state(m.chat.id) is not None)
def handle_new_flows(message):
    chat_id = str(message.chat.id)
    state = db.get_flow_state(chat_id)
    if not state: return
    text = (message.text or "").strip()
    if text in ("❌ Отмена", "Отмена", "/cancel"):
        db.clear_flow_state(chat_id)
        if is_admin_chat(chat_id):
            _admin_flows.pop(chat_id, None)
            bot.reply_to(message, "Отменено.", reply_markup=admin_keyboard())
        else:
            bot.reply_to(message, "Отменено.", reply_markup=main_keyboard())
        return
    if state["flow"] == "support":
        db.clear_flow_state(chat_id)
        admin_id = safe_admin_chat_id()
        if admin_id:
            try: bot.send_message(admin_id, f"💬 Support от {chat_id}: {text}")
            except Exception: pass
        bot.reply_to(message, "✅ Сообщение отправлено.", reply_markup=main_keyboard())
        return
    if state["flow"] == "withdraw_amount":
        amount = parse_withdrawal_amount(text)
        if amount is None:
            bot.reply_to(message, "❌ Введите сумму от $10 до $999999999999.99999999, максимум 8 знаков после запятой.", reply_markup=cancel_keyboard())
            return
        user = linked_user(chat_id)
        data = db.fetch_user_data_from_neon(user["username"]) if user else None
        try: balance = Decimal(str((data or {}).get("balance", 0)))
        except (InvalidOperation, ValueError): balance = Decimal("0")
        if amount > balance:
            bot.reply_to(message, "❌ Сумма превышает доступный баланс.", reply_markup=cancel_keyboard())
            return
        payload = {"username": user["username"], "amount": str(amount)}
        db.set_flow_state(chat_id, "withdraw_destination", payload)
        bot.reply_to(message, "Введите реквизит (до 256 символов):", reply_markup=cancel_keyboard())
        return
    if state["flow"] == "withdraw_destination":
        if not text or len(text) > 256:
            bot.reply_to(message, "❌ Реквизит должен содержать 1–256 символов.", reply_markup=cancel_keyboard())
            return
        payload = state["payload"]
        db.set_flow_state(chat_id, "withdraw_method", {**payload, "destination": text})
        kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
        kb.row("USDT", "BTC", "Bank Card")
        kb.row("❌ Отмена")
        bot.reply_to(message, "Выберите метод вывода:", reply_markup=kb)
        return
    if state["flow"] == "withdraw_method":
        if text not in {"USDT", "BTC", "Bank Card"}:
            bot.reply_to(message, "❌ Выберите USDT, BTC или Bank Card.", reply_markup=main_keyboard())
            return
        payload = state["payload"]
        token = secrets.token_urlsafe(24)
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        row = db.create_withdrawal_request(payload["username"], chat_id, Decimal(payload["amount"]), payload["destination"], text, token_hash(token), expires)
        db.clear_flow_state(chat_id)
        summary = f"💸 Заявка #{row[0]}\nСумма: ${payload['amount']}\nМетод: {text}\nРеквизит: {payload['destination']}\n\nПодтвердить заявку?"
        bot.send_message(chat_id, summary, reply_markup=callback_keyboard(row[0], token))
        return


@bot.message_handler(func=lambda m: True)
def handle_unknown(message):
    # Проверка на команду /reply в тексте, если вдруг handler не сработал
    if message.text and message.text.startswith("/reply"):
        handle_admin_reply(message)
        return

    if is_admin_chat(message.chat.id):
        bot.reply_to(message, "Выберите раздел админ-панели 👇", reply_markup=admin_keyboard())
        return

    if db.get_link_state(message.chat.id): return
    bot.reply_to(message, "Выберите действие на клавиатуре 👇", reply_markup=main_keyboard())

if __name__ == "__main__":
    print(f"🚀 Bot @{BOT_USERNAME} started in POLLING mode")
    # Keep polling alive across transient DB/Telegram/network errors.
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
        except Exception as exc:
            print(f"⚠️ Polling error (retrying): {exc}", file=sys.stderr)
            time.sleep(5)
