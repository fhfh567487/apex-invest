"""Deposit flow tests: nothing is credited without a server-side confirmation."""

from decimal import Decimal

import pytest

import ledger
from app import ADMIN_EMAIL, app


@pytest.fixture()
def client():
    app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
    with app.test_client() as test_client:
        yield test_client


def login(client, email="user@example.com", verified=True):
    with client.session_transaction() as session:
        session["email"] = email
        session["email_verified"] = verified


# --- amount validation -------------------------------------------------------


@pytest.mark.parametrize("value", ["10", 10, "10.5", "999999999999.99999999"])
def test_parse_amount_accepts_valid_values(value):
    assert ledger.parse_amount(value, minimum=Decimal("10")) > 0


@pytest.mark.parametrize(
    "value",
    ["", "abc", "0", "-5", None, True, "9.99", "1e400", "10.123456789", float("nan")],
)
def test_parse_amount_rejects_invalid_values(value):
    with pytest.raises(ledger.InvalidAmount):
        ledger.parse_amount(value, minimum=Decimal("10"))


def test_parse_amount_enforces_maximum():
    with pytest.raises(ledger.InvalidAmount):
        ledger.parse_amount("1000000000000", maximum=ledger.MAX_AMOUNT)


# --- deposit creation --------------------------------------------------------


def test_deposit_requires_login(client):
    response = client.post("/api/deposits", json={"amount": 50, "method": "USDT TRC20"})
    assert response.status_code == 401


def test_unverified_session_cannot_create_deposit(client):
    login(client, verified=False)
    response = client.post("/api/deposits", json={"amount": 50, "method": "USDT TRC20"})
    assert response.status_code == 403
    assert response.get_json()["code"] == "email_not_verified"


def test_unknown_method_is_rejected(client):
    login(client)
    response = client.post("/api/deposits", json={"amount": 50, "method": "PayPal"})
    assert response.status_code == 400


def test_bank_card_is_not_an_allowed_deposit_method(client):
    login(client)
    response = client.post("/api/deposits", json={"amount": 50, "method": "Bank Card"})
    assert response.status_code == 400


def test_method_without_configured_details_is_rejected(client, monkeypatch):
    login(client)
    monkeypatch.delenv("DEPOSIT_USDT_TRC20", raising=False)
    response = client.post("/api/deposits", json={"amount": 50, "method": "USDT TRC20"})
    assert response.status_code == 503


def test_deposit_is_created_as_pending(client, monkeypatch):
    login(client)
    monkeypatch.setenv("DEPOSIT_USDT_TRC20", "TNtestAddressForUnitTests")
    captured = {}

    def fake_create(username, amount, method, plan=None):
        captured.update({"username": username, "amount": amount, "method": method, "plan": plan})
        return {
            "id": 7,
            "username": username,
            "amount": float(Decimal(str(amount))),
            "method": method,
            "plan": plan,
            "status": "pending",
            "created_at": "2026-11-30T10:00:00+00:00",
        }

    monkeypatch.setattr("ledger.create_deposit", fake_create)
    response = client.post(
        "/api/deposits", json={"amount": "250.50", "method": "USDT TRC20", "plan": "Pro"}
    )

    assert response.status_code == 201
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["deposit"]["status"] == "pending"
    # Amount parsing lives in the ledger, so the route hands over the raw value.
    assert captured["amount"] == "250.50"
    assert ledger.parse_amount(captured["amount"], minimum=ledger.MIN_DEPOSIT) == Decimal("250.50")
    assert captured["plan"] == "Pro"
    # The response must not claim that money was credited.
    assert "баланс" not in payload["message"].lower()


def test_invalid_amount_returns_400(client, monkeypatch):
    login(client)
    monkeypatch.setenv("DEPOSIT_USDT_TRC20", "TNtestAddressForUnitTests")

    def fail(*args, **kwargs):
        raise ledger.InvalidAmount("Amount must be at least 10")

    monkeypatch.setattr("ledger.create_deposit", fail)
    response = client.post("/api/deposits", json={"amount": 1, "method": "USDT TRC20"})
    assert response.status_code == 400


def test_unknown_plan_is_rejected(client, monkeypatch):
    login(client)
    monkeypatch.setenv("DEPOSIT_USDT_TRC20", "TNtestAddressForUnitTests")
    response = client.post(
        "/api/deposits", json={"amount": 50, "method": "USDT TRC20", "plan": "Turbo"}
    )
    assert response.status_code == 400


# --- administrator confirmation ---------------------------------------------


def test_confirm_requires_admin(client):
    login(client)
    response = client.post("/api/admin/deposits/1/confirm", json={})
    assert response.status_code == 403


def test_admin_can_confirm_pending_deposit(client, monkeypatch):
    login(client, email=ADMIN_EMAIL)
    seen = {}

    def fake_confirm(deposit_id, reviewed_by, note=None):
        seen.update({"id": deposit_id, "by": reviewed_by})
        return {"outcome": "confirmed", "deposit": {"id": deposit_id, "status": "confirmed"}}

    monkeypatch.setattr("ledger.confirm_deposit", fake_confirm)
    response = client.post("/api/admin/deposits/12/confirm", json={"note": "tx 0xabc"})

    assert response.status_code == 200
    assert response.get_json()["outcome"] == "confirmed"
    assert seen == {"id": 12, "by": ADMIN_EMAIL}


def test_second_confirmation_is_reported_not_reapplied(client, monkeypatch):
    login(client, email=ADMIN_EMAIL)
    monkeypatch.setattr(
        "ledger.confirm_deposit", lambda *args, **kwargs: {"outcome": "already_confirmed"}
    )
    response = client.post("/api/admin/deposits/12/confirm", json={})
    assert response.status_code == 200
    assert response.get_json()["outcome"] == "already_confirmed"


def test_confirm_unknown_deposit_returns_404(client, monkeypatch):
    login(client, email=ADMIN_EMAIL)
    monkeypatch.setattr("ledger.confirm_deposit", lambda *args, **kwargs: {"outcome": "not_found"})
    response = client.post("/api/admin/deposits/999/confirm", json={})
    assert response.status_code == 404


def test_reject_marks_deposit_rejected(client, monkeypatch):
    login(client, email=ADMIN_EMAIL)
    monkeypatch.setattr(
        "ledger.reject_deposit",
        lambda *args, **kwargs: {"outcome": "rejected", "deposit": {"id": 3, "status": "rejected"}},
    )
    response = client.post("/api/admin/deposits/3/reject", json={"note": "no transfer"})
    assert response.status_code == 200
    assert response.get_json()["outcome"] == "rejected"


# --- withdrawal settlement ---------------------------------------------------


def test_mark_withdrawal_paid_requires_admin(client):
    login(client)
    response = client.post("/api/admin/withdrawals/5/paid")
    assert response.status_code == 403


def test_mark_withdrawal_paid_returns_settlement(client, monkeypatch):
    login(client, email=ADMIN_EMAIL)
    monkeypatch.setattr(
        "database.mark_withdrawal_paid",
        lambda request_id: {
            "outcome": "paid",
            "request": {"id": request_id, "status": "paid", "balance": 90.0},
        },
    )
    response = client.post("/api/admin/withdrawals/5/paid")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["outcome"] == "paid"
    assert payload["request"]["balance"] == 90.0
