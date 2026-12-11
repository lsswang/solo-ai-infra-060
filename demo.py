#!/usr/bin/env python3
"""Fast human-facing demo: hazard parsing + the 15-step dispensing narrative.

Run:  python3 demo.py
For the full gated verification (stress, memory, all tests, REPORT.md):
      python3 verify.py
"""

from __future__ import annotations

from cssd_trace.generator import tricky_stream_explicit
from cssd_trace.parser import LabelParser
from cssd_trace.scenario import run_dispenser_acceptance


def demo_parser() -> None:
    stream = tricky_stream_explicit()
    # Deliberately feed in weird pieces: 1 byte, then 3-byte blocks, then rest.
    p = LabelParser()
    events = p.feed_byte(stream[0])
    # Partition the remainder into 3-byte blocks (arbitrary cuts everywhere).
    for i in range(1, len(stream), 3):
        events += p.feed(stream[i:i + 3])
    p.finish()
    pack1 = next(e for e in events if e.name == "PACK"
                 and dict(e.attrs).get("id") == "PKG-T1")
    print("== 增量状态机：陷阱样本（任意切分）还原首包 note ==")
    print(" ", dict(pack1.attrs)["note"])
    print(f"  解析事件 {len(events)} 条；未闭合残尾标记={p.tail_incomplete}")


def demo_dispenser() -> None:
    print("\n== 发放台同一台手术复验剧本（15 步） ==")
    rep = run_dispenser_acceptance()
    for c in rep["checks"]:
        mark = "PASS" if c["passed"] else "FAIL"
        print(f"  [{mark}] {c['name']:<28} -> {c['actual']}")
    print(f"\n  订单簿: {rep['order_numbers']}")
    print(f"  最终台账状态: {rep['final_state_counts']}")
    print(f"  结论: {'全部通过' if rep['all_passed'] else '存在失败'}")


if __name__ == "__main__":
    demo_parser()
    demo_dispenser()
