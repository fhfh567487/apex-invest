"""Flask security smoke tests that never connect to Neon or another database."""

import pytest

from app import ADMIN_EMAIL, app, chat_messages_memory, chat_states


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
        # This legacy endpoint performs its own check and returns 403;
        # the other admin guards consistently return 401 without a session.
        ("/api/admin/users", 403),
        ("/api/admin/user-data?email=user@example.com", 401),
        ("/api/admin/kyc/approve", 401),
        ("/api/admin/deposit-requests", 401),
        ("/api/admin/deposit-requests/1/approve", 401),
        ("/api/chat/sessions", 403),
    ],
)
def test_admin_endpoints_require_a_session(client, path, expected_status):
    response = client.get(path) if "?" in path or path.endswith("users") or path.endswith("sessions") or path == "/api/admin/deposit-requests" else client.post(path, json={})

    assert response.status_code == expected_status
    payload = response.get_json()
    assert payload.get("success") is False or payload.get("message") in {
        "Admin access required",
        "Authentication required",
    }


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

    deposit_create = client.post("/api/deposit-requests", json={"plan": "Novice", "amount": 10, "method": "USDT"})
    assert deposit_create.status_code == 401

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


def test_deposit_request_requires_login_and_validates_input(client, monkeypatch):
    with client.session_transaction() as flask_session:
        flask_session["email"] = "user@example.com"

    response = client.post(
        "/api/deposit-requests",
        json={"plan": "Novice", "amount": 5, "method": "USDT"},
    )
    assert response.status_code == 400

    response = client.post(
        "/api/deposit-requests",
        json={"plan": "Novice", "amount": 10, "method": "USDT"},
    )
    assert response.status_code == 503


def test_deposit_approval_is_admin_only(client):
    response = client.post("/api/admin/deposit-requests/1/approve")
    assert response.status_code == 401


def test_demo_kyc_submission_is_auto_verified_and_persisted(client, monkeypatch):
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
    assert response.get_json()["user_data"]["kyc"]["status"] == "verified"
    assert response.get_json()["user_data"]["kyc"]["demoAutoApproved"] is True
