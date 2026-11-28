"""End-to-end rule tests against the FastAPI ASGI app.

Run:  python -m unittest tests.test_api -v
A throwaway SQLite file in the OS temp dir is used per test class; the
persistence test closes and reopens the connection to emulate a restart.
"""
from __future__ import annotations

import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from app.main import app
from app.db import init_db, reset_connection


class ApiTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.unlink(self.tmp.name)  # let the app create it fresh
        reset_connection()
        init_db(self.tmp.name)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        reset_connection()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.tmp.name + suffix)
            except FileNotFoundError:
                pass

    # -- helpers ----------------------------------------------------------- #
    def advance(self, block: int) -> dict:
        r = self.client.post("/blocks/advance", json={"to_block": block})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def stake(self, amount: int) -> dict:
        r = self.client.post("/stakes", json={"amount": amount})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def unstake(self, stake_id: int, amount: int) -> dict:
        r = self.client.post("/unstakes", json={"stake_id": stake_id, "amount": amount})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def slash(self, uid: str, fault: int, pct: int) -> dict:
        r = self.client.post(
            "/slashes", json={"slash_uid": uid, "fault_block": fault, "percent": pct}
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def pay(self, ticket_id: int):
        return self.client.post(f"/unstakes/{ticket_id}/pay")

    def ticket(self, ticket_id: int) -> dict:
        r = self.client.get(f"/unstakes/{ticket_id}")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()


class TestBlockHeight(ApiTestBase):
    def test_height_starts_at_zero_and_advances(self):
        self.assertEqual(self.client.get("/state").json()["current_block"], 0)
        self.assertEqual(self.advance(10)["current_block"], 10)
        # same block is a no-op, not a rollback
        self.assertEqual(self.advance(10)["advanced"], 0)

    def test_height_cannot_go_backwards(self):
        self.advance(10)
        r = self.client.post("/blocks/advance", json={"to_block": 9})
        self.assertEqual(r.status_code, 400)
        self.assertIn("only move forward", r.json()["detail"])


class TestStakingAndUnstaking(ApiTestBase):
    def test_stake_takes_effect_at_entry_block_and_unstake_leaves_at_apply_block(self):
        self.advance(10)
        s = self.stake(10_000)
        self.assertEqual(s["entry_block"], 10)
        self.assertEqual(s["stake_balance"], 10_000)

        u = self.unstake(s["id"], 4_000)
        self.assertEqual(u["applied_block"], 10)
        self.assertEqual(u["payable_block"], 15)  # apply block + 5
        self.assertEqual(self.ticket(u["id"])["status"], "pending")

        stakes = self.client.get("/stakes").json()
        self.assertEqual(stakes[0]["stake_balance"], 6_000)

    def test_unstake_cannot_exceed_in_staking_balance(self):
        s = self.stake(100)
        r = self.client.post(
            "/unstakes", json={"stake_id": s["id"], "amount": 101}
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("insufficient", r.json()["detail"])

    def test_unknown_stake_and_ticket_404(self):
        self.assertEqual(self.client.post(
            "/unstakes", json={"stake_id": 99, "amount": 1}).status_code, 404)
        self.assertEqual(self.client.get("/unstakes/99").status_code, 404)


class TestLateSlash(ApiTestBase):
    def _setup_late_slash(self):
        """block 10: stake 10000; fault at 12; block 13: unstake 4000.

        The validator faults while the full 10000 is still staked. The
        operator only enters the partial-unstake request after the fault,
        so the later (block 14) slash still reaches the pending ticket.
        """
        self.advance(10)
        s = self.stake(10_000)
        self.advance(12)  # fault happens here, no on-chain event recorded yet
        self.advance(13)
        u = self.unstake(s["id"], 4_000)  # applied after the fault
        return s, u

    def test_late_slash_claws_pending_ticket_then_staked_balance(self):
        s, u = self._setup_late_slash()
        self.advance(14)  # registration 2 blocks after the fault -> still valid
        res = self.slash("S-1", 12, 10)
        self.assertEqual(res["total_slashed"], 1_000)
        alloc = res["allocations"][0]
        # base = 6000 still staked + 4000 pending (applied after the fault) = 10000
        self.assertEqual(alloc["base"], 10_000)
        self.assertEqual(alloc["from_pending"], 1_000)
        self.assertEqual(alloc["from_staked"], 0)

        ticket = self.ticket(u["id"])
        self.assertEqual(ticket["pending_pay"], 3_000)  # clawed principal
        self.assertEqual(ticket["paid"], 0)
        self.assertEqual(
            self.client.get("/stakes").json()[0]["stake_balance"], 6_000
        )

        # payable at block 18, still pending at 14..17
        self.assertEqual(self.pay(u["id"]).status_code, 400)
        self.advance(18)
        r = self.pay(u["id"])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["paid"], 3_000)
        self.assertEqual(r.json()["paid_block"], 18)

        # a ticket can only be paid once; balances are untouched afterwards
        r2 = self.pay(u["id"])
        self.assertEqual(r2.status_code, 409)
        self.assertEqual(self.ticket(u["id"])["paid"], 3_000)
        self.assertEqual(self.ticket(u["id"])["status"], "paid")

    def test_pending_balance_exhausted_then_staked_balance_takes_the_rest(self):
        s, u = self._setup_late_slash()
        self.advance(14)
        res = self.slash("S-BIG", 12, 50)  # 10000 * 50% = 5000
        alloc = res["allocations"][0]
        self.assertEqual(alloc["slash_amount"], 5_000)
        self.assertEqual(alloc["from_pending"], 4_000)  # whole pending ticket
        self.assertEqual(alloc["from_staked"], 1_000)   # remainder from staking
        self.assertEqual(self.ticket(u["id"])["pending_pay"], 0)
        self.assertEqual(
            self.client.get("/stakes").json()[0]["stake_balance"], 5_000
        )

        # zero-remaining ticket still pays exactly once, paying 0
        self.advance(18)
        r = self.pay(u["id"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["paid"], 0)
        self.assertEqual(self.pay(u["id"]).status_code, 409)

    def test_pending_deduction_follows_application_order(self):
        self.advance(10)
        s = self.stake(10_000)
        self.advance(13)  # fault
        self.advance(14)
        u1 = self.unstake(s["id"], 1_000)  # application order #1, after fault
        u2 = self.unstake(s["id"], 2_000)  # application order #2, after fault
        self.advance(15)
        res = self.slash("S-ORDER", 13, 15)  # base 10000 -> 1500
        hits = res["allocations"][0]["pending_hits"]
        self.assertEqual(hits, [
            {"unstake_id": u1["id"], "amount": 1_000},
            {"unstake_id": u2["id"], "amount": 500},
        ])
        self.assertEqual(self.ticket(u1["id"])["pending_pay"], 0)
        self.assertEqual(self.ticket(u2["id"])["pending_pay"], 1_500)

    def test_unstake_at_or_before_fault_is_not_part_of_slash_base(self):
        self.advance(10)
        s = self.stake(10_000)
        self.advance(13)
        u = self.unstake(s["id"], 4_000)  # applied at fault block 13 itself
        self.advance(15)
        res = self.slash("S-PRE", 13, 10)
        alloc = res["allocations"][0]
        # the 4000 had already left staking at the fault block -> base is 6000
        self.assertEqual(alloc["base"], 6_000)
        self.assertEqual(alloc["slash_amount"], 600)
        self.assertEqual(self.ticket(u["id"])["pending_pay"], 4_000)  # untouched

    def test_stakes_entered_after_fault_are_not_punished(self):
        self.advance(10)
        old = self.stake(1_000)
        self.advance(13)  # fault
        self.advance(14)
        new = self.stake(10_000)  # entered after the fault
        self.advance(15)
        res = self.slash("S-NEW", 13, 50)
        ids = {a["stake_id"] for a in res["allocations"]}
        self.assertEqual(ids, {old["id"]})
        self.assertNotIn(new["id"], ids)
        self.assertEqual(
            self.client.get("/stakes").json()[1]["stake_balance"], 10_000
        )

    def test_slash_amount_floors_per_original_stake(self):
        self.advance(10)
        a = self.stake(99)   # 99 * 33% = 32.67 -> 32
        b = self.stake(101)  # 101 * 33% = 33.33 -> 33
        self.advance(13)
        self.advance(15)
        res = self.slash("S-FLOOR", 13, 33)
        by_id = {x["stake_id"]: x["slash_amount"] for x in res["allocations"]}
        self.assertEqual(by_id[a["id"]], 32)
        self.assertEqual(by_id[b["id"]], 33)
        self.assertEqual(res["total_slashed"], 65)

    def test_repeated_slash_same_content_returns_original_result(self):
        self.advance(10)
        self.stake(10_000)
        self.advance(15)
        first = self.slash("S-DUP", 13, 10)
        again = self.slash("S-DUP", 13, 10)
        self.assertEqual(again, first)  # cached original payload replayed verbatim
        self.assertEqual(len(self.client.get("/slashes").json()), 1)

    def test_same_uid_different_content_is_rejected(self):
        self.advance(15)
        self.slash("S-X", 13, 10)
        r = self.client.post(
            "/slashes",
            json={"slash_uid": "S-X", "fault_block": 13, "percent": 20},
        )
        self.assertEqual(r.status_code, 409)
        self.assertIn("different content", r.json()["detail"])
        r2 = self.client.post(
            "/slashes",
            json={"slash_uid": "S-X", "fault_block": 12, "percent": 10},
        )
        self.assertEqual(r2.status_code, 409)
        # original slash stays intact
        original = self.client.get("/slashes/S-X").json()
        self.assertEqual(original["percent"], 10)
        self.assertEqual(original["fault_block"], 13)

    def test_registration_window_is_fault_plus_1_to_5(self):
        self.advance(10)
        self.stake(10_000)
        # same block -> too early
        self.advance(13)
        r = self.client.post(
            "/slashes", json={"slash_uid": "E0", "fault_block": 13, "percent": 10}
        )
        self.assertEqual(r.status_code, 400)
        # fault+1 and fault+5 boundaries are accepted
        self.advance(14)
        self.assertEqual(self.slash("E1", 13, 10)["registered_block"], 14)
        self.advance(18)
        self.assertEqual(self.slash("E5", 13, 10)["registered_block"], 18)
        # fault+6 -> window closed
        self.advance(19)
        r = self.client.post(
            "/slashes", json={"slash_uid": "E6", "fault_block": 13, "percent": 10}
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("fault+1..fault+5", r.json()["detail"])

    def test_second_slash_uses_current_balances_and_cumulates(self):
        self.advance(10)
        s = self.stake(10_000)
        self.advance(15)
        first = self.slash("C-1", 13, 10)  # 1000 from staking
        self.assertEqual(first["total_slashed"], 1_000)
        second = self.slash("C-2", 13, 10)  # 9000 * 10% = 900
        self.assertEqual(second["total_slashed"], 900)
        self.assertEqual(
            self.client.get("/stakes").json()[0]["stake_balance"], 8_100
        )
        self.assertEqual(self.client.get("/state").json()["slashed_total"], 1_900)

    def test_early_payout_is_rejected_and_leaves_balance_unchanged(self):
        self.advance(10)
        s = self.stake(1_000)
        u = self.unstake(s["id"], 400)  # payable at 15
        self.advance(14)
        before = self.ticket(u["id"])
        r = self.pay(u["id"])
        self.assertEqual(r.status_code, 400)
        after = self.ticket(u["id"])
        self.assertEqual(before, after)
        self.assertIsNone(after["paid_block"])


class TestPersistence(ApiTestBase):
    def test_paid_amount_survives_restart(self):
        self.advance(10)
        s = self.stake(10_000)
        self.advance(12)  # fault
        self.advance(13)
        u = self.unstake(s["id"], 4_000)  # applied after the fault
        self.advance(15)
        self.slash("R-1", 12, 25)  # 2500 clawed from the pending ticket
        self.advance(18)  # ticket applied at 13 -> payable at 18
        paid = self.pay(u["id"]).json()
        self.assertEqual(paid["paid"], 1_500)

        # simulate process restart: close connection and reopen against the file
        self.client.close()
        reset_connection()
        init_db(self.tmp.name)
        from app.main import app
        self.client = TestClient(app)

        ticket = self.ticket(u["id"])
        self.assertEqual(ticket["paid"], 1_500)
        self.assertEqual(ticket["paid_block"], 18)
        self.assertEqual(ticket["status"], "paid")
        self.assertEqual(self.pay(u["id"]).status_code, 409)  # still single-use
        self.assertEqual(self.client.get("/state").json()["slashed_total"], 2_500)
        # idempotent slash replay still works after restart as well
        replay = self.slash("R-1", 12, 25)
        self.assertEqual(replay["total_slashed"], 2_500)
        self.assertEqual(len(self.client.get("/slashes").json()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
