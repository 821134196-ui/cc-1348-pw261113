# 表引擎原型：延迟唯一性/引用检查 × 全量扫描 vs 待核对集合

生成日期：2026-12-03 ｜ Python 3.11.2 ｜ 纯标准库、单进程确定性重放

## 1. 机制要点

- 所有唯一性（含主键/唯一索引）与外键检查延迟到 `COMMIT`；事务内维护私有工作副本与 undo 日志。
- 每个变更向事务级 `pending` 集合登记受影响的约束键（unique / fk_out / fk_in）；`SAVEPOINT` 记录 undo 长度与 pending 快照，`ROLLBACK TO` 同时反向撤销行变更并**恢复 pending 集合**，被撤销的索引增量不会进入提交检查。
- 提交顺序：行版本冲突校验（first-committer-wins）→ 把**净变更**合并进已提交库并维护索引 → 执行检查器 → 失败则回滚合并；成功则推进版本号。
- 两种正确策略在**同一份脚本、同一种提交顺序、同一份种子**上重放，对比判定签名（各事务提交/中止原因 + 最终表内容）与检查成本。

## 2. 交换唯一值为什么必须延迟检查

种子：`departments(1, ENG)`、`(2, SAL)`。执行 `UPDATE d1 SET code='SAL'` 后、第二条更新之前，事务私有工作副本中的 code 计数为：

```json
{
  "seed_code_counts": {
    "ENG": 1,
    "SAL": 1,
    "HR": 1
  },
  "after_first_update_work_counts": {
    "HR": 1,
    "SAL": 2
  },
  "after_first_update_pending_keys": [
    [
      "unique",
      "dept_code_uq",
      [
        "ENG"
      ]
    ],
    [
      "unique",
      "dept_code_uq",
      [
        "SAL"
      ]
    ]
  ],
  "after_second_update_codes": [
    "ENG",
    "HR",
    "SAL"
  ]
}
```

此时 `SAL` 出现两次——立即检查会在第一条语句就拒绝交换；延迟到两条更新完成后，`ENG<->SAL` 交换成立并提交。

## 3. 同事务重放：判定结果与检查成本（14 个脚本）

| 场景 | 全量扫描判定 | 待核对集合判定 | 结果等价 | 全量成本(单位) | 待核对成本(单位) | 成本比 |
| --- | --- | --- | --- | --- | --- | --- |
| S1_swap_unique | T:COMMIT | T:COMMIT | ✅一致 | 14 | 6 | 2.33× |
| S2_savepoint_cancel | T:COMMIT | T:COMMIT | ✅一致 | 18 | 12 | 1.5× |
| S3_fk_supplement_delete | T:COMMIT | T:COMMIT | ✅一致 | 16 | 9 | 1.78× |
| S4_unique_violation | T:ABORT unique:dept_code_uq=('ENG',) | T:ABORT unique:dept_code_uq=('ENG',) | ✅一致 | 14 | 4 | 3.5× |
| S5_fk_orphan | T:ABORT fk:emp_dept_fk=(999,) | T:ABORT fk:emp_dept_fk=(999,) | ✅一致 | 16 | 5 | 3.2× |
| S6_rollback_dup_caught | T:ABORT unique:dept_code_uq=('SAL',) | T:ABORT unique:dept_code_uq=('SAL',) | ✅一致 | 13 | 5 | 2.6× |
| S7_naive_delta_trap | T:COMMIT | T:COMMIT | ✅一致 | 13 | 4 | 3.25× |
| S8_race_unique_A_first | A:COMMIT; B:ABORT unique:dept_code_uq=('SHARED',) | A:COMMIT; B:ABORT unique:dept_code_uq=('SHARED',) | ✅一致 | 29 | 7 | 4.14× |
| S8_race_unique_B_first | B:COMMIT; A:ABORT unique:dept_code_uq=('SHARED',) | B:COMMIT; A:ABORT unique:dept_code_uq=('SHARED',) | ✅一致 | 29 | 7 | 4.14× |
| S10_lost_update | A:COMMIT; B:ABORT commit_conflict(departments#1) | A:COMMIT; B:ABORT commit_conflict(departments#1) | ✅一致 | 14 | 4 | 3.5× |
| S11_fk_delete_race_child_first | A:COMMIT; B:COMMIT | A:COMMIT; B:COMMIT | ✅一致 | 19 | 6 | 3.17× |
| S11_fk_delete_race_parent_first | B:ABORT fk:emp_dept_fk=(2,); A:COMMIT | B:ABORT fk:emp_dept_fk=(2,); A:COMMIT | ✅一致 | 22 | 7 | 3.14× |
| S13_fk_supplement_race_parent_first | A:COMMIT; B:COMMIT | A:COMMIT; B:COMMIT | ✅一致 | 31 | 8 | 3.88× |
| S13_fk_supplement_race_child_first | B:ABORT fk:emp_dept_fk=(9,); A:COMMIT | B:ABORT fk:emp_dept_fk=(9,); A:COMMIT | ✅一致 | 30 | 8 | 3.75× |

**两种正确策略在全部 14 个脚本上的判定与最终状态完全一致 ✅。**

成本单位定义：顺序扫描一个索引/表条目计 1；一次索引点查（hash probe）计 1；读取命中桶内条目按实际数量计；行版本校验每次计 1。索引维护成本两种策略完全相同（同一批变更），不计入检查成本。

### 3.1 成本结构明细

| 场景 | 全:唯一扫描条目 | 全:FK子行扫描 | 全:点查 | 全:桶条目 | 全:版本校验 | 待:唯一扫描 | 待:FK扫描 | 待:点查 | 待:桶条目 | 待:版本校验 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S1_swap_unique | 6 | 3 | 3 | 0 | 2 | 0 | 0 | 2 | 2 | 2 |
| S2_savepoint_cancel | 8 | 4 | 4 | 0 | 2 | 0 | 0 | 8 | 2 | 2 |
| S3_fk_supplement_delete | 7 | 4 | 4 | 0 | 1 | 0 | 0 | 7 | 1 | 1 |
| S4_unique_violation | 7 | 3 | 3 | 0 | 1 | 0 | 0 | 1 | 2 | 1 |
| S5_fk_orphan | 7 | 4 | 4 | 0 | 1 | 0 | 0 | 3 | 1 | 1 |
| S6_rollback_dup_caught | 6 | 3 | 3 | 0 | 1 | 0 | 0 | 2 | 2 | 1 |
| S7_naive_delta_trap | 6 | 3 | 3 | 0 | 1 | 0 | 0 | 2 | 1 | 1 |
| S8_race_unique_A_first | 15 | 6 | 6 | 0 | 2 | 0 | 0 | 2 | 3 | 2 |
| S8_race_unique_B_first | 15 | 6 | 6 | 0 | 2 | 0 | 0 | 2 | 3 | 2 |
| S10_lost_update | 6 | 3 | 3 | 0 | 2 | 0 | 0 | 1 | 1 | 2 |
| S11_fk_delete_race_child_first | 9 | 4 | 4 | 0 | 2 | 0 | 0 | 4 | 0 | 2 |
| S11_fk_delete_race_parent_first | 10 | 5 | 5 | 0 | 2 | 0 | 0 | 4 | 1 | 2 |
| S13_fk_supplement_race_parent_first | 15 | 7 | 7 | 0 | 2 | 0 | 0 | 4 | 2 | 2 |
| S13_fk_supplement_race_child_first | 14 | 7 | 7 | 0 | 2 | 0 | 0 | 4 | 2 | 2 |

## 4. 保存点回退与“已撤销索引增量”陷阱

S7 脚本：`d1: ENG→TMP`（保留）→ `SAVEPOINT sp` → `d2: SAL→TMP`（随后 `ROLLBACK TO sp`）。回退后真实最终状态是 `d1=TMP, d2=SAL`，唯一约束有效。三种实现的结果：

| 实现 | 事务判定 | 检查成本(单位) | 说明 |
| --- | --- | --- | --- |
| FullScanChecker（全量扫描真实索引） | T=COMMIT | 13 | 扫描回退后的真实索引，TMP 仅 1 条 → 提交 |
| PendingSetChecker（pending 随保存点恢复） | T=COMMIT | 4 | 回滚把 pending 恢复到 sp 快照，撤销腿的 TMP 描述符被移除 → 提交 |
| NaiveDeltaChecker（增量账本不随回滚恢复，反面教材） | T=ABORT unique:dept_code_uq | 4 | 仍计入已撤销的 d2→TMP 增量，投影 TMP 计数=2 → 误报唯一冲突、错误中止 |

S6 则是反向对照：回滚后确实留下 `d1=d2=SAL` 的真实重复，全量与待核对两种正确策略都在提交时中止——说明回滚恢复的是**真实状态与检查队列**，而不是把问题“回滚没”。

## 5. 覆盖矩阵（任务要求的三类场景）

### 交换唯一值
- `S1_swap_unique` — Swap departments code ENG<->SAL; the first update temporarily duplicates SAL, which only a deferred commit check can permit.
  - 全量：`COMMIT`（14 单位）；待核对：`COMMIT`（6 单位）；等价：✅
- `S6_rollback_dup_caught` — Swap's first leg survives the savepoint while the second leg is rolled back, leaving d1=d2=SAL; the commit check must flag the true final duplicate (rollback does not erase reality).
  - 全量：`ABORT unique:dept_code_uq=('SAL',)`（13 单位）；待核对：`ABORT unique:dept_code_uq=('SAL',)`（5 单位）；等价：✅
- `S8_race_unique_A_first` — Two transactions insert different department pks with the same unique code SHARED; the second committer loses the deferred uniqueness check (commit conflict on constraint).
  - 全量：`COMMIT; ABORT unique:dept_code_uq=('SHARED',)`（29 单位）；待核对：`COMMIT; ABORT unique:dept_code_uq=('SHARED',)`（7 单位）；等价：✅
- `S8_race_unique_B_first` — Two transactions insert different department pks with the same unique code SHARED; the second committer loses the deferred uniqueness check (commit conflict on constraint).
  - 全量：`COMMIT; ABORT unique:dept_code_uq=('SHARED',)`（29 单位）；待核对：`COMMIT; ABORT unique:dept_code_uq=('SHARED',)`（7 单位）；等价：✅

### 插入/更新/删除抵消 + 嵌套保存点回退
- `S2_savepoint_cancel` — Insert/update/delete chain nets to zero; nested savepoints; ROLLBACK TO inner discards a colliding code update and its pending descriptors; releases keep the surviving changes.
  - 全量：`COMMIT`（18 单位）；待核对：`COMMIT`（12 单位）；等价：✅
- `S7_naive_delta_trap` — After ROLLBACK TO sp the real final state is valid (d1=TMP, d2=SAL). A delta ledger that was not restored still counts the revoked d2->TMP increment and projects TMP count=2.
  - 全量：`COMMIT`（13 单位）；待核对：`COMMIT`（4 单位）；等价：✅

### 先补后删引用（延迟外键）
- `S3_fk_supplement_delete` — Insert a child pointing at a missing department, then supplement the parent; add+delete a reference (cancellation); delete the supplemented parent and repair the child before commit so the final state is valid.
  - 全量：`COMMIT`（16 单位）；待核对：`COMMIT`（9 单位）；等价：✅
- `S13_fk_supplement_race_parent_first` — A inserts department 9 (parent); B inserts employee 909 referencing dept 9. Whoever commits second validates against the merged committed state.
  - 全量：`COMMIT; COMMIT`（31 单位）；待核对：`COMMIT; COMMIT`（8 单位）；等价：✅
- `S13_fk_supplement_race_child_first` — A inserts department 9 (parent); B inserts employee 909 referencing dept 9. Whoever commits second validates against the merged committed state.
  - 全量：`ABORT fk:emp_dept_fk=(9,); COMMIT`（30 单位）；待核对：`ABORT fk:emp_dept_fk=(9,); COMMIT`（8 单位）；等价：✅

### 并发事务提交冲突
- `S8_race_unique_A_first` — Two transactions insert different department pks with the same unique code SHARED; the second committer loses the deferred uniqueness check (commit conflict on constraint).
  - 全量：`COMMIT; ABORT unique:dept_code_uq=('SHARED',)`（29 单位）；待核对：`COMMIT; ABORT unique:dept_code_uq=('SHARED',)`（7 单位）；等价：✅
- `S8_race_unique_B_first` — Two transactions insert different department pks with the same unique code SHARED; the second committer loses the deferred uniqueness check (commit conflict on constraint).
  - 全量：`COMMIT; ABORT unique:dept_code_uq=('SHARED',)`（29 单位）；待核对：`COMMIT; ABORT unique:dept_code_uq=('SHARED',)`（7 单位）；等价：✅
- `S10_lost_update` — Both transactions update department 1; first commit wins, the second gets a version CommitConflict before constraint checking.
  - 全量：`COMMIT; ABORT commit_conflict(departments#1)`（14 单位）；待核对：`COMMIT; ABORT commit_conflict(departments#1)`（4 单位）；等价：✅
- `S11_fk_delete_race_child_first` — A deletes employee 201 (the only child of department 2); B deletes department 2. Commit order decides whether B's deferred incoming-FK check sees the child.
  - 全量：`COMMIT; COMMIT`（19 单位）；待核对：`COMMIT; COMMIT`（6 单位）；等价：✅
- `S11_fk_delete_race_parent_first` — A deletes employee 201 (the only child of department 2); B deletes department 2. Commit order decides whether B's deferred incoming-FK check sees the child.
  - 全量：`ABORT fk:emp_dept_fk=(2,); COMMIT`（22 单位）；待核对：`ABORT fk:emp_dept_fk=(2,); COMMIT`（7 单位）；等价：✅
- `S13_fk_supplement_race_parent_first` — A inserts department 9 (parent); B inserts employee 909 referencing dept 9. Whoever commits second validates against the merged committed state.
  - 全量：`COMMIT; COMMIT`（31 单位）；待核对：`COMMIT; COMMIT`（8 单位）；等价：✅
- `S13_fk_supplement_race_child_first` — A inserts department 9 (parent); B inserts employee 909 referencing dept 9. Whoever commits second validates against the merged committed state.
  - 全量：`ABORT fk:emp_dept_fk=(9,); COMMIT`（30 单位）；待核对：`ABORT fk:emp_dept_fk=(9,); COMMIT`（8 单位）；等价：✅

## 6. 规模实验：固定触碰集合 vs 全量扫描

种子为 N 个部门 + N 个员工（每个员工归属一个部门）；工作负载固定触碰约 10 个约束键（两个 code 更新、一个部门插入、一个员工插入/删除、一个保存点内回滚的更新）。

| N=部门=员工 | 全量成本 | 全量:唯一条目 | 全量:FK子行 | 全量:点查 | 待核对成本 | 待核对:点查 | 成本比 | 结果等价 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 100 | 406 | 201 | 100 | 100 | 18 | 9 | 22.56× | ✅ |
| 1000 | 4006 | 2001 | 1000 | 1000 | 18 | 9 | 222.56× | ✅ |
| 10000 | 40006 | 20001 | 10000 | 10000 | 18 | 9 | 2222.56× | ✅ |

全量扫描成本随基表大小 O(N) 线性增长；待核对集合成本只随事务触碰的不同键数增长 O(k)，且两者在每个规模点的提交/中止判定与最终状态完全相同。

## 7. 复现方式

```bash
python3 demo.py            # 生成 results/report.md、results.json、costs.csv
python3 -m unittest test_engine -v   # 单元 + 随机等价性测试
```
