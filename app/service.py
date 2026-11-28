"""Domain services: block height, staking, partial unstaking, slashing, payout.

Concurrency model
-----------------
A single validator / single operator drives this offline service, but uvicorn
serves requests on a thread pool. Every write takes a process-wide RLock and
runs inside one SQLite IMMEDIATE transaction, so the observed state never
changes between the validation and the update of a request.
"""
from __future__ import annotations

import json
import sqlite3

from .db import get_conn, get_lock


class ApiError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _get_height(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = 'height'").fetchone()
    return int(row["value"])


def _set_height(conn: sqlite3.Connection, height: int) -> None:
    conn.execute("UPDATE meta SET value = ? WHERE key = 'height'", (str(height),))


def _stake_out(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "amount": row["amount"],
        "entry_block": row["entry_block"],
        "stake_balance": row["stake_balance"],
    }


def _unstake_out(row: sqlite3.Row) -> dict:
    status = "paid" if row["paid_block"] is not None else (
        "payable" if _get_height(get_conn()) >= row["payable_block"] else "pending"
    )
    return {
        "id": row["id"],
        "stake_id": row["stake_id"],
        "amount": row["amount"],
        "applied_block": row["applied_block"],
        "payable_block": row["payable_block"],
        "pending_pay": row["pending_pay"],
        "paid": row["paid"],
        "paid_block": row["paid_block"],
        "status": status,
    }


# --------------------------------------------------------------------------- #
# block height (monotonic)
# --------------------------------------------------------------------------- #
def advance_block(to_block: int) -> dict:
    with get_lock():
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _get_height(conn)
            if to_block < current:
                raise ApiError(
                    400,
                    f"block height can only move forward: current={current}, "
                    f"requested={to_block}",
                )
            if to_block != current:
                _set_height(conn, to_block)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"current_block": to_block, "advanced": to_block - current}


def get_state() -> dict:
    with get_lock():
        conn = get_conn()
        height = _get_height(conn)
        totals = conn.execute(
            "SELECT "
            " COALESCE(SUM(amount),0) AS staked_total, "
            " COALESCE(SUM(stake_balance),0) AS staking_balance "
            "FROM stakes"
        ).fetchone()
        pending_total = conn.execute(
            "SELECT COALESCE(SUM(pending_pay),0) AS s FROM unstakes "
            "WHERE paid_block IS NULL"
        ).fetchone()["s"]
        paid_total = conn.execute(
            "SELECT COALESCE(SUM(paid),0) AS s FROM unstakes"
        ).fetchone()["s"]
        slash_total = conn.execute(
            "SELECT COALESCE(SUM(total_slashed),0) AS s FROM slashes"
        ).fetchone()["s"]
        return {
            "current_block": height,
            "staking_balance": totals["staking_balance"],
            "pending_withdraw_balance": pending_total,
            "slashed_total": slash_total,
            "paid_total": paid_total,
        }


# --------------------------------------------------------------------------- #
# stakes and partial unstakes
# --------------------------------------------------------------------------- #
def create_stake(amount: int) -> dict:
    if amount <= 0:
        raise ApiError(422, "amount must be a positive integer")
    with get_lock():
        conn = get_conn()
        height = _get_height(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "INSERT INTO stakes(amount, entry_block, stake_balance, created_block) "
                "VALUES (?, ?, ?, ?)",
                (amount, height, amount, height),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        stake_id = cur.lastrowid
    return {
        "id": stake_id,
        "amount": amount,
        "entry_block": height,
        "stake_balance": amount,
    }


def list_stakes() -> list[dict]:
    conn = get_conn()
    return [_stake_out(r) for r in conn.execute("SELECT * FROM stakes ORDER BY id")]


def create_unstake(stake_id: int, amount: int) -> dict:
    if amount <= 0:
        raise ApiError(422, "amount must be a positive integer")
    with get_lock():
        conn = get_conn()
        height = _get_height(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM stakes WHERE id = ?", (stake_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, f"stake {stake_id} not found")
            if amount > row["stake_balance"]:
                raise ApiError(
                    400,
                    f"insufficient in-staking balance: "
                    f"requested={amount}, available={row['stake_balance']}",
                )
            payable_block = height + 5
            cur = conn.execute(
                "INSERT INTO unstakes(stake_id, amount, applied_block, payable_block, "
                "pending_pay, paid, paid_block) VALUES (?, ?, ?, ?, ?, 0, NULL)",
                (stake_id, amount, height, payable_block, amount),
            )
            # the unstaked part leaves staking from the application block
            conn.execute(
                "UPDATE stakes SET stake_balance = stake_balance - ? WHERE id = ?",
                (amount, stake_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        unstake_id = cur.lastrowid
    return {
        "id": unstake_id,
        "stake_id": stake_id,
        "amount": amount,
        "applied_block": height,
        "payable_block": payable_block,
        "pending_pay": amount,
        "paid": 0,
        "status": "pending",
    }


def list_unstakes(stake_id: int | None = None) -> list[dict]:
    conn = get_conn()
    if stake_id is None:
        rows = conn.execute("SELECT * FROM unstakes ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM unstakes WHERE stake_id = ? ORDER BY id", (stake_id,)
        ).fetchall()
    return [_unstake_out(r) for r in rows]


def get_unstake(unstake_id: int) -> dict:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM unstakes WHERE id = ?", (unstake_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, f"unstake ticket {unstake_id} not found")
    return _unstake_out(row)


# --------------------------------------------------------------------------- #
# slashing
# --------------------------------------------------------------------------- #
def _registered_slash(conn: sqlite3.Connection, slash_uid: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM slashes WHERE slash_uid = ?", (slash_uid,)
    ).fetchone()


def register_slash(slash_uid: str, fault_block: int, percent: int) -> dict:
    if not (1 <= percent <= 100):
        raise ApiError(422, "percent must be an integer in [1, 100]")
    if fault_block < 0:
        raise ApiError(422, "fault_block must be >= 0")
    with get_lock():
        conn = get_conn()
        height = _get_height(conn)

        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = _registered_slash(conn, slash_uid)
            if existing is not None:
                # same number + same content -> replay the original result
                if (
                    existing["fault_block"] == fault_block
                    and existing["percent"] == percent
                ):
                    conn.execute("COMMIT")
                    return json.loads(existing["response_json"])
                raise ApiError(
                    409,
                    f"slash_uid '{slash_uid}' already registered with different "
                    f"content (fault_block={existing['fault_block']}, "
                    f"percent={existing['percent']}); re-registration rejected",
                )

            distance = height - fault_block
            if not (1 <= distance <= 5):
                raise ApiError(
                    400,
                    f"slash must be first registered within blocks "
                    f"fault+1..fault+5: fault_block={fault_block}, "
                    f"current_block={height}, distance={distance}",
                )

            allocations: list[dict] = []
            total_slashed = 0

            # only stakes already in staking at the fault block are punishable
            stakes = conn.execute(
                "SELECT * FROM stakes WHERE entry_block <= ? ORDER BY id",
                (fault_block,),
            ).fetchall()

            for stake in stakes:
                stake_id = stake["id"]
                in_staking = stake["stake_balance"]

                # pending unpaid unstake tickets whose application block is AFTER
                # the fault block still counted as staked at the fault block.
                # Tickets applied at/before the fault block had already left staking.
                pending_rows = conn.execute(
                    "SELECT * FROM unstakes "
                    "WHERE stake_id = ? AND paid_block IS NULL "
                    "AND pending_pay > 0 AND applied_block > ? "
                    "ORDER BY id",
                    (stake_id, fault_block),
                ).fetchall()
                eligible_pending = sum(r["pending_pay"] for r in pending_rows)
                base = in_staking + eligible_pending
                if base <= 0:
                    continue

                slash_amount = base * percent // 100  # floor
                if slash_amount <= 0:
                    continue

                # 1) deduct penalised pending balances, in application order
                remaining = slash_amount
                from_pending = 0
                hits: list[dict] = []
                for ticket in pending_rows:
                    if remaining == 0:
                        break
                    take = min(remaining, ticket["pending_pay"])
                    conn.execute(
                        "UPDATE unstakes SET pending_pay = pending_pay - ? WHERE id = ?",
                        (take, ticket["id"]),
                    )
                    conn.execute(
                        "INSERT INTO slash_unstake_hits(slash_uid, unstake_id, amount) "
                        "VALUES (?, ?, ?)",
                        (slash_uid, ticket["id"], take),
                    )
                    hits.append({"unstake_id": ticket["id"], "amount": take})
                    from_pending += take
                    remaining -= take

                # 2) whatever is left comes out of the in-staking balance
                from_staked = remaining
                if from_staked:
                    conn.execute(
                        "UPDATE stakes SET stake_balance = stake_balance - ? WHERE id = ?",
                        (from_staked, stake_id),
                    )

                conn.execute(
                    "INSERT INTO slash_stake_allocations(slash_uid, stake_id, base, "
                    "slash_amount, from_pending, from_staked) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        slash_uid,
                        stake_id,
                        base,
                        slash_amount,
                        from_pending,
                        from_staked,
                    ),
                )
                allocations.append(
                    {
                        "stake_id": stake_id,
                        "base": base,
                        "in_staking_balance": in_staking,
                        "eligible_pending_balance": eligible_pending,
                        "slash_amount": slash_amount,
                        "from_pending": from_pending,
                        "from_staked": from_staked,
                        "pending_hits": hits,
                    }
                )
                total_slashed += slash_amount

            result = {
                "slash_uid": slash_uid,
                "fault_block": fault_block,
                "registered_block": height,
                "percent": percent,
                "total_slashed": total_slashed,
                "allocations": allocations,
                "replayed": False,
            }
            conn.execute(
                "INSERT INTO slashes(slash_uid, fault_block, registered_block, "
                "percent, total_slashed, response_json) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    slash_uid,
                    fault_block,
                    height,
                    percent,
                    total_slashed,
                    json.dumps(result, sort_keys=True),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return result


def list_slashes() -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT slash_uid, fault_block, registered_block, percent, total_slashed "
        "FROM slashes ORDER BY rowid"
    ).fetchall()
    return [dict(r) for r in rows]


def get_slash(slash_uid: str) -> dict:
    conn = get_conn()
    row = _registered_slash(conn, slash_uid)
    if row is None:
        raise ApiError(404, f"slash '{slash_uid}' not found")
    return json.loads(row["response_json"])


# --------------------------------------------------------------------------- #
# payout
# --------------------------------------------------------------------------- #
def pay_unstake(unstake_id: int) -> dict:
    with get_lock():
        conn = get_conn()
        height = _get_height(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM unstakes WHERE id = ?", (unstake_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, f"unstake ticket {unstake_id} not found")
            if row["paid_block"] is not None:
                raise ApiError(
                    409,
                    f"unstake ticket {unstake_id} was already paid at block "
                    f"{row['paid_block']} (paid={row['paid']}); each ticket "
                    f"can be paid only once",
                )
            if height < row["payable_block"]:
                raise ApiError(
                    400,
                    f"early payout rejected: ticket {unstake_id} becomes payable "
                    f"at block {row['payable_block']}, current block is {height}; "
                    f"balances are left unchanged",
                )
            payout = row["pending_pay"]  # may be 0 if a late slash clawed it all
            conn.execute(
                "UPDATE unstakes SET paid = ?, paid_block = ?, pending_pay = 0 "
                "WHERE id = ?",
                (payout, height, unstake_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {
        "unstake_id": unstake_id,
        "paid": payout,
        "paid_block": height,
        "stake_id": row["stake_id"],
    }
