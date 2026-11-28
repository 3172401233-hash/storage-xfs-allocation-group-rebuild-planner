# storage-xfs-allocation-group-rebuild-planner

规划 XFS allocation group（AG）在线重建：计算可修复范围与安全 I/O 预算，输出重建顺序、受影响文件与回滚步骤。

> **重要：本项目是纯规划/仿真工具，不操作真实文件系统。**
> 所有输入都是内存中的数据结构快照，所有输出只是计划文本。
> 它不会挂载、读写或修改任何真实设备、文件或 XFS 元数据。

## 环境

- Python 3.8.2+（仅使用标准库：`dataclasses`、`typing`、`unittest`）

## 功能

- **可修复范围**：排除冻结的 AG、修复失败的 AG、校验和损坏且无日志覆盖的 AG
- **安全 I/O 预算**：`max(0, (max_iops - 业务读写 IOPS) × (1 - reserve_ratio))`，业务饱和时预算为 0
- **重建顺序**：中断恢复的 AG 优先 → 有未提交日志的 AG 优先 → 按损坏严重度降序
- **AG 冻结**：冻结的 AG 标记为 `defer_frozen`，解冻前不重建
- **旧 extent 引用**：仍引用 stale extent 的 inode 计入受影响文件并提示
- **元数据校验和**：校验和损坏但日志可覆盖的 AG 通过日志重放修复；否则跳过并建议离线 `xfs_repair`
- **恢复中断**：`rebuild_interrupted` 的 AG 从检查点恢复（`resume`），每个 AG 计划都带检查点与回滚步骤
- **修复失败**：`repair_failure` 故障事件触发 `rollback`，生成回滚步骤（丢弃半成品元数据、恢复旧 extent 引用、重放日志、解冻、转离线修复）

## 输入 / 输出

输入（`xfs_ag_planner.models`）：`AllocationGroup`、`Inode`、`Extent`、`FreeSpace`、`JournalEntry`、`BusinessIO`、`FaultEvent`。

输出（`RebuildPlan`）：

| 字段 | 含义 |
| --- | --- |
| `repairable_ag_ids` | 可在线修复的 AG 列表 |
| `rebuild_order` | 重建顺序 |
| `ag_plans` | 每个 AG 的动作（rebuild/resume/defer_frozen/rollback/skip）、检查点、回滚步骤 |
| `affected_files` | 受影响文件（位于损坏 AG 或引用 stale extent） |
| `safe_io_budget_iops` | 重建可安全占用的 IOPS |
| `rollback_steps` | 全局回滚步骤 |

## 用法

```python
from xfs_ag_planner import (AllocationGroup, BusinessIO, Extent, FaultEvent,
                            FreeSpace, Inode, JournalEntry, RebuildPlanner)

ags = [AllocationGroup(ag_id=1, total_blocks=1000, free_blocks=100,
                       corrupt=True, severity=0.8)]
inodes = [Inode(ino=10, ag_id=1, path="/data/a.db",
                extents=[Extent(start_block=100, length=10, owner_ino=10)])]
plan = RebuildPlanner(
    ags, inodes,
    free_space=[FreeSpace(ag_id=1, start_block=900, length=100)],
    journal=[JournalEntry(seq=1, ag_id=1, committed=True)],
    business_io=BusinessIO(read_iops=100, write_iops=100, max_iops=1000),
    fault_events=[FaultEvent(kind="corruption", ag_id=1)],
).plan()

print(plan.rebuild_order, plan.affected_files, plan.safe_io_budget_iops)
```

## 测试

```bash
python -m unittest
```

覆盖：部分损坏、AG 冻结、校验和与日志组合、并发业务写下的 I/O 预算、
未提交日志排序、stale extent 引用、修复失败回滚、中断恢复。
