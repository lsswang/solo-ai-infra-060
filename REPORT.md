# 手术室器械追溯标签流 —— 增量嵌套状态机与无菌包发放台 验收报告

- 生成日期：2026-12-10
- 结论：**全部关卡通过 ✅**（40/40 项检查通过）
- 一键复现：`python3 verify.py`（约 1 分钟，含 pytest 与子进程压测）；单独跑测试：`python3 -m pytest tests/ -q`（45 tests, 0 failures, 0 errors, 0 skipped (28.0s)）
- 运行环境：Python 3.11（纯标准库，无第三方依赖），Linux，1 CPU 沙箱

## 1. 问题与方案

老脚本用 `<[^>]+>` 类正则硬抠标签：属性引号内一旦出现原始 `>`（如
`note="raw:<a>b>c"`），匹配在引号内第一个 `>` 处截断，标签支离破碎；且“看见打包标签就
计入可用库存”，使未过灭菌终审的半成品/作废包错派手术间。

本成果交付：

| 模块 | 职责 |
| --- | --- |
| `cssd_trace/wire.py` | 完整属性值的确定性还原：XML 实体（`&lt; &gt; &amp; &quot; &#39; &#NN; &#xHH;`）与反斜杠转义（`\" \n \t \xHH \uHHHH`，含 `\xe4\xb8\xad` 拼 UTF-8） |
| `cssd_trace/parser.py` | 增量字节级嵌套标签状态机（10 个词法态 + 标签栈 + 绝对偏移），支持空片、逐字节、任意位切断、引号/实体/转义/中文多字节跨块、未闭合残尾；事件可列表收集或流式回调 |
| `cssd_trace/ledger.py` | 精简常驻增量台账（`__slots__` 对象 + dict 表，无 DOM）：BATCH/PACK/ITEM/REV/VOID/FINAL；乱序修订作废先挂 `pending` 后补；版本号 reconcile；**FINAL 边界才把 DRAFT/REVISED 包转入 AVAILABLE**；作废永不出库；发放扣减置 ISSUED 且不被终审复活 |
| `cssd_trace/dispenser.py` | 发放台：不可变投影 + 偏移/变更序号新鲜度校验（旧投影卡壳 `STALE_PROJECTION`）、手术间排期、锅生物监测隔离锁、幂等请求与冻结只读领包单 |
| `cssd_trace/generator.py` | 确定性施压语料与陷阱样本（精确计数，种子 20261210） |
| `cssd_trace/resume.py` | 路线 A 偏移续读 / 路线 B 终审检查点回退重扫与重扫量网格 |
| `cssd_trace/scenario.py` | 发放台 15 步复验剧本（pytest 与 verify 共用） |
| `cssd_trace/stress.py` | 独立子进程压测：byte / burst / tree 对照 / open-batches 内存探针 |
| `tests/` | 45 个 pytest 用例（切分等价、实体、台账闸门、续传、发放台，JUnit 全绿） |

## 2. 规模台账（挂台账施压语料）

| 标签类型 | 条数 |
| --- | ---: |
| BATCH（灭菌锅批次嵌套外框，128 锅次） | 128 |
| PACK（手术包） | 4250 |
| ITEM（包内器械嵌套标签） | 21274 |
| REV（插队修订） | 640 |
| VOID（插队作废，180 个不同包） | 180 |
| FINAL（灭菌终审确认） | 128 |
| **合计嵌套标签** | **26600** |
| 语料字节数 | 3,105,351 B（2.96 MiB） |
| 终审后可用包（4250 − 180 作废） | **4070** |
| 语料末尾附加未闭合残尾 | 97 B（不计入 26600，解析器标记 incomplete 且零记录） |

## 3. 三关 + 发放台 + 压测检查明细

| 关卡 | 检查 | 结果 | 实测/证据 |
| --- | --- | --- | --- |
| G1-全切法等价 | 标签总数精确为 26600（含 4250 包 / 21274 器械） | ✅ PASS | {"BATCH": 128, "PACK": 4250, "ITEM": 21274, "REV": 640, "VOID": 180, "FINAL": 128} |
| G1-全切法等价 | 未闭合残尾不产生记录且被标记 | ✅ PASS | tail_state=6 |
| G1-全切法等价 | 12 种切分策略（1/2/3 字节、定长、随机、突发长块）事件流逐键等价 | ✅ PASS | mismatch=[] |
| G1-全切法等价 | 3.1MB 语料逐字节灌入与一次读完事件完全吻合 | ✅ PASS | events=30978 |
| G1-全切法等价 | 各切分下台账规范化快照（包/条目/状态/偏移/边界）完全一致 | ✅ PASS | mismatch=[] |
| G1-全切法等价 | 陷阱样本 628 字节在全部 629 个切点位两刀切等价 | ✅ PASS | bad_cuts=0 |
| G2-转义实体还原 | XML 实体 / 数字字符实体 / 反斜杠转义全部还原 | ✅ PASS |  |
| G2-转义实体还原 | 引号内原始尖括号与跨块实体/转义还原为预期语义串 | ✅ PASS | 'raw:<a>b>c | ent:<x>&y | esc:<中文 | q:"end' |
| G2-转义实体还原 | 老正则在引号内尖括号处被切碎（对照实证） | ✅ PASS | shredded_fragment='<PACK id="PKG-T1" bid="BT" pot="POT-T" seq="1" operator="王秀兰' |
| G3-终审零误入库与断点续传 | 全量台账：4070 有效未作废包入可用库存、180 作废包排除 | ✅ PASS | {"AVAILABLE": 4070, "VOID": 180} |
| G3-终审零误入库与断点续传 | 180 个作废包编号与生成清单一致 | ✅ PASS |  |
| G3-终审零误入库与断点续传 | 首条预览记录定位（PKG-000001） | ✅ PASS | first_preview=('PKG-000001', 108, 784) |
| G3-终审零误入库与断点续传 | 终审前任何打包/修订/作废标签都不折算可用包（作业屏仅预览 8 草稿） | ✅ PASS | {"DRAFT": 8, "VOID": 1} |
| G3-终审零误入库与断点续传 | 路线A 断流按偏移续读：台账与一次读完吻合且重扫 0 字节 | ✅ PASS | cut=1552675 replay=0 time=0.387s |
| G3-终审零误入库与断点续传 | 路线B 终审检查点回退重扫：重建台账完全吻合 | ✅ PASS | O=1538594 replay=14081B span=1566757B time=0.925s |
| G3-终审零误入库与断点续传 | 路线B 最大重扫缺口演练（网格最差点）重建吻合 | ✅ PASS | cut=2621440 O=2597257 replay=24183B |
| G3-终审零误入库与断点续传 | 终审边界间距有界：最坏重扫 < 64KiB 且占流 < 2% | ✅ PASS | worst_replay=24183B ratio=0.7788% |
| G3-终审零误入库与断点续传 | 发放扣减幂等：断流重试同一请求返回原单且不二次扣库存 | ✅ PASS | order=SO-000001 |
| G4-发放台场景 | 同一手术-终审前扣留 | ✅ PASS | expected=DENY_NOT_FINAL actual=DENY_NOT_FINAL |
| G4-发放台场景 | 同一手术-含作废包扣留 | ✅ PASS | expected=DENY_VOID actual=DENY_VOID |
| G4-发放台场景 | 消费旧投影卡壳-拒绝放行 | ✅ PASS | expected=STALE_PROJECTION actual=STALE_PROJECTION |
| G4-发放台场景 | 终审后修订-扣留待再确认 | ✅ PASS | expected=DENY_REVISED actual=DENY_REVISED |
| G4-发放台场景 | 修订再终审后-OR01顺畅领包 | ✅ PASS | expected=ISSUED actual=ISSUED |
| G4-发放台场景 | 断点重试-幂等不重扣 | ✅ PASS | expected=DUPLICATE actual=DUPLICATE |
| G4-发放台场景 | 锅挂生物隔离锁-拒发 | ✅ PASS | expected=DENY_BIO_LOCK actual=DENY_BIO_LOCK |
| G4-发放台场景 | 解除隔离锁-OR03领包 | ✅ PASS | expected=ISSUED actual=ISSUED |
| G4-发放台场景 | 缺手术排期-拒发 | ✅ PASS | expected=DENY_NO_SCHEDULE actual=DENY_NO_SCHEDULE |
| G4-发放台场景 | 补排期后-OR04领包 | ✅ PASS | expected=ISSUED actual=ISSUED |
| G4-发放台场景 | 撤掉手术排期-拒发 | ✅ PASS | expected=DENY_NO_SCHEDULE actual=DENY_NO_SCHEDULE |
| G4-发放台场景 | 恢复排期后-OR06领包 | ✅ PASS | expected=ISSUED actual=ISSUED |
| G4-发放台场景 | 隔壁无隔离且排期有效-顺畅领包 | ✅ PASS | expected=ISSUED actual=ISSUED |
| G4-发放台场景 | 延迟终审包-终审前拒发 | ✅ PASS | expected=DENY_NOT_FINAL actual=DENY_NOT_FINAL |
| G4-发放台场景 | 收到终审确认-状态变态后领包 | ✅ PASS | expected=ISSUED actual=ISSUED |
| G4-发放台场景 | 既往领包单按编号回溯且记录冻结只读（6 单 / 8 包已签出 / 1 作废） | ✅ PASS | orders=['SO-000001', 'SO-000002', 'SO-000003', 'SO-000004', 'SO-000005', 'SO-000006'] |
| G5-pytest | tests/ 全套 pytest 通过（JUnit 解析） | ✅ PASS | 45 tests, 0 failures, 0 errors, 0 skipped (28.0s) |
| G6-施压指标 | byte 第1次 26600标签全量跑完 <5s 且 RSS<32MiB | ✅ PASS | time=1.0097s rss=26572KB (25.9MiB) |
| G6-施压指标 | byte 第2次 26600标签全量跑完 <5s 且 RSS<32MiB | ✅ PASS | time=1.0317s rss=26608KB (26.0MiB) |
| G6-施压指标 | burst 第1次 26600标签全量跑完 <5s 且 RSS<32MiB | ✅ PASS | time=0.386s rss=27632KB (27.0MiB) |
| G6-施压指标 | burst 第2次 26600标签全量跑完 <5s 且 RSS<32MiB | ✅ PASS | time=0.3874s rss=27620KB (27.0MiB) |
| G6-对照 | 整树驻内存方案被淘汰且实测越线（仅对照） | ✅ PASS | tree rss=48672KB nodes=26601 |

### 发放台同一台手术复验剧本（15 项，全部实测通过）

| 场景动作 | 期望响应 | 实际响应 | 结果 |
| --- | --- | --- | --- |
| 同一手术-终审前扣留 | `DENY_NOT_FINAL` | `DENY_NOT_FINAL` | ✅ |
| 同一手术-含作废包扣留 | `DENY_VOID` | `DENY_VOID` | ✅ |
| 消费旧投影卡壳-拒绝放行 | `STALE_PROJECTION` | `STALE_PROJECTION` | ✅ |
| 终审后修订-扣留待再确认 | `DENY_REVISED` | `DENY_REVISED` | ✅ |
| 修订再终审后-OR01顺畅领包 | `ISSUED` | `ISSUED` | ✅ |
| 断点重试-幂等不重扣 | `DUPLICATE` | `DUPLICATE` | ✅ |
| 锅挂生物隔离锁-拒发 | `DENY_BIO_LOCK` | `DENY_BIO_LOCK` | ✅ |
| 解除隔离锁-OR03领包 | `ISSUED` | `ISSUED` | ✅ |
| 缺手术排期-拒发 | `DENY_NO_SCHEDULE` | `DENY_NO_SCHEDULE` | ✅ |
| 补排期后-OR04领包 | `ISSUED` | `ISSUED` | ✅ |
| 撤掉手术排期-拒发 | `DENY_NO_SCHEDULE` | `DENY_NO_SCHEDULE` | ✅ |
| 恢复排期后-OR06领包 | `ISSUED` | `ISSUED` | ✅ |
| 隔壁无隔离且排期有效-顺畅领包 | `ISSUED` | `ISSUED` | ✅ |
| 延迟终审包-终审前拒发 | `DENY_NOT_FINAL` | `DENY_NOT_FINAL` | ✅ |
| 收到终审确认-状态变态后领包 | `ISSUED` | `ISSUED` | ✅ |

关键不变量：所有拒发路径前后 `(可用包集合, 状态计数, 订单数)` 快照完全一致；
仅在全部闸门通过后生成 `SO-000001`…`SO-000006` 六张冻结领包单并一次性扣减 8 个包；
重复请求返回同一单号（`DUPLICATE`），不二次扣库存；历史单按编号回溯字段纹丝不改，
对冻结单赋值抛 `FrozenInstanceError`，`OrderStore` 无 update/delete/remove 接口。

## 4. 性能与 32 MiB 驻留峰顶

压测均以**全新 Python 子进程**运行 `cssd_trace.stress`；内存取
`/proc/self/status` 的 **VmHWM**（内核记录的该进程驻留峰顶，含解释器自身；
本沙箱内 `getrusage(RUSAGE_SELF).ru_maxrss` 在“父进程派生压测子进程”的路径上
会被包装层虚拟化成父进程峰值，故以 VmHWM 为准，顶层直接运行时两者一致）：

| 喂入方式 | 最快耗时 | 两次运行峰值 RSS（取最高） | 5s 时限 | 32 MiB 红线 |
| --- | ---: | --- | --- | --- |
| 单字节逐字节灌入（3,105,351 次 feed） | 1.010 s | 26.0 MiB（26608 KB） | ✅ | ✅ |
| 突发长块（12 个不均匀长块，首块约 40%） | 0.386 s | 27.0 MiB（27632 KB） | ✅ | ✅ |
| 整树驻留方案（对照，已淘汰） | 0.298 s | 47.5 MiB（48672 KB）（26601 节点） | — | ❌ 越线 |
| 并发未结批次探针：2000 个全开批次 / 16,000 包 / 80,000 条目 | 0.031 s | 30.7 MiB（31432 KB）（约 2012 B/包） | — | 扩容探针 |

生产路径使用事件流式回调：长块处理时事件随完随投台账并丢弃，驻留与块大小无关；
对照的整树方案把 26,601 个节点、属性 dict、子节点 list 全部常驻，峰顶约
47.5 MiB，直接冲破 32 MiB，故淘汰。

## 5. 首条预览字节位与续传重扫量（题目要求写清）

**首条预览字节位**：首个打包标签 `PKG-000001`（批次 `B0001` / 锅 `POT-01`）
- `<PACK` 的 `<` 绝对字节位（0-based）：**108**
- 其 `</PACK>` 结束后的排他偏移（作业屏首条预览记录可完整呈现的字节位）：
  **784** —— 即读完前 784 个字节
  即可在作业屏看到第一条打包预览（此时仍为 DRAFT，严禁计入可用库存）。

**断点续传重扫量**（偏移均为流内绝对字节，语料总长 3,105,351 B）：

| 路线 | 断流切位 D | 最近终审检查点 O | 冗余重扫 `D−O` | 恢复总扫描 `N−O` | 台账等价 |
| --- | ---: | ---: | ---: | ---: | --- |
| A 常驻增量表 + 偏移续读（在线断流，状态保留） | 1,552,675 | 1,552,675（直接续读） | **0 B** | 1,552,676 B（仅新字节） | ✅ |
| B 仅终审边界检查点 + 回退重读未结片段（D=N/2） | 1,552,675 | 1,538,594 | **14,081 B**（13.8 KiB） | 1,566,757 B | ✅ |
| B 网格最差点（每 32 KiB 一切） | 2,621,440 | 2,597,257 | **24,183 B**（23.6 KiB，全流最大间隙） | — | ✅ |

终审边界间距网格统计：128 个 FINAL 边界，
最坏重扫间隙 24,183 B，仅占全流
0.779%（顺序批次布局下最坏只回退一个批次片段）。

## 6. 内存 vs 续传代价的权衡与最终选择

- **路线 A（常驻精简增量状态表）**：解析器仅 O(单标签) 词法缓冲，台账用 `__slots__`
  紧凑记录（4,250 包 + 21,274 条目全量驻留，实测单字节/突发两模式峰顶分别约
  26.0/27.0 MiB（VmHWM 两次运行取最高），
  均在 32 MiB 内）。在线断流凭偏移接着读，**重扫 0 字节、绝不重计漏计**；代价是并发
  未结批次越多，DRAFT 表越大（探针显示 16,000 个并发未结包时仍约
  30.7 MiB、约 2012 B/包，线性可估）。
- **路线 B（只在 FINAL 边界落检查点，断链回退重读未结片段）**：运行态可更省，
  但进程/状态丢失后必须重扫最近终审边界之后的未结片段；本语料实测最坏
  24,183 B（约 23.6 KiB，
  重解析耗时毫秒级），在多批次交错时该片段会随并发窗口增大。
- **采用混合路线（已实现并验证）**：在线消费走路线 A 的常驻紧凑表 + 绝对偏移，
  链路中断零重扫续读；同时在每个 FINAL 边界把紧凑台账导出为 `build/checkpoints/*.json`
  检查点，进程级灾难恢复时回退最近边界、重扫未结片段（实测 ≤ 24 KiB 量级）。
  检查点只在终审边界落盘，不做整树快照，32 MiB 峰顶红线由流式解析 + 紧凑表 +
  事件随完随投共同保证；整树驻留方案实测越线（47.5 MiB）被淘汰。

## 7. 对抗能力对照

| 陷阱 | 处理 |
| --- | --- |
| 空片 / `feed(b"")` | 直接 no-op，偏移不变 |
| 逐字节灌入 / 短流任意位切断 | 同一状态机；629 个切点位全等价；3.1MB 逐字节与一次读完事件键逐字节相同 |
| 引号跨块 | 引号态与原始值缓冲跨 feed 保留 |
| 转义实体跨块（`&l`+`t;`、`&lt;` 被切） | 原值缓冲在属性闭合后一次性解码，切分点无关 |
| `\` 与 `"` 跨块（反斜杠在块尾） | `escape_pending` 态把下一块首字节（哪怕是引号）作内容 |
| 中文多字节劈断（E4 B8 AD 跨块） | 属性值按原始字节累积，闭合时 UTF-8 严格解码 |
| 乱序修订/作废插队（先于 PACK 到达、rev 号倒挂） | `pending` 有序重放 + `rev_seq` 版本 reconcile + 控制 mid 去重 |
| 未闭合残尾 | `finish()` 标记 incomplete 并记录状态，残尾绝不产出记录 |
| 终审前误入库 | 台账硬不变量：仅 REVIEWED 批次的 DRAFT/REVISED 包转 AVAILABLE；每个 chunk 边界断言 |
| 断点续传重扣 | 偏移精确到字节 + 事件一次投递；发放请求 `req_id` 幂等，重试返回原单 |

## 8. 复现实验

```bash
python3 verify.py            # 全关卡 + 压测 + 生成 REPORT.md / build/metrics.json
python3 -m pytest tests/ -q  # 45 个用例（或看 build/pytest_junit.xml）
python3 -m cssd_trace.stress byte        # 单字节压测 JSON（耗时/RSS/首预览位）
python3 -m cssd_trace.stress burst       # 突发长块压测 JSON
python3 -m cssd_trace.stress tree        # 整树对照
python3 -m cssd_trace.stress open-batches# 并发未结批次内存探针
```

`build/stress_stream.bin` 为确定性施压语料（可直接用任意切分方式重放），
`build/metrics.json` 为本报告全部数字的机器可读来源。
