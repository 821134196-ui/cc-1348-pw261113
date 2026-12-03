"""Commit-time constraint checkers and the cost model.

* FullScanChecker  — scan every unique index entry and every FK child row at
                     commit.  Cost is O(total indexed rows + FK edges).
* PendingSetChecker — evaluate only the Pending descriptors accumulated by the
                     transaction (and restored by savepoint rollback).  Cost is
                     O(distinct touched constraint keys).
* NaiveDeltaChecker — deliberate anti-pattern: a per-transaction index delta
                     ledger that is NEVER restored on savepoint rollback.  It
                     checks committed counts + accumulated deltas, so revoked
                     increments produce phantom violations.  Used only to
                     demonstrate the hazard called out in the task.
"""

from __future__ import annotations

from .engine import (
    CostMeter, ConstraintViolation, Pending, Transaction,
)


class Checker:
    name = "base"

    def __init__(self, meter: CostMeter | None = None):
        self.meter = meter or CostMeter()

    def check(self, txn: Transaction) -> list[ConstraintViolation]:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Strategy 1: commit-time full scan
# ---------------------------------------------------------------------------

class FullScanChecker(Checker):
    name = "full_scan"

    def check(self, txn: Transaction) -> list[ConstraintViolation]:
        db = txn.db
        violations: list[ConstraintViolation] = []

        # --- every unique index: any bucket with >1 pk is a duplicate ------
        for uc in db.uniques:
            index = db.unique_index[uc.name]
            for key, pks in index.items():
                self.meter.charge(len(pks), unique_entries_scanned=len(pks))
                if len(pks) > 1:
                    violations.append(ConstraintViolation(
                        "unique", uc.name, key,
                        f"duplicate {uc.columns}={key} on {uc.table}; "
                        f"rows={sorted(pks, key=str)}",
                        refs=sorted(pks, key=str)))

        # --- every FK: every child row must find its parent ----------------
        for fk in db.fks:
            child_table = db.tables[fk.child_table]
            for child_pk, row in child_table.rows.items():
                self.meter.charge(1, fk_child_rows_scanned=1)
                key = fk.child_key(row)
                self.meter.charge(1, point_probes=1)
                if not db.parent_exists(fk, key):
                    violations.append(ConstraintViolation(
                        "fk_missing_parent", fk.name, key,
                        f"{fk.child_table}.{fk.child_columns}={key} row "
                        f"{child_pk} has no parent in "
                        f"{fk.parent_table}.{fk.parent_columns}",
                        refs=[child_pk]))
        return violations


# ---------------------------------------------------------------------------
# Strategy 2: per-transaction pending-check set (pointwise)
# ---------------------------------------------------------------------------

class PendingSetChecker(Checker):
    name = "pending_set"

    def check(self, txn: Transaction) -> list[ConstraintViolation]:
        db = txn.db
        violations: list[ConstraintViolation] = []

        # Sorted only for deterministic report ordering; the set itself is
        # the transaction's maintained queue (already savepoint-restored).
        for item in sorted(txn.pending, key=Pending.sort_key):
            if item.kind == "unique":
                uc = db.unique_by_name[item.constraint]
                self.meter.charge(1, point_probes=1)
                bucket = db.unique_index[uc.name].get(item.key)
                if bucket:
                    self.meter.charge(len(bucket), bucket_entries_read=len(bucket))
                if bucket is not None and len(bucket) > 1:
                    violations.append(ConstraintViolation(
                        "unique", uc.name, item.key,
                        f"duplicate {uc.columns}={item.key} on {uc.table}; "
                        f"rows={sorted(bucket, key=str)}",
                        refs=sorted(bucket, key=str)))

            elif item.kind == "fk_out":
                fk = db.fk_by_name[item.constraint]
                # The descriptor may name a *historical* child key (the row
                # later moved to another key, or was deleted).  In the merged
                # candidate state the reverse index tells whether any final
                # child row still carries this key; if not, the descriptor is
                # stale and there is nothing to validate.
                self.meter.charge(1, point_probes=1)
                live_children = db.fk_reverse[fk.name].get(item.key)
                if not live_children:
                    continue
                self.meter.charge(1, point_probes=1)
                if not db.parent_exists(fk, item.key):
                    violations.append(ConstraintViolation(
                        "fk_missing_parent", fk.name, item.key,
                        f"{fk.child_table}.{fk.child_columns}={item.key} "
                        f"is still used by child rows "
                        f"{sorted(live_children, key=str)} but has no parent "
                        f"in {fk.parent_table}.{fk.parent_columns}"))

            elif item.kind == "fk_in":
                fk = db.fk_by_name[item.constraint]
                self.meter.charge(1, point_probes=1)
                children = db.fk_reverse[fk.name].get(item.key)
                if children:
                    self.meter.charge(len(children),
                                      bucket_entries_read=len(children))
                if children:
                    violations.append(ConstraintViolation(
                        "fk_referenced", fk.name, item.key,
                        f"parent key {fk.parent_table}."
                        f"{fk.parent_columns}={item.key} is still referenced "
                        f"by child rows {sorted(children, key=str)}",
                        refs=sorted(children, key=str)))
        return violations


# ---------------------------------------------------------------------------
# Strategy 3 (FOIL): naive delta ledger without savepoint reconciliation
# ---------------------------------------------------------------------------

class DeltaLedger:
    """Accumulates per-key index occurrence deltas.

    The bug modelled here: mutation deltas are appended on every operation but
    ROLLBACK TO SAVEPOINT only reverses the row working copy — the ledger is
    not restored.  At commit the checker trusts ``base_count + delta`` instead
    of inspecting the real (already-undone) index state.
    """

    def __init__(self):
        # ('unique', cname, key) -> delta occurrences
        self.unique_delta: dict[tuple, int] = {}
        # ('fk_edge', fname, child_key) -> delta child rows
        self.fk_delta: dict[tuple, int] = {}
        self.recorded_ops = 0

    def record(self, table_name: str, old: dict | None, new: dict | None,
               db) -> None:
        self.recorded_ops += 1
        for uc in db.uniques:
            if uc.table != table_name:
                continue
            if old is not None:
                k = ("unique", uc.name, uc.key_of(old))
                self.unique_delta[k] = self.unique_delta.get(k, 0) - 1
            if new is not None:
                k = ("unique", uc.name, uc.key_of(new))
                self.unique_delta[k] = self.unique_delta.get(k, 0) + 1
        for fk in db.fks:
            if fk.child_table != table_name:
                continue
            if old is not None:
                k = ("fk_edge", fk.name, fk.child_key(old))
                self.fk_delta[k] = self.fk_delta.get(k, 0) - 1
            if new is not None:
                k = ("fk_edge", fk.name, fk.child_key(new))
                self.fk_delta[k] = self.fk_delta.get(k, 0) + 1


class NaiveDeltaChecker(Checker):
    """Checks ``committed base + unreconciled delta`` — the wrong approach."""

    name = "naive_delta"

    def check(self, txn: Transaction) -> list[ConstraintViolation]:
        db = txn.db
        ledger: DeltaLedger = txn.delta_ledger  # type: ignore[assignment]
        violations: list[ConstraintViolation] = []
        if ledger is None:
            return violations

        for (kind, cname, key), delta in sorted(
                ledger.unique_delta.items(), key=lambda kv: str(kv[0])):
            uc = db.unique_by_name[cname]
            base = len(db.unique_index[cname].get(key, ()))
            self.meter.charge(1, point_probes=1)
            projected = base + delta
            if projected > 1:
                violations.append(ConstraintViolation(
                    "unique", cname, key,
                    f"[naive-delta] projected count {projected} "
                    f"(base={base}, delta={delta}); rolled-back increments "
                    f"may still be counted"))

        for (kind, fname, key), delta in sorted(
                ledger.fk_delta.items(), key=lambda kv: str(kv[0])):
            fk = db.fk_by_name[fname]
            base_edges = len(db.fk_reverse[fname].get(key, ()))
            self.meter.charge(1, point_probes=1)
            projected_edges = base_edges + delta
            # A child-key edge must resolve to an existing parent.  The naive
            # ledger tracks edge counts, not parent existence; approximate by
            # checking the committed parent index plus delta sign.
            parent_exists = db.parent_exists(fk, key)
            if projected_edges > 0 and not parent_exists:
                violations.append(ConstraintViolation(
                    "fk_missing_parent", fname, key,
                    f"[naive-delta] projected edges={projected_edges} "
                    f"(base={base_edges}, delta={delta}) without parent"))
        return violations


CHECKERS = {
    "full": FullScanChecker,
    "pending": PendingSetChecker,
    "naive": NaiveDeltaChecker,
}


def make_checker(strategy: str, meter: CostMeter | None = None) -> Checker:
    if strategy not in CHECKERS:
        raise ValueError(f"unknown strategy {strategy!r}; "
                         f"choose from {sorted(CHECKERS)}")
    return CHECKERS[strategy](meter)
