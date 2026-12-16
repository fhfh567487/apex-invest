"""Flask security smoke tests that never connect to Neon or another database."""

import pytest

from app import ADMIN_EMAIL, app, chat_messages_memory, chat_states


class FakeAuthDb:
    def __init__(self, email="user@example.com", verified=False):
        self.email = email
        self.verified = verified
        self.sent = None
        self.verification = None

    def get_user_auth_record(self, email):
        if email != self.email:
            return []
        return [(self.email, "scrypt:32768:8:1$fake$hash", {}, self.verified)]

    def save_email_verification(self, email, code_hash, expires_at, sent_at):
        self.verification = {"email": email, "code_hash": code_hash, "expires_at": expires_at, "attempts": 0, "sent_at": sent_at}

    def get_email_verification(self, email):
        return self.verification

    def bump_email_verification_attempts(self, email):
        self.verification["attempts"] += 1
        return self.verification["attempts"]

    def delete_email_verification(self, email):
        self.verification = None

    def mark_email_verified(self, email):
        self.verified = True
        return (email,)



@pytest.fixture()
def client():
    app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
    chat_messages_memory.clear()
    chat_states.clear()
    with app.test_client() as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("path", "expected_status"),
    [
        # All admin endpoints consistently require an authenticated session.
        ("/api/admin/users", 401),
        ("/api/admin/user-data?email=user@example.com", 401),
        ("/api/admin/kyc/approve", 401),
        ("/api/chat/sessions", 403),
    ],
)
def test_admin_endpoints_require_a_session(client, path, expected_status):
    response = client.get(path) if "?" in path or path.endswith("users") or path.endswith("sessions") else client.post(path, json={})

    assert response.status_code == expected_status
    payload = response.get_json()
    assert payload.get("success") is False or payload.get("message") in {
        "Admin access required",
        "Authentication required",
    }


def test_registration_requires_email_verification_and_accepts_code(client, monkeypatch):
    import app as app_module

    fake_db = FakeAuthDb()
    monkeypatch.setattr("app.db.get_user_auth_record", fake_db.get_user_auth_record)
    monkeypatch.setattr("app.db.create_user", lambda email, password, user_data, email_verified=False: (email,))
    monkeypatch.setattr("app.db.save_email_verification", fake_db.save_email_verification)
    monkeypatch.setattr("app.db.get_email_verification", fake_db.get_email_verification)
    monkeypatch.setattr("app.db.bump_email_verification_attempts", fake_db.bump_email_verification_attempts)
    monkeypatch.setattr("app.db.delete_email_verification", fake_db.delete_email_verification)
    monkeypatch.setattr("app.db.mark_email_verified", fake_db.mark_email_verified)
    monkeypatch.setattr("app.mailer.email_configured", lambda: False)
    monkeypatch.setattr(app_module, "EMAIL_DEV_MODE", True)

    response = client.post(
        "/api/auth/register",
        json={"email": "new@example.com", "password": "strong-password"},
    )

    assert response.status_code == 201
    payload = response.get_json()
    assert payload["success"] is False
    assert payload["requiresEmailVerification"] is True
    assert payload["devCode"].isdigit()

    verify = client.post(
        "/api/auth/verify-email",
        json={"email": "new@example.com", "code": payload["devCode"]},
    )

    assert verify.status_code == 200
    assert verify.get_json()["success"] is True
    with client.session_transaction() as flask_session:
        assert flask_session["email"] == "new@example.com"
        assert flask_session["email_verified"] is True


def test_unverified_session_cannot_use_authenticated_api(client):
    with client.session_transaction() as flask_session:
        flask_session["email"] = "user@example.com"
        flask_session["email_verified"] = False

    response = client.post(
        "/api/auth/password",
        json={"current_password": "old-password", "new_password": "new-password"},
    )

    assert response.status_code == 403
    assert response.get_json()["code"] == "email_not_verified"


def test_logout_password_and_telegram_routes_are_present(client):
    routes = {rule.rule for rule in app.url_map.iter_rules()}
    assert "/api/auth/logout" in routes
    assert "/api/auth/password" in routes
    assert "/api/telegram/webhook" in routes

    webhook = client.post("/api/telegram/webhook", json={})
    assert webhook.status_code in {403, 503}

    logout = client.post("/api/auth/logout")
    assert logout.status_code == 200
    assert logout.get_json() == {"success": True}

    password = client.post(
        "/api/auth/password",
        json={"current_password": "old-password", "new_password": "new-password"},
    )
    assert password.status_code == 401
    assert password.get_json()["message"] == "Authentication required"


def test_chat_cannot_be_read_or_written_without_authorization(client):
    get_response = client.get("/api/chat/get?session_id=someone@example.com")
    send_response = client.post(
        "/api/chat/send",
        json={"session_id": "someone@example.com", "message": "hello"},
    )

    assert get_response.status_code == 403
    assert send_response.status_code == 403
    assert get_response.get_json()["message"] == "Chat access denied"
    assert send_response.get_json()["message"] == "Chat access denied"


def test_chat_session_token_is_scoped_to_the_current_session(client):
    with client.session_transaction() as flask_session:
        flask_session["email"] = "user@example.com"
        flask_session["chat_token"] = "private-token"

    allowed = client.post(
        "/api/chat/send",
        json={"session_id": "private-token", "message": "hello"},
    )
    denied = client.get("/api/chat/get?session_id=other-token")

    assert allowed.status_code == 200
    assert denied.status_code == 403


def test_admin_session_can_access_chat_sessions_without_database_call(client, monkeypatch):
    def fail_if_database_is_used(*args, **kwargs):
        raise AssertionError("security check unexpectedly used the database")

    monkeypatch.setattr("app.db.get_connection", fail_if_database_is_used)
    with client.session_transaction() as flask_session:
        flask_session["email"] = ADMIN_EMAIL
        flask_session["email_verified"] = True

    response = client.get("/api/chat/sessions")

    assert response.status_code == 200
    assert response.get_json()["status"] == "success"


def test_public_feed_shows_real_name_without_full_email(client, monkeypatch):
    monkeypatch.setattr(
        "app.db.get_recent_transactions",
        lambda limit=8: [{
            "name": "Иван П.",
            "type": "DEPOSIT",
            "amount": 250.0,
            "method": "USDT TRC20",
            "status": "Completed",
            "date": "01.02.2026",
        }],
    )

    response = client.get("/api/public/recent-transactions")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["transactions"][0]["name"] == "Иван П."
    assert "user@example.com" not in response.get_data(as_text=True)


def test_public_feed_handles_database_failure(client, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr("app.db.get_recent_transactions", boom)

    response = client.get("/api/public/recent-transactions")

    assert response.status_code == 503
    assert response.get_json()["transactions"] == []


def test_display_name_uses_profile_name_and_masks_email():
    from database import display_name_for

    assert display_name_for({"firstName": "Иван", "lastName": "Петров"}, "x@y.com") == "Иван П."
    assert display_name_for({"firstName": "Иван"}, "x@y.com") == "Иван"
    assert display_name_for({}, "investor99@example.com") == "in***99"


def test_kyc_submission_remains_pending_when_auto_approval_is_disabled(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "KYC_AUTO_APPROVE", False)
    saved_fields = {}

    with client.session_transaction() as flask_session:
        flask_session["email"] = "user@example.com"

    monkeypatch.setattr("app.db.update_user_data_fields", lambda email, fields: saved_fields.update(fields) or (email,))
    monkeypatch.setattr("app.db.fetch_user_data_from_neon", lambda email: saved_fields)
    response = client.post(
        "/api/user/data",
        json={
            "user_data": {
                "kyc": {
                    "status": "pending",
                    "docType": "National Passport",
                    "docNumber": "AB1234567",
                    "fileData": "",
                }
            }
        },
    )

    assert response.status_code == 200
    assert response.get_json()["user_data"]["kyc"]["status"] == "pending"
    assert "autoApproved" not in response.get_json()["user_data"]["kyc"]


def test_security_headers_are_present(client):
    response = client.get("/healthz")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]


def test_cross_origin_mutation_is_rejected(client):
    response = client.post(
        "/api/auth/logout",
        headers={"Origin": "https://attacker.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert response.status_code == 403
    assert response.get_json()["message"] == "Cross-site request rejected"


def test_rate_limit_blocks_repeated_login_attempts(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "_RATE_RULES", {"/api/auth/login": (2, 60)})
    monkeypatch.setattr("app.db.get_user_auth_record", lambda email: [])
    for _ in range(2):
        response = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "bad"})
        assert response.status_code == 401
    blocked = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "bad"})
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "60"


def test_admin_users_endpoint_requires_verified_admin(client, monkeypatch):
    with client.session_transaction() as flask_session:
        flask_session["email"] = "ordinary@example.com"
        flask_session["email_verified"] = True
    response = client.get("/api/admin/users")
    assert response.status_code == 403


def test_kyc_auto_approval_cannot_be_enabled_by_environment(monkeypatch):
    import app as app_module
    assert app_module.KYC_AUTO_APPROVE is False


def test_development_email_codes_are_never_returned_in_production(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "_is_production", True)
    monkeypatch.setattr(app_module, "EMAIL_DEV_MODE", True)
    payload = app_module.verification_payload({"status": "sent", "dev_code": "123456"}, "user@example.com")
    assert "devCode" not in payload


def test_resend_verification_never_returns_dev_code_in_production(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "_is_production", True)
    monkeypatch.setattr(
        app_module,
        "start_email_verification",
        lambda email: {"status": "sent", "dev_code": "654321"},
    )
    with client.session_transaction() as flask_session:
        flask_session["pending_email_verification"] = "user@example.com"

    response = client.post("/api/auth/resend-verification", json={})

    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert "devCode" not in response.get_json()


@pytest.mark.parametrize("password", ["", "short", "x" * 257])
def test_registration_rejects_invalid_password_lengths(client, password):
    response = client.post(
        "/api/auth/register",
        json={"email": "new-user@example.com", "password": password},
        environ_base={"REMOTE_ADDR": "192.0.2.201"},
    )
    assert response.status_code == 400


def test_login_rejects_oversized_password_before_database_access(client, monkeypatch):
    def fail_if_database_is_used(*args, **kwargs):
        raise AssertionError("oversized password must be rejected before database access")

    monkeypatch.setattr("app.db.get_user_auth_record", fail_if_database_is_used)
    response = client.post(
        "/api/auth/login",
        json={"email": "user@example.com", "password": "x" * 257},
    )
    assert response.status_code == 400


@pytest.mark.parametrize("code", ["12345", "1234567", "abc123", "12 3456"])
def test_email_verification_requires_exactly_six_digits(client, code, monkeypatch):
    monkeypatch.setattr("app.db.get_email_verification", lambda email: None)
    response = client.post(
        "/api/auth/verify-email",
        json={"email": "user@example.com", "code": code},
    )
    assert response.status_code == 400


def test_unverified_admin_session_cannot_access_admin_or_support_data(client):
    with client.session_transaction() as flask_session:
        flask_session["email"] = ADMIN_EMAIL
        flask_session["email_verified"] = False

    admin_api = client.get("/api/admin/users")
    chat_list = client.get("/api/chat/sessions")
    chat_data = client.get("/api/chat/get?session_id=someone@example.com")
    chat_send = client.post(
        "/api/chat/send",
        json={"session_id": "someone@example.com", "message": "unauthorized", "sender": "admin"},
    )

    assert admin_api.status_code == 403
    assert chat_list.status_code == 403
    assert chat_data.status_code == 403
    assert chat_send.status_code == 403


def test_chat_messages_are_persisted_when_database_is_ready(client, monkeypatch):
    import app as app_module

    saved = {}
    with client.session_transaction() as flask_session:
        flask_session["email"] = "user@example.com"
        flask_session["email_verified"] = True
        flask_session["chat_token"] = "private-chat-token"
    monkeypatch.setattr(app_module, "_db_ready", True)
    monkeypatch.setattr(
        "app.db.add_support_messages",
        lambda session_id, messages: saved.update({"session_id": session_id, "messages": messages}),
    )
    monkeypatch.setattr("app.db.get_support_messages", lambda session_id: saved["messages"])

    response = client.post(
        "/api/chat/send",
        json={"session_id": "private-chat-token", "message": "Please help"},
    )

    assert response.status_code == 200
    assert saved["session_id"] == "private-chat-token"
    assert saved["messages"][0]["text"] == "Please help"


def test_admin_chat_sessions_load_from_database_when_ready(client, monkeypatch):
    import app as app_module

    with client.session_transaction() as flask_session:
        flask_session["email"] = ADMIN_EMAIL
        flask_session["email_verified"] = True
    monkeypatch.setattr(app_module, "_db_ready", True)
    monkeypatch.setattr(
        "app.db.list_support_sessions",
        lambda: [{"session_id": "customer@example.com", "last_msg": "Hello"}],
    )

    response = client.get("/api/chat/sessions")

    assert response.status_code == 200
    assert response.get_json()["sessions"][0]["session_id"] == "customer@example.com"


def test_admin_chat_history_loads_from_database_when_ready(client, monkeypatch):
    import app as app_module

    with client.session_transaction() as flask_session:
        flask_session["email"] = ADMIN_EMAIL
        flask_session["email_verified"] = True
    monkeypatch.setattr(app_module, "_db_ready", True)
    monkeypatch.setattr(
        "app.db.get_support_messages",
        lambda session_id: [{"sender": "user", "text": "Persisted message", "image": None}],
    )

    response = client.get("/api/chat/get?session_id=customer@example.com")

    assert response.status_code == 200
    assert response.get_json()["messages"][0]["text"] == "Persisted message"


def test_transaction_history_uses_text_nodes_for_untrusted_fields():
    from pathlib import Path

    template = (Path(app.root_path) / "templates" / "index.html").read_text(encoding="utf-8")
    assert "row.innerHTML" not in template
    assert "detailsCell.textContent = String(tx.details || '—')" in template
