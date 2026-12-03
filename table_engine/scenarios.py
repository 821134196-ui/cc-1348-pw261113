"""Seed schema and the canonical transaction-replay scenarios.

Schema
------
departments(id PK, code UNIQUE, name)
employees(id PK, emp_code UNIQUE, dept_id FK -> departments(id), name)

Scenario index (each script is replayed with every checker strategy):

S1 swap_unique ............ swap two unique codes via a transient collision
S2 savepoint_cancel ....... insert/update/delete cancel + nested savepoints +
                            rollback-to restoring the pending set
S3 fk_supplement_delete ... dangling child -> supplement parent -> cancel
                            reference -> delete parent -> repair before commit
S4 unique_violation ....... genuine duplicate unique key at commit
S5 fk_orphan .............. genuine dangling FK at commit
S6 rollback_dup_caught .... rollback to savepoint leaves a real duplicate that
                            the deferred check must still catch
S7 naive_delta_trap ...... rollback leaves VALID final state; the un-reconciled
                            naive delta ledger emits a phantom violation
S8 race_unique ............ two txns insert the same unique code (commit order A)
S9 race_unique_reverse .... same ops, opposite commit order
S10 lost_update .......... write-write version conflict on one row
S11 fk_delete_race_child_first ... remove child ref, then delete parent (ok)
S12 fk_delete_race_parent_first .. parent commits while child ref uncommitted
S13 fk_supplement_race .... parent/child insert race, both commit orders
"""

from __future__ import annotations

from .engine import Database, CostMeter
from .replay import Script


def build_seed(meter: CostMeter | None = None) -> Database:
    db = Database(meter=meter)
    db.create_table("departments", ["id", "code", "name"], pk="id")
    db.create_table("employees", ["id", "emp_code", "dept_id", "name"], pk="id")
    db.add_unique("dept_code_uq", "departments", ("code",))
    db.add_unique("emp_code_uq", "employees", ("emp_code",))
    db.add_fk("emp_dept_fk", "employees", ("dept_id",),
              "departments", ("id",))

    db.seed_row("departments", {"id": 1, "code": "ENG", "name": "Engineering"})
    db.seed_row("departments", {"id": 2, "code": "SAL", "name": "Sales"})
    db.seed_row("departments", {"id": 3, "code": "HR", "name": "Human Resources"})

    db.seed_row("employees", {"id": 101, "emp_code": "E101",
                              "dept_id": 1, "name": "Alice"})
    db.seed_row("employees", {"id": 201, "emp_code": "E201",
                              "dept_id": 2, "name": "Bob"})
    db.seed_row("employees", {"id": 301, "emp_code": "E301",
                              "dept_id": 3, "name": "Carol"})
    return db


# ---------------------------------------------------------------------------
# S1: swap unique values (deferred checks make the mid-swap collision legal)
# ---------------------------------------------------------------------------

def s1_swap_unique() -> Script:
    s = Script("S1_swap_unique",
               "Swap departments code ENG<->SAL; the first update temporarily "
               "duplicates SAL, which only a deferred commit check can permit.")
    s.begin("T")
    s.update("T", "departments", 1, code="SAL")   # d1=SAL collides with d2
    s.update("T", "departments", 2, code="ENG")   # swap completes
    s.commit("T")
    return s


# ---------------------------------------------------------------------------
# S2: cancellation chain + nested savepoints + pending-set restoration
# ---------------------------------------------------------------------------

def s2_savepoint_cancel() -> Script:
    s = Script("S2_savepoint_cancel",
               "Insert/update/delete chain nets to zero; nested savepoints; "
               "ROLLBACK TO inner discards a colliding code update and its "
               "pending descriptors; releases keep the surviving changes.")
    s.begin("T")
    # --- chain that cancels itself entirely -----------------------------
    s.insert("T", "employees",
             {"id": 901, "emp_code": "E901", "dept_id": 1, "name": "Cancel"})
    s.update("T", "employees", 901, dept_id=2)
    s.update("T", "employees", 901, dept_id=1)
    s.delete("T", "employees", 901)
    # --- nested savepoints with a rolled-back bad leg --------------------
    s.savepoint("T", "outer")
    s.insert("T", "departments",
             {"id": 4, "code": "NEW", "name": "NewDept"})
    s.insert("T", "employees",
             {"id": 902, "emp_code": "E902", "dept_id": 4, "name": "SP"})
    s.savepoint("T", "inner")
    # This leg creates a transient duplicate ENG (d4 -> ENG vs d1=ENG)...
    s.update("T", "departments", 4, code="ENG")
    # ...and is then revoked along with its pending descriptors.
    s.rollback_to("T", "inner")
    # Surviving work: d4=NEW, emp902 references d4; move it to d1.
    s.update("T", "employees", 902, dept_id=1)
    s.release("T", "inner")
    s.release("T", "outer")
    s.commit("T")
    return s


# ---------------------------------------------------------------------------
# S3: deferred FK — dangling reference, supplement parent, cancel, repair
# ---------------------------------------------------------------------------

def s3_fk_supplement_delete() -> Script:
    s = Script("S3_fk_supplement_delete",
                "Insert a child pointing at a missing department, then "
                "supplement the parent; add+delete a reference (cancellation); "
                "delete the supplemented parent and repair the child before "
                "commit so the final state is valid.")
    s.begin("T")
    # 1) dangling reference first — immediate FK check would reject here.
    s.insert("T", "employees",
             {"id": 903, "emp_code": "E903", "dept_id": 9, "name": "LateParent"})
    # 2) 补: insert the missing parent.
    s.insert("T", "departments",
             {"id": 9, "code": "D9", "name": "Supplied"})
    # 3) 先补引用后删引用: add a reference and delete it -> cancels.
    s.insert("T", "employees",
             {"id": 904, "emp_code": "E904", "dept_id": 1, "name": "AddedThenRemoved"})
    s.delete("T", "employees", 904)
    # 4) delete the supplied parent while 903 still points at it...
    s.delete("T", "departments", 9)
    # 5) repair: move 903 to an existing department before commit.
    s.update("T", "employees", 903, dept_id=1)
    s.commit("T")
    return s


# ---------------------------------------------------------------------------
# S4 / S5: genuine constraint violations (both strategies must reject)
# ---------------------------------------------------------------------------

def s4_unique_violation() -> Script:
    s = Script("S4_unique_violation",
               "Insert a department whose code already exists; deferred "
               "unique check at commit must abort.")
    s.begin("T")
    s.insert("T", "departments",
             {"id": 10, "code": "ENG", "name": "Duplicate"})
    s.commit("T")
    return s


def s5_fk_orphan() -> Script:
    s = Script("S5_fk_orphan",
               "Insert an employee referencing a nonexistent department; "
               "deferred FK check at commit must abort.")
    s.begin("T")
    s.insert("T", "employees",
             {"id": 905, "emp_code": "E905", "dept_id": 999, "name": "Orphan"})
    s.commit("T")
    return s


# ---------------------------------------------------------------------------
# S6: rollback to savepoint leaves a REAL duplicate -> check must catch it
# ---------------------------------------------------------------------------

def s6_rollback_dup_caught() -> Script:
    s = Script("S6_rollback_dup_caught",
               "Swap's first leg survives the savepoint while the second leg "
               "is rolled back, leaving d1=d2=SAL; the commit check must flag "
               "the true final duplicate (rollback does not erase reality).")
    s.begin("T")
    s.update("T", "departments", 1, code="SAL")   # first leg (kept)
    s.savepoint("T", "sp")
    s.update("T", "departments", 2, code="ENG")   # second leg (revoked)
    s.rollback_to("T", "sp")
    s.commit("T")
    return s


# ---------------------------------------------------------------------------
# S7: the stale-delta trap (naive checker false positive; correct pass)
# ---------------------------------------------------------------------------

def s7_naive_delta_trap() -> Script:
    s = Script("S7_naive_delta_trap",
               "After ROLLBACK TO sp the real final state is valid "
               "(d1=TMP, d2=SAL). A delta ledger that was not restored still "
               "counts the revoked d2->TMP increment and projects TMP count=2.")
    s.begin("T")
    s.update("T", "departments", 1, code="TMP")   # kept leg: ENG -> TMP
    s.savepoint("T", "sp")
    s.update("T", "departments", 2, code="TMP")   # revoked leg: SAL -> TMP
    s.rollback_to("T", "sp")
    s.commit("T")
    return s


# ---------------------------------------------------------------------------
# S8/S9: concurrent unique-value race, both commit orders
# ---------------------------------------------------------------------------

def s8_race_unique(order: str = "A_first") -> Script:
    s = Script(f"S8_race_unique_{order}",
               "Two transactions insert different department pks with the "
               "same unique code SHARED; the second committer loses the "
               "deferred uniqueness check (commit conflict on constraint).")
    s.begin("A")
    s.begin("B")
    s.insert("A", "departments",
             {"id": 10, "code": "SHARED", "name": "RaceA"})
    s.insert("B", "departments",
             {"id": 11, "code": "SHARED", "name": "RaceB"})
    if order == "A_first":
        s.commit("A")
        s.commit("B")
    else:
        s.commit("B")
        s.commit("A")
    return s


# ---------------------------------------------------------------------------
# S10: concurrent write-write conflict on the same row
# ---------------------------------------------------------------------------

def s10_lost_update() -> Script:
    s = Script("S10_lost_update",
               "Both transactions update department 1; first commit wins, "
               "the second gets a version CommitConflict before constraint "
               "checking.")
    s.begin("A")
    s.begin("B")
    s.update("A", "departments", 1, name="Engineering-A")
    s.update("B", "departments", 1, name="Engineering-B")
    s.commit("A")
    s.commit("B")
    return s


# ---------------------------------------------------------------------------
# S11/S12: concurrent parent-delete vs child-reference removal race
# ---------------------------------------------------------------------------

def s11_fk_delete_race(child_first: bool = True) -> Script:
    tag = "child_first" if child_first else "parent_first"
    s = Script(f"S11_fk_delete_race_{tag}",
               "A deletes employee 201 (the only child of department 2); "
               "B deletes department 2. Commit order decides whether B's "
               "deferred incoming-FK check sees the child.")
    s.begin("A")
    s.begin("B")
    s.delete("A", "employees", 201)
    s.delete("B", "departments", 2)
    if child_first:
        s.commit("A")   # reference removed and merged first
        s.commit("B")   # parent delete now valid
    else:
        s.commit("B")   # parent delete sees uncommitted child -> FK abort
        s.commit("A")   # child removal still commits
    return s


# ---------------------------------------------------------------------------
# S13: concurrent supplement race (parent insert vs dangling child insert)
# ---------------------------------------------------------------------------

def s13_fk_supplement_race(parent_first: bool = True) -> Script:
    tag = "parent_first" if parent_first else "child_first"
    s = Script(f"S13_fk_supplement_race_{tag}",
               "A inserts department 9 (parent); B inserts employee 909 "
               "referencing dept 9. Whoever commits second validates against "
               "the merged committed state.")
    s.begin("A")
    s.begin("B")
    s.insert("A", "departments",
             {"id": 9, "code": "D9", "name": "RaceParent"})
    s.insert("B", "employees",
             {"id": 909, "emp_code": "E909", "dept_id": 9, "name": "RaceChild"})
    if parent_first:
        s.commit("A")
        s.commit("B")
    else:
        s.commit("B")   # parent not yet committed -> FK violation
        s.commit("A")
    return s


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def all_scenarios() -> list[Script]:
    return [
        s1_swap_unique(),
        s2_savepoint_cancel(),
        s3_fk_supplement_delete(),
        s4_unique_violation(),
        s5_fk_orphan(),
        s6_rollback_dup_caught(),
        s7_naive_delta_trap(),
        s8_race_unique("A_first"),
        s8_race_unique("B_first"),
        s10_lost_update(),
        s11_fk_delete_race(child_first=True),
        s11_fk_delete_race(child_first=False),
        s13_fk_supplement_race(parent_first=True),
        s13_fk_supplement_race(parent_first=False),
    ]


TASK_COVERAGE = [
    ("交换唯一值", ["S1_swap_unique", "S6_rollback_dup_caught",
                  "S8_race_unique_A_first", "S8_race_unique_B_first"]),
    ("插入/更新/删除抵消 + 嵌套保存点回退", ["S2_savepoint_cancel",
                                    "S7_naive_delta_trap"]),
    ("先补后删引用（延迟外键）", ["S3_fk_supplement_delete",
                            "S13_fk_supplement_race_parent_first",
                            "S13_fk_supplement_race_child_first"]),
    ("并发事务提交冲突", ["S8_race_unique_A_first", "S8_race_unique_B_first",
                  "S10_lost_update", "S11_fk_delete_race_child_first",
                  "S11_fk_delete_race_parent_first",
                  "S13_fk_supplement_race_*"]),
]
