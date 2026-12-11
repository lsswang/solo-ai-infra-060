"""Gate 4: dispensing station responses and read-only historical orders."""

import pytest

from cssd_trace.scenario import ScenarioWorld, run_dispenser_acceptance
from cssd_trace.dispenser import (
    Dispenser, ScheduleBook, BioLockRegistry, OrderStore, IssueRequest,
    ISSUED, DUPLICATE, STALE_PROJECTION, DENY_NOT_FINAL, DENY_VOID,
    DENY_REVISED, DENY_BIO_LOCK, DENY_NO_SCHEDULE,
)


DATE = "2026-12-10"


def test_full_acceptance_narrative_passes():
    rep = run_dispenser_acceptance()
    assert rep["all_passed"], [c for c in rep["checks"] if not c["passed"]]
    assert rep["n_checks"] == 15
    assert rep["n_orders"] == 6
    assert rep["final_state_counts"] == {"ISSUED": 8, "VOID": 1}


def test_not_final_detained_and_stock_unchanged():
    w = ScenarioWorld.build(through="phase1_packs_only")
    before = w.snapshot()
    r = w.dispenser.issue(w.req("R1", "OR-01", "SURG-01", ("A1",)))
    assert r.code == DENY_NOT_FINAL
    assert w.snapshot() == before
    assert len(w.orders) == 0


def test_void_and_revision_denials():
    w = ScenarioWorld.build(through="phase2_finals_B1-B5")
    w.dispenser.refresh()
    r = w.dispenser.issue(w.req("RV", "OR-01", "SURG-01", ("A1", "A2", "A3")))
    assert r.code == DENY_VOID
    # Post-final revision hold.
    w.advance("phase3a_postfinal_rev_A2")
    w.dispenser.refresh()
    r = w.dispenser.issue(w.req("RR", "OR-01", "SURG-01", ("A1", "A2")))
    assert r.code == DENY_REVISED


def test_stale_projection_jams_then_refresh_works():
    w = ScenarioWorld.build(through="phase2_finals_B1-B5")
    w.dispenser.refresh()
    old_proj = w.dispenser.proj
    w.advance("phase3a_postfinal_rev_A2")
    # A fresh dispenser pinned to the old projection.
    d = Dispenser(w.ledger, w.schedule, w.locks, w.orders)
    d.proj = old_proj
    r = d.issue(w.req("ST", "OR-01", "SURG-01", ("A1",)))
    assert r.code == STALE_PROJECTION
    assert len(w.orders) == 0
    d.refresh()
    r = d.issue(w.req("ST2", "OR-01", "SURG-01", ("A1",)))
    assert r.code == ISSUED


def test_bio_lock_and_missing_schedule_and_adjacent_room():
    w = ScenarioWorld.build(through="phase2_finals_B1-B5")
    w.dispenser.refresh()

    # OR-03 / POT-3 bio isolation lock.
    w.locks.lock("POT-3", "生物监测隔离")
    r = w.dispenser.issue(w.req("L", "OR-03", "SURG-03", ("L1",)))
    assert r.code == DENY_BIO_LOCK
    assert w.ledger.pkgs["L1"].state == "AVAILABLE"
    w.locks.unlock("POT-3")
    assert w.dispenser.issue(w.req("L2", "OR-03", "SURG-03", ("L1",))).code == ISSUED

    # OR-04 has no schedule at all.
    r = w.dispenser.issue(w.req("N", "OR-04", "SURG-04", ("M1",)))
    assert r.code == DENY_NO_SCHEDULE

    # Adjacent OR-02: valid schedule, unlocked pot -> smooth issue.
    r = w.dispenser.issue(w.req("A", "OR-02", "SURG-02", ("D1", "D2")))
    assert r.code == ISSUED
    assert [l.pid for l in r.order.lines] == ["D1", "D2"]


def test_schedule_removal_blocks_then_restore_allows():
    w = ScenarioWorld.build(through="phase2_finals_B1-B5")
    w.dispenser.refresh()
    assert w.schedule.remove("OR-06", "SURG-06", DATE)
    r = w.dispenser.issue(w.req("S", "OR-06", "SURG-06", ("W1",)))
    assert r.code == DENY_NO_SCHEDULE
    w.schedule.add("OR-06", "SURG-06", DATE)
    assert w.dispenser.issue(w.req("S2", "OR-06", "SURG-06", ("W1",))).code == ISSUED


def test_final_state_transition_unblocks_delayed_batch():
    w = ScenarioWorld.build(through="phase2_finals_B1-B5")
    w.dispenser.refresh()
    assert w.ledger.pkgs["Z1"].state == "DRAFT"
    r = w.dispenser.issue(w.req("Z", "OR-05", "SURG-05", ("Z1",)))
    assert r.code == DENY_NOT_FINAL
    w.advance("phase4_final_B0")
    w.dispenser.refresh()
    assert w.ledger.pkgs["Z1"].state == "AVAILABLE"
    r = w.dispenser.issue(w.req("Z2", "OR-05", "SURG-05", ("Z1",)))
    assert r.code == ISSUED


def test_historical_orders_are_immutable_and_traceable_by_number():
    w = ScenarioWorld.build(through="phase2_finals_B1-B5")
    w.dispenser.refresh()
    r = w.dispenser.issue(w.req("H1", "OR-02", "SURG-02", ("D1", "D2")))
    order_no = r.order.order_no
    frozen_copy = r.order
    # More activity afterwards (a denied lock attempt and a successful issue).
    w.locks.lock("POT-3")
    assert w.dispenser.issue(w.req("H3", "OR-03", "SURG-03", ("L1",))).code == DENY_BIO_LOCK
    w.locks.unlock("POT-3")
    w.dispenser.issue(w.req("H2", "OR-03", "SURG-03", ("L1",)))

    got = w.orders.get(order_no)
    assert got is frozen_copy or got == frozen_copy
    assert got.order_no == order_no
    # Frozen dataclass cannot be mutated.
    with pytest.raises(Exception):
        got.room = "OR-HACK"  # type: ignore[misc]
    # Store exposes no mutation/delete API.
    for forbidden in ("update", "delete", "remove", "remove_order", "set"):
        assert not hasattr(w.orders, forbidden)
    # The order still carries the original decoded trace snapshot.
    assert [l.pid for l in got.lines] == ["D1", "D2"]
    assert got.lines[0].items[0][1] == "持针器"
    # Second issue of the same request is the duplicate, not a new order.
    again = w.dispenser.issue(w.req("H1", "OR-02", "SURG-02", ("D1", "D2")))
    assert again.code == DUPLICATE
    assert again.order.order_no == order_no
    assert len(w.orders) == 2


def test_schedule_book_and_lock_registry_basic():
    s = ScheduleBook()
    assert s.active("OR-1", "S1", DATE) is None
    s.add("OR-1", "S1", DATE)
    assert s.active("OR-1", "S1", DATE).room == "OR-1"
    assert s.remove("OR-1", "S1", DATE)
    assert s.active("OR-1", "S1", DATE) is None
    lk = BioLockRegistry()
    assert not lk.is_locked("P1")
    lk.lock("P1")
    assert lk.is_locked("P1")
    assert lk.unlock("P1")
    assert not lk.is_locked("P1")
    assert not lk.unlock("P1")
