#!/usr/bin/env python3
"""Tests for the pointwise deferred-check table-engine prototype.

Run:  python3 -m unittest test_engine -v
"""

import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from table_engine.engine import (  # noqa: E402
    Database, CostMeter, Transaction, Pending, CommitConflictError,
)
from table_engine.checkers import (  # noqa: E402
    FullScanChecker, PendingSetChecker, NaiveDeltaChecker, DeltaLedger,
)
from table_engine.replay import Script, Step, replay, signatures_equal  # noqa: E402
from table_engine.scenarios import (  # noqa: E402
    build_seed, all_scenarios,
    s1_swap_unique, s2_savepoint_cancel, s3_fk_supplement_delete,
    s4_unique_violation, s5_fk_orphan, s6_rollback_dup_caught,
    s7_naive_delta_trap, s8_race_unique, s10_lost_update,
    s11_fk_delete_race, s13_fk_supplement_race,
)


def run_both(script):
    rf = replay(script, "full")
    rp = replay(script, "pending")
    return rf, rp


def assert_equivalent(testcase, script):
    rf, rp = run_both(script)
    testcase.assertEqual(rf.protocol_errors, [], rf.protocol_errors)
    testcase.assertEqual(rp.protocol_errors, [], rp.protocol_errors)
    ok, note = signatures_equal(rf, rp)
    testcase.assertTrue(ok, msg=f"{script.name}: {note}\n"
                                f"full={rf.signature()['commits']}\n"
                                f"pend={rp.signature()['commits']}")
    return rf, rp


def verdict(outcome):
    if outcome.conflict is not None:
        return "conflict"
    return "committed" if outcome.committed else "aborted"


class TestScenariosEquivalence(unittest.TestCase):
    def test_all_named_scenarios_match_between_strategies(self):
        for script in all_scenarios():
            with self.subTest(script=script.name):
                assert_equivalent(self, script)

    def test_deterministic_replay(self):
        s = s2_savepoint_cancel()
        r1 = replay(s, "pending")
        r2 = replay(s, "pending")
        self.assertEqual(r1.signature(), r2.signature())


class TestSwapUnique(unittest.TestCase):
    def test_swap_commits_with_deferred_check(self):
        rf, rp = assert_equivalent(self, s1_swap_unique())
        for r in (rf, rp):
            o = r.outcomes[0]
            self.assertTrue(o.committed, o.errors)
            d = r.db.dump()["departments"]
            self.assertEqual(d[1]["code"], "SAL")
            self.assertEqual(d[2]["code"], "ENG")

    def test_transient_duplicate_exists_mid_transaction(self):
        # The exact state that immediate checking would reject.
        db = build_seed()
        tx = Transaction(db, "T")
        tx.update("departments", 1, code="SAL")
        codes = [r["code"] for r in tx.work["departments"].values()]
        self.assertEqual(codes.count("SAL"), 2)  # d1 (new) + d2 (seed)
        # ...and the deferred commit check accepts the completed swap.
        tx.update("departments", 2, code="ENG")
        out = tx.commit(PendingSetChecker(CostMeter()))
        self.assertTrue(out.committed, out.errors)


class TestSavepointsAndCancellation(unittest.TestCase):
    def test_insert_update_delete_cancel_to_net_zero(self):
        db = build_seed()
        tx = Transaction(db, "T")
        tx.insert("employees", {"id": 901, "emp_code": "E901",
                                "dept_id": 1, "name": "X"})
        tx.update("employees", 901, dept_id=2)
        tx.update("employees", 901, dept_id=1)
        tx.delete("employees", 901)
        self.assertEqual(tx.net_changes(), {})
        out = tx.commit(PendingSetChecker(CostMeter()))
        self.assertTrue(out.committed, out.errors)
        self.assertNotIn(901, db.tables["employees"].rows)
        # Pending queue may over-approximate, but every probe is cheap and the
        # final-state check is what decides.
        self.assertTrue(any(p.kind == "unique" and p.key == ("E901",)
                            for p in tx.pending))

    def test_rollback_to_restores_pending_set(self):
        """The core requirement: revoked index increments leave the queue."""
        db = build_seed()
        meter = CostMeter()
        db.meter = meter
        tx = Transaction(db, "T")
        tx.update("departments", 1, code="TMP")       # kept leg
        tx.savepoint("sp")
        pending_at_sp = set(tx.pending)
        undo_len_at_sp = len(tx.undo)
        tx.update("departments", 2, code="TMP")       # revoked leg
        # The revoked leg's descriptor (TMP already present from leg 1, but
        # the d2 old key SAL descriptor is new)...
        self.assertTrue(any(p.constraint == "dept_code_uq"
                            and p.key == ("SAL",) for p in tx.pending))
        tx.rollback_to("sp")
        self.assertEqual(tx.pending, pending_at_sp)
        self.assertEqual(len(tx.undo), undo_len_at_sp)
        # Working copy really restored.
        self.assertEqual(tx.work["departments"][2]["code"], "SAL")
        self.assertEqual(tx.work["departments"][1]["code"], "TMP")
        out = tx.commit(PendingSetChecker(meter))
        self.assertTrue(out.committed, out.errors)
        # Final committed index has exactly one TMP.
        bucket = db.unique_index["dept_code_uq"][("TMP",)]
        self.assertEqual(bucket, {1})

    def test_nested_savepoints_rollback_scopes(self):
        db = build_seed()
        tx = Transaction(db, "T")
        tx.savepoint("outer")
        tx.insert("departments", {"id": 4, "code": "D4", "name": "O"})
        tx.savepoint("inner")
        tx.insert("employees", {"id": 902, "emp_code": "E902",
                                "dept_id": 4, "name": "I"})
        tx.update("departments", 4, name="changed")
        # Roll back inner: employee insert + d4 update undone, d4 insert kept.
        tx.rollback_to("inner")
        self.assertNotIn(902, tx.work["employees"])
        self.assertEqual(tx.work["departments"][4]["name"], "O")
        self.assertIn(4, tx.work["departments"])
        # New work after rollback is fine.
        tx.update("departments", 4, name="renamed")
        tx.release_savepoint("inner")
        # Rolling back outer removes the d4 insert too.
        tx.rollback_to("outer")
        self.assertNotIn(4, tx.work["departments"])
        self.assertEqual(tx.pending, frozenset())  # snapshot at outer was empty
        out = tx.commit(PendingSetChecker(CostMeter()))
        self.assertTrue(out.committed, out.errors)
        self.assertEqual(set(db.tables["departments"].rows), {1, 2, 3})

    def test_release_and_duplicate_savepoint_name(self):
        db = build_seed()
        tx = Transaction(db, "T")
        tx.savepoint("sp")
        tx.insert("departments", {"id": 4, "code": "D4", "name": "x"})
        tx.release_savepoint("sp")
        self.assertEqual(tx.savepoints, [])
        # Re-defining a name and rolling back to the latest works.
        tx.savepoint("sp")
        tx.insert("departments", {"id": 5, "code": "D5", "name": "y"})
        tx.savepoint("sp")
        tx.delete("departments", 4)
        tx.rollback_to("sp")  # latest marker: after d5 insert, before d4 delete
        self.assertIn(4, tx.work["departments"])
        self.assertIn(5, tx.work["departments"])

    def test_full_rollback_discards_private_changes(self):
        db = build_seed()
        tx = Transaction(db, "T")
        tx.insert("departments", {"id": 4, "code": "D4", "name": "x"})
        tx.rollback()
        self.assertEqual(tx.status, "aborted")
        with self.assertRaises(Exception):
            tx.commit(PendingSetChecker())
        self.assertNotIn(4, db.tables["departments"].rows)

    def test_rollback_to_unknown_savepoint_raises(self):
        tx = Transaction(build_seed(), "T")
        with self.assertRaises(Exception):
            tx.rollback_to("nope")


class TestFKScenarios(unittest.TestCase):
    def test_deferred_supplement_and_repair(self):
        rf, rp = assert_equivalent(self, s3_fk_supplement_delete())
        for r in (rf, rp):
            o = r.outcomes[0]
            self.assertTrue(o.committed, o.errors)
            d = r.db.dump()
            self.assertNotIn(9, d["departments"])       # d9 inserted+deleted
            self.assertNotIn(904, d["employees"])       # add+delete cancel
            self.assertEqual(d["employees"][903]["dept_id"], 1)

    def test_genuine_orphan_rejected_by_both(self):
        rf, rp = assert_equivalent(self, s5_fk_orphan())
        for r in (rf, rp):
            self.assertFalse(r.outcomes[0].committed)
            kinds = {e.kind for e in r.outcomes[0].errors}
            self.assertIn("fk_missing_parent", kinds)
            # Merge was rolled back: no orphan row in committed state.
            self.assertNotIn(905, r.db.tables["employees"].rows)

    def test_rollback_leaves_real_duplicate_that_check_catches(self):
        rf, rp = assert_equivalent(self, s6_rollback_dup_caught())
        for r in (rf, rp):
            o = r.outcomes[0]
            self.assertFalse(o.committed)
            self.assertTrue(any(e.constraint == "dept_code_uq"
                                and e.key == ("SAL",) for e in o.errors))
            # Aborted commit restores the merge -> seed codes untouched.
            self.assertEqual(r.db.tables["departments"].rows[1]["code"], "ENG")


class TestNaiveDeltaFoil(unittest.TestCase):
    def test_naive_ledger_false_positive_on_revoked_increment(self):
        # The correct strategies commit S7...
        rf, rp = run_both(s7_naive_delta_trap())
        self.assertTrue(rf.outcomes[0].committed, rf.outcomes[0].errors)
        self.assertTrue(rp.outcomes[0].committed, rp.outcomes[0].errors)
        # ...while the un-reconciled delta ledger invents a TMP duplicate.
        rn = replay(s7_naive_delta_trap(), "naive")
        o = rn.outcomes[0]
        self.assertFalse(o.committed)
        self.assertTrue(any(e.kind == "unique" and e.key == ("TMP",)
                            for e in o.errors), o.errors)
        # The correct (committing) replays leave the real index valid:
        # exactly one TMP row; the naive abort rolled its own merge back.
        self.assertEqual(rp.db.unique_index["dept_code_uq"].get(("TMP",)), {1})
        self.assertNotIn(
            ("TMP",), rn.db.unique_index["dept_code_uq"],
            "aborted naive commit must roll its merge back")

    def test_delta_ledger_records_and_is_not_restored_by_design(self):
        db = build_seed()
        ledger = DeltaLedger()
        tx = Transaction(db, "T", delta_ledger=ledger)
        tx.update("departments", 1, code="TMP")
        tx.savepoint("sp")
        tx.update("departments", 2, code="TMP")
        tx.rollback_to("sp")
        # The foil's ledger still carries the revoked leg's +1 on TMP.
        self.assertEqual(ledger.unique_delta[
            ("unique", "dept_code_uq", ("TMP",))], 2)
        self.assertIn(("unique", "dept_code_uq", ("SAL",)),
                      ledger.unique_delta)


class TestConcurrency(unittest.TestCase):
    def test_unique_race_both_orders(self):
        for order, winner in (("A_first", "A"), ("B_first", "B")):
            with self.subTest(order=order):
                s = s8_race_unique(order)
                rf, rp = assert_equivalent(self, s)
                for r in (rf, rp):
                    omap = {o.txid: o for o in r.outcomes}
                    self.assertTrue(omap[winner].committed)
                    loser = "B" if winner == "A" else "A"
                    self.assertFalse(omap[loser].committed)
                    self.assertTrue(any(
                        e.constraint == "dept_code_uq"
                        and e.key == ("SHARED",)
                        for e in omap[loser].errors))
                # Exactly one SHARED department survives.
                shared = [pk for pk, row in rf.db.tables["departments"].rows.items()
                          if row["code"] == "SHARED"]
                self.assertEqual(len(shared), 1)

    def test_lost_update_version_conflict(self):
        rf, rp = assert_equivalent(self, s10_lost_update())
        for r in (rf, rp):
            omap = {o.txid: o for o in r.outcomes}
            self.assertTrue(omap["A"].committed)
            self.assertEqual(verdict(omap["B"]), "conflict")
            self.assertIsNotNone(omap["B"].conflict)
            # A's write is the one that survives.
            self.assertEqual(r.db.tables["departments"].rows[1]["name"],
                             "Engineering-A")

    def test_fk_delete_race_commit_orders(self):
        # child removed first -> both commit; parent delete sees no children.
        s = s11_fk_delete_race(child_first=True)
        rf, rp = assert_equivalent(self, s)
        for r in (rf, rp):
            self.assertTrue(all(o.committed for o in r.outcomes))
            self.assertNotIn(2, r.db.tables["departments"].rows)
            self.assertNotIn(201, r.db.tables["employees"].rows)

        # parent commit first -> B fails the incoming-FK check; A later wins.
        s = s11_fk_delete_race(child_first=False)
        rf, rp = assert_equivalent(self, s)
        for r in (rf, rp):
            omap = {o.txid: o for o in r.outcomes}
            self.assertFalse(omap["B"].committed)
            self.assertTrue(omap["A"].committed)
            self.assertTrue(any(e.constraint == "emp_dept_fk"
                               for e in omap["B"].errors))
            # B's merge was rolled back: department 2 still there...
            self.assertIn(2, r.db.tables["departments"].rows)
            # ...and A's child deletion is the final net effect.
            self.assertNotIn(201, r.db.tables["employees"].rows)
            self.assertIn(2, r.db.tables["departments"].rows)

    def test_fk_supplement_race_orders(self):
        s = s13_fk_supplement_race(parent_first=True)
        rf, rp = assert_equivalent(self, s)
        for r in (rf, rp):
            self.assertTrue(all(o.committed for o in r.outcomes))
            self.assertIn(9, r.db.tables["departments"].rows)
            self.assertIn(909, r.db.tables["employees"].rows)

        s = s13_fk_supplement_race(parent_first=False)
        rf, rp = assert_equivalent(self, s)
        for r in (rf, rp):
            omap = {o.txid: o for o in r.outcomes}
            self.assertFalse(omap["B"].committed)  # child before parent
            self.assertTrue(omap["A"].committed)


class TestCostAccounting(unittest.TestCase):
    def test_pending_uses_far_fewer_units_on_small_touch(self):
        rf = replay(s2_savepoint_cancel(), "full")
        rp = replay(s2_savepoint_cancel(), "pending")
        self.assertLess(rp.meter.units, rf.meter.units)
        self.assertGreater(rf.meter.unique_entries_scanned, 0)
        self.assertGreater(rf.meter.fk_child_rows_scanned, 0)
        # Pending checks are pure point probes after the queue is restored.
        self.assertGreater(rp.meter.point_probes, 0)
        self.assertEqual(rp.meter.unique_entries_scanned, 0)
        self.assertEqual(rp.meter.fk_child_rows_scanned, 0)

    def test_cost_meter_delta_marks(self):
        m = CostMeter()
        mark = m.mark()
        m.charge(3, point_probes=3)
        d = m.delta(mark)
        self.assertEqual(d["units"], 3)
        self.assertEqual(d["point_probes"], 3)


# ---------------------------------------------------------------------------
# Randomized equivalence fuzz
# ---------------------------------------------------------------------------

CODE_POOL = ["C0", "C1", "C2", "ENG", "SAL", "HR", "SHARED", "TMP",
             "DUP", "X", "Y"]
EMP_CODE_POOL = ["E101", "E201", "E301", "EC0", "EC1", "E9", "SHARED-E"]


def gen_fuzz_script(rng: random.Random, idx: int) -> Script:
    """Generate an interleaved multi-txn script with valid savepoint ops."""
    s = Script(f"fuzz_{idx}_{rng.randrange(1 << 20)}", "randomized equivalence")
    n_tx = rng.randint(1, 4)
    programs: list[list[Step]] = []

    for ti in range(n_tx):
        tx = f"T{ti}"
        prog: list[Step] = [Step("begin", tx)]
        alive_d = {1, 2, 3}
        alive_e = {101, 201, 301}
        # savepoint stack: (name, alive_d snapshot, alive_e snapshot)
        sp_stack: list[tuple[str, set, set]] = []
        d_seq = 1000 + ti * 500
        e_seq = 5000 + ti * 500

        def fresh_did():
            nonlocal d_seq
            d_seq += 1
            return d_seq

        def fresh_eid():
            nonlocal e_seq
            e_seq += 1
            return e_seq

        n_ops = rng.randint(6, 22)
        for _ in range(n_ops):
            choice = rng.random()
            if choice < 0.18 and sp_stack:
                name = f"sp{len(sp_stack)}"
                prog.append(Step("savepoint", tx, (name,)))
                sp_stack.append((name, set(alive_d), set(alive_e)))
            elif choice < 0.30 and sp_stack:
                name, sd, se = rng.choice(sp_stack)
                prog.append(Step("rollback_to", tx, (name,)))
                alive_d, alive_e = set(sd), set(se)
                # Rollback to `name` destroys nested savepoints.
                k = next(i for i, sp in enumerate(sp_stack) if sp[0] == name)
                del sp_stack[k + 1:]
            elif choice < 0.38 and sp_stack:
                name, _, _ = rng.choice(sp_stack)
                prog.append(Step("release", tx, (name,)))
                k = next(i for i, sp in enumerate(sp_stack) if sp[0] == name)
                del sp_stack[k:]
            elif choice < 0.55:
                # insert department
                if rng.random() < 0.7 or not alive_d:
                    did = fresh_did()
                else:
                    did = rng.choice(sorted(alive_d))  # maybe overwrite
                code = rng.choice(CODE_POOL) if rng.random() < 0.8 \
                    else f"G{rng.randrange(30)}"
                prog.append(Step("insert", tx,
                                 ("departments",
                                  {"id": did, "code": code, "name": f"D{did}"})))
                alive_d.add(did)
            elif choice < 0.72:
                # insert employee (sometimes dangling)
                if rng.random() < 0.7 or not alive_e:
                    eid = fresh_eid()
                else:
                    eid = rng.choice(sorted(alive_e))
                if rng.random() < 0.85 and alive_d:
                    did = rng.choice(sorted(alive_d))
                else:
                    did = 9000 + rng.randrange(50)  # likely missing parent
                ecode = rng.choice(EMP_CODE_POOL)
                prog.append(Step("insert", tx,
                                 ("employees",
                                  {"id": eid, "emp_code": ecode,
                                   "dept_id": did, "name": f"E{eid}"})))
                alive_e.add(eid)
            elif choice < 0.86 and alive_d:
                did = rng.choice(sorted(alive_d))
                changes = {}
                if rng.random() < 0.6:
                    changes["code"] = rng.choice(CODE_POOL)
                if rng.random() < 0.5:
                    changes["name"] = f"N{rng.randrange(100)}"
                if changes:
                    prog.append(Step("update", tx,
                                     ("departments", did, changes)))
            elif choice < 0.94 and alive_e:
                eid = rng.choice(sorted(alive_e))
                changes = {}
                if rng.random() < 0.5:
                    changes["emp_code"] = rng.choice(EMP_CODE_POOL)
                if rng.random() < 0.7 and alive_d:
                    changes["dept_id"] = rng.choice(sorted(alive_d))
                if changes:
                    prog.append(Step("update", tx,
                                     ("employees", eid, changes)))
            else:
                # delete something
                if rng.random() < 0.5 and alive_d:
                    did = rng.choice(sorted(alive_d))
                    prog.append(Step("delete", tx, ("departments", did)))
                    alive_d.discard(did)
                elif alive_e:
                    eid = rng.choice(sorted(alive_e))
                    prog.append(Step("delete", tx, ("employees", eid)))
                    alive_e.discard(eid)
                else:
                    # Nothing alive to delete; insert a fresh department.
                    did = fresh_did()
                    prog.append(Step("insert", tx,
                                     ("departments",
                                      {"id": did, "code": rng.choice(CODE_POOL),
                                       "name": f"D{did}"})))
                    alive_d.add(did)
        prog.append(Step("commit", tx))
        programs.append(prog)

    # Deterministic round-robin-ish interleaving: each round pick a random
    # txn that still has steps and emit its next step.
    pointers = [0] * n_tx
    remaining = list(range(n_tx))
    while remaining:
        ti = rng.choice(remaining)
        prog = programs[ti]
        s.steps.append(prog[pointers[ti]])
        pointers[ti] += 1
        if pointers[ti] >= len(prog):
            remaining.remove(ti)
    return s


class TestRandomEquivalenceFuzz(unittest.TestCase):
    def test_300_random_scripts_full_vs_pending(self):
        rng = random.Random(20261203)
        for i in range(300):
            script = gen_fuzz_script(rng, i)
            with self.subTest(i=i, name=script.name):
                rf, rp = run_both(script)
                self.assertEqual(rf.protocol_errors, [],
                                 msg=f"full protocol errors: {rf.protocol_errors}")
                self.assertEqual(rp.protocol_errors, [],
                                 msg=f"pending protocol errors: {rp.protocol_errors}")
                ok, note = signatures_equal(rf, rp)
                self.assertTrue(ok, msg=f"script steps:\n"
                                        + "\n".join(f"  {st.kind} {st.tx} "
                                                    f"{st.args} {st.kwargs}"
                                                    for st in script.steps)
                                        + f"\n{note}\n"
                                        f"full={rf.signature()['commits']}\n"
                                        f"pend={rp.signature()['commits']}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
