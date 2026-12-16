"""Administrator provisioning: no public path may create an admin account."""

import pytest

import seed_admin
from app import ADMIN_EMAIL, app


@pytest.fixture()
def client():
    app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
    with app.test_client() as test_client:
        yield test_client


def test_registration_on_admin_address_is_refused(client, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("create_user must not run for the admin address")

    monkeypatch.setattr("database.create_user", forbidden)

    response = client.post(
        "/api/auth/register",
        json={"email": ADMIN_EMAIL, "password": "long-enough-password"},
    )

    assert response.status_code == 403
    payload = response.get_json()
    assert payload["code"] == "admin_registration_blocked"
    assert payload["success"] is False


def test_admin_address_is_case_insensitive(client):
    response = client.post(
        "/api/auth/register",
        json={"email": ADMIN_EMAIL.upper(), "password": "long-enough-password"},
    )
    assert response.status_code == 403


def test_empty_admin_email_disables_admin_access(client, monkeypatch):
    monkeypatch.setattr("app.ADMIN_EMAIL", "")
    with client.session_transaction() as session:
        session["email"] = "user@example.com"
        session["email_verified"] = True

    response = client.get("/api/admin/deposits?status=pending")
    assert response.status_code == 403
    # Empty ADMIN_EMAIL must not make every account an admin.
    with client.session_transaction() as session:
        assert session["email"] != app.config.get("ADMIN_EMAIL", "")


# --- seed_admin script -------------------------------------------------------


def test_seed_requires_admin_email(monkeypatch, capsys):
    monkeypatch.delenv("ADMIN_EMAIL", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    assert seed_admin.main() == 1
    assert "ADMIN_EMAIL" in capsys.readouterr().err


def test_seed_rejects_short_password(monkeypatch, capsys):
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.test")
    monkeypatch.setenv("ADMIN_PASSWORD", "short")

    assert seed_admin.main() == 1
    assert "at least" in capsys.readouterr().err


def test_seed_creates_verified_admin(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.test")
    monkeypatch.setenv("ADMIN_PASSWORD", "a-long-enough-password")
    calls = {}

    monkeypatch.setattr(seed_admin.db, "init_db", lambda: None)
    monkeypatch.setattr(seed_admin.db, "get_user_auth_record", lambda email: [])
    monkeypatch.setattr(
        seed_admin.db,
        "create_user",
        lambda email, password, user_data, email_verified=False: calls.update(
            {"email": email, "verified": email_verified, "hash": password}
        ) or (email,),
    )
    monkeypatch.setattr(seed_admin.db, "mark_email_verified", lambda email: (email,))

    assert seed_admin.main() == 0
    assert calls["email"] == "admin@example.test"
    assert calls["verified"] is True
    # The stored value must be a hash, never the plain password.
    assert calls["hash"] != "a-long-enough-password"
    assert calls["hash"].startswith(("scrypt:", "pbkdf2:"))


def test_seed_rotates_password_for_existing_admin(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.test")
    monkeypatch.setenv("ADMIN_PASSWORD", "another-long-password")
    seen = {}

    monkeypatch.setattr(seed_admin.db, "init_db", lambda: None)
    monkeypatch.setattr(seed_admin.db, "get_user_auth_record", lambda email: [(email, "x", {}, True)])
    monkeypatch.setattr(seed_admin.db, "update_password", lambda email, pw: seen.update({"email": email, "pw": pw}))
    monkeypatch.setattr(seed_admin.db, "mark_email_verified", lambda email: (email,))

    assert seed_admin.main() == 0
    assert seen["email"] == "admin@example.test"
    assert seen["pw"].startswith(("scrypt:", "pbkdf2:"))


def test_admin_panel_is_available_only_to_configured_admin(client, monkeypatch):
    with client.session_transaction() as session:
        session["email"] = "ordinary@example.test"
        session["email_verified"] = True

    denied = client.get("/admin")
    assert denied.status_code == 403

    with client.session_transaction() as session:
        session["email"] = ADMIN_EMAIL
        session["email_verified"] = True

    allowed = client.get("/admin")
    assert allowed.status_code == 200
    assert "Apex Admin" in allowed.get_data(as_text=True)
    assert "workers.dev" not in allowed.get_data(as_text=True)
