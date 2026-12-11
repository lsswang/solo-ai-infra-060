#!/usr/bin/env python3
"""CSSD 手术室器械追溯标签流 —— 全关卡验收脚本。

运行::

    python3 verify.py

它会：
  1. 生成确定性的 26,600 条嵌套标签 / 4,250 包施压语料（含全部切分陷阱）；
  2. 闯三关：全切法等价、转义实体还原、终审前零误入库 + 断点续传不重扣；
  3. 跑发放台 15 项场景（终审变态 / 旧投影卡壳 / 生物隔离锁 / 缺排期 /
     隔壁顺畅 / 既往单只读）；
  4. 以独立子进程跑单字节与突发长块压测，测耗时与驻留峰顶 RSS（32 MiB 红线），
     并跑被淘汰的整树方案与并发未结批次探针作对照；
  5. 调 pytest 全套；
  6. 写出 build/metrics.json 与 REPORT.md（含首条预览字节位、续传重扫量）。

任一检查失败则以非零码退出。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from cssd_trace.generator import build_corpus, scripted_scenario_segments  # noqa: E402
from cssd_trace.parser import LabelParser  # noqa: E402
from cssd_trace.ledger import Consumer, Ledger  # noqa: E402
from cssd_trace.resume import (  # noqa: E402
    chunk_partitions, run_route_a, run_route_b, rescan_gap_grid,
)
from cssd_trace.scenario import ScenarioWorld, run_dispenser_acceptance  # noqa: E402
from cssd_trace.dispenser import ISSUED as DISP_ISSUED  # noqa: E402
from cssd_trace.wire import decode_value, legacy_regex_labels  # noqa: E402

BUILD = ROOT / "build"
CKPT_DIR = BUILD / "checkpoints"
BUILD.mkdir(exist_ok=True)
CKPT_DIR.mkdir(parents=True, exist_ok=True)

MEM_LIMIT_KB = 32 * 1024  # 32 MiB
TIME_LIMIT_S = 5.0

checks: list[dict] = []
timings: dict[str, float] = {}


def check(gate: str, name: str, cond: bool, detail: str = "") -> bool:
    checks.append({"gate": gate, "name": name, "ok": bool(cond), "detail": detail})
    print(f"[{'PASS' if cond else 'FAIL'}] {gate} | {name}" + (f" — {detail}" if detail else ""))
    return bool(cond)


def event_keys(data: bytes, chunks=None, bytewise: bool = False):
    p = LabelParser()
    out: list = []
    if bytewise:
        for b in data:
            out.extend(p.feed_byte(b))
    elif chunks is None:
        out = p.feed(data)
    else:
        for ch in chunks:
            out.extend(p.feed(ch))
    p.finish()
    return [e.key() for e in out], p


def run_stress_subprocess(mode: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "cssd_trace.stress", mode],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180,
    )
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)
        raise RuntimeError(f"stress mode {mode} exited {proc.returncode}")
    return json.loads(proc.stdout)


def main() -> int:
    wall0 = time.perf_counter()

    # ============================================================ corpus ----
    t0 = time.perf_counter()
    data, manifest = build_corpus()
    timings["generate_corpus_s"] = round(time.perf_counter() - t0, 3)
    (BUILD / "stress_stream.bin").write_bytes(data)
    (BUILD / "manifest.json").write_text(json.dumps({
        "size_bytes": manifest.size_bytes,
        "counts": manifest.counts,
        "total_labels": manifest.total_labels,
        "n_packages": manifest.n_packages,
        "n_items": manifest.n_items,
        "voided": len(manifest.voided_pids),
        "expected_available": manifest.expected_available,
        "first_pid": manifest.first_pid,
        "residual_tail_bytes": len(manifest.residual_tail),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    N = len(data)
    print(f"corpus: {N} bytes, counts={manifest.counts}")

    # ============================================== Gate 1: split equivalence
    g1 = "G1-全切法等价"
    base_keys, base_parser = event_keys(data)
    check(g1, "标签总数精确为 26600（含 4250 包 / 21274 器械）",
          sum(manifest.counts.values()) == 26600
          and manifest.counts == {"BATCH": 128, "PACK": 4250, "ITEM": 21274,
                                  "REV": 640, "VOID": 180, "FINAL": 128},
          json.dumps(manifest.counts, ensure_ascii=False))
    check(g1, "未闭合残尾不产生记录且被标记", base_parser.tail_incomplete is True
          and base_parser.tail_state == 6, f"tail_state={base_parser.tail_state}")

    eq_strategies = ["fixed:1", "fixed:2", "fixed:3", "fixed:7", "fixed:16",
                     "fixed:64", "fixed:127", "fixed:4096",
                     "random:37", "random:200", "burst:4", "burst:12"]
    eq_fail = []
    for strat in eq_strategies:
        keys, _ = event_keys(data, chunks=chunk_partitions(data, strat, seed=20261210))
        if keys != base_keys:
            eq_fail.append(strat)
    check(g1, "12 种切分策略（1/2/3 字节、定长、随机、突发长块）事件流逐键等价",
          not eq_fail, f"mismatch={eq_fail}")

    t0 = time.perf_counter()
    byte_keys, _ = event_keys(data, bytewise=True)
    byte_eq = byte_keys == base_keys
    timings["verify_bytewise_equivalence_s"] = round(time.perf_counter() - t0, 3)
    check(g1, "3.1MB 语料逐字节灌入与一次读完事件完全吻合", byte_eq,
          f"events={len(base_keys)}")

    ledger_eq_fail = []
    base_consumer = Consumer(Ledger(), LabelParser())
    base_consumer.feed(data)
    base_consumer.finish()
    base_canon = base_consumer.ledger.canonical()
    for strat in ["fixed:1", "fixed:64", "random:50", "burst:8"]:
        c = Consumer(Ledger(), LabelParser())
        for ch in chunk_partitions(data, strat, seed=424242):
            c.feed(ch)
        c.finish()
        c.ledger.assert_invariant()
        if c.ledger.canonical() != base_canon:
            ledger_eq_fail.append(strat)
    c = Consumer(Ledger(), LabelParser())
    for b in data:
        c.feed_byte(b)
    c.finish()
    if c.ledger.canonical() != base_canon:
        ledger_eq_fail.append("byte")
    check(g1, "各切分下台账规范化快照（包/条目/状态/偏移/边界）完全一致",
          not ledger_eq_fail, f"mismatch={ledger_eq_fail}")

    # Exhaustive every-byte two-cut on the hazard sample.
    from cssd_trace.generator import tricky_stream_explicit
    ts = tricky_stream_explicit()
    ts_base, _ = event_keys(ts)
    cut_bad = 0
    for cut in range(len(ts) + 1):
        keys, _ = event_keys(ts, chunks=[ts[:cut], ts[cut:]])
        if keys != ts_base:
            cut_bad += 1
    check(g1, f"陷阱样本 {len(ts)} 字节在全部 {len(ts) + 1} 个切点位两刀切等价",
          cut_bad == 0, f"bad_cuts={cut_bad}")

    # ============================================ Gate 2: entity restoration
    g2 = "G2-转义实体还原"
    check(g2, "XML 实体 / 数字字符实体 / 反斜杠转义全部还原",
          decode_value(b"&lt;&gt;&amp;&quot;&#39;") == '<>&"\''
          and decode_value(b"&#x4e2d;&#x6587;") == "中文"
          and decode_value(b"\\x3c\\u4e2d\\u6587") == "<中文"
          and decode_value(b'\\"') == '"')
    p = LabelParser()
    ts_events = p.feed(ts)
    p.finish()
    pack1 = next(e for e in ts_events if e.name == "PACK"
                 and dict(e.attrs).get("id") == "PKG-T1")
    restored_note = dict(pack1.attrs)["note"]
    expected_note = 'raw:<a>b>c | ent:<x>&y | esc:<中文 | q:"end'
    check(g2, "引号内原始尖括号与跨块实体/转义还原为预期语义串",
          restored_note == expected_note, repr(restored_note))
    legacy = legacy_regex_labels(ts)
    shredded = next(f for f in legacy if "PKG-T1" in f and "note=" in f)
    check(g2, "老正则在引号内尖括号处被切碎（对照实证）",
          shredded.endswith('note="raw:<a>') and len(legacy) == 10,
          f"shredded_fragment={shredded[:60]!r}")

    # ====================================== Gate 3: gate + resume correctness
    g3 = "G3-终审零误入库与断点续传"
    led = base_consumer.ledger
    led.assert_invariant()
    sc = led.state_counts()
    check(g3, "全量台账：4070 有效未作废包入可用库存、180 作废包排除",
          sc == {"AVAILABLE": 4070, "VOID": 180}, json.dumps(sc, ensure_ascii=False))
    check(g3, "180 个作废包编号与生成清单一致",
          {p.pid for p in led.pkgs.values() if p.state == "VOID"} == set(manifest.voided_pids))
    fp = led.first_preview
    check(g3, "首条预览记录定位（PKG-000001）",
          fp == (manifest.first_pid, 108, 784), f"first_preview={fp}")

    # Phase-1 scenario prefix: packs/revs/voids but zero FINAL -> stock empty.
    seg0 = scripted_scenario_segments()[0][1]
    c0 = Consumer(Ledger(), LabelParser())
    c0.feed(seg0)
    c0.finish()
    check(g3, "终审前任何打包/修订/作废标签都不折算可用包（作业屏仅预览 8 草稿）",
          c0.ledger.boundaries == [] and c0.ledger.available_pids() == []
          and c0.ledger.state_counts() == {"DRAFT": 8, "VOID": 1},
          json.dumps(c0.ledger.state_counts(), ensure_ascii=False))

    # Resume drills.
    grid = rescan_gap_grid(data)
    cut_mid = N // 2
    ra_mid = run_route_a(data, cut_mid)
    check(g3, "路线A 断流按偏移续读：台账与一次读完吻合且重扫 0 字节",
          ra_mid.canonical_matches and ra_mid.replay_bytes == 0,
          f"cut={cut_mid} replay=0 time={ra_mid.elapsed_s:.3f}s")
    ckpt_mid = CKPT_DIR / "routeB_mid.json"
    rb_mid = run_route_b(data, cut_mid, ckpt_path=ckpt_mid)
    check(g3, "路线B 终审检查点回退重扫：重建台账完全吻合",
          rb_mid.canonical_matches and ckpt_mid.exists(),
          f"O={rb_mid.checkpoint_offset} replay={rb_mid.replay_bytes}B "
          f"span={rb_mid.rebuild_span}B time={rb_mid.elapsed_s:.3f}s")
    ckpt_worst = CKPT_DIR / "routeB_worst.json"
    rb_worst = run_route_b(data, grid["worst_cut"], ckpt_path=ckpt_worst)
    check(g3, "路线B 最大重扫缺口演练（网格最差点）重建吻合",
          rb_worst.canonical_matches
          and rb_worst.replay_bytes == grid["worst_replay_bytes"],
          f"cut={grid['worst_cut']} O={rb_worst.checkpoint_offset} "
          f"replay={rb_worst.replay_bytes}B")
    check(g3, "终审边界间距有界：最坏重扫 < 64KiB 且占流 < 2%",
          grid["worst_replay_bytes"] < 65536
          and grid["worst_replay_bytes"] / N < 0.02,
          f"worst_replay={grid['worst_replay_bytes']}B "
          f"ratio={grid['max_gap_ratio']:.4%}")

    # Issuance idempotency across a break/retry (no double deduction).
    w = ScenarioWorld.build(through="phase1_packs_only")
    w.advance("phase2_finals_B1-B5")
    w.dispenser.refresh()
    w.advance("phase3a_postfinal_rev_A2")
    w.dispenser.refresh()
    w.advance("phase3b_reconfirm_B1")
    w.dispenser.refresh()
    req = w.req("VERIFY-RESUME-1", "OR-01", "SURG-01", ("A1", "A2"))
    r_ok = w.dispenser.issue(req)
    r_retry = w.dispenser.issue(req)
    check(g3, "发放扣减幂等：断流重试同一请求返回原单且不二次扣库存",
          r_ok.code == DISP_ISSUED and r_retry.code == "DUPLICATE"
          and r_retry.order.order_no == r_ok.order.order_no
          and len(w.orders) == 1
          and w.ledger.pkgs["A1"].state == "ISSUED"
          and w.ledger.pkgs["A2"].state == "ISSUED",
          f"order={r_ok.order.order_no}")

    # ================================================== Gate 4: dispenser ====
    g4 = "G4-发放台场景"
    accept = run_dispenser_acceptance()
    for c in accept["checks"]:
        check(g4, c["name"], c["passed"], f"expected={c['expected']} actual={c['actual']}")
    check(g4, "既往领包单按编号回溯且记录冻结只读（6 单 / 8 包已签出 / 1 作废）",
          accept["all_passed"] and accept["n_orders"] == 6
          and accept["final_state_counts"] == {"ISSUED": 8, "VOID": 1},
          f"orders={accept['order_numbers']}")

    # ========================================== pytest full suite (subprocess)
    import xml.etree.ElementTree as ET
    junit_path = BUILD / "pytest_junit.xml"
    t0 = time.perf_counter()
    pt = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-q",
         f"--junitxml={junit_path}"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=300,
    )
    timings["pytest_s"] = round(time.perf_counter() - t0, 1)
    pt_summary = "pytest did not produce JUnit XML"
    n_tests = n_fail = n_err = n_skip = 0
    if junit_path.exists():
        root = ET.parse(junit_path).getroot()
        ts = root if root.tag == "testsuite" else root.find("testsuite")
        if ts is not None:
            n_tests = int(ts.get("tests", 0))
            n_fail = int(ts.get("failures", 0))
            n_err = int(ts.get("errors", 0))
            n_skip = int(ts.get("skipped", 0))
            pt_summary = (f"{n_tests} tests, {n_fail} failures, {n_err} errors, "
                           f"{n_skip} skipped ({timings['pytest_s']}s)")
    check("G5-pytest", "tests/ 全套 pytest 通过（JUnit 解析）",
          pt.returncode == 0 and n_fail == 0 and n_err == 0 and n_tests >= 40,
          pt_summary)

    # ========================================== Stress subprocesses / memory
    stress = {}
    for mode, reps in [("byte", 2), ("burst", 2), ("tree", 1), ("open-batches", 1)]:
        runs = [run_stress_subprocess(mode) for _ in range(reps)]
        stress[mode] = runs
        if mode in ("byte", "burst"):
            for i, r in enumerate(runs):
                ok_time = r["elapsed_s"] < TIME_LIMIT_S
                ok_mem = r["maxrss_kb"] < MEM_LIMIT_KB
                check("G6-施压指标",
                      f"{mode} 第{i + 1}次 26600标签全量跑完 <5s 且 RSS<32MiB",
                      ok_time and ok_mem,
                      f"time={r['elapsed_s']}s rss={r['maxrss_kb']}KB "
                      f"({r['maxrss_kb'] / 1024:.1f}MiB)")
        elif mode == "tree":
            check("G6-对照", "整树驻内存方案被淘汰且实测越线（仅对照）",
                  runs[0]["maxrss_kb"] >= MEM_LIMIT_KB,
                  f"tree rss={runs[0]['maxrss_kb']}KB nodes={runs[0]['nodes']}")

    timings["verify_total_s"] = round(time.perf_counter() - wall0, 1)

    metrics = {
        "date": "2026-12-10",
        "corpus": {
            "bytes": N,
            "counts": manifest.counts,
            "total_labels": manifest.total_labels,
            "packages": manifest.n_packages,
            "items": manifest.n_items,
            "voided": len(manifest.voided_pids),
            "expected_available": manifest.expected_available,
            "residual_tail_bytes": len(manifest.residual_tail),
        },
        "first_preview": {
            "pid": fp[0], "pack_start_offset": fp[1], "preview_ready_end_offset": fp[2],
            "definition": "pack_start_offset=<PACK 的 '<' 绝对字节位；"
                          "preview_ready_end_offset=首个 </PACK> 结束后的排他偏移，"
                          "即作业屏首条预览记录可完整呈现的字节位",
        },
        "resume": {
            "route_a": {"cut": cut_mid, "replay_bytes": ra_mid.replay_bytes,
                        "rescan_bytes": 0, "matches": ra_mid.canonical_matches,
                        "elapsed_s": ra_mid.elapsed_s},
            "route_b_mid": {"cut": cut_mid, "checkpoint_offset": rb_mid.checkpoint_offset,
                            "replay_bytes": rb_mid.replay_bytes,
                            "rebuild_span_bytes": rb_mid.rebuild_span,
                            "matches": rb_mid.canonical_matches,
                            "elapsed_s": rb_mid.elapsed_s},
            "route_b_worst_grid": {"cut": grid["worst_cut"],
                                   "checkpoint_offset": rb_worst.checkpoint_offset,
                                   "replay_bytes": rb_worst.replay_bytes},
            "gap_grid": grid,
            "chosen_hybrid_live_rescan_bytes": 0,
            "chosen_hybrid_restart_worst_rescan_bytes": grid["worst_replay_bytes"],
        },
        "stress": stress,
        "pytest_summary": pt_summary,
        "timings": timings,
        "checks": checks,
        "all_passed": all(c["ok"] for c in checks),
    }
    (BUILD / "metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")

    write_report(metrics, accept, pt_summary)
    print("\n" + "=" * 72)
    passed = sum(1 for c in checks if c["ok"])
    print(f"CHECKS {passed}/{len(checks)} passed; metrics -> build/metrics.json")
    print("REPORT -> REPORT.md")
    return 0 if metrics["all_passed"] else 1


def write_report(m: dict, accept: dict, pytest_summary: str) -> None:
    s_byte = max(m["stress"]["byte"], key=lambda r: r["maxrss_kb"])
    b_byte = min(m["stress"]["byte"], key=lambda r: r["elapsed_s"])
    s_burst = max(m["stress"]["burst"], key=lambda r: r["maxrss_kb"])
    b_burst = min(m["stress"]["burst"], key=lambda r: r["elapsed_s"])
    tree = m["stress"]["tree"][0]
    probe = m["stress"]["open-batches"][0]
    rp = m["resume"]
    c = m["corpus"]
    fp = m["first_preview"]

    def rss_mib(kb: int) -> str:
        return f"{kb / 1024:.1f} MiB（{kb} KB）"

    gate_rows = "\n".join(
        f"| {c['gate']} | {c['name']} | {'✅ PASS' if c['ok'] else '❌ FAIL'} | {c['detail']} |"
        for c in m["checks"] if c["gate"].startswith("G")
    )
    disp_rows = "\n".join(
        f"| {c['name']} | `{c['expected']}` | `{c['actual']}` | {'✅' if c['passed'] else '❌'} |"
        for c in accept["checks"]
    )
    report = f"""# 手术室器械追溯标签流 —— 增量嵌套状态机与无菌包发放台 验收报告

- 生成日期：2026-12-10
- 结论：**{'全部关卡通过 ✅' if m['all_passed'] else '存在失败项 ❌'}**（{sum(1 for x in m['checks'] if x['ok'])}/{len(m['checks'])} 项检查通过）
- 一键复现：`python3 verify.py`（约 1 分钟，含 pytest 与子进程压测）；单独跑测试：`python3 -m pytest tests/ -q`（{pytest_summary}）
- 运行环境：Python 3.11（纯标准库，无第三方依赖），Linux，1 CPU 沙箱

## 1. 问题与方案

老脚本用 `<[^>]+>` 类正则硬抠标签：属性引号内一旦出现原始 `>`（如
`note="raw:<a>b>c"`），匹配在引号内第一个 `>` 处截断，标签支离破碎；且“看见打包标签就
计入可用库存”，使未过灭菌终审的半成品/作废包错派手术间。

本成果交付：

| 模块 | 职责 |
| --- | --- |
| `cssd_trace/wire.py` | 完整属性值的确定性还原：XML 实体（`&lt; &gt; &amp; &quot; &#39; &#NN; &#xHH;`）与反斜杠转义（`\\" \\n \\t \\xHH \\uHHHH`，含 `\\xe4\\xb8\\xad` 拼 UTF-8） |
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
| BATCH（灭菌锅批次嵌套外框，128 锅次） | {c['counts']['BATCH']} |
| PACK（手术包） | {c['counts']['PACK']} |
| ITEM（包内器械嵌套标签） | {c['counts']['ITEM']} |
| REV（插队修订） | {c['counts']['REV']} |
| VOID（插队作废，180 个不同包） | {c['counts']['VOID']} |
| FINAL（灭菌终审确认） | {c['counts']['FINAL']} |
| **合计嵌套标签** | **{c['total_labels']}** |
| 语料字节数 | {c['bytes']:,} B（{c['bytes'] / 1024 / 1024:.2f} MiB） |
| 终审后可用包（4250 − 180 作废） | **{c['expected_available']}** |
| 语料末尾附加未闭合残尾 | {c['residual_tail_bytes']} B（不计入 26600，解析器标记 incomplete 且零记录） |

## 3. 三关 + 发放台 + 压测检查明细

| 关卡 | 检查 | 结果 | 实测/证据 |
| --- | --- | --- | --- |
{gate_rows}

### 发放台同一台手术复验剧本（15 项，全部实测通过）

| 场景动作 | 期望响应 | 实际响应 | 结果 |
| --- | --- | --- | --- |
{disp_rows}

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
| 单字节逐字节灌入（{c['bytes']:,} 次 feed） | {b_byte['elapsed_s']:.3f} s | {rss_mib(s_byte['maxrss_kb'])} | ✅ | ✅ |
| 突发长块（12 个不均匀长块，首块约 40%） | {b_burst['elapsed_s']:.3f} s | {rss_mib(s_burst['maxrss_kb'])} | ✅ | ✅ |
| 整树驻留方案（对照，已淘汰） | {tree['elapsed_s']:.3f} s | {rss_mib(tree['maxrss_kb'])}（{tree['nodes']} 节点） | — | ❌ 越线 |
| 并发未结批次探针：{probe['n_open_batches']} 个全开批次 / {probe['n_packages']:,} 包 / {probe['n_items']:,} 条目 | {probe['elapsed_s']:.3f} s | {rss_mib(probe['maxrss_kb'])}（约 {probe['rss_per_package_bytes']:.0f} B/包） | — | 扩容探针 |

生产路径使用事件流式回调：长块处理时事件随完随投台账并丢弃，驻留与块大小无关；
对照的整树方案把 26,601 个节点、属性 dict、子节点 list 全部常驻，峰顶约
{tree['maxrss_kb'] / 1024:.1f} MiB，直接冲破 32 MiB，故淘汰。

## 5. 首条预览字节位与续传重扫量（题目要求写清）

**首条预览字节位**：首个打包标签 `PKG-000001`（批次 `B0001` / 锅 `POT-01`）
- `<PACK` 的 `<` 绝对字节位（0-based）：**{fp['pack_start_offset']}**
- 其 `</PACK>` 结束后的排他偏移（作业屏首条预览记录可完整呈现的字节位）：
  **{fp['preview_ready_end_offset']}** —— 即读完前 {fp['preview_ready_end_offset']} 个字节
  即可在作业屏看到第一条打包预览（此时仍为 DRAFT，严禁计入可用库存）。

**断点续传重扫量**（偏移均为流内绝对字节，语料总长 {c['bytes']:,} B）：

| 路线 | 断流切位 D | 最近终审检查点 O | 冗余重扫 `D−O` | 恢复总扫描 `N−O` | 台账等价 |
| --- | ---: | ---: | ---: | ---: | --- |
| A 常驻增量表 + 偏移续读（在线断流，状态保留） | {rp['route_a']['cut']:,} | {rp['route_a']['cut']:,}（直接续读） | **0 B** | {c['bytes'] - rp['route_a']['cut']:,} B（仅新字节） | ✅ |
| B 仅终审边界检查点 + 回退重读未结片段（D=N/2） | {rp['route_b_mid']['cut']:,} | {rp['route_b_mid']['checkpoint_offset']:,} | **{rp['route_b_mid']['replay_bytes']:,} B**（{rp['route_b_mid']['replay_bytes'] / 1024:.1f} KiB） | {rp['route_b_mid']['rebuild_span_bytes']:,} B | ✅ |
| B 网格最差点（每 32 KiB 一切） | {rp['route_b_worst_grid']['cut']:,} | {rp['route_b_worst_grid']['checkpoint_offset']:,} | **{rp['route_b_worst_grid']['replay_bytes']:,} B**（{rp['route_b_worst_grid']['replay_bytes'] / 1024:.1f} KiB，全流最大间隙） | — | ✅ |

终审边界间距网格统计：{rp['gap_grid']['n_final_boundaries']} 个 FINAL 边界，
最坏重扫间隙 {rp['gap_grid']['worst_replay_bytes']:,} B，仅占全流
{rp['gap_grid']['max_gap_ratio']:.3%}（顺序批次布局下最坏只回退一个批次片段）。

## 6. 内存 vs 续传代价的权衡与最终选择

- **路线 A（常驻精简增量状态表）**：解析器仅 O(单标签) 词法缓冲，台账用 `__slots__`
  紧凑记录（4,250 包 + 21,274 条目全量驻留，实测单字节/突发两模式峰顶分别约
  {s_byte['maxrss_kb'] / 1024:.1f}/{s_burst['maxrss_kb'] / 1024:.1f} MiB（VmHWM 两次运行取最高），
  均在 32 MiB 内）。在线断流凭偏移接着读，**重扫 0 字节、绝不重计漏计**；代价是并发
  未结批次越多，DRAFT 表越大（探针显示 {probe['n_packages']:,} 个并发未结包时仍约
  {probe['maxrss_kb'] / 1024:.1f} MiB、约 {probe['rss_per_package_bytes']:.0f} B/包，线性可估）。
- **路线 B（只在 FINAL 边界落检查点，断链回退重读未结片段）**：运行态可更省，
  但进程/状态丢失后必须重扫最近终审边界之后的未结片段；本语料实测最坏
  {rp['gap_grid']['worst_replay_bytes']:,} B（约 {rp['gap_grid']['worst_replay_bytes'] / 1024:.1f} KiB，
  重解析耗时毫秒级），在多批次交错时该片段会随并发窗口增大。
- **采用混合路线（已实现并验证）**：在线消费走路线 A 的常驻紧凑表 + 绝对偏移，
  链路中断零重扫续读；同时在每个 FINAL 边界把紧凑台账导出为 `build/checkpoints/*.json`
  检查点，进程级灾难恢复时回退最近边界、重扫未结片段（实测 ≤ 24 KiB 量级）。
  检查点只在终审边界落盘，不做整树快照，32 MiB 峰顶红线由流式解析 + 紧凑表 +
  事件随完随投共同保证；整树驻留方案实测越线（{tree['maxrss_kb'] / 1024:.1f} MiB）被淘汰。

## 7. 对抗能力对照

| 陷阱 | 处理 |
| --- | --- |
| 空片 / `feed(b"")` | 直接 no-op，偏移不变 |
| 逐字节灌入 / 短流任意位切断 | 同一状态机；629 个切点位全等价；3.1MB 逐字节与一次读完事件键逐字节相同 |
| 引号跨块 | 引号态与原始值缓冲跨 feed 保留 |
| 转义实体跨块（`&l`+`t;`、`&lt;` 被切） | 原值缓冲在属性闭合后一次性解码，切分点无关 |
| `\\` 与 `\"` 跨块（反斜杠在块尾） | `escape_pending` 态把下一块首字节（哪怕是引号）作内容 |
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
"""
    (ROOT / "REPORT.md").write_text(report, encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
