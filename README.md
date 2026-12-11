# CSSD 手术室器械追溯标签流 —— 增量嵌套状态机 + 无菌包发放台

医院供应室实时接收打包台 / 灭菌锅吐出的**嵌套标签字节流**：属性引号里藏着原始
尖括号、XML 实体与反斜杠转义，修订（REV）与作废（VOID）消息中途插队甚至先于
打包标签到达，流还会在任意字节位断开（引号 / 实体 / 转义 / 中文 UTF-8 多字节都可能
跨块）。本项目用一个**增量字节状态机 + 精简台账**取代脆弱正则，并把“灭菌终审
FINAL 边界”作为唯一的入库闸门，联动发放台的排期 / 生物隔离锁 / 只读领包单校验。

完整验收数据与权衡分析见 **[`REPORT.md`](REPORT.md)**（由 `python3 verify.py`
实测生成），机器可读指标在 `build/metrics.json`。

## 一键验收

```bash
python3 verify.py            # 40 项检查全跑：三关 + 发放台 15 场景 + pytest + 压测/内存
python3 -m pytest tests/ -q  # 45 个用例
```

最近一次实测（Python 3.11 纯标准库，1 CPU）：

- 语料 **26,600 条嵌套标签 / 4,250 包**（3,105,351 B，另附未闭合残尾）；
- 单字节灌入 **≈1.03 s**、突发 12 长块 **≈0.39 s**（红线 5 s）；
- 驻留峰顶 VmHWM：单字节 **26.1 MiB**、突发 **27.0 MiB**（红线 32 MiB）；
  整树 DOM 对照 **47.6 MiB 越线，已淘汰**；
- 全切法等价：12 种策略 + 逐字节 + 陷阱样本全部 629 个切点位，事件键逐字节相同；
- 终审前可用库存恒为 0；终审后 **4070** 包可用、**180** 作废排除；
- 首条预览字节位：`PKG-000001` 的 `<PACK` 起于 **108**，`</PACK>` 完于 **784**；
- 断点续传：常驻表偏移续读 **重扫 0 B**；终审检查点回退路线最坏重扫 **24,183 B**
  （23.6 KiB，占流 0.78%），重建台账与一次读完完全一致；
- 发放台 15 个场景响应全部正确，6 张领包单冻结只读、重试幂等不重扣。

## 代码地图

| 文件 | 作用 |
| --- | --- |
| `cssd_trace/wire.py` | 属性值还原：XML 实体 + 数字字符实体 + 反斜杠转义（含 `\xHH` 拼 UTF-8、`\uXXXX`） |
| `cssd_trace/parser.py` | `LabelParser` 增量 FSM：`feed(bytes)` / `feed_byte(b)`，绝对偏移，状态跨块保持，`finish()` 报残尾；支持事件列表或流式回调 |
| `cssd_trace/ledger.py` | `Ledger` / `Consumer`：紧凑 `__slots__` 台账；DRAFT→AVAILABLE/REVISED/VOID/ISSUED 状态机；pending 乱序突变；FINAL 闸门；canonical 快照；检查点导出/载入 |
| `cssd_trace/dispenser.py` | `Dispenser` + `Projection`（新鲜度）+ `ScheduleBook` + `BioLockRegistry` + `OrderStore`/`SignOrder`（冻结只读、req_id 幂等） |
| `cssd_trace/generator.py` | 确定性 26,600 标签语料、629 切点位陷阱样本、发放台分段剧本 |
| `cssd_trace/resume.py` | 路线 A/B 续传演练、重扫量网格、切分分区工具 |
| `cssd_trace/scenario.py` | 发放台 15 步复验剧本（pytest 与 verify 共用） |
| `cssd_trace/stress.py` | CLI 压测：`byte` / `burst` / `tree` / `open-batches`，输出 JSON 指标 |
| `tests/` | 45 个 pytest 用例 |
| `verify.py` | 总验收入口，生成 `REPORT.md` 与 `build/metrics.json` |

## 编程用法

```python
from cssd_trace.parser import LabelParser
from cssd_trace.ledger import Ledger, Consumer
from cssd_trace.dispenser import (Dispenser, ScheduleBook, BioLockRegistry, IssueRequest)

# 1) 任意方式切分字节流，状态机+台账得到同一份结果
c = Consumer(Ledger(), LabelParser())
for chunk in arbitrary_chunks:      # 可以是 1 字节、任意位切断、跨块
    c.feed(chunk)                    # 事件流式投递台账，不保留整批事件
c.finish()

assert c.ledger.available_pids() == [...]      # 仅 FINAL 后有效未作废包
c.ledger.assert_invariant()

# 2) 发放台：投影新鲜度 -> 排期 -> 包状态 -> 生物隔离锁 -> 出单扣减
station = Dispenser(c.ledger, ScheduleBook(), BioLockRegistry())
station.schedule.add("OR-01", "SURG-01", "2026-12-10")
station.refresh()
result = station.issue(IssueRequest(
    req_id="REQ-0001", room="OR-01", surgery_id="SURG-01",
    date="2026-12-10", pkg_ids=("A1", "A2")))
print(result.code, result.order.order_no)     # ISSUED / SO-000001
```

## 关键语义约定

- **字节偏移为流内绝对偏移**（0-based；事件 `end` 为排他偏移），与切分方式无关。
- **预览 ≠ 入库**：PACK 闭合即上作业屏（DRAFT，含修订实时更新）；只有收到该批
  `FINAL` 终审标签，批次内非 VOID 包才转 AVAILABLE。终审后的 REV 把包置 REVISED
  扣留，需新的 FINAL 再确认才回 AVAILABLE；VOID 终身不出库；已签出 ISSUED 不被
  终审复活。
- **续传两条路线**：在线断流保留 FSM+台账状态、按偏移续读（0 重扫）；进程级恢复
  用 FINAL 边界检查点回退重扫未结片段。详见 REPORT 第 5–6 节的实测权衡。
- **领包单只增不改**：`SignOrder` 为 frozen dataclass，`OrderStore` 无更新/删除接口，
  同一 `req_id` 重试返回原单。
