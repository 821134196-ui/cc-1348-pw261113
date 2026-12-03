"""Pointwise table-engine prototype — core.

Design goals (see /workspace/README.md):

* Uniqueness and foreign-key checks are *deferred to commit*.
* Transactions support nested named savepoints with rollback-to; the
  per-transaction pending-check set is restored together with the undo log,
  so increments revoked by a savepoint rollback can never be checked.
* Mutations live in a private working copy (snapshot at BEGIN) with an undo
  log.  At COMMIT we (1) validate first-committer-wins row versions,
  (2) merge the *net* changes into the committed database while maintaining
  unique / FK-reverse indexes, (3) run the configured commit checker, and
  (4) either finalize versions or roll the merge back.
* CostMeter counts the primitive operations performed by a checker so the
  full-scan and pending-set strategies can be compared on identical replays.

The engine is single-process and deterministic: concurrency is simulated by
an explicit, scripted interleaving of transaction steps (see replay.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------------------
# Errors / outcomes
# ---------------------------------------------------------------------------

class EngineError(Exception):
    """Protocol / usage error (unknown table, bad savepoint, ...)."""


class ConstraintViolation(Exception):
    """A deferred constraint failed at commit."""

    def __init__(self, kind: str, constraint: str, key: tuple, detail: str,
                 refs: Optional[list] = None):
        self.kind = kind            # 'unique' | 'fk_missing_parent' | 'fk_referenced'
        self.constraint = constraint
        self.key = tuple(key)
        self.detail = detail
        self.refs = refs or []
        super().__init__(f"[{kind}] {constraint} key={key}: {detail}")

    def signature(self) -> tuple:
        return (self.kind, self.constraint, self.key)


class CommitConflictError(Exception):
    """Write-write / version conflict detected at commit (OCC first-writer)."""

    def __init__(self, table: str, pk: Any, base_version: int, cur_version: int):
        self.table = table
        self.pk = pk
        self.base_version = base_version
        self.cur_version = cur_version
        super().__init__(
            f"commit conflict on {table}({pk}): snapshot version {base_version} "
            f"but committed version is {cur_version}")


# ---------------------------------------------------------------------------
# Cost meter
# ---------------------------------------------------------------------------

_COUNTERS = (
    "units",
    "unique_entries_scanned",   # index entries visited by a full unique scan
    "fk_child_rows_scanned",    # child rows visited by a full FK scan
    "point_probes",             # hash/index point lookups
    "bucket_entries_read",      # entries read inside a looked-up bucket
    "version_checks",          # row-version validations at commit
)


@dataclass
class CostMeter:
    """Accumulates primitive check operations. One visited entry/probe = 1 unit."""

    units: int = 0
    unique_entries_scanned: int = 0
    fk_child_rows_scanned: int = 0
    point_probes: int = 0
    bucket_entries_read: int = 0
    version_checks: int = 0

    def charge(self, units: int = 1, **categories: int) -> None:
        self.units += units
        for name, value in categories.items():
            if name not in _COUNTERS:
                raise KeyError(f"unknown meter category {name}")
            setattr(self, name, getattr(self, name) + value)

    def mark(self) -> tuple:
        return tuple(getattr(self, name) for name in _COUNTERS)

    def delta(self, mark: tuple) -> dict:
        cur = tuple(getattr(self, name) for name in _COUNTERS)
        return {name: cur[i] - mark[i] for i, name in enumerate(_COUNTERS)}

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in _COUNTERS}


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UniqueConstraint:
    name: str
    table: str
    columns: tuple

    def key_of(self, row: dict) -> tuple:
        return tuple(row[c] for c in self.columns)


@dataclass(frozen=True)
class ForeignKey:
    name: str
    child_table: str
    child_columns: tuple
    parent_table: str
    parent_columns: tuple
    # Name of the UniqueConstraint (or PK) index on the parent columns.
    parent_index: Optional[str] = None

    def child_key(self, row: dict) -> tuple:
        return tuple(row[c] for c in self.child_columns)

    def parent_key(self, row: dict) -> tuple:
        return tuple(row[c] for c in self.parent_columns)


class Table:
    def __init__(self, name: str, columns: list, pk: str = "id"):
        self.name = name
        self.columns = list(columns)
        self.pk = pk
        if pk not in self.columns:
            self.columns.insert(0, pk)
        self.rows: dict[Any, dict] = {}


class Database:
    """Committed state: tables, constraint catalogs and maintained indexes."""

    def __init__(self, meter: Optional[CostMeter] = None):
        self.tables: dict[str, Table] = {}
        self.uniques: list[UniqueConstraint] = []
        self.fks: list[ForeignKey] = []
        self.unique_by_name: dict[str, UniqueConstraint] = {}
        self.fk_by_name: dict[str, ForeignKey] = {}
        # unique index: constraint name -> {key: set(pk)}
        self.unique_index: dict[str, dict[tuple, set]] = {}
        # FK reverse index: fk name -> {child key: set(child pk)}
        self.fk_reverse: dict[str, dict[tuple, set]] = {}
        # Per-pk committed version, bumped on every commit that writes the pk.
        self.row_versions: dict[tuple[str, Any], int] = {}
        self.commit_count = 0
        self.meter = meter or CostMeter()

    # -- schema -----------------------------------------------------------
    def create_table(self, name: str, columns: list, pk: str = "id") -> Table:
        if name in self.tables:
            raise EngineError(f"table {name} already exists")
        self.tables[name] = Table(name, columns, pk)
        return self.tables[name]

    def add_unique(self, name: str, table: str, columns) -> UniqueConstraint:
        if name in self.unique_by_name:
            raise EngineError(f"constraint {name} already exists")
        if table not in self.tables:
            raise EngineError(f"unknown table {table}")
        cols = tuple(columns)
        for c in cols:
            if c not in self.tables[table].columns:
                raise EngineError(f"column {table}.{c} unknown")
        uc = UniqueConstraint(name, table, cols)
        self.uniques.append(uc)
        self.unique_by_name[name] = uc
        self.unique_index[name] = {}
        # Backfill from existing rows (seed order).
        for pk, row in self.tables[table].rows.items():
            self._unique_add(uc, uc.key_of(row), pk)
        return uc

    def add_fk(self, name: str, child_table: str, child_columns,
               parent_table: str, parent_columns,
               parent_index: Optional[str] = None) -> ForeignKey:
        if name in self.fk_by_name:
            raise EngineError(f"constraint {name} already exists")
        if child_table not in self.tables or parent_table not in self.tables:
            raise EngineError("fk references unknown table")
        cc, pc = tuple(child_columns), tuple(parent_columns)
        for c in cc:
            if c not in self.tables[child_table].columns:
                raise EngineError(f"column {child_table}.{c} unknown")
        for c in pc:
            if c not in self.tables[parent_table].columns:
                raise EngineError(f"column {parent_table}.{c} unknown")
        if parent_index is None:
            pt = self.tables[parent_table]
            if pc == (pt.pk,):
                parent_index = f"__pk__{parent_table}"
            else:
                raise EngineError("fk parent columns need a declared unique index")
        fk = ForeignKey(name, child_table, cc, parent_table, pc, parent_index)
        self.fks.append(fk)
        self.fk_by_name[name] = fk
        self.fk_reverse[name] = {}
        for pk, row in self.tables[child_table].rows.items():
            self._fk_rev_add(fk, fk.child_key(row), pk)
        return fk

    # -- index maintenance (committed state) ------------------------------
    def _unique_add(self, uc: UniqueConstraint, key: tuple, pk: Any) -> None:
        self.unique_index[uc.name].setdefault(key, set()).add(pk)

    def _unique_remove(self, uc: UniqueConstraint, key: tuple, pk: Any) -> None:
        bucket = self.unique_index[uc.name].get(key)
        if bucket is not None:
            bucket.discard(pk)
            if not bucket:
                del self.unique_index[uc.name][key]

    def _fk_rev_add(self, fk: ForeignKey, key: tuple, child_pk: Any) -> None:
        self.fk_reverse[fk.name].setdefault(key, set()).add(child_pk)

    def _fk_rev_remove(self, fk: ForeignKey, key: tuple, child_pk: Any) -> None:
        bucket = self.fk_reverse[fk.name].get(key)
        if bucket is not None:
            bucket.discard(child_pk)
            if not bucket:
                del self.fk_reverse[fk.name][key]

    def _row_indexes_add(self, table_name: str, row: dict) -> None:
        pk = row[self.tables[table_name].pk]
        for uc in self.uniques:
            if uc.table == table_name:
                self._unique_add(uc, uc.key_of(row), pk)
        for fk in self.fks:
            if fk.child_table == table_name:
                self._fk_rev_add(fk, fk.child_key(row), pk)

    def _row_indexes_remove(self, table_name: str, row: dict) -> None:
        pk = row[self.tables[table_name].pk]
        for uc in self.uniques:
            if uc.table == table_name:
                self._unique_remove(uc, uc.key_of(row), pk)
        for fk in self.fks:
            if fk.child_table == table_name:
                self._fk_rev_remove(fk, fk.child_key(row), pk)

    def seed_row(self, table_name: str, row: dict) -> None:
        """Load a committed seed row; maintains indexes, no version bump."""
        t = self.tables[table_name]
        pk = row[t.pk]
        if pk in t.rows:
            raise EngineError(f"seed duplicate pk {table_name}({pk})")
        t.rows[pk] = dict(row)
        self._row_indexes_add(table_name, row)

    def _put_row(self, table_name: str, pk: Any, row: dict) -> None:
        """Commit-merge upsert with index maintenance."""
        t = self.tables[table_name]
        old = t.rows.get(pk)
        if old is not None:
            self._row_indexes_remove(table_name, old)
        t.rows[pk] = dict(row)
        self._row_indexes_add(table_name, row)

    def _delete_row(self, table_name: str, pk: Any) -> None:
        old = self.tables[table_name].rows.pop(pk, None)
        if old is not None:
            self._row_indexes_remove(table_name, old)

    # -- parent lookup used by FK checks ----------------------------------
    def parent_exists(self, fk: ForeignKey, parent_key: tuple) -> bool:
        if fk.parent_index and fk.parent_index.startswith("__pk__"):
            table = self.tables[fk.parent_table]
            if len(parent_key) != 1:
                return False
            return parent_key[0] in table.rows
        idx = self.unique_index.get(fk.parent_index)
        return bool(idx and parent_key in idx)

    def dump(self) -> dict:
        """Canonical committed state for result comparison."""
        out = {}
        for name, t in self.tables.items():
            out[name] = {pk: dict(row) for pk, row in sorted(t.rows.items(),
                                                            key=lambda kv: str(kv[0]))}
        return out


# ---------------------------------------------------------------------------
# Pending-check descriptor
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Pending:
    """One constraint key that a transaction must (re)check at commit."""

    kind: str        # 'unique' | 'fk_out' | 'fk_in'
    constraint: str  # constraint name
    table: str       # owner table of the key
    key: tuple       # key values in the constraint's column order

    def sort_key(self) -> tuple:
        return (self.kind, self.constraint, self.table, tuple(map(str, self.key)))


@dataclass
class Savepoint:
    name: str
    undo_len: int
    pending: frozenset  # snapshot of txn.pending at savepoint creation


@dataclass
class CommitOutcome:
    txid: str
    committed: bool = False
    errors: list = field(default_factory=list)          # list[ConstraintViolation]
    conflict: Optional[CommitConflictError] = None
    cost: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.committed

    def error_codes(self) -> list:
        if self.conflict is not None:
            return ["commit_conflict"]
        return [e.signature()[0] + ":" + e.constraint for e in self.errors]


# ---------------------------------------------------------------------------
# Transaction
# ---------------------------------------------------------------------------

class Transaction:
    """Private working copy + undo log + savepoints + pending-check set."""

    def __init__(self, db: Database, txid: str, delta_ledger=None):
        self.db = db
        self.txid = txid
        # Private snapshot (deep enough: rows are flat dicts of scalars).
        self.snapshot: dict[str, dict] = {
            name: {pk: dict(row) for pk, row in t.rows.items()}
            for name, t in db.tables.items()
        }
        self.work: dict[str, dict] = {
            name: {pk: dict(row) for pk, row in t.rows.items()}
            for name, t in db.tables.items()
        }
        self.snapshot_versions = dict(db.row_versions)
        self.undo: list[tuple] = []          # (table, pk, before_row|None)
        self.savepoints: list[Savepoint] = []
        self.pending: set[Pending] = set()
        self.status = "active"               # active | committed | aborted
        # Optional hook used by the deliberately-buggy NaiveDeltaChecker foil.
        self.delta_ledger = delta_ledger

    # -- mutation primitives ----------------------------------------------
    def _touch_pending(self, table_name: str, old: Optional[dict],
                       new: Optional[dict]) -> None:
        # Unique keys: every old/new key is a candidate; a stale key is
        # harmless for uniqueness (a bucket with 0/1 entry never violates).
        for uc in self.db.uniques:
            if uc.table == table_name:
                if old is not None:
                    self.pending.add(Pending("unique", uc.name, table_name,
                                             uc.key_of(old)))
                if new is not None:
                    self.pending.add(Pending("unique", uc.name, table_name,
                                             uc.key_of(new)))
        # Outgoing FK edges of this table (this table is the child side).
        for fk in self.db.fks:
            if fk.child_table == table_name:
                if old is not None:
                    self.pending.add(Pending("fk_out", fk.name, table_name,
                                             fk.child_key(old)))
                if new is not None:
                    self.pending.add(Pending("fk_out", fk.name, table_name,
                                             fk.child_key(new)))
        # Incoming FK edges where this table is the parent side.  A check is
        # only needed when a parent key actually disappears (row deleted or
        # parent-key columns changed); touching an unrelated column leaves
        # every reference intact.
        for fk in self.db.fks:
            if fk.parent_table != table_name:
                continue
            old_key = fk.parent_key(old) if old is not None else None
            new_key = fk.parent_key(new) if new is not None else None
            if old is not None and (new is None or old_key != new_key):
                self.pending.add(Pending("fk_in", fk.name, table_name,
                                         old_key))

    def _apply(self, table_name: str, pk: Any, new_row: Optional[dict]) -> None:
        if table_name not in self.db.tables:
            raise EngineError(f"unknown table {table_name}")
        work_table = self.work[table_name]
        old = work_table.get(pk)
        old_copy = dict(old) if old is not None else None
        self.undo.append((table_name, pk, old_copy))
        if new_row is None:
            work_table.pop(pk, None)
        else:
            if self.db.tables[table_name].pk not in new_row:
                new_row = dict(new_row)
                new_row[self.db.tables[table_name].pk] = pk
            work_table[pk] = dict(new_row)
        self._touch_pending(table_name, old_copy, new_row)
        if self.delta_ledger is not None:
            self.delta_ledger.record(table_name, old_copy, new_row, self.db)

    def insert(self, table_name: str, row: dict) -> "Transaction":
        t = self.db.tables[table_name]
        pk = row.get(t.pk)
        if pk is None:
            raise EngineError(f"insert into {table_name} missing pk {t.pk}")
        self._apply(table_name, pk, dict(row))
        return self

    def update(self, table_name: str, pk: Any, **changes) -> "Transaction":
        t = self.db.tables[table_name]
        if t.pk in changes and changes[t.pk] != pk:
            raise EngineError("primary key is immutable in this prototype")
        if pk not in self.work[table_name]:
            raise EngineError(f"update missing row {table_name}({pk})")
        for col in changes:
            if col not in t.columns:
                raise EngineError(f"unknown column {table_name}.{col}")
        new_row = dict(self.work[table_name][pk])
        new_row.update(changes)
        self._apply(table_name, pk, new_row)
        return self

    def delete(self, table_name: str, pk: Any) -> "Transaction":
        if pk not in self.work[table_name]:
            raise EngineError(f"delete missing row {table_name}({pk})")
        self._apply(table_name, pk, None)
        return self

    # -- savepoints --------------------------------------------------------
    def savepoint(self, name: str) -> "Transaction":
        if not name or not isinstance(name, str):
            raise EngineError("savepoint name required")
        self.savepoints.append(Savepoint(name, len(self.undo),
                                         frozenset(self.pending)))
        return self

    def rollback_to(self, name: str) -> "Transaction":
        matches = [i for i, sp in enumerate(self.savepoints) if sp.name == name]
        if not matches:
            raise EngineError(f"no such savepoint {name}")
        idx = matches[-1]  # most recent definition wins
        sp = self.savepoints[idx]
        # Reverse the undo suffix -> working copy restored to the marker.
        while len(self.undo) > sp.undo_len:
            table_name, pk, before = self.undo.pop()
            if before is None:
                self.work[table_name].pop(pk, None)
            else:
                self.work[table_name][pk] = dict(before)
        # The revoked increments must not survive in the check queue.
        self.pending = set(sp.pending)
        # Rollback to a savepoint destroys savepoints nested inside it; the
        # named savepoint itself remains (SQL semantics).
        del self.savepoints[idx + 1:]
        return self

    def release_savepoint(self, name: str) -> "Transaction":
        matches = [i for i, sp in enumerate(self.savepoints) if sp.name == name]
        if not matches:
            raise EngineError(f"no such savepoint {name}")
        idx = matches[-1]
        del self.savepoints[idx:]
        return self

    def rollback(self) -> None:
        """Full transaction rollback: discard the private working copy."""
        self.status = "aborted"
        self.work = {name: {} for name in self.work}
        self.pending.clear()
        self.undo.clear()
        self.savepoints.clear()

    # -- commit ------------------------------------------------------------
    def net_changes(self) -> dict:
        """Net (table, pk) -> final row dict or None(tombstone) vs snapshot."""
        net: dict[tuple[str, Any], Optional[dict]] = {}
        for name in self.db.tables:
            snap = self.snapshot[name]
            work = self.work[name]
            for pk, row in work.items():
                base = snap.get(pk)
                if base is None or base != row:
                    net[(name, pk)] = dict(row)
            for pk in snap:
                if pk not in work:
                    net[(name, pk)] = None
        return net

    def commit(self, checker) -> CommitOutcome:
        if self.status != "active":
            raise EngineError(f"transaction {self.txid} is {self.status}")
        meter = self.db.meter
        mark = meter.mark()
        outcome = CommitOutcome(self.txid)

        net = self.net_changes()

        # 1) First-committer-wins version validation on every net-written pk.
        for (table_name, pk) in sorted(net, key=lambda x: (x[0], str(x[1]))):
            meter.charge(1, version_checks=1)
            base_v = self.snapshot_versions.get((table_name, pk), 0)
            cur_v = self.db.row_versions.get((table_name, pk), 0)
            if cur_v != base_v:
                outcome.conflict = CommitConflictError(
                    table_name, pk, base_v, cur_v)
                outcome.committed = False
                self.status = "aborted"
                outcome.cost = meter.delta(mark)
                return outcome

        # 2) Merge net changes into committed state (indexes maintained).
        merge_undo: list[tuple] = []
        for (table_name, pk), row in sorted(net.items(),
                                             key=lambda x: (x[0], str(x[1]))):
            before = self.db.tables[table_name].rows.get(pk)
            merge_undo.append((table_name, pk,
                               dict(before) if before is not None else None))
            if row is None:
                self.db._delete_row(table_name, pk)
            else:
                self.db._put_row(table_name, pk, row)

        # 3) Deferred constraint check against the merged candidate state.
        violations = checker.check(self)
        if violations:
            for table_name, pk, before in reversed(merge_undo):
                if before is None:
                    self.db._delete_row(table_name, pk)
                else:
                    self.db._put_row(table_name, pk, before)
            outcome.errors = violations
            outcome.committed = False
            self.status = "aborted"
            outcome.cost = meter.delta(mark)
            return outcome

        # 4) Commit: bump versions / commit seq.
        for (table_name, pk) in net:
            self.db.row_versions[(table_name, pk)] = \
                self.db.row_versions.get((table_name, pk), 0) + 1
        self.db.commit_count += 1
        outcome.committed = True
        outcome.cost = meter.delta(mark)
        return outcome
