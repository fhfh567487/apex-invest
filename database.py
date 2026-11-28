import json
import os
from typing import Any, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

SUPABASE_URL = (os.getenv("SUPABASE_URL") or "").rstrip("/")
# The service-role key must exist only in backend environment variables.
# Fall back to SUPABASE_KEY for compatibility with the existing deployment.
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")


def _headers() -> dict[str, str]:
    if not SUPABASE_KEY:
        return {"Content-Type": "application/json"}
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


def supabase_request(
    table: str,
    method: str = "GET",
    params: Optional[dict[str, Any]] = None,
    data: Optional[dict[str, Any]] = None,
):
    if not SUPABASE_URL or not SUPABASE_KEY:
        print("Supabase variables are missing.")
        return None

    url = f"{SUPABASE_URL}/rest/v1/{table}"
    try:
        if method == "GET":
            response = requests.get(url, headers=_headers(), params=params, timeout=15)
        elif method == "POST":
            response = requests.post(url, headers=_headers(), json=data, timeout=15)
        elif method == "PATCH":
            response = requests.patch(url, headers=_headers(), params=params, json=data, timeout=15)
        elif method == "DELETE":
            response = requests.delete(url, headers=_headers(), params=params, timeout=15)
        else:
            raise ValueError(f"Unsupported Supabase method: {method}")

        if response.status_code >= 400:
            print(f"Supabase Error {response.status_code}: {response.text[:500]}")
            return None
        if not response.content:
            return []
        return response.json()
    except requests.RequestException as exc:
        print(f"Supabase Request Exception: {exc}")
        return None


def get_user_auth_record(email: str):
    """Read a user by email without sending the password from the browser."""
    email = email.strip().lower()
    return supabase_request(
        "tradepiramid",
        params={
            "username": f"eq.{email}",
            "select": "username,password,user_data",
            "limit": "1",
        },
    )


def update_user_data(email: str, user_data: dict[str, Any]):
    return supabase_request(
        "tradepiramid",
        method="PATCH",
        params={"username": f"eq.{email.strip().lower()}"},
        data={"user_data": json.dumps(user_data)},
    )


def create_user(email: str, password: str, user_data: dict[str, Any]):
    return supabase_request(
        "tradepiramid",
        method="POST",
        data={
            "id148877": __import__("time").time_ns() // 1_000_000,
            "username": email.strip().lower(),
            "password": password,
            "user_data": json.dumps(user_data),
        },
    )


def get_user_by_chat_id(chat_id):
    res = supabase_request(
        "telegram_users",
        params={"telegram_chat_id": f"eq.{chat_id}", "select": "username", "limit": "1"},
    )
    return res[0] if res else None


def get_user_by_auth_token(token):
    res = supabase_request(
        "telegram_users",
        params={"auth_token": f"eq.{token}", "select": "username", "limit": "1"},
    )
    return res[0] if res else None


def link_user_by_email(email, chat_id):
    email = email.strip().lower()
    supabase_request(
        "telegram_users",
        method="PATCH",
        params={"telegram_chat_id": f"eq.{chat_id}"},
        data={"telegram_chat_id": None},
    )

    user_data = supabase_request(
        "tradepiramid",
        params={"username": f"eq.{email}", "select": "username", "limit": "1"},
    )

    if user_data:
        username = user_data[0]["username"]
        existing = supabase_request(
            "telegram_users", params={"username": f"eq.{username}", "limit": "1"}
        )
        if existing:
            supabase_request(
                "telegram_users",
                method="PATCH",
                params={"username": f"eq.{username}"},
                data={"telegram_chat_id": chat_id, "auth_token": None},
            )
        else:
            supabase_request(
                "telegram_users",
                method="POST",
                data={"username": username, "telegram_chat_id": chat_id},
            )
    return email


def get_link_state(chat_id):
    res = supabase_request(
        "link_states", params={"chat_id": f"eq.{chat_id}", "select": "*", "limit": "1"}
    )
    return res[0] if res else None


def set_link_state(chat_id, step, email=None):
    existing = get_link_state(chat_id)
    if existing:
        supabase_request(
            "link_states",
            method="PATCH",
            params={"chat_id": f"eq.{chat_id}"},
            data={"step": step, "email": email},
        )
    else:
        supabase_request(
            "link_states",
            method="POST",
            data={"chat_id": chat_id, "step": step, "email": email},
        )


def clear_link_state(chat_id):
    supabase_request("link_states", method="DELETE", params={"chat_id": f"eq.{chat_id}"})


def save_support_message(session_id, sender, text=None, image=None):
    return supabase_request(
        "support_messages",
        method="POST",
        data={"session_id": session_id, "sender": sender, "text": text, "image": image},
    )


def get_support_history(session_id):
    return supabase_request(
        "support_messages",
        params={"session_id": f"eq.{session_id}", "select": "*", "order": "id.asc"},
    )


def fetch_user_data_from_supabase(email):
    res = supabase_request(
        "tradepiramid", params={"username": f"eq.{email}", "select": "user_data", "limit": "1"}
    )
    if not res:
        return None
    raw = res[0].get("user_data")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return {}
    return raw or {}
