"""Gate 2: escape-entity restoration and the legacy-regex regression."""

from cssd_trace.generator import tricky_stream_explicit
from cssd_trace.parser import LabelParser
from cssd_trace.wire import decode_value, legacy_regex_labels


def test_decode_named_and_numeric_entities():
    assert decode_value(b"&lt;") == "<"
    assert decode_value(b"&gt;") == ">"
    assert decode_value(b"&amp;") == "&"
    assert decode_value(b"&quot;") == '"'
    assert decode_value(b"&apos;") == "'"
    assert decode_value(b"&#39;") == "'"
    assert decode_value(b"&#x4e2d;&#x6587;") == "中文"
    assert decode_value(b"&#20013;") == "中"
    # Entities may be mixed with raw UTF-8 literals.
    assert decode_value(b"\xe4\xb8\xad&amp;\xe6\x96\x87") == "中&文"


def test_decode_backslash_escapes():
    assert decode_value(b'\\"') == '"'
    assert decode_value(b"\\\\") == "\\"
    assert decode_value(b"\\n\\t\\r") == "\n\t\r"
    assert decode_value(b"\\x3c\\x3e") == "<>"
    assert decode_value(b"\\u4e2d\\u6587") == "中文"
    # A byte-level \xHH escape can assemble a UTF-8 Chinese character.
    assert decode_value(b"\\xe4\\xb8\\xad") == "中"
    # Unknown escape is preserved literally rather than crashing.
    assert decode_value(b"\\q") == "\\q"


def test_raw_angle_brackets_inside_quotes_survive():
    # The exact trap: raw > inside a quoted attribute must not end the tag.
    assert decode_value(b"a>b<c") == "a>b<c"


def test_tricky_sample_decodes_to_expected_semantic_values():
    p = LabelParser()
    events = p.feed(tricky_stream_explicit())
    p.finish()
    pack1 = next(e for e in events if e.name == "PACK" and
                 dict(e.attrs).get("id") == "PKG-T1")
    note = dict(pack1.attrs)["note"]
    assert note == 'raw:<a>b>c | ent:<x>&y | esc:<中文 | q:"end', repr(note)
    item = next(e for e in events if e.name == "ITEM")
    attrs = dict(item.attrs)
    assert attrs["name"] == "止血钳"
    assert attrs["spec"] == "直头>18cm"  # raw > preserved
    rev = next(e for e in events if e.name == "REV")
    assert dict(rev.attrs)["value"] == "修订 <ok> 中"
    void = next(e for e in events if e.name == "VOID")
    assert dict(void.attrs)["reason"] == "未见到的包"


def test_legacy_regex_is_shredded_by_quoted_angle_bracket():
    data = tricky_stream_explicit()
    fragments = legacy_regex_labels(data)
    # The naive <[^>]+> sweep starts the PKG-T1 match at '<PACK' and terminates
    # it at the FIRST '>', which is the raw '>' hidden inside the note value
    # ('raw:<a>b>c') -- so the PACK label is cut to a meaningless fragment and
    # the real tag terminator / rest of the attributes are lost.
    pack_frag = next(f for f in fragments if "PKG-T1" in f and "note=" in f)
    assert pack_frag.endswith('note="raw:<a>')
    assert not any('q:\\"end' in f or 'q:"end' in f for f in fragments)
    # Our quote-aware state machine emits the complete PKG-T1 label with the
    # fully restored note instead of the shredded fragment.
    p = LabelParser()
    events = p.feed(data)
    p.finish()
    assert len(events) == 10
    pack1 = next(e for e in events if e.name == "PACK" and
                 dict(e.attrs).get("id") == "PKG-T1")
    assert dict(pack1.attrs)["note"].endswith('q:"end')


def test_entity_and_escape_split_across_arbitrary_blocks_restore_identically():
    sample = (
        b'<PACK id="X" note="a &lt;b&gt; c \\u4e2d\\u6587 d \\"q\\" '
        b'\xe4\xb8\xad\xe6\x96\x87 &amp; e"/>'
    )
    expected_note = 'a <b> c 中文 d "q" 中文 & e'
    base = LabelParser()
    base_ev = base.feed(sample)
    base.finish()
    assert dict(base_ev[0].attrs)["note"] == expected_note
    # Cut at every byte position with a two-chunk partition.
    for cut in range(len(sample) + 1):
        p = LabelParser()
        evs = p.feed(sample[:cut]) + p.feed(sample[cut:])
        p.finish()
        assert dict(evs[0].attrs)["note"] == expected_note, cut
