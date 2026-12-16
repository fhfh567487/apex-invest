import json
import os
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg
from dotenv import load_dotenv

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL")
# Fail fast when the database host is unreachable. Without an explicit timeout
# psycopg waits for the OS TCP timeout (minutes), and the web process never
# binds its port, so the site and the Telegram webhook look "dead".
DB_CONNECT_TIMEOUT = int(os.getenv("DB_CONNECT_TIMEOUT", "5") or "5")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tradepiramid (
    id148877 BIGINT PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    user_data JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE tradepiramid ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE tradepiramid ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS email_verifications (
    email TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS email_verifications_expires_idx ON email_verifications (expires_at);
CREATE TABLE IF NOT EXISTS telegram_users (
    username TEXT PRIMARY KEY REFERENCES tradepiramid(username) ON DELETE CASCADE,
    telegram_chat_id TEXT UNIQUE,
    auth_token TEXT UNIQUE,
    auth_token_expires_at TIMESTAMPTZ
);
ALTER TABLE telegram_users ADD COLUMN IF NOT EXISTS auth_token_expires_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS link_states (
    chat_id TEXT PRIMARY KEY,
    step TEXT NOT NULL,
    email TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS support_messages (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    text TEXT,
    image TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS support_messages_session_idx ON support_messages (session_id, id);
CREATE TABLE IF NOT EXISTS flow_states (
    chat_id TEXT PRIMARY KEY,
    flow TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS withdrawal_requests (
    id BIGSERIAL PRIMARY KEY,
    username TEXT NOT NULL REFERENCES tradepiramid(username) ON DELETE CASCADE,
    chat_id TEXT NOT NULL,
    amount NUMERIC(20, 8) NOT NULL CHECK (amount >= 0),
    destination TEXT NOT NULL,
    method TEXT NOT NULL CHECK (method IN ('USDT', 'BTC', 'Bank Card')),
    status TEXT NOT NULL CHECK (status IN ('pending_confirmation', 'confirmed', 'cancelled', 'processing', 'paid', 'rejected')),
    confirmation_token_hash TEXT UNIQUE NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS withdrawal_requests_user_idx ON withdrawal_requests (username, chat_id, created_at DESC);
-- Historical card rows remain readable/updatable, but new card requests are blocked.
CREATE OR REPLACE FUNCTION reject_new_card_withdrawals() RETURNS trigger
LANGUAGE plpgsql AS $func$
BEGIN
    IF NEW.method NOT IN ('USDT', 'BTC') THEN
        RAISE EXCEPTION 'Unsupported withdrawal method';
    END IF;
    RETURN NEW;
END;
$func$;
DO $block$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'withdrawal_requests_supported_method_insert'
          AND tgrelid = 'withdrawal_requests'::regclass
    ) THEN
        CREATE TRIGGER withdrawal_requests_supported_method_insert
            BEFORE INSERT ON withdrawal_requests
            FOR EACH ROW EXECUTE FUNCTION reject_new_card_withdrawals();
    END IF;
END;
$block$;
"""


@contextmanager
def get_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    with psycopg.connect(DATABASE_URL, connect_timeout=DB_CONNECT_TIMEOUT) as connection:
        yield connection


def init_db():
    with get_connection() as connection:
        connection.execute(SCHEMA_SQL)
        connection.commit()
    # The ledger owns balances and must exist before any money operation.
    import ledger

    ledger.init_schema()


def initial_user_data():
    """Shape of a fresh account document. Money fields are owned by the ledger."""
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


def _json_value(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value or {}


def get_user_auth_record(email):
    with get_connection() as connection:
        return connection.execute(
            "SELECT username, password, user_data, email_verified FROM tradepiramid WHERE username = %s LIMIT 1",
            (email.strip().lower(),),
        ).fetchall()


def create_user(email, password, user_data, email_verified=False):
    import time
    with get_connection() as connection:
        row = connection.execute(
            """INSERT INTO tradepiramid (id148877, username, password, user_data, email_verified)
               VALUES (%s, %s, %s, %s::jsonb, %s) RETURNING username""",
            (
                time.time_ns() // 1_000_000,
                email.strip().lower(),
                password,
                json.dumps(user_data),
                bool(email_verified),
            ),
        ).fetchone()
        connection.commit()
        return row


def mark_email_verified(email):
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE tradepiramid
               SET email_verified = TRUE, email_verified_at = NOW()
               WHERE username = %s RETURNING username""",
            (email.strip().lower(),),
        ).fetchone()
        connection.commit()
        return row


def save_email_verification(email, code_hash, expires_at, sent_at):
    with get_connection() as connection:
        connection.execute(
            """INSERT INTO email_verifications (email, code_hash, expires_at, attempts, sent_at)
               VALUES (%s, %s, %s, 0, %s)
               ON CONFLICT (email) DO UPDATE
               SET code_hash = EXCLUDED.code_hash,
                   expires_at = EXCLUDED.expires_at,
                   attempts = 0,
                   sent_at = EXCLUDED.sent_at""",
            (email.strip().lower(), code_hash, expires_at, sent_at),
        )
        connection.commit()


def get_email_verification(email):
    with get_connection() as connection:
        row = connection.execute(
            """SELECT code_hash, expires_at, attempts, sent_at
               FROM email_verifications WHERE email = %s LIMIT 1""",
            (email.strip().lower(),),
        ).fetchone()
    if not row:
        return None
    return {
        "code_hash": row[0],
        "expires_at": row[1],
        "attempts": int(row[2] or 0),
        "sent_at": row[3],
    }


def bump_email_verification_attempts(email):
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE email_verifications SET attempts = attempts + 1
               WHERE email = %s RETURNING attempts""",
            (email.strip().lower(),),
        ).fetchone()
        connection.commit()
        return int(row[0]) if row else 0


def delete_email_verification(email):
    with get_connection() as connection:
        connection.execute("DELETE FROM email_verifications WHERE email = %s", (email.strip().lower(),))
        connection.commit()


def update_password(email, password):
    with get_connection() as connection:
        connection.execute("UPDATE tradepiramid SET password = %s WHERE username = %s", (password, email.strip().lower()))
        connection.commit()


def get_user_by_chat_id(chat_id):
    with get_connection() as connection:
        row = connection.execute("SELECT username FROM telegram_users WHERE telegram_chat_id = %s LIMIT 1", (str(chat_id),)).fetchone()
        return {"username": row[0]} if row else None


def get_user_by_auth_token(token):
    """Resolve an unexpired one-time web linking token."""
    with get_connection() as connection:
        row = connection.execute(
            """SELECT username FROM telegram_users
               WHERE auth_token = %s AND auth_token_expires_at IS NOT NULL
                 AND auth_token_expires_at > NOW() LIMIT 1""",
            (token,),
        ).fetchone()
        return {"username": row[0]} if row else None


def issue_telegram_link_token(email, token, expires_at):
    with get_connection() as connection:
        row = connection.execute(
            """INSERT INTO telegram_users (username, auth_token, auth_token_expires_at)
               VALUES (%s, %s, %s)
               ON CONFLICT (username) DO UPDATE SET auth_token = EXCLUDED.auth_token,
                 auth_token_expires_at = EXCLUDED.auth_token_expires_at
               RETURNING username""",
            (email.strip().lower(), token, expires_at),
        ).fetchone()
        connection.commit()
        return row


def consume_telegram_link_token(token, chat_id):
    """Atomically consume a valid token and bind it to the requesting chat."""
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE telegram_users SET telegram_chat_id = %s,
                      auth_token = NULL, auth_token_expires_at = NULL
               WHERE auth_token = %s AND auth_token_expires_at IS NOT NULL
                 AND auth_token_expires_at > NOW()
               RETURNING username""",
            (str(chat_id), token),
        ).fetchone()
        connection.commit()
        return {"username": row[0]} if row else None


def link_user_by_email(email, chat_id):
    email = email.strip().lower()
    with get_connection() as connection:
        connection.execute("UPDATE telegram_users SET telegram_chat_id = NULL WHERE telegram_chat_id = %s", (str(chat_id),))
        connection.execute(
            """INSERT INTO telegram_users (username, telegram_chat_id, auth_token)
               VALUES (%s, %s, NULL)
               ON CONFLICT (username) DO UPDATE SET telegram_chat_id = EXCLUDED.telegram_chat_id, auth_token = NULL""",
            (email, str(chat_id)),
        )
        connection.commit()
    return email


def get_link_state(chat_id):
    with get_connection() as connection:
        row = connection.execute("SELECT chat_id, step, email FROM link_states WHERE chat_id = %s LIMIT 1", (str(chat_id),)).fetchone()
        return {"chat_id": row[0], "step": row[1], "email": row[2]} if row else None


def set_link_state(chat_id, step, email=None):
    with get_connection() as connection:
        connection.execute(
            """INSERT INTO link_states (chat_id, step, email, updated_at) VALUES (%s, %s, %s, NOW())
               ON CONFLICT (chat_id) DO UPDATE SET step = EXCLUDED.step, email = EXCLUDED.email, updated_at = NOW()""",
            (str(chat_id), step, email),
        )
        connection.commit()


def clear_link_state(chat_id):
    with get_connection() as connection:
        connection.execute("DELETE FROM link_states WHERE chat_id = %s", (str(chat_id),))
        connection.commit()


def save_support_message(session_id, sender, text=None, image=None):
    with get_connection() as connection:
        row = connection.execute(
            "INSERT INTO support_messages (session_id, sender, text, image) VALUES (%s, %s, %s, %s) RETURNING id",
            (session_id, sender, text, image),
        ).fetchone()
        connection.commit()
        return row[0] if row else None


def get_support_history(session_id):
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT id, session_id, sender, text, image, created_at FROM support_messages WHERE session_id = %s ORDER BY id ASC",
            (session_id,),
        ).fetchall()
        return [{"id": r[0], "session_id": r[1], "sender": r[2], "text": r[3], "image": r[4], "created_at": r[5].isoformat()} for r in rows]


def _apply_ledger_overlay(user_data, email):
    """Replace legacy JSON money fields with the authoritative ledger values."""
    if not isinstance(user_data, dict):
        return user_data
    try:
        import ledger

        summary = ledger.get_summary(email)
        transactions = ledger.get_transactions(email)
    except Exception:
        # A ledger failure must not expose numbers stored in the JSON document:
        # those were client-managed and cannot be trusted as money.
        user_data["balance"] = 0
        user_data["reserved"] = 0
        user_data["available"] = 0
        user_data["totalProfit"] = 0
        user_data["totalInvested"] = 0
        user_data["activeDeposits"] = 0
        return user_data
    legacy = user_data.get("transactions") if isinstance(user_data.get("transactions"), list) else []
    merged = transactions + [tx for tx in legacy if isinstance(tx, dict)]
    merged.sort(key=lambda item: str(item.get("createdAt") or ""), reverse=True)
    user_data["balance"] = float(summary["balance"])
    user_data["reserved"] = float(summary["reserved"])
    user_data["available"] = float(summary["available"])
    user_data["totalProfit"] = float(summary["total_profit"])
    user_data["totalInvested"] = float(summary["total_invested"])
    user_data["activeDeposits"] = int(summary["active_deposits"])
    user_data["transactions"] = merged[:50]
    return user_data


def fetch_user_data_from_neon(email):
    with get_connection() as connection:
        row = connection.execute("SELECT user_data FROM tradepiramid WHERE username = %s LIMIT 1", (email.strip().lower(),)).fetchone()
    if not row:
        return None
    return _apply_ledger_overlay(_json_value(row[0]), email)


def display_name_for(user_data, email):
    """Public display name: real first name, last name reduced to an initial."""
    data = user_data if isinstance(user_data, dict) else {}
    first = str(data.get("firstName") or "").strip()
    last = str(data.get("lastName") or "").strip()
    if first and last:
        return f"{first[:32]} {last[0].upper()}."
    if first:
        return first[:32]
    local = str(email or "").split("@")[0].strip()
    if len(local) > 4:
        return f"{local[:2]}***{local[-2:]}"
    return local or "User"


def _transaction_sort_key(value):
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    for fmt in ("%d.%m.%Y", "%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    return 0.0


def get_recent_transactions(limit=8):
    """Newest real deposit/withdrawal entries across all users.

    Table-backed movements (deposits, withdrawals) are the primary source; the
    legacy JSON transaction list is still merged in for older accounts.
    """
    limit = max(1, min(int(limit or 8), 50))
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT username, user_data FROM tradepiramid
               WHERE jsonb_typeof(user_data -> 'transactions') = 'array'"""
        ).fetchall()
        table_rows = connection.execute(
            """SELECT 'DEPOSIT' AS kind, d.username, d.amount, d.method, d.status, d.created_at
               FROM deposits d WHERE d.status = 'confirmed'
               UNION ALL
               SELECT 'WITHDRAWAL', w.username, w.amount, w.method, w.status, w.created_at
               FROM withdrawal_requests w WHERE w.status IN ('confirmed', 'paid')
               ORDER BY created_at DESC LIMIT 100"""
        ).fetchall()

    profiles = {username: _json_value(user_data) for username, user_data in rows}
    items = []
    status_labels = {"confirmed": "Completed", "paid": "Paid"}
    for kind, username, amount, method, status, created_at in table_rows:
        items.append({
            "name": display_name_for(profiles.get(username), username),
            "type": kind,
            "amount": round(float(Decimal(amount)), 2),
            "method": str(method or "")[:64],
            "status": status_labels.get(status, str(status or "")[:32]),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "_sort": (created_at.timestamp() if created_at else 0.0, 0),
        })

    for username, user_data in rows:
        data = _json_value(user_data)
        transactions = data.get("transactions")
        if not isinstance(transactions, list):
            continue
        name = display_name_for(data, username)
        for position, tx in enumerate(transactions):
            if not isinstance(tx, dict):
                continue
            # Manual administrator credits are private account adjustments.
            # Keep them in the user's own history, but never expose them in the
            # public activity feed after a page refresh.
            if tx.get("adminGranted") is True:
                continue
            method = str(tx.get("method") or "").strip().lower()
            if method in {"admin manual credit", "ручной кредит администратора"}:
                continue
            tx_type = str(tx.get("type") or "").upper()
            if tx_type not in {"DEPOSIT", "WITHDRAWAL", "PAYOUT"}:
                continue
            try:
                amount = float(tx.get("amount") or 0)
            except (TypeError, ValueError):
                continue
            if amount <= 0:
                continue
            items.append({
                "name": name,
                "type": tx_type,
                "amount": round(amount, 2),
                "method": str(tx.get("method") or "")[:64],
                "status": str(tx.get("status") or "")[:32],
                "date": str(tx.get("date") or "")[:32],
                "_sort": (_transaction_sort_key(tx.get("createdAt") or tx.get("date")), position),
            })

    items.sort(key=lambda item: item["_sort"], reverse=True)
    for item in items:
        item.pop("_sort", None)
    return items[:limit]


def update_user_data(email, user_data):
    with get_connection() as connection:
        row = connection.execute(
            "UPDATE tradepiramid SET user_data = %s::jsonb WHERE username = %s RETURNING username",
            (json.dumps(user_data), email.strip().lower()),
        ).fetchone()
        connection.commit()
        return row


def list_admin_users():
    """Return the minimal user list needed by the protected Telegram admin flow."""
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT t.id148877, t.username, t.user_data, COALESCE(a.balance, 0)
               FROM tradepiramid t
               LEFT JOIN accounts a ON a.username = t.username
               ORDER BY t.created_at DESC"""
        ).fetchall()
    users = []
    for user_id, username, user_data, balance in rows:
        data = _json_value(user_data)
        users.append({
            "id": str(user_id),
            "username": username,
            "firstName": str(data.get("firstName") or "")[:64],
            "lastName": str(data.get("lastName") or "")[:64],
            "balance": float(balance or 0),
        })
    return users


def get_username_by_id(user_id):
    with get_connection() as connection:
        row = connection.execute(
            "SELECT username FROM tradepiramid WHERE id148877 = %s LIMIT 1",
            (int(user_id),),
        ).fetchone()
    return row[0] if row else None


def get_telegram_chat_id(username):
    with get_connection() as connection:
        row = connection.execute(
            "SELECT telegram_chat_id FROM telegram_users WHERE username = %s LIMIT 1",
            (username.strip().lower(),),
        ).fetchone()
    return row[0] if row else None


def credit_user_balance(email, amount, method="Admin manual credit"):
    """Credit a user through the ledger (kept for the existing bot call site)."""
    import ledger

    return ledger.credit_adjustment(email, amount, reference=method)


def update_user_data_fields(email, fields):
    """Merge only server-approved profile/KYC fields into the existing JSON document."""
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE tradepiramid
               SET user_data = COALESCE(user_data, '{}'::jsonb) || %s::jsonb
               WHERE username = %s RETURNING username""",
            (json.dumps(fields), email.strip().lower()),
        ).fetchone()
        connection.commit()
        return row


def set_kyc_status(email, status):
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE tradepiramid
               SET user_data = jsonb_set(COALESCE(user_data, '{}'::jsonb), '{kyc,status}', to_jsonb(%s::text), true)
               WHERE username = %s RETURNING username""",
            (status, email.strip().lower()),
        ).fetchone()
        connection.commit()
        return row


def set_flow_state(chat_id, flow, payload=None):
    with get_connection() as connection:
        connection.execute(
            """INSERT INTO flow_states (chat_id, flow, payload, updated_at) VALUES (%s, %s, %s::jsonb, NOW())
               ON CONFLICT (chat_id) DO UPDATE SET flow = EXCLUDED.flow, payload = EXCLUDED.payload, updated_at = NOW()""",
            (str(chat_id), flow, json.dumps(payload or {})),
        )
        connection.commit()


def get_flow_state(chat_id):
    with get_connection() as connection:
        row = connection.execute("SELECT chat_id, flow, payload FROM flow_states WHERE chat_id = %s", (str(chat_id),)).fetchone()
        if not row:
            return None
        return {"chat_id": row[0], "flow": row[1], "payload": _json_value(row[2])}


def clear_flow_state(chat_id):
    with get_connection() as connection:
        connection.execute("DELETE FROM flow_states WHERE chat_id = %s", (str(chat_id),))
        connection.commit()


def create_withdrawal_request(username, chat_id, amount, destination, method, token_hash, expires_at):
    """Create the request and reserve its amount in one transaction.

    Raises ``ledger.InsufficientFunds`` when the available balance cannot cover
    the amount; a request is never stored without a matching reservation.
    """
    import ledger

    username = username.strip().lower()
    money = ledger.parse_amount(amount, minimum=ledger.MIN_WITHDRAWAL)
    if method not in {"USDT", "BTC"}:
        raise ledger.LedgerError("Unsupported withdrawal method")
    with get_connection() as connection:
        ledger.reserve_withdrawal(connection, username, money, reference=f"withdrawal:{chat_id}")
        row = connection.execute(
            """INSERT INTO withdrawal_requests
               (username, chat_id, amount, destination, method, status, confirmation_token_hash, expires_at)
               VALUES (%s, %s, %s, %s, %s, 'pending_confirmation', %s, %s)
               RETURNING id, created_at, expires_at""",
            (username, str(chat_id), money, destination, method, token_hash, expires_at),
        ).fetchone()
        connection.commit()
        return row


def confirm_withdrawal_request(request_id, chat_id, token_hash):
    """Confirm a pending request. Money stays reserved until the payout."""
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE withdrawal_requests SET status = 'confirmed', updated_at = NOW()
               WHERE id = %s AND chat_id = %s AND confirmation_token_hash = %s
                 AND status = 'pending_confirmation' AND expires_at > NOW()
               RETURNING id, username, amount, destination, method""",
            (request_id, str(chat_id), token_hash),
        ).fetchone()
        connection.commit()
        return row


def cancel_withdrawal_request(request_id, chat_id, token_hash):
    """Cancel a request and release its reservation."""
    import ledger

    with get_connection() as connection:
        row = connection.execute(
            """UPDATE withdrawal_requests SET status = 'cancelled', updated_at = NOW()
               WHERE id = %s AND chat_id = %s AND confirmation_token_hash = %s
                 AND status = 'pending_confirmation' AND expires_at > NOW()
               RETURNING id, username, amount""",
            (request_id, str(chat_id), token_hash),
        ).fetchone()
        if row:
            ledger.release_withdrawal(connection, row[1], row[2], reference=f"withdrawal:{row[0]}")
        connection.commit()
        return row


def expire_withdrawal_requests():
    """Release reservations of requests that were never confirmed in time."""
    import ledger

    with get_connection() as connection:
        rows = connection.execute(
            """UPDATE withdrawal_requests SET status = 'cancelled', updated_at = NOW()
               WHERE status = 'pending_confirmation' AND expires_at <= NOW()
               RETURNING id, username, amount"""
        ).fetchall()
        for request_id, username, amount in rows:
            ledger.release_withdrawal(connection, username, amount, reference=f"withdrawal:{request_id}")
        connection.commit()
    return len(rows)


def mark_withdrawal_paid(request_id, reviewed_by=None):
    """Settle a confirmed payout: deduct the balance and clear the reservation."""
    import ledger

    with get_connection() as connection:
        row = connection.execute(
            """UPDATE withdrawal_requests SET status = 'paid', updated_at = NOW()
               WHERE id = %s AND status IN ('confirmed', 'processing')
               RETURNING id, username, amount, destination, method, status""",
            (int(request_id),),
        ).fetchone()
        if not row:
            existing = connection.execute(
                "SELECT status FROM withdrawal_requests WHERE id = %s LIMIT 1", (int(request_id),)
            ).fetchone()
            if not existing:
                return {"outcome": "not_found"}
            return {"outcome": "already_" + str(existing[0])}
        balance = ledger.settle_withdrawal(
            connection,
            row[1],
            row[2],
            reference=f"withdrawal:{row[0]}",
            idempotency_key=f"withdrawal:{row[0]}",
        )
        connection.commit()
    return {
        "outcome": "paid",
        "request": {
            "id": int(row[0]),
            "username": row[1],
            "amount": float(row[2]),
            "destination": row[3],
            "method": row[4],
            "status": "paid",
            "balance": float(balance),
        },
    }


def list_withdrawal_requests(status=None, limit=100):
    sql = """SELECT id, username, chat_id, amount, destination, method, status, created_at
             FROM withdrawal_requests"""
    params = []
    if status:
        sql += " WHERE status = %s"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 100), 500)))
    with get_connection() as connection:
        rows = connection.execute(sql, tuple(params)).fetchall()
    return [
        {
            "id": int(row[0]),
            "username": row[1],
            "chat_id": row[2],
            "amount": float(row[3]),
            "destination": row[4],
            "method": row[5],
            "status": row[6],
            "created_at": row[7].isoformat() if row[7] else None,
        }
        for row in rows
    ]


def get_latest_withdrawal(username, chat_id):
    with get_connection() as connection:
        return connection.execute(
            """SELECT id, amount, destination, method, status, created_at, expires_at
               FROM withdrawal_requests WHERE username = %s AND chat_id = %s
               ORDER BY created_at DESC LIMIT 1""",
            (username.strip().lower(), str(chat_id)),
        ).fetchone()


fetch_user_data_from_supabase = fetch_user_data_from_neon


def add_support_messages(session_id, messages):
    """Persist a batch of support messages in one transaction."""
    session_id = str(session_id or "").strip()[:200]
    if not session_id or not isinstance(messages, list):
        return
    with get_connection() as connection:
        for message in messages:
            if not isinstance(message, dict):
                continue
            sender = str(message.get("sender") or "user")
            if sender not in {"user", "admin", "support"}:
                sender = "user"
            text = str(message.get("text") or "")[:5000]
            image = message.get("image")
            connection.execute(
                """INSERT INTO support_messages (session_id, sender, text, image)
                   VALUES (%s, %s, %s, %s)""",
                (session_id, sender, text, image),
            )
        connection.commit()


def list_support_sessions(limit=200):
    """Return recent support conversations with a safe text preview."""
    limit = max(1, min(int(limit or 200), 500))
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT messages.session_id, messages.text, messages.created_at
               FROM support_messages AS messages
               JOIN (
                   SELECT session_id, MAX(id) AS latest_id
                   FROM support_messages
                   GROUP BY session_id
               ) AS latest ON latest.latest_id = messages.id
               ORDER BY messages.id DESC
               LIMIT %s""",
            (limit,),
        ).fetchall()
    return [
        {
            "session_id": row[0],
            "last_msg": str(row[1] or "[Медиа/Фото]")[:500],
            "created_at": row[2].isoformat() if row[2] else None,
        }
        for row in rows
    ]


def get_support_messages(session_id, limit=500):
    """Return the latest messages in chronological order for one conversation."""
    session_id = str(session_id or "").strip()[:200]
    limit = max(1, min(int(limit or 500), 1000))
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT sender, text, image, created_at
               FROM support_messages
               WHERE session_id = %s
               ORDER BY id DESC
               LIMIT %s""",
            (session_id, limit),
        ).fetchall()
    rows.reverse()
    return [
        {
            "sender": row[0],
            "text": row[1] or "",
            "image": row[2],
            "created_at": row[3].isoformat() if row[3] else None,
        }
        for row in rows
    ]
