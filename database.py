import json
import os
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import psycopg
from dotenv import load_dotenv

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tradepiramid (
    id148877 BIGINT PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    user_data JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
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
CREATE TABLE IF NOT EXISTS deposit_requests (
    id BIGSERIAL PRIMARY KEY,
    username TEXT NOT NULL REFERENCES tradepiramid(username) ON DELETE CASCADE,
    amount NUMERIC(20, 8) NOT NULL CHECK (amount > 0),
    plan TEXT NOT NULL,
    method TEXT NOT NULL,
    payment_details TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS deposit_requests_status_idx ON deposit_requests (status, created_at DESC);
CREATE INDEX IF NOT EXISTS deposit_requests_user_idx ON deposit_requests (username, created_at DESC);
"""


@contextmanager
def get_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    with psycopg.connect(DATABASE_URL) as connection:
        yield connection


def init_db():
    with get_connection() as connection:
        connection.execute(SCHEMA_SQL)
        connection.commit()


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
            "SELECT username, password, user_data FROM tradepiramid WHERE username = %s LIMIT 1",
            (email.strip().lower(),),
        ).fetchall()


def create_user(email, password, user_data):
    import time
    with get_connection() as connection:
        row = connection.execute(
            """INSERT INTO tradepiramid (id148877, username, password, user_data)
               VALUES (%s, %s, %s, %s::jsonb) RETURNING username""",
            (time.time_ns() // 1_000_000, email.strip().lower(), password, json.dumps(user_data)),
        ).fetchone()
        connection.commit()
        return row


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


def fetch_user_data_from_neon(email):
    with get_connection() as connection:
        row = connection.execute("SELECT user_data FROM tradepiramid WHERE username = %s LIMIT 1", (email.strip().lower(),)).fetchone()
        return _json_value(row[0]) if row else None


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
    """Newest real deposit/withdrawal entries across all users."""
    limit = max(1, min(int(limit or 8), 50))
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT username, user_data FROM tradepiramid
               WHERE jsonb_typeof(user_data -> 'transactions') = 'array'"""
        ).fetchall()

    items = []
    for username, user_data in rows:
        data = _json_value(user_data)
        transactions = data.get("transactions")
        if not isinstance(transactions, list):
            continue
        name = display_name_for(data, username)
        for position, tx in enumerate(transactions):
            if not isinstance(tx, dict):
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


def create_deposit_request(username, amount, plan, method, payment_details=''):
    with get_connection() as connection:
        row = connection.execute(
            """INSERT INTO deposit_requests
               (username, amount, plan, method, payment_details, status)
               VALUES (%s, %s, %s, %s, %s, 'pending')
               RETURNING id, status, created_at""",
            (username.strip().lower(), amount, plan, method, payment_details),
        ).fetchone()
        connection.commit()
        return row


def get_deposit_requests(username=None, status=None, limit=100):
    limit = max(1, min(int(limit or 100), 200))
    clauses = []
    params = []
    if username:
        clauses.append("username = %s")
        params.append(username.strip().lower())
    if status:
        clauses.append("status = %s")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with get_connection() as connection:
        rows = connection.execute(
            f"""SELECT id, username, amount, plan, method, payment_details, status, created_at, updated_at
                FROM deposit_requests {where} ORDER BY created_at DESC LIMIT %s""",
            tuple(params),
        ).fetchall()
    return [
        {
            "id": row[0], "username": row[1], "amount": float(row[2]),
            "plan": row[3], "method": row[4], "payment_details": row[5],
            "status": row[6], "created_at": row[7].isoformat(),
            "updated_at": row[8].isoformat(),
        }
        for row in rows
    ]


def reject_deposit_request(request_id):
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE deposit_requests SET status = 'rejected', updated_at = NOW()
               WHERE id = %s AND status = 'pending' RETURNING id""",
            (request_id,),
        ).fetchone()
        connection.commit()
        return row


def approve_deposit_request(request_id):
    """Approve once and credit the ledger in the same database transaction."""
    with get_connection() as connection:
        request = connection.execute(
            """SELECT id, username, amount, plan, method FROM deposit_requests
               WHERE id = %s AND status = 'pending' FOR UPDATE""",
            (request_id,),
        ).fetchone()
        if not request:
            return None
        _, username, amount, plan, method = request
        transaction = {
            "type": "DEPOSIT", "amount": float(amount), "plan": plan,
            "method": method, "date": datetime.now().strftime("%d.%m.%Y"),
            "createdAt": datetime.now().isoformat(), "status": "Completed",
            "depositRequestId": request_id,
        }
        updated = connection.execute(
            """UPDATE tradepiramid
               SET user_data = jsonb_set(
                   jsonb_set(
                       jsonb_set(
                           jsonb_set(COALESCE(user_data, '{}'::jsonb), '{balance}',
                               to_jsonb(COALESCE((user_data->>'balance')::numeric, 0) + %s)),
                           '{totalInvested}', to_jsonb(COALESCE((user_data->>'totalInvested')::numeric, 0) + %s)),
                       '{activeDeposits}', to_jsonb(COALESCE((user_data->>'activeDeposits')::numeric, 0) + 1)),
                   '{transactions}', COALESCE(user_data->'transactions', '[]'::jsonb) || %s::jsonb)
               WHERE username = %s RETURNING username""",
            (amount, amount, json.dumps([transaction]), username),
        ).fetchone()
        if not updated:
            return None
        connection.execute(
            "UPDATE deposit_requests SET status = 'approved', updated_at = NOW() WHERE id = %s",
            (request_id,),
        )
        connection.commit()
        return {"id": request_id, "username": username, "amount": float(amount), "status": "approved"}


def update_user_financials_for_deposit(username, request_id, amount, plan, method):
    transaction = {
        "type": "DEPOSIT", "amount": float(amount), "plan": plan,
        "method": method, "date": datetime.now().strftime("%d.%m.%Y"),
        "createdAt": datetime.now().isoformat(), "status": "Completed",
        "depositRequestId": request_id,
    }
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE tradepiramid
               SET user_data = jsonb_set(
                   jsonb_set(
                       jsonb_set(
                           jsonb_set(COALESCE(user_data, '{}'::jsonb), '{balance}',
                               to_jsonb(COALESCE((user_data->>'balance')::numeric, 0) + %s)),
                           '{totalInvested}', to_jsonb(COALESCE((user_data->>'totalInvested')::numeric, 0) + %s)),
                       '{activeDeposits}', to_jsonb(COALESCE((user_data->>'activeDeposits')::numeric, 0) + 1)),
                   '{transactions}', COALESCE(user_data->'transactions', '[]'::jsonb) || %s::jsonb)
               WHERE username = %s RETURNING username""",
            (amount, amount, json.dumps([transaction]), username.strip().lower()),
        ).fetchone()
        connection.commit()
        return row


def update_user_data(email, user_data):
    with get_connection() as connection:
        row = connection.execute(
            "UPDATE tradepiramid SET user_data = %s::jsonb WHERE username = %s RETURNING username",
            (json.dumps(user_data), email.strip().lower()),
        ).fetchone()
        connection.commit()
        return row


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
    with get_connection() as connection:
        row = connection.execute(
            """INSERT INTO withdrawal_requests
               (username, chat_id, amount, destination, method, status, confirmation_token_hash, expires_at)
               VALUES (%s, %s, %s, %s, %s, 'pending_confirmation', %s, %s)
               RETURNING id, created_at, expires_at""",
            (username.strip().lower(), str(chat_id), amount, destination, method, token_hash, expires_at),
        ).fetchone()
        connection.commit()
        return row


def confirm_withdrawal_request(request_id, chat_id, token_hash):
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
    with get_connection() as connection:
        row = connection.execute(
            """UPDATE withdrawal_requests SET status = 'cancelled', updated_at = NOW()
               WHERE id = %s AND chat_id = %s AND confirmation_token_hash = %s
                 AND status = 'pending_confirmation' AND expires_at > NOW()
               RETURNING id""",
            (request_id, str(chat_id), token_hash),
        ).fetchone()
        connection.commit()
        return row


def get_latest_withdrawal(username, chat_id):
    with get_connection() as connection:
        return connection.execute(
            """SELECT id, amount, destination, method, status, created_at, expires_at
               FROM withdrawal_requests WHERE username = %s AND chat_id = %s
               ORDER BY created_at DESC LIMIT 1""",
            (username.strip().lower(), str(chat_id)),
        ).fetchone()


fetch_user_data_from_supabase = fetch_user_data_from_neon
