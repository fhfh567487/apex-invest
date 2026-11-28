"""Unit tests for investment calculations; no database or network required."""

from datetime import datetime, timedelta

import pytest

from investments import InvestmentDeposit


@pytest.mark.parametrize(
    ("plan", "days", "daily_pct"),
    [
        ("Novice", 1, 0.12),
        ("Pro", 10, 0.25),
        ("Master", 30, 0.15),
    ],
)
def test_supported_tariffs_have_expected_terms(plan, days, daily_pct):
    deposit = InvestmentDeposit(plan, 1000)

    assert deposit.total_days == days
    assert deposit.daily_pct == daily_pct
    assert deposit.daily_profit == pytest.approx(1000 * daily_pct)
    assert deposit.config["days"] == days


def test_unknown_tariff_is_rejected():
    with pytest.raises(ValueError, match="не найден"):
        InvestmentDeposit("Unknown", 100)


def test_accrual_is_idempotent_and_returns_principal_at_maturity():
    deposit = InvestmentDeposit("Novice", 100)
    deposit.start_time = datetime.now() - timedelta(days=1, minutes=1)

    balance, profit = deposit.process_accrual(50, 10)

    assert balance == pytest.approx(162)  # 50 + 12 daily profit + 100 principal
    assert profit == pytest.approx(22)
    assert deposit.days_paid == 1
    assert deposit.is_completed is True

    # A second scheduler run must not pay the deposit twice.
    balance_again, profit_again = deposit.process_accrual(balance, profit)
    assert balance_again == pytest.approx(162)
    assert profit_again == pytest.approx(22)


def test_remaining_time_reports_paid_after_completion_time():
    deposit = InvestmentDeposit("Pro", 100)
    deposit.end_time = datetime.now() - timedelta(seconds=1)

    assert deposit.get_formatted_remaining_time() == "Выплачено"
