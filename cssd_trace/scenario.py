"""Scripted dispensing-station acceptance world.

Builds the phase-segmented scenario from :func:`cssd_trace.generator.scripted_scenario_segments`
and runs the complete same-surgery re-verification narrative required by the
task.  Both ``pytest`` and ``verify.py`` call :func:`run_dispenser_acceptance`,
so the claimed behaviour is executed rather than merely described.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .dispenser import (
    BioLockRegistry, Dispenser, IssueRequest, OrderStore, ScheduleBook,
    ISSUED, DUPLICATE, STALE_PROJECTION, DENY_NOT_FINAL, DENY_VOID,
    DENY_REVISED, DENY_BIO_LOCK, DENY_NO_SCHEDULE,
)
from .generator import scripted_scenario_segments
from .ledger import Consumer, Ledger
from .parser import LabelParser

DATE = "2026-12-10"

SCHEDULE_SETUP = [
    ("OR-01", "SURG-01", DATE, "同一台手术 复验主场景"),
    ("OR-02", "SURG-02", DATE, "隔壁手术间 排期有效 无隔离"),
    ("OR-03", "SURG-03", DATE, "生物监测隔离锁场景"),
    ("OR-05", "SURG-05", DATE, "延迟终审变态场景"),
    ("OR-06", "SURG-06", DATE, "排期可撤场景"),
    # OR-04 deliberately has NO appointment -> missing-schedule case.
]


@dataclass
class ScenarioWorld:
    segments: list[tuple[str, bytes]]
    ledger: Ledger
    consumer: Consumer
    schedule: ScheduleBook
    locks: BioLockRegistry
    orders: OrderStore
    dispenser: Dispenser
    phase_offsets: dict[str, int] = field(default_factory=dict)
    fed_through: str | None = None

    @classmethod
    def build(cls, through: str | None = None, with_schedule: bool = True) -> "ScenarioWorld":
        segs = scripted_scenario_segments()
        consumer = Consumer(Ledger(), LabelParser())
        offsets: dict[str, int] = {}
        acc = 0
        fed = None
        for name, blob in segs:
            consumer.feed(blob)
            acc += len(blob)
            offsets[name] = acc
            fed = name
            if through == name:
                break
        schedule = ScheduleBook()
        if with_schedule:
            for room, surg, date, note in SCHEDULE_SETUP:
                schedule.add(room, surg, date, note)
        locks = BioLockRegistry()
        orders = OrderStore()
        d = Dispenser(consumer.ledger, schedule, locks, orders)
        d.refresh()
        return cls(segs, consumer.ledger, consumer, schedule, locks, orders, d,
                   offsets, fed)

    def advance(self, phase: str) -> int:
        """Feed segments up to and including ``phase`` (in declaration order)."""
        names = [n for n, _ in self.segments]
        if phase not in names:
            raise KeyError(phase)
        target_idx = names.index(phase)
        start_idx = names.index(self.fed_through) + 1 if self.fed_through in names else 0
        for n, blob in self.segments[start_idx:target_idx + 1]:
            self.consumer.feed(blob)
            self.phase_offsets[n] = self._cumulative(n)
        self.fed_through = phase
        return self.ledger.applied_offset

    def _cumulative(self, name: str) -> int:
        acc = 0
        for n, blob in self.segments:
            acc += len(blob)
            if n == name:
                return acc
        return acc

    def snapshot(self) -> tuple[tuple[str, ...], dict[str, int], int]:
        return (
            tuple(self.ledger.available_pids()),
            dict(self.ledger.state_counts()),
            len(self.orders),
        )

    def req(self, req_id: str, room: str, surgery: str, pids: tuple[str, ...],
             date: str = DATE) -> IssueRequest:
        return IssueRequest(req_id=req_id, room=room, surgery_id=surgery,
                            date=date, pkg_ids=pids)


@dataclass
class Check:
    name: str
    expected: str
    actual: str
    passed: bool
    detail: str = ""


def run_dispenser_acceptance() -> dict:
    """Execute the full narrative; raise AssertionError on any mismatch.

    Returns a dict with every response code, order numbers and the inventory
    snapshots used by the report.
    """
    checks: list[Check] = []

    def record(name: str, expected: str, result, detail: str = "") -> None:
        passed = result.code == expected
        checks.append(Check(name, expected, result.code, passed,
                            detail or "; ".join(result.reasons)))
        if not passed:
            raise AssertionError(f"{name}: expected {expected}, got {result.code} "
                                 f"({'; '.join(result.reasons)})")

    # ================================================================ phase 1
    w = ScenarioWorld.build(through="phase1_packs_only")
    inv_before = w.snapshot()
    r = w.dispenser.issue(w.req("REQ-S1-PRE", "OR-01", "SURG-01", ("A1", "A2", "A3")))
    record("同一手术-终审前扣留", DENY_NOT_FINAL, r)
    inv_after = w.snapshot()
    # Phase 1 contains 9 packages: A3 already carries its VOID label; the
    # other 8 (incl. delayed Z1) are DRAFT preview only; stock is empty.
    assert inv_before == inv_after == ((), {"DRAFT": 8, "VOID": 1}, 0), inv_after
    assert "A1" in w.ledger.preview_pids()
    preview_count_at_phase1 = len(w.ledger.preview_pids())  # 8 drafts

    # ================================================================ phase 2
    w.advance("phase2_finals_B1-B5")
    w.dispenser.refresh()
    assert w.snapshot()[0] == ("A1", "A2", "D1", "D2", "L1", "M1", "W1"), w.snapshot()

    # Voided package on the same surgery's sign list -> detain, stock unchanged.
    inv_before = w.snapshot()
    r = w.dispenser.issue(w.req("REQ-S1-VOID", "OR-01", "SURG-01", ("A1", "A2", "A3")))
    record("同一手术-含作废包扣留", DENY_VOID, r)
    assert w.snapshot() == inv_before
    assert w.ledger.pkgs["A1"].state == "AVAILABLE"
    assert w.ledger.pkgs["A2"].state == "AVAILABLE"

    # Stale projection: dispenser pinned at phase-2 projection while the
    # stream advances with the post-final revision -> must jam, not issue.
    stale_dispenser = Dispenser(w.ledger, w.schedule, w.locks, w.orders)
    stale_dispenser.proj = w.dispenser.proj  # same current phase-2 projection
    w.advance("phase3a_postfinal_rev_A2")
    r = stale_dispenser.issue(w.req("REQ-STALE", "OR-01", "SURG-01", ("A1",)))
    record("消费旧投影卡壳-拒绝放行", STALE_PROJECTION, r)
    assert len(w.orders) == 0  # stale call created nothing
    # The fresh dispenser also sees the ledger advanced; refresh then observe
    # A2 held by revision.
    w.dispenser.refresh()
    r = w.dispenser.issue(w.req("REQ-S1-REV", "OR-01", "SURG-01", ("A1", "A2")))
    record("终审后修订-扣留待再确认", DENY_REVISED, r)
    assert w.ledger.pkgs["A2"].state == "REVISED"
    assert w.ledger.pkgs["A1"].state == "AVAILABLE"
    assert len(w.orders) == 0

    # Re-confirmation FINAL for B1 -> revision hold cleared (终审变态 recovery).
    w.advance("phase3b_reconfirm_B1")
    w.dispenser.refresh()
    assert w.ledger.pkgs["A2"].state == "AVAILABLE"
    r = w.dispenser.issue(w.req("REQ-S1-OK", "OR-01", "SURG-01", ("A1", "A2")))
    record("修订再终审后-OR01顺畅领包", ISSUED, r)
    order_or01 = r.order
    assert order_or01 is not None and len(order_or01.lines) == 2
    assert w.ledger.pkgs["A1"].state == "ISSUED"
    assert w.ledger.pkgs["A2"].state == "ISSUED"

    # Idempotent retry of the same request after a break -> same order, no
    # second deduction.
    r2 = w.dispenser.issue(w.req("REQ-S1-OK", "OR-01", "SURG-01", ("A1", "A2")))
    record("断点重试-幂等不重扣", DUPLICATE, r2)
    assert r2.order.order_no == order_or01.order_no
    assert len(w.orders) == 1
    assert w.ledger.state_counts()["ISSUED"] == 2

    # ====================================================== bio isolation lock
    w.locks.lock("POT-3", reason="生物监测阳性隔离", since=DATE)
    inv_before = w.snapshot()
    r = w.dispenser.issue(w.req("REQ-OR03-LOCK", "OR-03", "SURG-03", ("L1",)))
    record("锅挂生物隔离锁-拒发", DENY_BIO_LOCK, r)
    assert w.snapshot() == inv_before
    assert w.ledger.pkgs["L1"].state == "AVAILABLE"
    w.locks.unlock("POT-3")
    r = w.dispenser.issue(w.req("REQ-OR03-OK", "OR-03", "SURG-03", ("L1",)))
    record("解除隔离锁-OR03领包", ISSUED, r)
    assert r.order is not None and r.order.lines[0].pid == "L1"

    # ========================================================== missing schedule
    r = w.dispenser.issue(w.req("REQ-OR04-NOSCHED", "OR-04", "SURG-04", ("M1",)))
    record("缺手术排期-拒发", DENY_NO_SCHEDULE, r)
    assert w.ledger.pkgs["M1"].state == "AVAILABLE"
    w.schedule.add("OR-04", "SURG-04", DATE, "补排期")
    r = w.dispenser.issue(w.req("REQ-OR04-OK", "OR-04", "SURG-04", ("M1",)))
    record("补排期后-OR04领包", ISSUED, r)

    # ==================================================== schedule removal case
    assert w.schedule.remove("OR-06", "SURG-06", DATE) is True
    r = w.dispenser.issue(w.req("REQ-OR06-NOSCHED", "OR-06", "SURG-06", ("W1",)))
    record("撤掉手术排期-拒发", DENY_NO_SCHEDULE, r)
    assert w.ledger.pkgs["W1"].state == "AVAILABLE"
    w.schedule.add("OR-06", "SURG-06", DATE, "恢复排期")
    r = w.dispenser.issue(w.req("REQ-OR06-OK", "OR-06", "SURG-06", ("W1",)))
    record("恢复排期后-OR06领包", ISSUED, r)

    # ========================================= adjacent OR with clean pot works
    r = w.dispenser.issue(w.req("REQ-OR02-OK", "OR-02", "SURG-02", ("D1", "D2")))
    record("隔壁无隔离且排期有效-顺畅领包", ISSUED, r)
    assert r.order is not None and [l.pid for l in r.order.lines] == ["D1", "D2"]
    assert all(l.pot == "POT-2" for l in r.order.lines)

    # ============================================== final-state transition B0
    # Z1/OR-05 still lacks its FINAL (phase4 not fed yet).
    r = w.dispenser.issue(w.req("REQ-OR05-PRE", "OR-05", "SURG-05", ("Z1",)))
    record("延迟终审包-终审前拒发", DENY_NOT_FINAL, r)
    w.advance("phase4_final_B0")
    w.dispenser.refresh()
    assert w.ledger.pkgs["Z1"].state == "AVAILABLE"
    r = w.dispenser.issue(w.req("REQ-OR05-OK", "OR-05", "SURG-05", ("Z1",)))
    record("收到终审确认-状态变态后领包", ISSUED, r)

    # ============================================== historical orders read-only
    orders_snapshot = [
        (o.order_no, o.req_id, o.room, o.surgery_id, o.date, o.created_seq,
         tuple((l.pid, l.bid, l.pot, l.note, l.version, l.items) for l in o.lines),
         o.status)
        for o in w.orders.all_orders()
    ]
    order_nos = [o.order_no for o in w.orders.all_orders()]
    # Query by number after all later activity -> identical frozen record.
    for snap in orders_snapshot:
        got = w.orders.get(snap[0])
        assert got is not None
        assert (got.order_no, got.req_id, got.room, got.surgery_id, got.date,
                got.created_seq,
                tuple((l.pid, l.bid, l.pot, l.note, l.version, l.items) for l in got.lines),
                got.status) == snap
    target = w.orders.get(order_or01.order_no)
    immutability_violated = False
    try:
        target.room = "OR-HACK"  # type: ignore[misc]
    except Exception:
        immutability_violated = True
    assert immutability_violated, "SignOrder must be frozen"
    assert not hasattr(w.orders, "update") and not hasattr(w.orders, "delete")
    assert not hasattr(w.orders, "remove_order")
    # The OR-01 order keeps the pre-issuance note snapshots (A1 raw angle note
    # was decoded through the state machine and survives in the line record).
    or01 = w.orders.get(order_or01.order_no)
    assert or01 is not None
    a1_line = next(l for l in or01.lines if l.pid == "A1")
    assert "含>尖<" in a1_line.note
    assert a1_line.items[0][1] == "止血钳"

    return {
        "checks": [c.__dict__ for c in checks],
        "n_checks": len(checks),
        "all_passed": all(c.passed for c in checks),
        "order_numbers": order_nos,
        "n_orders": len(w.orders),
        "final_state_counts": w.snapshot()[1],
        "preview_count_phase1": preview_count_at_phase1,
        "or01_order_no": order_or01.order_no,
        "world": w,  # retained for any caller that wants deeper inspection
    }
