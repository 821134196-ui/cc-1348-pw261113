#!/usr/bin/env python3
"""Run the table-engine prototype comparison and write results/.

Usage:
    python3 demo.py            # all scenarios + scaling experiment
    python3 demo.py --quick    # skip the largest scaling point
"""

from __future__ import annotations

import csv
import json
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from table_engine.engine import Database, CostMeter, Transaction
from table_engine.replay import replay, signatures_equal
from table_engine.scenarios import all_scenarios, build_seed, TASK_COVERAGE

RESULTS_DIR = os.path.join(ROOT, "results")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def verdict_of(outcome) -> str:
    if outcome.conflict is not None:
        return f"ABORT commit_conflict({outcome.conflict.table}#{outcome.conflict.pk})"
    if outcome.committed:
        return "COMMIT"
    codes = sorted({f"{e.kind}:{e.constraint}" for e in outcome.errors})
    return "ABORT " + ";".join(codes)


def verdict_map(result) -> dict:
    return {o.txid: verdict_of(o) for o in result.outcomes}


def norm_verdict_map(result) -> dict:
    """Canonical per-tx verdict: normalized constraint+key conflict sets."""
    out = {}
    for c in result.signature()["commits"]:
        if c["committed"]:
            out[c["tx"]] = "COMMIT"
        elif c["conflict"] is not None:
            cf = c["conflict"]
            out[c["tx"]] = f"ABORT commit_conflict({cf[0]}#{cf[1]})"
        else:
            tags = [f"{kind}:{cname}={tuple(key)}"
                    for kind, cname, key in c["errors"]]
            out[c["tx"]] = "ABORT " + ";".join(tags)
    return out


def cost_row(result) -> dict:
    m = result.meter.as_dict()
    return {
        "units": m["units"],
        "unique_entries_scanned": m["unique_entries_scanned"],
        "fk_child_rows_scanned": m["fk_child_rows_scanned"],
        "point_probes": m["point_probes"],
        "bucket_entries_read": m["bucket_entries_read"],
        "version_checks": m["version_checks"],
    }


def mid_swap_trace() -> dict:
    """Show the transient duplicate that deferral is what makes legal."""
    db = build_seed()
    tx = Transaction(db, "trace")
    seed_counts: dict[str, int] = {}
    for row in db.tables["departments"].rows.values():
        seed_counts[row["code"]] = seed_counts.get(row["code"], 0) + 1
    tx.update("departments", 1, code="SAL")
    work_codes = [r["code"] for r in tx.work["departments"].values()]
    counts = {c: work_codes.count(c) for c in sorted(set(work_codes))}
    pending_after_first = [
        (p.kind, p.constraint, p.key)
        for p in sorted(tx.pending, key=lambda p: p.sort_key())
    ]
    tx.update("departments", 2, code="ENG")
    final_codes = sorted(r["code"] for r in tx.work["departments"].values())
    return {
        "seed_code_counts": seed_counts,
        "after_first_update_work_counts": counts,
        "after_first_update_pending_keys": pending_after_first,
        "after_second_update_codes": final_codes,
    }


# ---------------------------------------------------------------------------
# Scaling experiment: fixed small touch set vs growing committed table
# ---------------------------------------------------------------------------

def build_scale_seed(n: int, meter: CostMeter | None = None) -> Database:
    db = Database(meter=meter)
    db.create_table("departments", ["id", "code", "name"], pk="id")
    db.create_table("employees", ["id", "emp_code", "dept_id", "name"], pk="id")
    db.add_unique("dept_code_uq", "departments", ("code",))
    db.add_unique("emp_code_uq", "employees", ("emp_code",))
    db.add_fk("emp_dept_fk", "employees", ("dept_id",),
              "departments", ("id",))
    for i in range(1, n + 1):
        db.seed_row("departments", {
            "id": i, "code": f"D{i:06d}", "name": f"Dept {i}"})
        db.seed_row("employees", {
            "id": 100000 + i, "emp_code": f"E{i:06d}",
            "dept_id": i, "name": f"Emp {i}"})
    return db


def scale_script():
    from table_engine.replay import Script
    s = Script("scale_touch", "fixed ~12-key touch set on a growing seed")
    s.begin("T")
    s.update("T", "departments", 1, code="X1")
    s.update("T", "departments", 2, code="X2")
    s.insert("T", "departments", {"id": 900001, "code": "NEWBIG",
                                   "name": "New"})
    s.insert("T", "employees", {"id": 900002, "emp_code": "ENEW",
                                "dept_id": 1, "name": "NewEmp"})
    s.delete("T", "employees", 100001)
    s.savepoint("T", "sp")
    s.update("T", "departments", 3, code="BADTMP")
    s.rollback_to("T", "sp")
    s.commit("T")
    return s


def scaling_experiment(quick: bool) -> list[dict]:
    sizes = [100, 1000] if quick else [100, 1000, 10000]
    script = scale_script()
    rows = []
    for n in sizes:
        factory = lambda meter=None, n=n: build_scale_seed(n, meter)
        rf = replay(script, "full", seed_factory=factory)
        rp = replay(script, "pending", seed_factory=factory)
        same, msg = signatures_equal(rf, rp)
        cf, cp = cost_row(rf), cost_row(rp)
        rows.append({
            "n_departments": n, "n_employees": n,
            "full": cf, "pending": cp,
            "equivalent": same, "equivalence_note": msg,
            "speedup_units": round(cf["units"] / max(cp["units"], 1), 2),
            # pending checker charges exactly one point probe per distinct
            # restored Pending descriptor -> probe count == queue size.
            "pending_distinct_keys": cp["point_probes"],
        })
    return rows


# ---------------------------------------------------------------------------
# Main matrix
# ---------------------------------------------------------------------------

def run_matrix() -> list[dict]:
    matrix = []
    for script in all_scenarios():
        rf = replay(script, "full")
        rp = replay(script, "pending")
        same, note = signatures_equal(rf, rp)
        entry = {
            "name": script.name,
            "description": script.description,
            "full_verdicts": verdict_map(rf),
            "pending_verdicts": verdict_map(rp),
            "full_norm": norm_verdict_map(rf),
            "pending_norm": norm_verdict_map(rp),
            "naive_verdicts": None,
            "equivalent": same,
            "equivalence_note": note,
            "full_cost": cost_row(rf),
            "pending_cost": cost_row(rp),
            "speedup_units": round(
                rf.meter.units / max(rp.meter.units, 1), 2),
            "protocol_errors_full": rf.protocol_errors,
            "protocol_errors_pending": rp.protocol_errors,
        }
        if script.name.startswith("S7"):
            rn = replay(script, "naive")
            entry["naive_verdicts"] = verdict_map(rn)
            entry["naive_cost"] = cost_row(rn)
        matrix.append(entry)
    return matrix


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------

def md_table(headers, rows) -> str:
    def esc(x):
        return str(x).replace("|", "\\|").replace("\n", " ")
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join("---" for _ in headers) + " |"]
    for r in rows:
        out.append("| " + " | ".join(esc(c) for c in r) + " |")
    return "\n".join(out)


def render_report(matrix, scale, trace) -> str:
    L = []
    L.append("# 表引擎原型：延迟唯一性/引用检查 × 全量扫描 vs 待核对集合\n")
    L.append(f"生成日期：{date.today().isoformat()} ｜ Python {sys.version.split()[0]} "
             f"｜ 纯标准库、单进程确定性重放\n")

    L.append("## 1. 机制要点\n")
    L.append("- 所有唯一性（含主键/唯一索引）与外键检查延迟到 `COMMIT`；事务内维护私有工作副本与 undo 日志。")
    L.append("- 每个变更向事务级 `pending` 集合登记受影响的约束键（unique / fk_out / fk_in）；"
             "`SAVEPOINT` 记录 undo 长度与 pending 快照，`ROLLBACK TO` 同时反向撤销行变更并**恢复 pending 集合**，"
             "被撤销的索引增量不会进入提交检查。")
    L.append("- 提交顺序：行版本冲突校验（first-committer-wins）→ 把**净变更**合并进已提交库并维护索引 → "
             "执行检查器 → 失败则回滚合并；成功则推进版本号。")
    L.append("- 两种正确策略在**同一份脚本、同一种提交顺序、同一份种子**上重放，对比判定签名（各事务提交/中止原因 + 最终表内容）与检查成本。\n")

    L.append("## 2. 交换唯一值为什么必须延迟检查\n")
    L.append("种子：`departments(1, ENG)`、`(2, SAL)`。执行 `UPDATE d1 SET code='SAL'` 后、第二条更新之前，"
             "事务私有工作副本中的 code 计数为：\n")
    L.append("```json")
    L.append(json.dumps(trace, ensure_ascii=False, indent=2))
    L.append("```\n")
    L.append("此时 `SAL` 出现两次——立即检查会在第一条语句就拒绝交换；延迟到两条更新完成后，`ENG<->SAL` 交换成立并提交。\n")

    L.append("## 3. 同事务重放：判定结果与检查成本（14 个脚本）\n")
    rows = []
    all_equiv = True
    for e in matrix:
        all_equiv &= e["equivalent"] and not e["protocol_errors_full"] \
            and not e["protocol_errors_pending"]
        fv = "; ".join(f"{k}:{v}" for k, v in e["full_norm"].items())
        pv = "; ".join(f"{k}:{v}" for k, v in e["pending_norm"].items())
        fc, pc = e["full_cost"], e["pending_cost"]
        rows.append([
            e["name"],
            fv,
            pv,
            "✅一致" if e["equivalent"] else "❌不一致",
            fc["units"],
            pc["units"],
            f"{e['speedup_units']}×",
        ])
    L.append(md_table(
        ["场景", "全量扫描判定", "待核对集合判定", "结果等价",
         "全量成本(单位)", "待核对成本(单位)", "成本比"],
        rows))
    L.append("")
    L.append(f"**两种正确策略在全部 {len(matrix)} 个脚本上的判定与最终状态"
             f"{'完全一致 ✅' if all_equiv else '存在分歧 ❌'}。**\n")

    L.append("成本单位定义：顺序扫描一个索引/表条目计 1；一次索引点查（hash probe）计 1；"
             "读取命中桶内条目按实际数量计；行版本校验每次计 1。索引维护成本两种策略完全相同（同一批变更），不计入检查成本。\n")

    L.append("### 3.1 成本结构明细\n")
    L.append(md_table(
        ["场景", "全:唯一扫描条目", "全:FK子行扫描", "全:点查", "全:桶条目", "全:版本校验",
         "待:唯一扫描", "待:FK扫描", "待:点查", "待:桶条目", "待:版本校验"],
        [[e["name"],
          e["full_cost"]["unique_entries_scanned"],
          e["full_cost"]["fk_child_rows_scanned"],
          e["full_cost"]["point_probes"],
          e["full_cost"]["bucket_entries_read"],
          e["full_cost"]["version_checks"],
          e["pending_cost"]["unique_entries_scanned"],
          e["pending_cost"]["fk_child_rows_scanned"],
          e["pending_cost"]["point_probes"],
          e["pending_cost"]["bucket_entries_read"],
          e["pending_cost"]["version_checks"]]
         for e in matrix]))
    L.append("")

    L.append("## 4. 保存点回退与“已撤销索引增量”陷阱\n")
    s7 = next(e for e in matrix if e["name"] == "S7_naive_delta_trap")
    L.append("S7 脚本：`d1: ENG→TMP`（保留）→ `SAVEPOINT sp` → `d2: SAL→TMP`（随后 `ROLLBACK TO sp`）。"
             "回退后真实最终状态是 `d1=TMP, d2=SAL`，唯一约束有效。三种实现的结果：\n")
    L.append(md_table(
        ["实现", "事务判定", "检查成本(单位)", "说明"],
        [
            ["FullScanChecker（全量扫描真实索引）",
             "; ".join(f"{k}={v}" for k, v in s7["full_verdicts"].items()),
             s7["full_cost"]["units"], "扫描回退后的真实索引，TMP 仅 1 条 → 提交"],
            ["PendingSetChecker（pending 随保存点恢复）",
             "; ".join(f"{k}={v}" for k, v in s7["pending_verdicts"].items()),
             s7["pending_cost"]["units"],
             "回滚把 pending 恢复到 sp 快照，撤销腿的 TMP 描述符被移除 → 提交"],
            ["NaiveDeltaChecker（增量账本不随回滚恢复，反面教材）",
             "; ".join(f"{k}={v}" for k, v in (s7["naive_verdicts"] or {}).items()),
             s7["naive_cost"]["units"],
             "仍计入已撤销的 d2→TMP 增量，投影 TMP 计数=2 → 误报唯一冲突、错误中止"],
        ]))
    L.append("")
    L.append("S6 则是反向对照：回滚后确实留下 `d1=d2=SAL` 的真实重复，全量与待核对两种正确策略都在提交时中止——"
             "说明回滚恢复的是**真实状态与检查队列**，而不是把问题“回滚没”。\n")

    L.append("## 5. 覆盖矩阵（任务要求的三类场景）\n")
    for topic, names in TASK_COVERAGE:
        L.append(f"### {topic}")
        for n in names:
            if n.endswith("*"):
                matched = [e["name"] for e in matrix if e["name"].startswith(n[:-1])]
            else:
                matched = [n]
            for mn in matched:
                e = next((x for x in matrix if x["name"] == mn), None)
                if e is None:
                    continue
                fv = "; ".join(e["full_norm"].values())
                pv = "; ".join(e["pending_norm"].values())
                L.append(f"- `{mn}` — {e['description']}")
                L.append(f"  - 全量：`{fv}`（{e['full_cost']['units']} 单位）；"
                         f"待核对：`{pv}`（{e['pending_cost']['units']} 单位）；"
                         f"等价：{'✅' if e['equivalent'] else '❌'}")
        L.append("")

    L.append("## 6. 规模实验：固定触碰集合 vs 全量扫描\n")
    L.append("种子为 N 个部门 + N 个员工（每个员工归属一个部门）；工作负载固定触碰约 10 个约束键"
             "（两个 code 更新、一个部门插入、一个员工插入/删除、一个保存点内回滚的更新）。\n")
    rows = []
    for r in scale:
        rows.append([
            r["n_departments"],
            r["full"]["units"],
            r["full"]["unique_entries_scanned"],
            r["full"]["fk_child_rows_scanned"],
            r["full"]["point_probes"],
            r["pending"]["units"],
            r["pending"]["point_probes"],
            f'{r["speedup_units"]}×',
            "✅" if r["equivalent"] else "❌",
        ])
    L.append(md_table(
        ["N=部门=员工", "全量成本", "全量:唯一条目", "全量:FK子行", "全量:点查",
         "待核对成本", "待核对:点查", "成本比", "结果等价"],
        rows))
    L.append("")
    L.append("全量扫描成本随基表大小 O(N) 线性增长；待核对集合成本只随事务触碰的不同键数增长 O(k)，"
             "且两者在每个规模点的提交/中止判定与最终状态完全相同。\n")

    L.append("## 7. 复现方式\n")
    L.append("```bash")
    L.append("python3 demo.py            # 生成 results/report.md、results.json、costs.csv")
    L.append("python3 -m unittest test_engine -v   # 单元 + 随机等价性测试")
    L.append("```\n")
    return "\n".join(L)


def main() -> int:
    quick = "--quick" in sys.argv
    os.makedirs(RESULTS_DIR, exist_ok=True)

    print("=== 表引擎原型：同事务重放对比 ===")
    trace = mid_swap_trace()
    print("[trace] 交换前计数:", trace["seed_code_counts"])
    print("[trace] 第一条更新后工作副本计数:", trace["after_first_update_work_counts"],
          "-> 立即检查会在此失败，延迟检查允许继续")

    matrix = run_matrix()
    print(f"\n{'场景':<34} {'全量判定':<46} {'待核对判定':<46} {'等价':<4} "
          f"全量/待成本")
    all_ok = True
    for e in matrix:
        fv = " ".join(e["full_verdicts"].values())
        pv = " ".join(e["pending_verdicts"].values())
        print(f"{e['name']:<34} {fv:<46} {pv:<46} "
              f"{'OK' if e['equivalent'] else 'DIFF':<4} "
              f"{e['full_cost']['units']}/{e['pending_cost']['units']} "
              f"({e['speedup_units']}x)")
        all_ok &= e["equivalent"]
        if e["naive_verdicts"]:
            nv = " ".join(e["naive_verdicts"].values())
            print(f"  └─ naive_delta 反例: {nv}  cost={e['naive_cost']['units']}")

    print("\n=== 规模实验 ===")
    scale = scaling_experiment(quick)
    for r in scale:
        print(f"N={r['n_departments']:>6}: full={r['full']['units']:>6}  "
              f"pending={r['pending']['units']:>4}  "
              f"speedup={r['speedup_units']:>8}x  equivalent={r['equivalent']}")
        all_ok &= r["equivalent"]

    report = render_report(matrix, scale, trace)
    with open(os.path.join(RESULTS_DIR, "report.md"), "w", encoding="utf-8") as f:
        f.write(report)
    with open(os.path.join(RESULTS_DIR, "results.json"), "w", encoding="utf-8") as f:
        json.dump({"generated": date.today().isoformat(),
                   "trace": trace, "scenarios": matrix,
                   "scaling": scale}, f, ensure_ascii=False, indent=2)
    with open(os.path.join(RESULTS_DIR, "costs.csv"), "w", newline="",
              encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["scope", "name", "strategy", "units",
                   "unique_entries_scanned", "fk_child_rows_scanned",
                   "point_probes", "bucket_entries_read", "version_checks"])
        for e in matrix:
            for strat, c in (("full", e["full_cost"]),
                             ("pending", e["pending_cost"])):
                w.writerow(["scenario", e["name"], strat, c["units"],
                            c["unique_entries_scanned"], c["fk_child_rows_scanned"],
                            c["point_probes"], c["bucket_entries_read"],
                            c["version_checks"]])
            if e.get("naive_cost"):
                c = e["naive_cost"]
                w.writerow(["scenario", e["name"], "naive", c["units"],
                            c["unique_entries_scanned"], c["fk_child_rows_scanned"],
                            c["point_probes"], c["bucket_entries_read"],
                            c["version_checks"]])
        for r in scale:
            for strat, c in (("full", r["full"]), ("pending", r["pending"])):
                w.writerow(["scaling", f"N={r['n_departments']}", strat,
                            c["units"], c["unique_entries_scanned"],
                            c["fk_child_rows_scanned"], c["point_probes"],
                            c["bucket_entries_read"], c["version_checks"]])

    print(f"\n报告已写入 {RESULTS_DIR}/report.md, results.json, costs.csv")
    print("总体等价性:", "ALL MATCH ✅" if all_ok else "MISMATCH ❌")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
