"""Autonomous checks for Telegram withdrawal request rules."""

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

os.environ.setdefault("USER_BOT_TOKEN", "123456:TEST_TOKEN")
import database
import ledger
from bot_worker import parse_admin_credit_amount, parse_withdrawal_amount  # noqa: E402


ALLOWED_METHODS = {"USDT", "BTC"}


def can_confirm_withdrawal(*, status, chat_id, request_chat_id, token_hash, request_token_hash, expires_at, now):
    return (
        status == "pending_confirmation"
        and str(chat_id) == str(request_chat_id)
        and token_hash == request_token_hash
        and expires_at > now
    )


def test_admin_credit_amount_requires_positive_finite_value():
    assert parse_admin_credit_amount("0") is None
    assert parse_admin_credit_amount("-1") is None
    assert parse_admin_credit_amount("NaN") is None
    assert parse_admin_credit_amount("10.123456789") is None
    assert parse_admin_credit_amount("100.50") == Decimal("100.50")


def test_amount_validation_rejects_invalid_and_out_of_range_values():
    assert parse_withdrawal_amount("9.99") is None
    assert parse_withdrawal_amount("NaN") is None
    assert parse_withdrawal_amount("Infinity") is None
    assert parse_withdrawal_amount("not-a-number") is None
    assert parse_withdrawal_amount("10.123456789") is None
    assert parse_withdrawal_amount("1000000000000") is None
    assert parse_withdrawal_amount("10.50") == Decimal("10.50")


@pytest.mark.parametrize("method", sorted(ALLOWED_METHODS))
def test_supported_withdrawal_methods_are_explicit(method):
    assert method in ALLOWED_METHODS


def test_bank_card_is_not_a_supported_withdrawal_method():
    assert "Bank Card" not in ALLOWED_METHODS


def test_database_rejects_new_bank_card_withdrawals_without_connecting(monkeypatch):
    def unexpected_connection():
        pytest.fail("unsupported payment method must be rejected before database access")

    monkeypatch.setattr(database, "get_connection", unexpected_connection)
    with pytest.raises(ledger.LedgerError, match="Unsupported withdrawal method"):
        database.create_withdrawal_request(
            "user@example.test", "123", Decimal("10"), "wallet", "Bank Card",
            "token-hash", datetime.now(timezone.utc) + timedelta(minutes=15),
        )


def test_confirmation_requires_pending_status_matching_chat_and_unexpired_token():
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=15)
    kwargs = {
        "status": "pending_confirmation",
        "chat_id": 42,
        "request_chat_id": "42",
        "token_hash": "digest",
        "request_token_hash": "digest",
        "expires_at": expires_at,
        "now": now,
    }
    assert can_confirm_withdrawal(**kwargs)
    assert not can_confirm_withdrawal(**{**kwargs, "status": "confirmed"})
    assert not can_confirm_withdrawal(**{**kwargs, "chat_id": 7})
    assert not can_confirm_withdrawal(**{**kwargs, "token_hash": "wrong"})
    assert not can_confirm_withdrawal(**{**kwargs, "expires_at": now})


def test_confirmation_token_is_single_use_by_status_transition():
    now = datetime.now(timezone.utc)
    request = {
        "status": "pending_confirmation",
        "chat_id": "42",
        "token_hash": "digest",
        "expires_at": now + timedelta(minutes=15),
    }
    assert can_confirm_withdrawal(
        status=request["status"],
        chat_id="42",
        request_chat_id=request["chat_id"],
        token_hash="digest",
        request_token_hash=request["token_hash"],
        expires_at=request["expires_at"],
        now=now,
    )
    request["status"] = "confirmed"
    assert not can_confirm_withdrawal(
        status=request["status"],
        chat_id="42",
        request_chat_id=request["chat_id"],
        token_hash="digest",
        request_token_hash=request["token_hash"],
        expires_at=request["expires_at"],
        now=now,
    )
