"""Gate 3 (resume side): offset continuation never recounts; FINAL-boundary
checkpoint rollback rescans only the unsettled fragment and rebuilds the
identical ledger; issuance retries are idempotent."""

from cssd_trace.generator import build_corpus
from cssd_trace.resume import (
    run_route_a, run_route_b, rescan_gap_grid, baseline_canonical,
)
from cssd_trace.scenario import ScenarioWorld
from cssd_trace.dispenser import DUPLICATE, ISSUED


def test_route_a_offset_continue_matches_one_shot_with_zero_rescan(tmp_path):
    data, _ = build_corpus()
    for cut in (0, 1, 100, len(data) // 2, len(data) // 2 + 17, len(data) - 1):
        rep = run_route_a(data, cut)
        assert rep.canonical_matches, cut
        assert rep.replay_bytes == 0
        assert rep.new_bytes == len(data) - cut


def test_route_b_checkpoint_rollback_rebuilds_identical_ledger(tmp_path):
    data, _ = build_corpus()
    grid = rescan_gap_grid(data)
    for cut in (len(data) // 2, grid["worst_cut"]):
        ckpt = tmp_path / f"ckpt_{cut}.json"
        rep = run_route_b(data, cut, ckpt_path=ckpt)
        assert rep.canonical_matches, cut
        assert rep.checkpoint_offset is not None
        assert rep.checkpoint_offset <= cut
        # Redundant rescan is exactly the fragment from the last FINAL boundary
        # to the break; it must be far smaller than the whole stream.
        assert rep.replay_bytes == cut - rep.checkpoint_offset
        assert 0 <= rep.replay_bytes <= grid["worst_replay_bytes"] + 1
        assert ckpt.exists() and ckpt.stat().st_size > 0


def test_rescan_gap_is_bounded_by_one_batch_fragment():
    data, manifest = build_corpus()
    grid = rescan_gap_grid(data, grid_step=32768)
    # 128 sequential batches over ~3.1 MiB -> worst gap between FINAL boundaries
    # is one batch span, measured here and asserted under a generous 64 KiB.
    assert grid["n_final_boundaries"] == manifest.counts["FINAL"] == 128
    assert grid["worst_replay_bytes"] < 65536
    assert grid["worst_replay_bytes"] / grid["size_bytes"] < 0.02


def test_resume_does_not_double_deduct_orders():
    # Full scenario through the OR-01 successful issuance, then replay the same
    # request (as a resumed station would) and verify one order / one deduction.
    w = ScenarioWorld.build(through="phase1_packs_only")
    w.advance("phase2_finals_B1-B5")
    w.dispenser.refresh()
    w.advance("phase3a_postfinal_rev_A2")
    w.dispenser.refresh()
    w.advance("phase3b_reconfirm_B1")
    w.dispenser.refresh()

    req = w.req("REQ-RESUME-1", "OR-01", "SURG-01", ("A1", "A2"))
    r1 = w.dispenser.issue(req)
    assert r1.code == ISSUED
    order_no = r1.order.order_no
    issued_states = {p: w.ledger.pkgs[p].state for p in ("A1", "A2")}
    assert issued_states == {"A1": "ISSUED", "A2": "ISSUED"}
    stock_after = w.snapshot()

    # Simulate a break + resume: the stream consumer continues by offset with
    # no new bytes (idempotent no-op feed), and the station retries the request.
    assert w.consumer.feed(b"") is None
    r2 = w.dispenser.issue(req)
    assert r2.code == DUPLICATE
    assert r2.order.order_no == order_no
    assert len(w.orders) == 1
    assert w.snapshot() == stock_after
    assert w.ledger.pkgs["A1"].issued_order == order_no
    assert w.ledger.pkgs["A2"].issued_order == order_no


def test_baseline_canonical_is_stable():
    data, _ = build_corpus()
    assert baseline_canonical(data) == baseline_canonical(data)
