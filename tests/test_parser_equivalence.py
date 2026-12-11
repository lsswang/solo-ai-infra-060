"""Gate 1: every chunking/splitting scheme reconstructs byte-identical records.

Covers one-shot, strict byte pumping, fixed blocks (including 1/2/3-byte),
random cuts, burst long blocks, every two-cut position on the hazard sample,
and arbitrary prefix truncation with residual-tail handling.
"""

import pytest

from cssd_trace.generator import build_corpus, tricky_stream_explicit
from cssd_trace.ledger import Consumer, Ledger
from cssd_trace.parser import LabelParser
from cssd_trace.resume import chunk_partitions


@pytest.fixture(scope="module")
def corpus():
    data, manifest = build_corpus()
    return data, manifest


def parse_all_events(data: bytes):
    p = LabelParser()
    events = p.feed(data)
    p.finish()
    return p, events


def feed_events_in_chunks(data: bytes, chunks) -> list:
    p = LabelParser()
    out = []
    for ch in chunks:
        out.extend(p.feed(ch))
    p.finish()
    return out


def feed_events_bytewise(data: bytes) -> list:
    p = LabelParser()
    out = []
    for b in data:
        out.extend(p.feed_byte(b))
    p.finish()
    return out


def test_stress_corpus_has_exact_label_counts_and_residual(corpus):
    data, manifest = corpus
    p, events = parse_all_events(data)
    starts = [e for e in events if e.kind == "start"]
    counts: dict[str, int] = {}
    for e in starts:
        counts[e.name] = counts.get(e.name, 0) + 1
    assert counts == manifest.counts
    assert sum(counts.values()) == 26600
    assert counts["PACK"] == 4250
    assert counts["ITEM"] == 21274
    assert p.tail_incomplete is True
    assert p.tail_state == 6  # S_ATTR_VAL: truncated inside the residual note


@pytest.mark.parametrize("strategy", [
    "one", "fixed:1", "fixed:2", "fixed:3", "fixed:7", "fixed:16",
    "fixed:64", "fixed:127", "fixed:4096",
    "random:37", "random:200", "burst:4", "burst:12",
])
def test_partition_strategies_match_one_shot_events(corpus, strategy):
    data, _ = corpus
    _, baseline = parse_all_events(data)
    base_keys = [e.key() for e in baseline]
    chunks = chunk_partitions(data, strategy, seed=1234)
    got = feed_events_in_chunks(data, chunks)
    assert [e.key() for e in got] == base_keys


def test_strict_byte_pumping_matches_one_shot_events(corpus):
    data, _ = corpus
    _, baseline = parse_all_events(data)
    got = feed_events_bytewise(data)
    assert [e.key() for e in got] == [e.key() for e in baseline]


def test_ledger_canonical_identical_across_split_strategies(corpus):
    data, _ = corpus
    base = Consumer(Ledger(), LabelParser())
    base.feed(data)
    base.finish()
    base_canon = base.ledger.canonical()

    for strategy in ["fixed:1", "fixed:64", "random:50", "burst:8"]:
        c = Consumer(Ledger(), LabelParser())
        for ch in chunk_partitions(data, strategy, seed=777):
            c.feed(ch)
        c.finish()
        c.ledger.assert_invariant()
        assert c.ledger.canonical() == base_canon, strategy

    # Strict byte path through the streaming consumer.
    c = Consumer(Ledger(), LabelParser())
    for b in data:
        c.feed_byte(b)
    c.finish()
    c.ledger.assert_invariant()
    assert c.ledger.canonical() == base_canon


def test_tricky_sample_every_byte_cut_equivalent():
    data = tricky_stream_explicit()
    _, baseline = parse_all_events(data)
    base_keys = [e.key() for e in baseline]
    for cut in range(len(data) + 1):
        p = LabelParser()
        events = p.feed(data[:cut]) + p.feed(data[cut:])
        p.finish()
        assert [e.key() for e in events] == base_keys, f"cut={cut}"


def test_arbitrary_prefixes_emit_only_completed_records():
    data = tricky_stream_explicit()
    _, baseline = parse_all_events(data)
    for cut in list(range(0, len(data), 17)) + [len(data) - 1, len(data)]:
        p = LabelParser()
        events = p.feed(data[:cut])
        p.finish()
        expected = [e.key() for e in baseline if e.end <= cut]
        assert [e.key() for e in events] == expected, f"prefix cut={cut}"


def test_empty_fragments_are_noop():
    p = LabelParser()
    assert p.feed(b"") == []
    assert p.offset == 0
    events = p.feed(b"<PACK id=\"P1\" note=\"\xe4\xb8\xad")  # split Chinese, no close
    assert events == []
    assert p.state == 6  # still inside attribute value
    events = p.feed(b"\xe6\x96\x87\"/>")
    assert len(events) == 1
    assert dict(events[0].attrs)["note"] == "中文"
    p.finish()
    assert p.tail_incomplete is False


def test_quote_and_entity_cross_block_state_persistence():
    # Cut exactly between the backslash and the escaped quote.
    stream = b'<PACK id="P" note="a \\" b"/>'
    cut = stream.index(b'\\"') + 1  # right after the backslash
    p = LabelParser()
    e1 = p.feed(stream[:cut])
    assert e1 == [] and p.escape_pending is True
    e2 = p.feed(stream[cut:])
    p.finish()
    assert len(e2) == 1
    assert dict(e2[0].attrs)["note"] == 'a " b'
