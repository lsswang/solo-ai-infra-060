"""Gate 3 (ledger side): final-review gate, zero early inventory, pending
out-of-order mutations, and the full stress ledger against the manifest."""

from cssd_trace.generator import build_corpus
from cssd_trace.ledger import (
    Ledger, Consumer, DRAFT, AVAILABLE, VOID, REVISED,
)
from cssd_trace.parser import LabelParser


def _consume(data: bytes, chunk: int | None = None) -> Consumer:
    c = Consumer(Ledger(), LabelParser())
    if chunk is None:
        c.feed(data)
    else:
        for i in range(0, len(data), chunk):
            c.feed(data[i:i + chunk])
    c.finish()
    return c


def test_pending_revision_and_void_before_target_package_are_applied():
    # REV and VOID for P9 arrive BEFORE the P9 PACK label (乱序插队).
    stream = (
        b'<BATCH id="BX" pot="POT-X" mid="MBX">'
        b'<REV mid="MR1" target="P9" rev="3" op="set" field="note" value="early-rev"/>'
        b'<VOID mid="MV1" target="P9" reason="early-void"/>'
        b'<PACK id="P9" bid="BX" pot="POT-X" seq="9" note="late-pack">'
        b'<ITEM id="I9" name="\xe9\x92\xb3" qty="1"/></PACK>'
        b'</BATCH>'
        b'<FINAL mid="MF1" batch="BX" pot="POT-X"/>'
    )
    c = _consume(stream)
    p9 = c.ledger.pkgs["P9"]
    assert p9.state == VOID
    assert p9.void_reason == "early-void"
    # Pending mutations replay in arrival order; the early revision is applied
    # before the void, and the void wins the final state.
    assert p9.revision_count == 1
    assert c.ledger.available_pids() == []  # void never enters stock


def test_revision_version_ordering_and_post_final_hold():
    # Arrival order carries rev=2 then a late rev=1 (stale, must be ignored).
    pre = (
        b'<BATCH id="B1" pot="P1" mid="M1">'
        b'<PACK id="P1" bid="B1" pot="P1" note="v0"><ITEM id="I1" name="\xe5\x89\xaa" qty="1"/></PACK>'
        b'<REV mid="R1" target="P1" rev="2" op="set" field="note" value="newer"/>'
        b'<REV mid="R2" target="P1" rev="1" op="set" field="note" value="stale-older"/>'
        b'</BATCH>'
        b'<FINAL mid="F1" batch="B1" pot="P1"/>'
    )
    c = _consume(pre)
    p = c.ledger.pkgs["P1"]
    assert p.note == "newer"          # rev=2 applied; late rev=1 ignored
    assert p.rev_seq == 2
    assert p.revision_count == 1
    assert p.state == AVAILABLE       # FINAL admitted the valid package
    assert c.ledger.available_pids() == ["P1"]

    # A rev=3 landing after FINAL pulls the package into the revision hold.
    post = pre + b'<REV mid="R3" target="P1" rev="3" op="set" field="note" value="post-final"/>'
    c2 = _consume(post)
    p2 = c2.ledger.pkgs["P1"]
    assert p2.note == "post-final"
    assert p2.rev_seq == 3
    assert p2.revision_count == 2
    assert p2.state == REVISED
    assert c2.ledger.available_pids() == []


def test_stress_ledger_matches_manifest_and_never_early_invents():
    data, manifest = build_corpus()
    c = _consume(data, chunk=4096)
    led = c.ledger
    led.assert_invariant()

    assert len(led.pkgs) == manifest.n_packages == 4250
    assert len(led.batches) == manifest.counts["BATCH"] == 128
    assert len(led.boundaries) == manifest.counts["FINAL"] == 128
    counts = led.state_counts()
    assert counts.get(AVAILABLE) == manifest.expected_available == 4070
    assert counts.get(VOID) == 180
    assert set(p.pid for p in led.pkgs.values() if p.state == VOID) == set(manifest.voided_pids)
    assert led.available_pids() == sorted(
        pid for pid, p in led.pkgs.items() if p.state == AVAILABLE
    )
    # Per-batch committed counts equal the manifest's non-void counts.
    for bid, total, nonvoid in manifest.batch_pkg_counts:
        b = led.batches[bid]
        assert len(b.pkg_ids) == total
        committed = sum(1 for pid in b.pkg_ids if led.pkgs[pid].state == AVAILABLE)
        assert committed == nonvoid

    # First preview byte position is recorded at the first </PACK> completion.
    pid, start, end = led.first_preview
    assert pid == manifest.first_pid == "PKG-000001"
    assert start == 108 and end == 784


def test_invariant_holds_after_every_chunk_boundary():
    data, _ = build_corpus()
    c = Consumer(Ledger(), LabelParser())
    for i in range(0, len(data), 1000):
        c.feed(data[i:i + 1000])
        c.ledger.assert_invariant()  # no AVAILABLE package may lack a FINAL batch
    c.finish()
    c.ledger.assert_invariant()


def test_inventory_zero_before_any_final_on_scenario_phase1():
    from cssd_trace.generator import scripted_scenario_segments
    segs = scripted_scenario_segments()
    c = Consumer(Ledger(), LabelParser())
    c.feed(segs[0][1])  # phase1: packs + revs + voids, zero FINAL labels
    c.finish()
    assert c.ledger.boundaries == []
    assert c.ledger.available_pids() == []
    states = c.ledger.state_counts()
    assert states.get(DRAFT) == 8
    assert states.get(VOID) == 1
    # The work-screen preview can already show all nine packages.
    assert len(c.ledger.preview_pids()) == 8
