"""Deterministic scripted replay and strategy comparison.

A Script is an ordered list of steps across named transactions.  The same
script is replayed from a fresh seed once per checker strategy; the canonical
outcome signature (per-commit verdicts + final committed tables) must match
between the two correct strategies (full scan and pending set).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .engine import Database, CostMeter, Transaction, CommitOutcome, EngineError
from .checkers import make_checker, DeltaLedger


# ---------------------------------------------------------------------------
# Script DSL
# ---------------------------------------------------------------------------

@dataclass
class Step:
    kind: str
    tx: str
    args: tuple = ()
    kwargs: dict = field(default_factory=dict)


class Script:
    """Fluent recorder for a deterministic transaction workload."""

    def __init__(self, name: str, description: str = ""):
        self.name = name
        self.description = description
        self.steps: list[Step] = []

    def _add(self, kind: str, tx: str, *args, **kwargs) -> "Script":
        self.steps.append(Step(kind, tx, args, kwargs))
        return self

    def begin(self, tx: str) -> "Script":
        return self._add("begin", tx)

    def savepoint(self, tx: str, name: str) -> "Script":
        return self._add("savepoint", tx, name)

    def rollback_to(self, tx: str, name: str) -> "Script":
        return self._add("rollback_to", tx, name)

    def release(self, tx: str, name: str) -> "Script":
        return self._add("release", tx, name)

    def rollback(self, tx: str) -> "Script":
        return self._add("rollback", tx)

    def insert(self, tx: str, table: str, row: dict) -> "Script":
        return self._add("insert", tx, table, row)

    def update(self, tx: str, table: str, pk: Any, **changes) -> "Script":
        return self._add("update", tx, table, pk, changes)

    def delete(self, tx: str, table: str, pk: Any) -> "Script":
        return self._add("delete", tx, table, pk)

    def commit(self, tx: str) -> "Script":
        return self._add("commit", tx)


# ---------------------------------------------------------------------------
# Replay result
# ---------------------------------------------------------------------------

@dataclass
class ReplayResult:
    script_name: str
    strategy: str
    db: Database
    outcomes: list[CommitOutcome]
    meter: CostMeter
    protocol_errors: list[str] = field(default_factory=list)

    @property
    def committed_txns(self) -> list[str]:
        return [o.txid for o in self.outcomes if o.committed]

    @property
    def aborted_txns(self) -> list[str]:
        return [o.txid for o in self.outcomes if not o.committed]

    def signature(self) -> dict:
        return {
            "script": self.script_name,
            "strategy": self.strategy,
            "commits": [
                {
                    "tx": o.txid,
                    "committed": o.committed,
                    # Normalize the two FK check perspectives
                    # (fk_missing_parent from a child scan vs fk_referenced
                    # from a parent-key probe) to the same (constraint, key).
                    "errors": sorted({
                        ("unique" if e.kind == "unique" else "fk",
                         e.constraint, tuple(e.key))
                        for e in o.errors}),
                    "conflict": (
                        None if o.conflict is None
                        else [o.conflict.table, o.conflict.pk,
                              o.conflict.base_version, o.conflict.cur_version]
                    ),
                }
                for o in self.outcomes
            ],
            "final": self.db.dump(),
        }

    def check_cost_total(self) -> dict:
        """Sum of per-commit checker+validation cost deltas."""
        totals: dict[str, int] = {}
        for o in self.outcomes:
            for k, v in o.cost.items():
                totals[k] = totals.get(k, 0) + v
        return totals


def replay(script: Script, strategy: str = "pending",
           seed_factory=None) -> ReplayResult:
    """Execute ``script`` against a fresh seed database.

    ``seed_factory`` defaults to scenarios.build_seed but is injectable to
    avoid import cycles in the fuzz tests.
    """
    if seed_factory is None:
        from .scenarios import build_seed
        seed_factory = build_seed

    meter = CostMeter()
    db = seed_factory(meter) if _accepts_meter(seed_factory) else seed_factory()
    db.meter = meter
    checker = make_checker(strategy, meter)
    ledger = DeltaLedger() if strategy == "naive" else None

    txns: dict[str, Transaction] = {}
    outcomes: list[CommitOutcome] = []
    protocol_errors: list[str] = []

    for step in script.steps:
        try:
            if step.kind == "begin":
                txns[step.tx] = Transaction(db, step.tx, delta_ledger=ledger)
            else:
                txn = txns.get(step.tx)
                if txn is None:
                    raise EngineError(f"step {step.kind} on unknown tx {step.tx}")
                if step.kind == "savepoint":
                    txn.savepoint(step.args[0])
                elif step.kind == "rollback_to":
                    txn.rollback_to(step.args[0])
                elif step.kind == "release":
                    txn.release_savepoint(step.args[0])
                elif step.kind == "rollback":
                    txn.rollback()
                elif step.kind == "insert":
                    table, row = step.args
                    txn.insert(table, row)
                elif step.kind == "update":
                    table, pk, changes = step.args
                    txn.update(table, pk, **changes)
                elif step.kind == "delete":
                    table, pk = step.args
                    txn.delete(table, pk)
                elif step.kind == "commit":
                    outcomes.append(txn.commit(checker))
                else:
                    raise EngineError(f"unknown step kind {step.kind}")
        except EngineError as exc:
            # Protocol mistakes in the script are recorded, not silently lost.
            protocol_errors.append(f"{step.kind} {step.tx}: {exc}")
            break

    return ReplayResult(
        script_name=script.name, strategy=strategy, db=db,
        outcomes=outcomes, meter=meter, protocol_errors=protocol_errors)


def _accepts_meter(fn) -> bool:
    import inspect
    try:
        sig = inspect.signature(fn)
        return any(p.name == "meter" or
                   p.kind == inspect.Parameter.VAR_POSITIONAL
                   for p in sig.parameters.values())
    except (TypeError, ValueError):
        return False


def signatures_equal(a: ReplayResult, b: ReplayResult) -> tuple[bool, str]:
    """Compare the logical outcome of two replays (ignores strategy name)."""
    sa, sb = a.signature(), b.signature()
    sa["strategy"] = sb["strategy"] = None
    if sa == sb:
        return True, "identical verdicts and final state"
    # Find first divergence for a useful message.
    if sa["commits"] != sb["commits"]:
        return False, f"commit verdicts differ:\n  {sa['commits']}\n  vs\n  {sb['commits']}"
    return False, "final committed state differs"
