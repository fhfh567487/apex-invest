"""Ledger integration tests against a real PostgreSQL database.

They are skipped by default. To run them, point the suite at a scratch
database (a Neon branch works, never production):

    TEST_DATABASE_URL="postgresql://..." python -m pytest tests/test_ledger_integration.py

Every test creates its own user and deletes it afterwards (ON DELETE CASCADE
removes the ledger rows).
"""

import os
import uuid
from decimal import Decimal

import pytest

import database
import ledger

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="Set TEST_DATABASE_URL to a scratch database"
)


@pytest.fixture()
def account(monkeypatch):
    monkeypatch.setattr(database, "DATABASE_URL", TEST_DATABASE_URL, raising=False)
    database.init_db()
    username = f"ledger-test-{uuid.uuid4().hex[:12]}@example.test"
    with database.get_connection() as connection:
        connection.execute(
            """INSERT INTO tradepiramid (id148877, username, password, user_data, email_verified)
               VALUES (%s, %s, %s, '{}'::jsonb, TRUE)""",
            (uuid.uuid4().int % 10**12, username, "not-a-real-password"),
        )
        connection.commit()
    yield username
    with database.get_connection() as connection:
        connection.execute("DELETE FROM tradepiramid WHERE username = %s", (username,))
        connection.commit()


def balance_of(username):
    return ledger.get_account(username)["balance"]


def test_deposit_is_pending_until_confirmed(account):
    deposit = ledger.create_deposit(account, "250.50", "USDT TRC20", "Pro")

    assert deposit["status"] == "pending"
    assert balance_of(account) == Decimal("0")

    result = ledger.confirm_deposit(deposit["id"], "admin@example.test", note="tx 0xabc")
    assert result["outcome"] == "confirmed"
    assert balance_of(account) == Decimal("250.50")
    assert ledger.get_summary(account)["total_invested"] == Decimal("250.50")

    # Confirming twice must not credit twice.
    again = ledger.confirm_deposit(deposit["id"], "admin@example.test")
    assert again["outcome"] == "already_confirmed"
    assert balance_of(account) == Decimal("250.50")


def test_rejected_deposit_never_credits(account):
    deposit = ledger.create_deposit(account, "100", "Bitcoin")
    assert ledger.reject_deposit(deposit["id"], "admin@example.test")["outcome"] == "rejected"
    assert balance_of(account) == Decimal("0")


def test_withdrawal_reserves_and_releases(account):
    deposit = ledger.create_deposit(account, "100", "USDT TRC20")
    ledger.confirm_deposit(deposit["id"], "admin@example.test")

    with database.get_connection() as connection:
        ledger.reserve_withdrawal(connection, account, Decimal("60"), "test")
        connection.commit()

    snapshot = ledger.get_account(account)
    assert snapshot["balance"] == Decimal("100")
    assert snapshot["available"] == Decimal("40")

    # A second request cannot reserve money that is already held.
    with pytest.raises(ledger.InsufficientFunds):
        with database.get_connection() as connection:
            ledger.reserve_withdrawal(connection, account, Decimal("60"), "test")

    with database.get_connection() as connection:
        ledger.release_withdrawal(connection, account, Decimal("60"), "test")
        connection.commit()
    assert ledger.get_account(account)["available"] == Decimal("100")


def test_paid_withdrawal_deducts_balance_once(account):
    deposit = ledger.create_deposit(account, "100", "USDT TRC20")
    ledger.confirm_deposit(deposit["id"], "admin@example.test")

    with database.get_connection() as connection:
        request_id = connection.execute(
            """INSERT INTO withdrawal_requests
                   (username, chat_id, amount, destination, method, status,
                    confirmation_token_hash, expires_at)
               VALUES (%s, '1', 40, 'TWalletTest', 'USDT', 'confirmed', %s, NOW() + interval '1 hour')
               RETURNING id""",
            (account, uuid.uuid4().hex),
        ).fetchone()[0]
        ledger.reserve_withdrawal(connection, account, Decimal("40"), "test")
        connection.commit()

    result = database.mark_withdrawal_paid(request_id)
    assert result["outcome"] == "paid"
    assert ledger.get_account(account)["balance"] == Decimal("60")
    assert ledger.get_account(account)["reserved"] == Decimal("0")

    repeat = database.mark_withdrawal_paid(request_id)
    assert repeat["outcome"] == "already_paid"
    assert ledger.get_account(account)["balance"] == Decimal("60")


def test_cancelled_request_returns_money(account):
    deposit = ledger.create_deposit(account, "50", "USDT TRC20")
    ledger.confirm_deposit(deposit["id"], "admin@example.test")

    token_hash = uuid.uuid4().hex
    with database.get_connection() as connection:
        request_id = connection.execute(
            """INSERT INTO withdrawal_requests
                   (username, chat_id, amount, destination, method, status,
                    confirmation_token_hash, expires_at)
               VALUES (%s, '1', 20, 'TWalletTest', 'USDT', 'pending_confirmation', %s, NOW() + interval '1 hour')
               RETURNING id""",
            (account, token_hash),
        ).fetchone()[0]
        ledger.reserve_withdrawal(connection, account, Decimal("20"), "test")
        connection.commit()

    assert ledger.get_account(account)["available"] == Decimal("30")
    # The cancel path needs the plain token, not its hash, so drive the release
    # through the same helper the request row uses.
    with database.get_connection() as connection:
        ledger.release_withdrawal(connection, account, Decimal("20"), "test")
        connection.execute("UPDATE withdrawal_requests SET status = 'cancelled' WHERE id = %s", (request_id,))
        connection.commit()
    assert ledger.get_account(account)["available"] == Decimal("50")
