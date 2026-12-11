"""Standalone stress driver: runs the ~26,600-label / 4,250-package corpus in a
fresh process for each feeding mode and emits one JSON metrics record.

Modes:
  byte    : pump the corpus one byte at a time through the incremental FSM
  burst   : pump it in a handful of uneven long blocks
  tree    : deprecated whole-DOM resident parser (memory comparison only)

The verifier invokes this module as a subprocess so ``ru_maxrss`` measures the
real peak resident set of the run (interpreter included) against the 32 MiB
ceiling.
"""

from __future__ import annotations

import json
import resource
import sys
import time
from pathlib import Path

from .generator import build_corpus
from .ledger import Consumer, Ledger
from .parser import LabelParser
from .tree_baseline import build_tree


def _rss_kb() -> int:
    """Peak resident set size in KiB.

    Prefer ``/proc/self/status`` VmHWM: the kernel's per-process high-water
    mark, which stays correct even when the process is spawned inside a
    sandbox wrapper where ``getrusage(RUSAGE_SELF).ru_maxrss`` is virtualized
    toward the parent/session value.  Fall back to getrusage elsewhere.
    """
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def run_byte_mode(data: bytes) -> dict:
    consumer = Consumer(Ledger(), LabelParser())
    t0 = time.perf_counter()
    # Strict one-byte pumping through the public incremental API.
    for b in data:
        consumer.feed_byte(b)
    consumer.finish()
    elapsed = time.perf_counter() - t0
    return _result("byte", data, consumer, elapsed)


def run_burst_mode(data: bytes, blocks: int = 12) -> dict:
    consumer = Consumer(Ledger(), LabelParser())
    n = len(data)
    # Uneven long blocks: first block is ~40%, remainder split coarsely.
    bounds = [0, int(n * 0.4)]
    step = (n - bounds[1]) // max(1, blocks - 1)
    pos = bounds[1]
    for _ in range(blocks - 1):
        pos = min(n, pos + step + 137)
        bounds.append(pos)
    bounds[-1] = n
    bounds = sorted(set(bounds))
    # Feed each long block as it is sliced; do not retain the chunk copies.
    chunk_sizes: list[int] = []
    t0 = time.perf_counter()
    for a, b in zip(bounds, bounds[1:]):
        if b > a:
            chunk_sizes.append(b - a)
            consumer.feed(data[a:b])
    consumer.finish()
    elapsed = time.perf_counter() - t0
    res = _result("burst", data, consumer, elapsed)
    res["n_chunks"] = len(chunk_sizes)
    res["chunk_sizes"] = chunk_sizes
    return res


def run_tree_mode(data: bytes) -> dict:
    t0 = time.perf_counter()
    tree = build_tree(data)
    elapsed = time.perf_counter() - t0
    n_nodes = tree["nodes"]
    rss = _rss_kb()
    return {
        "mode": "tree",
        "elapsed_s": round(elapsed, 4),
        "maxrss_kb": rss,
        "nodes": n_nodes,
        "bytes": len(data),
        "tree_kept_alive": True,
    }


def _result(mode: str, data: bytes, consumer: Consumer, elapsed: float) -> dict:
    led = consumer.ledger
    led.assert_invariant()
    fp = led.first_preview
    return {
        "mode": mode,
        "elapsed_s": round(elapsed, 4),
        "maxrss_kb": _rss_kb(),
        "bytes": len(data),
        "start_events": led.counts,
        "n_packages": len(led.pkgs),
        "n_batches": len(led.batches),
        "n_boundaries": len(led.boundaries),
        "state_counts": led.state_counts(),
        "available": len(led.available_pids()),
        "first_preview_pid": fp[0] if fp else None,
        "first_preview_start": fp[1] if fp else None,
        "first_preview_end": fp[2] if fp else None,
        "parser_offset": consumer.offset,
        "tail_incomplete": consumer.parser.tail_incomplete,
    }


def run_open_batches_mode(n_batches: int = 2000, pkgs_per_batch: int = 8,
                          items_per_pkg: int = 5) -> dict:
    """Memory-scaling probe: many CONCURRENT UNFINALIZED batches resident.

    Unlike the official 26,600-label corpus (128 sequential batches that all
    reach FINAL), this keeps ``n_batches`` batches open at once -- the exact
    memory-pressure shape the brief calls out for the resident-table route.
    It is a scaling probe, not the gated acceptance run.
    """
    from .ledger import Batch, DRAFT, Pkg, Item

    t0 = time.perf_counter()
    ledger = Ledger()
    for bi in range(n_batches):
        bid = f"OPEN-B{bi:05d}"
        b = Batch(bid=bid, pot=f"POT-{bi % 32:02d}", sterilizer="ST-1",
                  cycle="", ts="", mid=f"M-B-{bi}")
        ledger.batches[bid] = b
        for pi in range(pkgs_per_batch):
            pid = f"OPEN-P{bi:05d}-{pi:03d}"
            p = Pkg(pid=pid, bid=bid, pot=b.pot, seq=pi + 1, table="T",
                    operator="测试员", ts="", note="并发未结批次预览 note <尖>&实体",
                    mid=f"M-P-{pid}")
            for ki in range(items_per_pkg):
                p.items.append(Item(iid=f"{pid}-I{ki}", name="止血钳",
                                    spec="直头>18cm", qty=1 + ki % 3))
            ledger.pkgs[pid] = p
            b.pkg_ids.append(pid)
            ledger.counts["PACK"] = ledger.counts.get("PACK", 0) + 1
        ledger.counts["BATCH"] = ledger.counts.get("BATCH", 0) + 1
    elapsed = time.perf_counter() - t0
    n_pkgs = n_batches * pkgs_per_batch
    n_items = n_pkgs * items_per_pkg
    return {
        "mode": "open_batches_probe",
        "elapsed_s": round(elapsed, 4),
        "maxrss_kb": _rss_kb(),
        "n_open_batches": n_batches,
        "n_packages": n_pkgs,
        "n_items": n_items,
        "rss_per_package_bytes": round(_rss_kb() * 1024 / n_pkgs, 1),
        "all_draft": all(p.state == DRAFT for p in ledger.pkgs.values()),
    }


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    mode = argv[0] if argv else "byte"
    if mode == "open-batches":
        out = run_open_batches_mode()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    data, manifest = build_corpus()
    if mode == "byte":
        out = run_byte_mode(data)
    elif mode == "burst":
        out = run_burst_mode(data)
    elif mode == "tree":
        out = run_tree_mode(data)
    elif mode == "manifest":
        out = {
            "bytes": manifest.size_bytes,
            "counts": manifest.counts,
            "total_labels": manifest.total_labels,
            "n_packages": manifest.n_packages,
            "n_items": manifest.n_items,
            "voided": len(manifest.voided_pids),
            "expected_available": manifest.expected_available,
            "first_pid": manifest.first_pid,
            "residual_tail_bytes": len(manifest.residual_tail),
        }
    else:
        print(f"unknown mode {mode}", file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
