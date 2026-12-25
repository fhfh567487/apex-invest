"""Server-side money accounting for Apex Invest.

The ledger is the single source of truth for balances:

- ``accounts`` keeps the current balance and the part of it reserved for
  withdrawals that are waiting for confirmation (``balance - reserved`` is
  what the user can still spend).
- ``ledger_entries`` is append-only. Every balance change writes one entry in
  the same transaction, with ``balance_after`` and a unique
  ``idempotency_key`` for operations that must never be applied twice
  (deposit confirmation, withdrawal settlement).
- ``deposits`` stores user requests. A request is credited only after an
  administrator confirms that the transfer really arrived; nothing is
  credited from the browser.

All money is handled as :class:`decimal.Decimal` and stored as NUMERIC(20, 8).
"""

import os
from decimal import Decimal, InvalidOperation

import database as db

MAX_AMOUNT = Decimal("999999999999.99999999")
MIN_DEPOSIT = Decimal(os.getenv("DEPOSIT_MIN_AMOUNT", "10") or "10")
MIN_WITHDRAWAL = Decimal("10")

DEPOSIT_METHODS = ("USDT TRC20", "Bitcoin", "Ethereum")

DEPOSIT_STATUSES = ("pending", "confirmed", "rejected", "cancelled")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    username TEXT PRIMARY KEY REFERENCES tradepiramid(username) ON DELETE CASCADE,
    balance NUMERIC(20, 8) NOT NULL DEFAULT 0 CHECK (balance >= 0),
    reserved NUMERIC(20, 8) NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT accounts_reserved_within_balance CHECK (reserved <= balance)
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id BIGSERIAL PRIMARY KEY,
    username TEXT NOT NULL REFERENCES tradepiramid(username) ON DELETE CASCADE,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('deposit', 'withdrawal', 'withdrawal_release', 'profit', 'adjustment')),
    amount NUMERIC(20, 8) NOT NULL,
    balance_after NUMERIC(20, 8) NOT NULL,
    reference TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ledger_entries_user_idx ON ledger_entries (username, id DESC);

CREATE TABLE IF NOT EXISTS deposits (
    id BIGSERIAL PRIMARY KEY,
    username TEXT NOT NULL REFERENCES tradepiramid(username) ON DELETE CASCADE,
    amount NUMERIC(20, 8) NOT NULL CHECK (amount > 0),
    method TEXT NOT NULL,
    plan TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed', 'rejected', 'cancelled')),
    note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    reviewed_at TIMESTAMPTZ,
    reviewed_by TEXT
);
CREATE INDEX IF NOT EXISTS deposits_user_idx ON deposits (username, id DESC);
CREATE INDEX IF NOT EXISTS deposits_status_idx ON deposits (status, id DESC);

-- Legacy rows stored the balance inside the user JSON document. Copy the
-- numeric ones once so existing accounts keep their money.
INSERT INTO accounts (username, balance)
SELECT t.username, GREATEST((t.user_data ->> 'balance')::numeric, 0)
FROM tradepiramid t
WHERE (t.user_data ->> 'balance') ~ '^[0-9]+(\\.[0-9]+)?$'
  AND (t.user_data ->> 'balance')::numeric <= 999999999999.99999999
ON CONFLICT (username) DO NOTHING;
"""


class LedgerError(Exception):
    """Base class for expected ledger failures."""


class InvalidAmount(LedgerError):
    """The requested amount is not a valid money value."""


class InsufficientFunds(LedgerError):
    """The account cannot cover the requested reservation."""


def parse_amount(value, minimum=None, maximum=MAX_AMOUNT):
    """Return a validated Decimal amount or raise :class:`InvalidAmount`."""
    if isinstance(value, bool):
        raise InvalidAmount("Amount must be a number")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        raise InvalidAmount("Amount must be a number")
    if not amount.is_finite() or amount <= 0:
        raise InvalidAmount("Amount must be positive")
    if maximum is not None and amount > maximum:
        raise InvalidAmount("Amount is too large")
    if amount.as_tuple().exponent < -8:
        raise InvalidAmount("Amount has more than 8 decimal places")
    if minimum is not None and amount < minimum:
        raise InvalidAmount(f"Amount must be at least {minimum}")
    return amount


def init_schema():
    """Create ledger tables and backfill accounts. Safe to run on every boot."""
    with db.get_connection() as connection:
        connection.execute(SCHEMA_SQL)
        connection.commit()


def ensure_account(connection, username):
    username = (username or "").strip().lower()
    connection.execute(
        """INSERT INTO accounts (username, balance)
           SELECT username, 0 FROM tradepiramid WHERE username = %s
           ON CONFLICT (username) DO NOTHING""",
        (username,),
    )
    return username


def _write_entry(connection, username, entry_type, amount, balance_after, reference=None, idempotency_key=None):
    connection.execute(
        """INSERT INTO ledger_entries
               (username, entry_type, amount, balance_after, reference, idempotency_key)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (idempotency_key) DO NOTHING""",
        (username, entry_type, amount, balance_after, reference, idempotency_key),
    )


def _applied(connection, idempotency_key):
    if not idempotency_key:
        return False
    return bool(
        connection.execute(
            "SELECT 1 FROM ledger_entries WHERE idempotency_key = %s LIMIT 1", (idempotency_key,)
        ).fetchone()
    )


def _credit(connection, username, amount, entry_type, reference=None, idempotency_key=None):
    """Add money to the balance. Returns the new balance."""
    username = ensure_account(connection, username)
    if _applied(connection, idempotency_key):
        row = connection.execute("SELECT balance FROM accounts WHERE username = %s", (username,)).fetchone()
        return row[0]
    row = connection.execute(
        """UPDATE accounts SET balance = balance + %s, updated_at = NOW()
           WHERE username = %s RETURNING balance""",
        (amount, username),
    ).fetchone()
    if not row:
        raise LedgerError("Account not found")
    _write_entry(connection, username, entry_type, amount, row[0], reference, idempotency_key)
    return row[0]


def get_account(username):
    """Current balance snapshot for one user."""
    username = (username or "").strip().lower()
    with db.get_connection() as connection:
        row = connection.execute(
            "SELECT balance, reserved FROM accounts WHERE username = %s LIMIT 1",
            (username,),
        ).fetchone()
    if not row:
        return {"balance": Decimal("0"), "reserved": Decimal("0"), "available": Decimal("0")}
    balance, reserved = Decimal(row[0]), Decimal(row[1])
    return {"balance": balance, "reserved": reserved, "available": balance - reserved}


def get_summary(username):
    """Balance, totals and the display transaction list for one user."""
    username = (username or "").strip().lower()
    with db.get_connection() as connection:
        account = connection.execute(
            "SELECT balance, reserved FROM accounts WHERE username = %s LIMIT 1",
            (username,),
        ).fetchone()
        profit = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM ledger_entries WHERE username = %s AND entry_type = 'profit'",
            (username,),
        ).fetchone()
        invested = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE username = %s AND status = 'confirmed'",
            (username,),
        ).fetchone()
        active = connection.execute(
            "SELECT COUNT(*) FROM deposits WHERE username = %s AND status = 'confirmed'",
            (username,),
        ).fetchone()
    balance, reserved = (Decimal(account[0]), Decimal(account[1])) if account else (Decimal("0"), Decimal("0"))
    return {
        "balance": balance,
        "reserved": reserved,
        "available": balance - reserved,
        "total_profit": Decimal(profit[0] or 0),
        "total_invested": Decimal(invested[0] or 0),
        "active_deposits": int(active[0] or 0),
    }


def create_deposit(username, amount, method, plan=None):
    """Create a pending deposit request. Nothing is credited here."""
    username = (username or "").strip().lower()
    money = parse_amount(amount, minimum=MIN_DEPOSIT)
    if method not in DEPOSIT_METHODS:
        raise LedgerError("Unsupported deposit method")
    with db.get_connection() as connection:
        ensure_account(connection, username)
        row = connection.execute(
            """INSERT INTO deposits (username, amount, method, plan, status)
               VALUES (%s, %s, %s, %s, 'pending')
               RETURNING id, username, amount, method, plan, status, created_at""",
            (username, money, method, (plan or "")[:32] or None),
        ).fetchone()
        connection.commit()
    return _deposit_dict(row)


def _deposit_dict(row):
    if not row:
        return None
    return {
        "id": int(row[0]),
        "username": row[1],
        "amount": float(Decimal(row[2])),
        "method": row[3],
        "plan": row[4],
        "status": row[5],
        "created_at": row[6].isoformat() if row[6] else None,
    }


def confirm_deposit(deposit_id, reviewed_by, note=None):
    """Credit a pending deposit exactly once.

    Returns ``{"outcome": "confirmed"|"already_confirmed"|"not_found", ...}``.
    """
    with db.get_connection() as connection:
        row = connection.execute(
            """UPDATE deposits
               SET status = 'confirmed', reviewed_at = NOW(), reviewed_by = %s, note = %s
               WHERE id = %s AND status = 'pending'
               RETURNING id, username, amount, method, plan, status, created_at""",
            ((reviewed_by or "")[:128], (note or "")[:512] or None, int(deposit_id)),
        ).fetchone()
        if row:
            deposit = _deposit_dict(row)
            balance = _credit(
                connection,
                deposit["username"],
                Decimal(str(deposit["amount"])),
                "deposit",
                reference=f"deposit:{deposit['id']}",
                idempotency_key=f"deposit:{deposit['id']}",
            )
            connection.commit()
            deposit["balance"] = float(Decimal(balance))
            return {"outcome": "confirmed", "deposit": deposit}

        existing = connection.execute(
            "SELECT status FROM deposits WHERE id = %s LIMIT 1", (int(deposit_id),)
        ).fetchone()
    if not existing:
        return {"outcome": "not_found"}
    return {"outcome": "already_" + str(existing[0]) if existing[0] != "pending" else "not_found"}


def reject_deposit(deposit_id, reviewed_by, note=None):
    with db.get_connection() as connection:
        row = connection.execute(
            """UPDATE deposits
               SET status = 'rejected', reviewed_at = NOW(), reviewed_by = %s, note = %s
               WHERE id = %s AND status = 'pending'
               RETURNING id, username, amount, method, plan, status, created_at""",
            ((reviewed_by or "")[:128], (note or "")[:512] or None, int(deposit_id)),
        ).fetchone()
        connection.commit()
    if row:
        return {"outcome": "rejected", "deposit": _deposit_dict(row)}
    with db.get_connection() as connection:
        existing = connection.execute("SELECT status FROM deposits WHERE id = %s LIMIT 1", (int(deposit_id),)).fetchone()
    if not existing:
        return {"outcome": "not_found"}
    return {"outcome": "already_" + str(existing[0])}


def list_deposits(username, limit=50, status=None):
    username = (username or "").strip().lower()
    sql = """SELECT id, username, amount, method, plan, status, created_at
             FROM deposits WHERE username = %s"""
    params = [username]
    if status in DEPOSIT_STATUSES:
        sql += " AND status = %s"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 50), 200)))
    with db.get_connection() as connection:
        rows = connection.execute(sql, tuple(params)).fetchall()
    return [_deposit_dict(row) for row in rows]


def list_deposits_for_status(status, limit=200):
    """Administrator view: every deposit in one status, newest first."""
    if status not in DEPOSIT_STATUSES:
        return []
    with db.get_connection() as connection:
        rows = connection.execute(
            """SELECT id, username, amount, method, plan, status, created_at
               FROM deposits WHERE status = %s ORDER BY id DESC LIMIT %s""",
            (status, max(1, min(int(limit or 200), 500))),
        ).fetchall()
    return [_deposit_dict(row) for row in rows]


def list_pending_deposits(limit=100):
    with db.get_connection() as connection:
        rows = connection.execute(
            """SELECT id, username, amount, method, plan, status, created_at
               FROM deposits WHERE status = 'pending'
               ORDER BY id ASC LIMIT %s""",
            (max(1, min(int(limit or 100), 500)),),
        ).fetchall()
    return [_deposit_dict(row) for row in rows]


def credit_adjustment(username, amount, reference="Admin manual credit"):
    """Administrator credit. Appended to the ledger like any other movement."""
    money = parse_amount(amount)
    with db.get_connection() as connection:
        balance = _credit(connection, username, money, "adjustment", reference=reference)
        connection.commit()
    return {"username": (username or "").strip().lower(), "amount": float(money), "balance": float(Decimal(balance))}


def reserve_withdrawal(connection, username, amount, reference=None):
    """Reserve money for a pending withdrawal inside an open transaction."""
    username = ensure_account(connection, username)
    row = connection.execute(
        """UPDATE accounts
           SET reserved = reserved + %s, updated_at = NOW()
           WHERE username = %s AND balance - reserved >= %s
           RETURNING balance, reserved""",
        (amount, username, amount),
    ).fetchone()
    if not row:
        raise InsufficientFunds("Not enough available balance")
    return {"balance": Decimal(row[0]), "reserved": Decimal(row[1])}


def release_withdrawal(connection, username, amount, reference=None):
    """Give a reservation back (cancelled or expired request)."""
    connection.execute(
        """UPDATE accounts
           SET reserved = GREATEST(reserved - %s, 0), updated_at = NOW()
           WHERE username = %s""",
        (amount, (username or "").strip().lower()),
    )


def settle_withdrawal(connection, username, amount, reference=None, idempotency_key=None):
    """Move reserved money out of the balance once the payout was made."""
    username = (username or "").strip().lower()
    if _applied(connection, idempotency_key):
        row = connection.execute("SELECT balance FROM accounts WHERE username = %s", (username,)).fetchone()
        return Decimal(row[0]) if row else Decimal("0")
    row = connection.execute(
        """UPDATE accounts
           SET balance = balance - %s, reserved = GREATEST(reserved - %s, 0), updated_at = NOW()
           WHERE username = %s AND balance >= %s
           RETURNING balance""",
        (amount, amount, username, amount),
    ).fetchone()
    if not row:
        raise InsufficientFunds("Not enough balance to settle the withdrawal")
    _write_entry(connection, username, "withdrawal", -amount, row[0], reference, idempotency_key)
    return Decimal(row[0])


def debit_demo_purchase(username, amount, reference, idempotency_key):
    """Charge an explicitly labelled demo purchase against available ledger funds."""
    username = (username or "").strip().lower()
    money = parse_amount(amount, maximum=Decimal("499"))
    if not idempotency_key or len(str(idempotency_key)) > 128:
        raise InvalidAmount("Invalid purchase request key")
    with db.get_connection() as connection:
        ensure_account(connection, username)
        if _applied(connection, idempotency_key):
            row = connection.execute(
                "SELECT balance FROM accounts WHERE username = %s", (username,)
            ).fetchone()
            return {"balance": Decimal(row[0]), "duplicate": True}
        row = connection.execute(
            """UPDATE accounts
               SET balance = balance - %s, updated_at = NOW()
               WHERE username = %s AND balance - reserved >= %s
               RETURNING balance""",
            (money, username, money),
        ).fetchone()
        if not row:
            raise InsufficientFunds("Not enough available balance")
        _write_entry(
            connection, username, "adjustment", -money, row[0],
            (reference or "DEMO_PURCHASE")[:256], str(idempotency_key),
        )
        connection.commit()
    return {"balance": Decimal(row[0]), "duplicate": False}


def get_transactions(username, limit=50):
    """Display-ready list built from real deposit and withdrawal rows."""
    username = (username or "").strip().lower()
    limit = max(1, min(int(limit or 50), 200))
    with db.get_connection() as connection:
        deposits = connection.execute(
            """SELECT id, amount, method, plan, status, created_at
               FROM deposits WHERE username = %s ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()
        withdrawals = connection.execute(
            """SELECT id, amount, method, status, created_at
               FROM withdrawal_requests WHERE username = %s ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()
        demo_purchases = connection.execute(
            """SELECT id, amount, reference, created_at
               FROM ledger_entries
               WHERE username = %s AND entry_type = 'adjustment'
                 AND reference LIKE 'DEMO_PURCHASE:%%'
               ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()

    status_labels = {
        "pending": "Pending",
        "confirmed": "Confirmed",
        "rejected": "Rejected",
        "cancelled": "Cancelled",
        "pending_confirmation": "Awaiting confirmation",
        "processing": "Processing",
        "paid": "Paid",
    }
    items = []
    for deposit_id, amount, method, plan, status, created_at in deposits:
        items.append({
            "id": f"deposit-{deposit_id}",
            "type": "DEPOSIT",
            "amount": float(Decimal(amount)),
            "method": method or "",
            "details": f"Deposit request #{deposit_id}" + (f" · {plan}" if plan else ""),
            "status": status_labels.get(status, status),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    for request_id, amount, method, status, created_at in withdrawals:
        items.append({
            "id": f"withdrawal-{request_id}",
            "type": "WITHDRAWAL",
            "amount": float(Decimal(amount)),
            "method": method or "",
            "details": f"Withdrawal request #{request_id}",
            "status": status_labels.get(status, status),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    for entry_id, amount, reference, created_at in demo_purchases:
        plan_name = str(reference or "DEMO_PURCHASE:Pro").split(":", 1)[-1]
        items.append({
            "id": f"demo-purchase-{entry_id}",
            "type": "PURCHASE",
            "amount": abs(float(Decimal(amount))),
            "method": "Demo balance",
            "details": f"{plan_name} plan · DEMO",
            "status": "Completed · DEMO",
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    items.sort(key=lambda item: item.get("createdAt") or "", reverse=True)
    return items[:limit]

class LedgerError(Exception):
    """Base class for expected ledger failures."""


class InvalidAmount(LedgerError):
    """The requested amount is not a valid money value."""


class InsufficientFunds(LedgerError):
    """The account cannot cover the requested reservation."""


def parse_amount(value, minimum=None, maximum=MAX_AMOUNT):
    """Return a validated Decimal amount or raise :class:`InvalidAmount`."""
    if isinstance(value, bool):
        raise InvalidAmount("Amount must be a number")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        raise InvalidAmount("Amount must be a number")
    if not amount.is_finite() or amount <= 0:
        raise InvalidAmount("Amount must be positive")
    if maximum is not None and amount > maximum:
        raise InvalidAmount("Amount is too large")
    if amount.as_tuple().exponent < -8:
        raise InvalidAmount("Amount has more than 8 decimal places")
    if minimum is not None and amount < minimum:
        raise InvalidAmount(f"Amount must be at least {minimum}")
    return amount


def init_schema():
    """Create ledger tables and backfill accounts. Safe to run on every boot."""
    with db.get_connection() as connection:
        connection.execute(SCHEMA_SQL)
        connection.commit()


def ensure_account(connection, username):
    username = (username or "").strip().lower()
    connection.execute(
        """INSERT INTO accounts (username, balance)
           SELECT username, 0 FROM tradepiramid WHERE username = %s
           ON CONFLICT (username) DO NOTHING""",
        (username,),
    )
    return username


def _write_entry(connection, username, entry_type, amount, balance_after, reference=None, idempotency_key=None):
    connection.execute(
        """INSERT INTO ledger_entries
               (username, entry_type, amount, balance_after, reference, idempotency_key)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (idempotency_key) DO NOTHING""",
        (username, entry_type, amount, balance_after, reference, idempotency_key),
    )


def _applied(connection, idempotency_key):
    if not idempotency_key:
        return False
    return bool(
        connection.execute(
            "SELECT 1 FROM ledger_entries WHERE idempotency_key = %s LIMIT 1", (idempotency_key,)
        ).fetchone()
    )


def _credit(connection, username, amount, entry_type, reference=None, idempotency_key=None):
    """Add money to the balance. Returns the new balance."""
    username = ensure_account(connection, username)
    if _applied(connection, idempotency_key):
        row = connection.execute("SELECT balance FROM accounts WHERE username = %s", (username,)).fetchone()
        return row[0]
    row = connection.execute(
        """UPDATE accounts SET balance = balance + %s, updated_at = NOW()
           WHERE username = %s RETURNING balance""",
        (amount, username),
    ).fetchone()
    if not row:
        raise LedgerError("Account not found")
    _write_entry(connection, username, entry_type, amount, row[0], reference, idempotency_key)
    return row[0]


def get_account(username):
    """Current balance snapshot for one user."""
    username = (username or "").strip().lower()
    with db.get_connection() as connection:
        row = connection.execute(
            "SELECT balance, reserved FROM accounts WHERE username = %s LIMIT 1",
            (username,),
        ).fetchone()
    if not row:
        return {"balance": Decimal("0"), "reserved": Decimal("0"), "available": Decimal("0")}
    balance, reserved = Decimal(row[0]), Decimal(row[1])
    return {"balance": balance, "reserved": reserved, "available": balance - reserved}


def get_summary(username):
    """Balance, totals and the display transaction list for one user."""
    username = (username or "").strip().lower()
    with db.get_connection() as connection:
        account = connection.execute(
            "SELECT balance, reserved FROM accounts WHERE username = %s LIMIT 1",
            (username,),
        ).fetchone()
        profit = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM ledger_entries WHERE username = %s AND entry_type = 'profit'",
            (username,),
        ).fetchone()
        invested = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE username = %s AND status = 'confirmed'",
            (username,),
        ).fetchone()
        active = connection.execute(
            "SELECT COUNT(*) FROM deposits WHERE username = %s AND status = 'confirmed'",
            (username,),
        ).fetchone()
    balance, reserved = (Decimal(account[0]), Decimal(account[1])) if account else (Decimal("0"), Decimal("0"))
    return {
        "balance": balance,
        "reserved": reserved,
        "available": balance - reserved,
        "total_profit": Decimal(profit[0] or 0),
        "total_invested": Decimal(invested[0] or 0),
        "active_deposits": int(active[0] or 0),
    }


def create_deposit(username, amount, method, plan=None):
    """Create a pending deposit request. Nothing is credited here."""
    username = (username or "").strip().lower()
    money = parse_amount(amount, minimum=MIN_DEPOSIT)
    if method not in DEPOSIT_METHODS:
        raise LedgerError("Unsupported deposit method")
    with db.get_connection() as connection:
        ensure_account(connection, username)
        row = connection.execute(
            """INSERT INTO deposits (username, amount, method, plan, status)
               VALUES (%s, %s, %s, %s, 'pending')
               RETURNING id, username, amount, method, plan, status, created_at""",
            (username, money, method, (plan or "")[:32] or None),
        ).fetchone()
        connection.commit()
    return _deposit_dict(row)


def _deposit_dict(row):
    if not row:
        return None
    return {
        "id": int(row[0]),
        "username": row[1],
        "amount": float(Decimal(row[2])),
        "method": row[3],
        "plan": row[4],
        "status": row[5],
        "created_at": row[6].isoformat() if row[6] else None,
    }


def confirm_deposit(deposit_id, reviewed_by, note=None):
    """Credit a pending deposit exactly once.

    Returns ``{"outcome": "confirmed"|"already_confirmed"|"not_found", ...}``.
    """
    with db.get_connection() as connection:
        row = connection.execute(
            """UPDATE deposits
               SET status = 'confirmed', reviewed_at = NOW(), reviewed_by = %s, note = %s
               WHERE id = %s AND status = 'pending'
               RETURNING id, username, amount, method, plan, status, created_at""",
            ((reviewed_by or "")[:128], (note or "")[:512] or None, int(deposit_id)),
        ).fetchone()
        if row:
            deposit = _deposit_dict(row)
            balance = _credit(
                connection,
                deposit["username"],
                Decimal(str(deposit["amount"])),
                "deposit",
                reference=f"deposit:{deposit['id']}",
                idempotency_key=f"deposit:{deposit['id']}",
            )
            connection.commit()
            deposit["balance"] = float(Decimal(balance))
            return {"outcome": "confirmed", "deposit": deposit}

        existing = connection.execute(
            "SELECT status FROM deposits WHERE id = %s LIMIT 1", (int(deposit_id),)
        ).fetchone()
    if not existing:
        return {"outcome": "not_found"}
    return {"outcome": "already_" + str(existing[0]) if existing[0] != "pending" else "not_found"}


def reject_deposit(deposit_id, reviewed_by, note=None):
    with db.get_connection() as connection:
        row = connection.execute(
            """UPDATE deposits
               SET status = 'rejected', reviewed_at = NOW(), reviewed_by = %s, note = %s
               WHERE id = %s AND status = 'pending'
               RETURNING id, username, amount, method, plan, status, created_at""",
            ((reviewed_by or "")[:128], (note or "")[:512] or None, int(deposit_id)),
        ).fetchone()
        connection.commit()
    if row:
        return {"outcome": "rejected", "deposit": _deposit_dict(row)}
    with db.get_connection() as connection:
        existing = connection.execute("SELECT status FROM deposits WHERE id = %s LIMIT 1", (int(deposit_id),)).fetchone()
    if not existing:
        return {"outcome": "not_found"}
    return {"outcome": "already_" + str(existing[0])}


def list_deposits(username, limit=50, status=None):
    username = (username or "").strip().lower()
    sql = """SELECT id, username, amount, method, plan, status, created_at
             FROM deposits WHERE username = %s"""
    params = [username]
    if status in DEPOSIT_STATUSES:
        sql += " AND status = %s"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 50), 200)))
    with db.get_connection() as connection:
        rows = connection.execute(sql, tuple(params)).fetchall()
    return [_deposit_dict(row) for row in rows]


def list_deposits_for_status(status, limit=200):
    """Administrator view: every deposit in one status, newest first."""
    if status not in DEPOSIT_STATUSES:
        return []
    with db.get_connection() as connection:
        rows = connection.execute(
            """SELECT id, username, amount, method, plan, status, created_at
               FROM deposits WHERE status = %s ORDER BY id DESC LIMIT %s""",
            (status, max(1, min(int(limit or 200), 500))),
        ).fetchall()
    return [_deposit_dict(row) for row in rows]


def list_pending_deposits(limit=100):
    with db.get_connection() as connection:
        rows = connection.execute(
            """SELECT id, username, amount, method, plan, status, created_at
               FROM deposits WHERE status = 'pending'
               ORDER BY id ASC LIMIT %s""",
            (max(1, min(int(limit or 100), 500)),),
        ).fetchall()
    return [_deposit_dict(row) for row in rows]


def credit_adjustment(username, amount, reference="Admin manual credit"):
    """Administrator credit. Appended to the ledger like any other movement."""
    money = parse_amount(amount)
    with db.get_connection() as connection:
        balance = _credit(connection, username, money, "adjustment", reference=reference)
        connection.commit()
    return {"username": (username or "").strip().lower(), "amount": float(money), "balance": float(Decimal(balance))}


def reserve_withdrawal(connection, username, amount, reference=None):
    """Reserve money for a pending withdrawal inside an open transaction."""
    username = ensure_account(connection, username)
    row = connection.execute(
        """UPDATE accounts
           SET reserved = reserved + %s, updated_at = NOW()
           WHERE username = %s AND balance - reserved >= %s
           RETURNING balance, reserved""",
        (amount, username, amount),
    ).fetchone()
    if not row:
        raise InsufficientFunds("Not enough available balance")
    return {"balance": Decimal(row[0]), "reserved": Decimal(row[1])}


def release_withdrawal(connection, username, amount, reference=None):
    """Give a reservation back (cancelled or expired request)."""
    connection.execute(
        """UPDATE accounts
           SET reserved = GREATEST(reserved - %s, 0), updated_at = NOW()
           WHERE username = %s""",
        (amount, (username or "").strip().lower()),
    )


def settle_withdrawal(connection, username, amount, reference=None, idempotency_key=None):
    """Move reserved money out of the balance once the payout was made."""
    username = (username or "").strip().lower()
    if _applied(connection, idempotency_key):
        row = connection.execute("SELECT balance FROM accounts WHERE username = %s", (username,)).fetchone()
        return Decimal(row[0]) if row else Decimal("0")
    row = connection.execute(
        """UPDATE accounts
           SET balance = balance - %s, reserved = GREATEST(reserved - %s, 0), updated_at = NOW()
           WHERE username = %s AND balance >= %s
           RETURNING balance""",
        (amount, amount, username, amount),
    ).fetchone()
    if not row:
        raise InsufficientFunds("Not enough balance to settle the withdrawal")
    _write_entry(connection, username, "withdrawal", -amount, row[0], reference, idempotency_key)
    return Decimal(row[0])


def debit_demo_purchase(username, amount, reference, idempotency_key):
    """Charge an explicitly labelled demo purchase against available ledger funds."""
    username = (username or "").strip().lower()
    money = parse_amount(amount, maximum=Decimal("499"))
    if not idempotency_key or len(str(idempotency_key)) > 128:
        raise InvalidAmount("Invalid purchase request key")
    with db.get_connection() as connection:
        ensure_account(connection, username)
        if _applied(connection, idempotency_key):
            row = connection.execute(
                "SELECT balance FROM accounts WHERE username = %s", (username,)
            ).fetchone()
            return {"balance": Decimal(row[0]), "duplicate": True}
        row = connection.execute(
            """UPDATE accounts
               SET balance = balance - %s, updated_at = NOW()
               WHERE username = %s AND balance - reserved >= %s
               RETURNING balance""",
            (money, username, money),
        ).fetchone()
        if not row:
            raise InsufficientFunds("Not enough available balance")
        _write_entry(
            connection, username, "adjustment", -money, row[0],
            (reference or "DEMO_PURCHASE")[:256], str(idempotency_key),
        )
        connection.commit()
    return {"balance": Decimal(row[0]), "duplicate": False}


def get_transactions(username, limit=50):
    """Display-ready list built from real deposit and withdrawal rows."""
    username = (username or "").strip().lower()
    limit = max(1, min(int(limit or 50), 200))
    with db.get_connection() as connection:
        deposits = connection.execute(
            """SELECT id, amount, method, plan, status, created_at
               FROM deposits WHERE username = %s ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()
        withdrawals = connection.execute(
            """SELECT id, amount, method, status, created_at
               FROM withdrawal_requests WHERE username = %s ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()
        demo_purchases = connection.execute(
            """SELECT id, amount, reference, created_at
               FROM ledger_entries
               WHERE username = %s AND entry_type = 'adjustment'
                 AND reference LIKE 'DEMO_PURCHASE:%%'
               ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()

    status_labels = {
        "pending": "Pending",
        "confirmed": "Confirmed",
        "rejected": "Rejected",
        "cancelled": "Cancelled",
        "pending_confirmation": "Awaiting confirmation",
        "processing": "Processing",
        "paid": "Paid",
    }
    items = []
    for deposit_id, amount, method, plan, status, created_at in deposits:
        items.append({
            "id": f"deposit-{deposit_id}",
            "type": "DEPOSIT",
            "amount": float(Decimal(amount)),
            "method": method or "",
            "details": f"Deposit request #{deposit_id}" + (f" · {plan}" if plan else ""),
            "status": status_labels.get(status, status),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    for request_id, amount, method, status, created_at in withdrawals:
        items.append({
            "id": f"withdrawal-{request_id}",
            "type": "WITHDRAWAL",
            "amount": float(Decimal(amount)),
            "method": method or "",
            "details": f"Withdrawal request #{request_id}",
            "status": status_labels.get(status, status),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    for entry_id, amount, reference, created_at in demo_purchases:
        plan_name = str(reference or "DEMO_PURCHASE:Pro").split(":", 1)[-1]
        items.append({
            "id": f"demo-purchase-{entry_id}",
            "type": "PURCHASE",
            "amount": abs(float(Decimal(amount))),
            "method": "Demo balance",
            "details": f"{plan_name} plan · DEMO",
            "status": "Completed · DEMO",
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    items.sort(key=lambda item: item.get("createdAt") or "", reverse=True)
    return items[:limit]

  AND (t.user_data ->> 'balance')::numeric <= 999999999999.99999999
ON CONFLICT (username) DO NOTHING;
"""


class LedgerError(Exception):
    """Base class for expected ledger failures."""


class InvalidAmount(LedgerError):
    """The requested amount is not a valid money value."""


class InsufficientFunds(LedgerError):
    """The account cannot cover the requested reservation."""


def parse_amount(value, minimum=None, maximum=MAX_AMOUNT):
    """Return a validated Decimal amount or raise :class:`InvalidAmount`."""
    if isinstance(value, bool):
        raise InvalidAmount("Amount must be a number")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        raise InvalidAmount("Amount must be a number")
    if not amount.is_finite() or amount <= 0:
        raise InvalidAmount("Amount must be positive")
    if maximum is not None and amount > maximum:
        raise InvalidAmount("Amount is too large")
    if amount.as_tuple().exponent < -8:
        raise InvalidAmount("Amount has more than 8 decimal places")
    if minimum is not None and amount < minimum:
        raise InvalidAmount(f"Amount must be at least {minimum}")
    return amount


def init_schema():
    """Create ledger tables and backfill accounts. Safe to run on every boot."""
    with db.get_connection() as connection:
        connection.execute(SCHEMA_SQL)
        connection.commit()


def ensure_account(connection, username):
    username = (username or "").strip().lower()
    connection.execute(
        """INSERT INTO accounts (username, balance)
           SELECT username, 0 FROM tradepiramid WHERE username = %s
           ON CONFLICT (username) DO NOTHING""",
        (username,),
    )
    return username


def _write_entry(connection, username, entry_type, amount, balance_after, reference=None, idempotency_key=None):
    connection.execute(
        """INSERT INTO ledger_entries
               (username, entry_type, amount, balance_after, reference, idempotency_key)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (idempotency_key) DO NOTHING""",
        (username, entry_type, amount, balance_after, reference, idempotency_key),
    )


def _applied(connection, idempotency_key):
    if not idempotency_key:
        return False
    return bool(
        connection.execute(
            "SELECT 1 FROM ledger_entries WHERE idempotency_key = %s LIMIT 1", (idempotency_key,)
        ).fetchone()
    )


def _credit(connection, username, amount, entry_type, reference=None, idempotency_key=None):
    """Add money to the balance. Returns the new balance."""
    username = ensure_account(connection, username)
    if _applied(connection, idempotency_key):
        row = connection.execute("SELECT balance FROM accounts WHERE username = %s", (username,)).fetchone()
        return row[0]
    row = connection.execute(
        """UPDATE accounts SET balance = balance + %s, updated_at = NOW()
           WHERE username = %s RETURNING balance""",
        (amount, username),
    ).fetchone()
    if not row:
        raise LedgerError("Account not found")
    _write_entry(connection, username, entry_type, amount, row[0], reference, idempotency_key)
    return row[0]


def get_account(username):
    """Current balance snapshot for one user."""
    username = (username or "").strip().lower()
    with db.get_connection() as connection:
        row = connection.execute(
            "SELECT balance, reserved FROM accounts WHERE username = %s LIMIT 1",
            (username,),
        ).fetchone()
    if not row:
        return {"balance": Decimal("0"), "reserved": Decimal("0"), "available": Decimal("0")}
    balance, reserved = Decimal(row[0]), Decimal(row[1])
    return {"balance": balance, "reserved": reserved, "available": balance - reserved}


def get_summary(username):
    """Balance, totals and the display transaction list for one user."""
    username = (username or "").strip().lower()
    with db.get_connection() as connection:
        account = connection.execute(
            "SELECT balance, reserved FROM accounts WHERE username = %s LIMIT 1",
            (username,),
        ).fetchone()
        profit = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM ledger_entries WHERE username = %s AND entry_type = 'profit'",
            (username,),
        ).fetchone()
        invested = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE username = %s AND status = 'confirmed'",
            (username,),
        ).fetchone()
        active = connection.execute(
            "SELECT COUNT(*) FROM deposits WHERE username = %s AND status = 'confirmed'",
            (username,),
        ).fetchone()
    balance, reserved = (Decimal(account[0]), Decimal(account[1])) if account else (Decimal("0"), Decimal("0"))
    return {
        "balance": balance,
        "reserved": reserved,
        "available": balance - reserved,
        "total_profit": Decimal(profit[0] or 0),
        "total_invested": Decimal(invested[0] or 0),
        "active_deposits": int(active[0] or 0),
    }


def create_deposit(username, amount, method, plan=None):
    """Create a pending deposit request. Nothing is credited here."""
    username = (username or "").strip().lower()
    money = parse_amount(amount, minimum=MIN_DEPOSIT)
    if method not in DEPOSIT_METHODS:
        raise LedgerError("Unsupported deposit method")
    with db.get_connection() as connection:
        ensure_account(connection, username)
        row = connection.execute(
            """INSERT INTO deposits (username, amount, method, plan, status)
               VALUES (%s, %s, %s, %s, 'pending')
               RETURNING id, username, amount, method, plan, status, created_at""",
            (username, money, method, (plan or "")[:32] or None),
        ).fetchone()
        connection.commit()
    return _deposit_dict(row)


def _deposit_dict(row):
    if not row:
        return None
    return {
        "id": int(row[0]),
        "username": row[1],
        "amount": float(Decimal(row[2])),
        "method": row[3],
        "plan": row[4],
        "status": row[5],
        "created_at": row[6].isoformat() if row[6] else None,
    }


def confirm_deposit(deposit_id, reviewed_by, note=None):
    """Credit a pending deposit exactly once.

    Returns ``{"outcome": "confirmed"|"already_confirmed"|"not_found", ...}``.
    """
    with db.get_connection() as connection:
        row = connection.execute(
            """UPDATE deposits
               SET status = 'confirmed', reviewed_at = NOW(), reviewed_by = %s, note = %s
               WHERE id = %s AND status = 'pending'
               RETURNING id, username, amount, method, plan, status, created_at""",
            ((reviewed_by or "")[:128], (note or "")[:512] or None, int(deposit_id)),
        ).fetchone()
        if row:
            deposit = _deposit_dict(row)
            balance = _credit(
                connection,
                deposit["username"],
                Decimal(str(deposit["amount"])),
                "deposit",
                reference=f"deposit:{deposit['id']}",
                idempotency_key=f"deposit:{deposit['id']}",
            )
            connection.commit()
            deposit["balance"] = float(Decimal(balance))
            return {"outcome": "confirmed", "deposit": deposit}

        existing = connection.execute(
            "SELECT status FROM deposits WHERE id = %s LIMIT 1", (int(deposit_id),)
        ).fetchone()
    if not existing:
        return {"outcome": "not_found"}
    return {"outcome": "already_" + str(existing[0]) if existing[0] != "pending" else "not_found"}


def reject_deposit(deposit_id, reviewed_by, note=None):
    with db.get_connection() as connection:
        row = connection.execute(
            """UPDATE deposits
               SET status = 'rejected', reviewed_at = NOW(), reviewed_by = %s, note = %s
               WHERE id = %s AND status = 'pending'
               RETURNING id, username, amount, method, plan, status, created_at""",
            ((reviewed_by or "")[:128], (note or "")[:512] or None, int(deposit_id)),
        ).fetchone()
        connection.commit()
    if row:
        return {"outcome": "rejected", "deposit": _deposit_dict(row)}
    with db.get_connection() as connection:
        existing = connection.execute("SELECT status FROM deposits WHERE id = %s LIMIT 1", (int(deposit_id),)).fetchone()
    if not existing:
        return {"outcome": "not_found"}
    return {"outcome": "already_" + str(existing[0])}


def list_deposits(username, limit=50, status=None):
    username = (username or "").strip().lower()
    sql = """SELECT id, username, amount, method, plan, status, created_at
             FROM deposits WHERE username = %s"""
    params = [username]
    if status in DEPOSIT_STATUSES:
        sql += " AND status = %s"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 50), 200)))
    with db.get_connection() as connection:
        rows = connection.execute(sql, tuple(params)).fetchall()
    return [_deposit_dict(row) for row in rows]


def list_deposits_for_status(status, limit=200):
    """Administrator view: every deposit in one status, newest first."""
    if status not in DEPOSIT_STATUSES:
        return []
    with db.get_connection() as connection:
        rows = connection.execute(
            """SELECT id, username, amount, method, plan, status, created_at
               FROM deposits WHERE status = %s ORDER BY id DESC LIMIT %s""",
            (status, max(1, min(int(limit or 200), 500))),
        ).fetchall()
    return [_deposit_dict(row) for row in rows]


def list_pending_deposits(limit=100):
    with db.get_connection() as connection:
        rows = connection.execute(
            """SELECT id, username, amount, method, plan, status, created_at
               FROM deposits WHERE status = 'pending'
               ORDER BY id ASC LIMIT %s""",
            (max(1, min(int(limit or 100), 500)),),
        ).fetchall()
    return [_deposit_dict(row) for row in rows]


def credit_adjustment(username, amount, reference="Admin manual credit"):
    """Administrator credit. Appended to the ledger like any other movement."""
    money = parse_amount(amount)
    with db.get_connection() as connection:
        balance = _credit(connection, username, money, "adjustment", reference=reference)
        connection.commit()
    return {"username": (username or "").strip().lower(), "amount": float(money), "balance": float(Decimal(balance))}


def reserve_withdrawal(connection, username, amount, reference=None):
    """Reserve money for a pending withdrawal inside an open transaction."""
    username = ensure_account(connection, username)
    row = connection.execute(
        """UPDATE accounts
           SET reserved = reserved + %s, updated_at = NOW()
           WHERE username = %s AND balance - reserved >= %s
           RETURNING balance, reserved""",
        (amount, username, amount),
    ).fetchone()
    if not row:
        raise InsufficientFunds("Not enough available balance")
    return {"balance": Decimal(row[0]), "reserved": Decimal(row[1])}


def release_withdrawal(connection, username, amount, reference=None):
    """Give a reservation back (cancelled or expired request)."""
    connection.execute(
        """UPDATE accounts
           SET reserved = GREATEST(reserved - %s, 0), updated_at = NOW()
           WHERE username = %s""",
        (amount, (username or "").strip().lower()),
    )


def settle_withdrawal(connection, username, amount, reference=None, idempotency_key=None):
    """Move reserved money out of the balance once the payout was made."""
    username = (username or "").strip().lower()
    if _applied(connection, idempotency_key):
        row = connection.execute("SELECT balance FROM accounts WHERE username = %s", (username,)).fetchone()
        return Decimal(row[0]) if row else Decimal("0")
    row = connection.execute(
        """UPDATE accounts
           SET balance = balance - %s, reserved = GREATEST(reserved - %s, 0), updated_at = NOW()
           WHERE username = %s AND balance >= %s
           RETURNING balance""",
        (amount, amount, username, amount),
    ).fetchone()
    if not row:
        raise InsufficientFunds("Not enough balance to settle the withdrawal")
    _write_entry(connection, username, "withdrawal", -amount, row[0], reference, idempotency_key)
    return Decimal(row[0])


def debit_demo_purchase(username, amount, reference, idempotency_key):
    """Charge an explicitly labelled demo purchase against available ledger funds."""
    username = (username or "").strip().lower()
    money = parse_amount(amount, maximum=Decimal("499"))
    if not idempotency_key or len(str(idempotency_key)) > 128:
        raise InvalidAmount("Invalid purchase request key")
    with db.get_connection() as connection:
        ensure_account(connection, username)
        if _applied(connection, idempotency_key):
            row = connection.execute(
                "SELECT balance FROM accounts WHERE username = %s", (username,)
            ).fetchone()
            return {"balance": Decimal(row[0]), "duplicate": True}
        row = connection.execute(
            """UPDATE accounts
               SET balance = balance - %s, updated_at = NOW()
               WHERE username = %s AND balance - reserved >= %s
               RETURNING balance""",
            (money, username, money),
        ).fetchone()
        if not row:
            raise InsufficientFunds("Not enough available balance")
        _write_entry(
            connection, username, "adjustment", -money, row[0],
            (reference or "DEMO_PURCHASE")[:256], str(idempotency_key),
        )
        connection.commit()
    return {"balance": Decimal(row[0]), "duplicate": False}


def get_transactions(username, limit=50):
    """Display-ready list built from real deposit and withdrawal rows."""
    username = (username or "").strip().lower()
    limit = max(1, min(int(limit or 50), 200))
    with db.get_connection() as connection:
        deposits = connection.execute(
            """SELECT id, amount, method, plan, status, created_at
               FROM deposits WHERE username = %s ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()
        withdrawals = connection.execute(
            """SELECT id, amount, method, status, created_at
               FROM withdrawal_requests WHERE username = %s ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()
        demo_purchases = connection.execute(
            """SELECT id, amount, reference, created_at
               FROM ledger_entries
               WHERE username = %s AND entry_type = 'adjustment'
                 AND reference LIKE 'DEMO_PURCHASE:%%'
               ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()

    status_labels = {
        "pending": "Pending",
        "confirmed": "Confirmed",
        "rejected": "Rejected",
        "cancelled": "Cancelled",
        "pending_confirmation": "Awaiting confirmation",
        "processing": "Processing",
        "paid": "Paid",
    }
    items = []
    for deposit_id, amount, method, plan, status, created_at in deposits:
        items.append({
            "id": f"deposit-{deposit_id}",
            "type": "DEPOSIT",
            "amount": float(Decimal(amount)),
            "method": method or "",
            "details": f"Deposit request #{deposit_id}" + (f" · {plan}" if plan else ""),
            "status": status_labels.get(status, status),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    for request_id, amount, method, status, created_at in withdrawals:
        items.append({
            "id": f"withdrawal-{request_id}",
            "type": "WITHDRAWAL",
            "amount": float(Decimal(amount)),
            "method": method or "",
            "details": f"Withdrawal request #{request_id}",
            "status": status_labels.get(status, status),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    for entry_id, amount, reference, created_at in demo_purchases:
        plan_name = str(reference or "DEMO_PURCHASE:Pro").split(":", 1)[-1]
        items.append({
            "id": f"demo-purchase-{entry_id}",
            "type": "PURCHASE",
            "amount": abs(float(Decimal(amount))),
            "method": "Demo balance",
            "details": f"{plan_name} plan · DEMO",
            "status": "Completed · DEMO",
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    items.sort(key=lambda item: item.get("createdAt") or "", reverse=True)
    return items[:limit]

  AND (t.user_data ->> 'balance')::numeric <= 999999999999.99999999
ON CONFLICT (username) DO NOTHING;
"""


class LedgerError(Exception):
    """Base class for expected ledger failures."""


class InvalidAmount(LedgerError):
    """The requested amount is not a valid money value."""


class InsufficientFunds(LedgerError):
    """The account cannot cover the requested reservation."""


def parse_amount(value, minimum=None, maximum=MAX_AMOUNT):
    """Return a validated Decimal amount or raise :class:`InvalidAmount`."""
    if isinstance(value, bool):
        raise InvalidAmount("Amount must be a number")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        raise InvalidAmount("Amount must be a number")
    if not amount.is_finite() or amount <= 0:
        raise InvalidAmount("Amount must be positive")
    if maximum is not None and amount > maximum:
        raise InvalidAmount("Amount is too large")
    if amount.as_tuple().exponent < -8:
        raise InvalidAmount("Amount has more than 8 decimal places")
    if minimum is not None and amount < minimum:
        raise InvalidAmount(f"Amount must be at least {minimum}")
    return amount


def init_schema():
    """Create ledger tables and backfill accounts. Safe to run on every boot."""
    with db.get_connection() as connection:
        connection.execute(SCHEMA_SQL)
        connection.commit()


def ensure_account(connection, username):
    username = (username or "").strip().lower()
    connection.execute(
        """INSERT INTO accounts (username, balance)
           SELECT username, 0 FROM tradepiramid WHERE username = %s
           ON CONFLICT (username) DO NOTHING""",
        (username,),
    )
    return username


def _write_entry(connection, username, entry_type, amount, balance_after, reference=None, idempotency_key=None):
    connection.execute(
        """INSERT INTO ledger_entries
               (username, entry_type, amount, balance_after, reference, idempotency_key)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (idempotency_key) DO NOTHING""",
        (username, entry_type, amount, balance_after, reference, idempotency_key),
    )


def _applied(connection, idempotency_key):
    if not idempotency_key:
        return False
    return bool(
        connection.execute(
            "SELECT 1 FROM ledger_entries WHERE idempotency_key = %s LIMIT 1", (idempotency_key,)
        ).fetchone()
    )


def _credit(connection, username, amount, entry_type, reference=None, idempotency_key=None):
    """Add money to the balance. Returns the new balance."""
    username = ensure_account(connection, username)
    if _applied(connection, idempotency_key):
        row = connection.execute("SELECT balance FROM accounts WHERE username = %s", (username,)).fetchone()
        return row[0]
    row = connection.execute(
        """UPDATE accounts SET balance = balance + %s, updated_at = NOW()
           WHERE username = %s RETURNING balance""",
        (amount, username),
    ).fetchone()
    if not row:
        raise LedgerError("Account not found")
    _write_entry(connection, username, entry_type, amount, row[0], reference, idempotency_key)
    return row[0]


def get_account(username):
    """Current balance snapshot for one user."""
    username = (username or "").strip().lower()
    with db.get_connection() as connection:
        row = connection.execute(
            "SELECT balance, reserved FROM accounts WHERE username = %s LIMIT 1",
            (username,),
        ).fetchone()
    if not row:
        return {"balance": Decimal("0"), "reserved": Decimal("0"), "available": Decimal("0")}
    balance, reserved = Decimal(row[0]), Decimal(row[1])
    return {"balance": balance, "reserved": reserved, "available": balance - reserved}


def get_summary(username):
    """Balance, totals and the display transaction list for one user."""
    username = (username or "").strip().lower()
    with db.get_connection() as connection:
        account = connection.execute(
            "SELECT balance, reserved FROM accounts WHERE username = %s LIMIT 1",
            (username,),
        ).fetchone()
        profit = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM ledger_entries WHERE username = %s AND entry_type = 'profit'",
            (username,),
        ).fetchone()
        invested = connection.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE username = %s AND status = 'confirmed'",
            (username,),
        ).fetchone()
        active = connection.execute(
            "SELECT COUNT(*) FROM deposits WHERE username = %s AND status = 'confirmed'",
            (username,),
        ).fetchone()
    balance, reserved = (Decimal(account[0]), Decimal(account[1])) if account else (Decimal("0"), Decimal("0"))
    return {
        "balance": balance,
        "reserved": reserved,
        "available": balance - reserved,
        "total_profit": Decimal(profit[0] or 0),
        "total_invested": Decimal(invested[0] or 0),
        "active_deposits": int(active[0] or 0),
    }


def create_deposit(username, amount, method, plan=None):
    """Create a pending deposit request. Nothing is credited here."""
    username = (username or "").strip().lower()
    money = parse_amount(amount, minimum=MIN_DEPOSIT)
    if method not in DEPOSIT_METHODS:
        raise LedgerError("Unsupported deposit method")
    with db.get_connection() as connection:
        ensure_account(connection, username)
        row = connection.execute(
            """INSERT INTO deposits (username, amount, method, plan, status)
               VALUES (%s, %s, %s, %s, 'pending')
               RETURNING id, username, amount, method, plan, status, created_at""",
            (username, money, method, (plan or "")[:32] or None),
        ).fetchone()
        connection.commit()
    return _deposit_dict(row)


def _deposit_dict(row):
    if not row:
        return None
    return {
        "id": int(row[0]),
        "username": row[1],
        "amount": float(Decimal(row[2])),
        "method": row[3],
        "plan": row[4],
        "status": row[5],
        "created_at": row[6].isoformat() if row[6] else None,
    }


def confirm_deposit(deposit_id, reviewed_by, note=None):
    """Credit a pending deposit exactly once.

    Returns ``{"outcome": "confirmed"|"already_confirmed"|"not_found", ...}``.
    """
    with db.get_connection() as connection:
        row = connection.execute(
            """UPDATE deposits
               SET status = 'confirmed', reviewed_at = NOW(), reviewed_by = %s, note = %s
               WHERE id = %s AND status = 'pending'
               RETURNING id, username, amount, method, plan, status, created_at""",
            ((reviewed_by or "")[:128], (note or "")[:512] or None, int(deposit_id)),
        ).fetchone()
        if row:
            deposit = _deposit_dict(row)
            balance = _credit(
                connection,
                deposit["username"],
                Decimal(str(deposit["amount"])),
                "deposit",
                reference=f"deposit:{deposit['id']}",
                idempotency_key=f"deposit:{deposit['id']}",
            )
            connection.commit()
            deposit["balance"] = float(Decimal(balance))
            return {"outcome": "confirmed", "deposit": deposit}

        existing = connection.execute(
            "SELECT status FROM deposits WHERE id = %s LIMIT 1", (int(deposit_id),)
        ).fetchone()
    if not existing:
        return {"outcome": "not_found"}
    return {"outcome": "already_" + str(existing[0]) if existing[0] != "pending" else "not_found"}


def reject_deposit(deposit_id, reviewed_by, note=None):
    with db.get_connection() as connection:
        row = connection.execute(
            """UPDATE deposits
               SET status = 'rejected', reviewed_at = NOW(), reviewed_by = %s, note = %s
               WHERE id = %s AND status = 'pending'
               RETURNING id, username, amount, method, plan, status, created_at""",
            ((reviewed_by or "")[:128], (note or "")[:512] or None, int(deposit_id)),
        ).fetchone()
        connection.commit()
    if row:
        return {"outcome": "rejected", "deposit": _deposit_dict(row)}
    with db.get_connection() as connection:
        existing = connection.execute("SELECT status FROM deposits WHERE id = %s LIMIT 1", (int(deposit_id),)).fetchone()
    if not existing:
        return {"outcome": "not_found"}
    return {"outcome": "already_" + str(existing[0])}


def list_deposits(username, limit=50, status=None):
    username = (username or "").strip().lower()
    sql = """SELECT id, username, amount, method, plan, status, created_at
             FROM deposits WHERE username = %s"""
    params = [username]
    if status in DEPOSIT_STATUSES:
        sql += " AND status = %s"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 50), 200)))
    with db.get_connection() as connection:
        rows = connection.execute(sql, tuple(params)).fetchall()
    return [_deposit_dict(row) for row in rows]


def list_deposits_for_status(status, limit=200):
    """Administrator view: every deposit in one status, newest first."""
    if status not in DEPOSIT_STATUSES:
        return []
    with db.get_connection() as connection:
        rows = connection.execute(
            """SELECT id, username, amount, method, plan, status, created_at
               FROM deposits WHERE status = %s ORDER BY id DESC LIMIT %s""",
            (status, max(1, min(int(limit or 200), 500))),
        ).fetchall()
    return [_deposit_dict(row) for row in rows]


def list_pending_deposits(limit=100):
    with db.get_connection() as connection:
        rows = connection.execute(
            """SELECT id, username, amount, method, plan, status, created_at
               FROM deposits WHERE status = 'pending'
               ORDER BY id ASC LIMIT %s""",
            (max(1, min(int(limit or 100), 500)),),
        ).fetchall()
    return [_deposit_dict(row) for row in rows]


def credit_adjustment(username, amount, reference="Admin manual credit"):
    """Administrator credit. Appended to the ledger like any other movement."""
    money = parse_amount(amount)
    with db.get_connection() as connection:
        balance = _credit(connection, username, money, "adjustment", reference=reference)
        connection.commit()
    return {"username": (username or "").strip().lower(), "amount": float(money), "balance": float(Decimal(balance))}


def reserve_withdrawal(connection, username, amount, reference=None):
    """Reserve money for a pending withdrawal inside an open transaction."""
    username = ensure_account(connection, username)
    row = connection.execute(
        """UPDATE accounts
           SET reserved = reserved + %s, updated_at = NOW()
           WHERE username = %s AND balance - reserved >= %s
           RETURNING balance, reserved""",
        (amount, username, amount),
    ).fetchone()
    if not row:
        raise InsufficientFunds("Not enough available balance")
    return {"balance": Decimal(row[0]), "reserved": Decimal(row[1])}


def release_withdrawal(connection, username, amount, reference=None):
    """Give a reservation back (cancelled or expired request)."""
    connection.execute(
        """UPDATE accounts
           SET reserved = GREATEST(reserved - %s, 0), updated_at = NOW()
           WHERE username = %s""",
        (amount, (username or "").strip().lower()),
    )


def settle_withdrawal(connection, username, amount, reference=None, idempotency_key=None):
    """Move reserved money out of the balance once the payout was made."""
    username = (username or "").strip().lower()
    if _applied(connection, idempotency_key):
        row = connection.execute("SELECT balance FROM accounts WHERE username = %s", (username,)).fetchone()
        return Decimal(row[0]) if row else Decimal("0")
    row = connection.execute(
        """UPDATE accounts
           SET balance = balance - %s, reserved = GREATEST(reserved - %s, 0), updated_at = NOW()
           WHERE username = %s AND balance >= %s
           RETURNING balance""",
        (amount, amount, username, amount),
    ).fetchone()
    if not row:
        raise InsufficientFunds("Not enough balance to settle the withdrawal")
    _write_entry(connection, username, "withdrawal", -amount, row[0], reference, idempotency_key)
    return Decimal(row[0])


def debit_demo_purchase(username, amount, reference, idempotency_key):
    """Charge an explicitly labelled demo purchase against available ledger funds."""
    username = (username or "").strip().lower()
    money = parse_amount(amount, maximum=Decimal("499"))
    if not idempotency_key or len(str(idempotency_key)) > 128:
        raise InvalidAmount("Invalid purchase request key")
    with db.get_connection() as connection:
        ensure_account(connection, username)
        if _applied(connection, idempotency_key):
            row = connection.execute(
                "SELECT balance FROM accounts WHERE username = %s", (username,)
            ).fetchone()
            return {"balance": Decimal(row[0]), "duplicate": True}
        row = connection.execute(
            """UPDATE accounts
               SET balance = balance - %s, updated_at = NOW()
               WHERE username = %s AND balance - reserved >= %s
               RETURNING balance""",
            (money, username, money),
        ).fetchone()
        if not row:
            raise InsufficientFunds("Not enough available balance")
        _write_entry(
            connection, username, "adjustment", -money, row[0],
            (reference or "DEMO_PURCHASE")[:256], str(idempotency_key),
        )
        connection.commit()
    return {"balance": Decimal(row[0]), "duplicate": False}


def get_transactions(username, limit=50):
    """Display-ready list built from real deposit and withdrawal rows."""
    username = (username or "").strip().lower()
    limit = max(1, min(int(limit or 50), 200))
    with db.get_connection() as connection:
        deposits = connection.execute(
            """SELECT id, amount, method, plan, status, created_at
               FROM deposits WHERE username = %s ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()
        withdrawals = connection.execute(
            """SELECT id, amount, method, status, created_at
               FROM withdrawal_requests WHERE username = %s ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()
        demo_purchases = connection.execute(
            """SELECT id, amount, reference, created_at
               FROM ledger_entries
               WHERE username = %s AND entry_type = 'adjustment'
                 AND reference LIKE 'DEMO_PURCHASE:%%'
               ORDER BY id DESC LIMIT %s""",
            (username, limit),
        ).fetchall()

    status_labels = {
        "pending": "Pending",
        "confirmed": "Confirmed",
        "rejected": "Rejected",
        "cancelled": "Cancelled",
        "pending_confirmation": "Awaiting confirmation",
        "processing": "Processing",
        "paid": "Paid",
    }
    items = []
    for deposit_id, amount, method, plan, status, created_at in deposits:
        items.append({
            "id": f"deposit-{deposit_id}",
            "type": "DEPOSIT",
            "amount": float(Decimal(amount)),
            "method": method or "",
            "details": f"Deposit request #{deposit_id}" + (f" · {plan}" if plan else ""),
            "status": status_labels.get(status, status),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    for request_id, amount, method, status, created_at in withdrawals:
        items.append({
            "id": f"withdrawal-{request_id}",
            "type": "WITHDRAWAL",
            "amount": float(Decimal(amount)),
            "method": method or "",
            "details": f"Withdrawal request #{request_id}",
            "status": status_labels.get(status, status),
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    for entry_id, amount, reference, created_at in demo_purchases:
        plan_name = str(reference or "DEMO_PURCHASE:Pro").split(":", 1)[-1]
        items.append({
            "id": f"demo-purchase-{entry_id}",
            "type": "PURCHASE",
            "amount": abs(float(Decimal(amount))),
            "method": "Demo balance",
            "details": f"{plan_name} plan · DEMO",
            "status": "Completed · DEMO",
            "date": created_at.strftime("%d.%m.%Y") if created_at else "",
            "createdAt": created_at.isoformat() if created_at else "",
        })
    items.sort(key=lambda item: item.get("createdAt") or "", reverse=True)
    return items[:limit]
