"""Resume strategies and measured rescan accounting.

Two recovery routes from the task brief are implemented and benchmarked:

* **Route A — resident incremental table + offset continuation.**  The live
  parser/ledger keep their full state at the disconnect offset; reconnecting
  simply feeds ``data[cut:]``.  Redundant rescan = 0 bytes; no record is
  recounted.  Memory cost is the compact resident table measured by
  :mod:`cssd_trace.stress`.

* **Route B — FINAL-boundary checkpoints + rollback rescan.**  A checkpoint is
  written only when a ``FINAL`` label completes, storing the compact table and
  the boundary offset.  After state loss the consumer reloads the latest
  checkpoint at offset ``O <= cut`` and rescans the unsettled fragment
  ``data[O:cut]`` (plus the new tail to EOF).  Redundant replay bytes are
  ``cut - O``; the full rebuild span is ``len(data) - O``.

The shipped system uses the Route-A live consumer and additionally persists
Route-B checkpoints at FINAL boundaries for process-restart safety; the
drills below prove both routes reconstruct the identical canonical ledger.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from .ledger import Consumer, Ledger
from .parser import LabelParser


@dataclass(frozen=True, slots=True)
class ResumeReport:
    route: str
    cut: int
    checkpoint_offset: int | None
    replay_bytes: int          # bytes re-scanned that had already been delivered
    new_bytes: int             # bytes after the disconnect cut
    rebuild_span: int          # total bytes scanned during recovery
    elapsed_s: float
    canonical_matches: bool
    note: str = ""


def baseline_canonical(data: bytes) -> tuple:
    c = Consumer(Ledger(), LabelParser())
    c.feed(data)
    c.finish()
    c.ledger.assert_invariant()
    return c.ledger.canonical()


def final_boundary_offsets(data: bytes) -> list[int]:
    """Exclusive end offsets of every completed FINAL tag."""
    p = LabelParser()
    events = p.feed(data)
    p.finish()
    return [e.end for e in events if e.name == "FINAL" and e.kind == "start"]


def run_route_a(data: bytes, cut: int) -> ResumeReport:
    """Link break at ``cut`` with the live consumer state retained."""
    base = baseline_canonical(data)

    c = Consumer(Ledger(), LabelParser())
    t0 = time.perf_counter()
    c.feed(data[:cut])
    # The reconnect delivers the remainder; parser state (including any
    # mid-tag/quote/entity/UTF-8 split at the cut) is untouched.
    c.feed(data[cut:])
    c.finish()
    elapsed = time.perf_counter() - t0
    c.ledger.assert_invariant()
    matches = c.ledger.canonical() == base
    return ResumeReport(
        route="A_resident_offset", cut=cut, checkpoint_offset=cut,
        replay_bytes=0, new_bytes=len(data) - cut,
        rebuild_span=len(data) - cut, elapsed_s=elapsed,
        canonical_matches=matches,
        note="state retained; continuation starts exactly at the cut offset",
    )


def run_route_b(data: bytes, cut: int, ckpt_path: str | Path | None = None) -> ResumeReport:
    """Checkpoint at every FINAL boundary while ingesting the prefix; then
    simulate state loss, restore the latest checkpoint <= cut and rescan."""
    base = baseline_canonical(data)

    # --- phase 1: ingest prefix, persist a checkpoint at each FINAL ----------
    parser = LabelParser()
    ledger = Ledger()
    checkpoints: list[tuple[int, dict]] = []
    t0 = time.perf_counter()
    events = parser.feed(data[:cut])
    for ev in events:
        ledger.handle(ev)
        if ev.name == "FINAL" and ev.kind == "start":
            snap = ledger.export_committed()
            checkpoints.append((ev.end, snap))
            if ckpt_path is not None:
                Path(ckpt_path).write_text(
                    json.dumps({"offset": ev.end, "state": snap}, ensure_ascii=False),
                    encoding="utf-8",
                )
    ledger.assert_invariant()

    if not checkpoints:
        raise RuntimeError(f"no FINAL checkpoint before cut={cut}; choose a later cut")
    O, snap = max(checkpoints, key=lambda x: x[0])

    # --- phase 2: simulated crash + restore + rollback rescan --------------
    restored = Ledger()
    restored.load_committed(snap)
    rp = LabelParser()
    rp.offset = O  # absolute offsets must keep matching the original stream
    # Rescan the unsettled fragment from the checkpoint to the break, then the
    # not-yet-delivered tail through EOF.
    frag = data[O:]
    rec_events = rp.feed(frag)
    for ev in rec_events:
        restored.handle(ev)
    rp.finish()
    elapsed = time.perf_counter() - t0
    restored.assert_invariant()
    matches = restored.canonical() == base

    return ResumeReport(
        route="B_final_checkpoint_rescan", cut=cut, checkpoint_offset=O,
        replay_bytes=cut - O, new_bytes=len(data) - cut,
        rebuild_span=len(data) - O, elapsed_s=elapsed,
        canonical_matches=matches,
        note=(f"rolled back to FINAL boundary O={O}; rescanned unsettled "
              f"fragment {cut - O} bytes before the cut"),
    )


def rescan_gap_grid(data: bytes, grid_step: int = 32768) -> dict:
    """For cuts on a byte grid, compute the Route-B redundant replay gap
    ``cut - latest_FINAL_offset`` and return summary statistics."""
    finals = final_boundary_offsets(data)
    n = len(data)
    cuts = list(range(grid_step, n, grid_step))
    cuts.append(n // 2)
    cuts.append(n - 1)
    gaps: list[tuple[int, int]] = []
    for cut in sorted(set(cuts)):
        prev = max((f for f in finals if f <= cut), default=0)
        gaps.append((cut, cut - prev))
    worst_cut, worst_gap = max(gaps, key=lambda x: x[1])
    return {
        "size_bytes": n,
        "n_final_boundaries": len(finals),
        "grid_step": grid_step,
        "worst_cut": worst_cut,
        "worst_replay_bytes": worst_gap,
        "max_gap_ratio": round(worst_gap / n, 6),
        "sample": gaps[:8],
    }


def chunk_partitions(data: bytes, strategy: str, seed: int = 1) -> list[bytes]:
    """Produce chunk partitions for equivalence testing.

    strategies: one | byte | fixed:<n> | random:<count> | burst:<n>
    """
    n = len(data)
    if strategy == "one":
        return [data]
    if strategy == "byte":
        return [bytes((b,)) for b in data]
    if strategy.startswith("fixed:"):
        size = int(strategy.split(":", 1)[1])
        return [data[i:i + size] for i in range(0, n, size)]
    if strategy.startswith("burst:"):
        k = int(strategy.split(":", 1)[1])
        # k long blocks with uneven (but deterministic) boundaries.
        bounds = [0]
        for j in range(1, k):
            bounds.append(min(n, (n * j) // k + ((seed * 7919 * j) % 97)))
        bounds = sorted(set(bounds))
        bounds.append(n)
        return [data[a:b] for a, b in zip(bounds, bounds[1:]) if b > a]
    if strategy.startswith("random:"):
        import random
        k = int(strategy.split(":", 1)[1])
        rnd = random.Random(seed)
        cuts = sorted(rnd.randrange(1, n) for _ in range(k))
        bounds = [0] + cuts + [n]
        return [data[a:b] for a, b in zip(bounds, bounds[1:])]
    raise ValueError(strategy)
