"""Administrator audit log endpoint and financial-action coverage."""

import pytest

from app import ADMIN_EMAIL, app


@pytest.fixture()
def client():
    app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
    with app.test_client() as test_client:
        yield test_client


def login(client, email):
    with client.session_transaction() as session:
        session["email"] = email
        session["email_verified"] = True


def test_audit_log_requires_admin(client):
    login(client, "user@example.com")
    response = client.get("/api/admin/audit-log")
    assert response.status_code == 403


def test_admin_can_read_audit_log(client, monkeypatch):
    login(client, ADMIN_EMAIL)
    events = [{
        "id": 5,
        "actor": ADMIN_EMAIL,
        "action": "deposit.confirm",
        "target": "12",
        "details": {"username": "user@example.com", "amount": 25},
        "created_at": "2026-12-16T10:00:00+00:00",
    }]
    seen = {}
    def fake_list(limit=100):
        seen["limit"] = limit
        return events

    monkeypatch.setattr("database.list_admin_audit_actions", fake_list)
    response = client.get("/api/admin/audit-log?limit=25")
    assert response.status_code == 200
    assert response.get_json()["events"] == events
    assert seen["limit"] == 25


def test_successful_deposit_confirmation_is_audited(client, monkeypatch):
    login(client, ADMIN_EMAIL)
    monkeypatch.setattr(
        "ledger.confirm_deposit",
        lambda *args, **kwargs: {
            "outcome": "confirmed",
            "deposit": {"id": 12, "username": "user@example.com", "amount": 25, "status": "confirmed"},
        },
    )
    recorded = {}
    monkeypatch.setattr(
        "database.record_admin_action",
        lambda actor, action, target=None, details=None: recorded.update(
            actor=actor, action=action, target=target, details=details
        ),
    )
    response = client.post("/api/admin/deposits/12/confirm", json={})
    assert response.status_code == 200
    assert recorded["actor"] == ADMIN_EMAIL
    assert recorded["action"] == "deposit.confirm"
    assert recorded["target"] == 12
    assert recorded["details"]["amount"] == 25
