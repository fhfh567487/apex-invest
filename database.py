import json
import os
from contextlib import contextmanager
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
    auth_token TEXT UNIQUE
);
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
    with get_connection() as connection:
        row = connection.execute("SELECT username FROM telegram_users WHERE auth_token = %s LIMIT 1", (token,)).fetchone()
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


fetch_user_data_from_supabase = fetch_user_data_from_neon
