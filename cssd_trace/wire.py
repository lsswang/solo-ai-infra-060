"""Byte-level wire grammar for the CSSD nested label stream.

The stream is a sequence of nested XML-ish labels::

    <BATCH id="B0001" pot="POT-07" ...>
      <PACK id="PKG-000001" note="剪刀&gt;镊 规格:直头&gt;18cm" ...>
        <ITEM id="INS-1" name="止血钳" spec="..."/>
      </PACK>
      <REV target="PKG-000002" rev="3" value="..."/>
      <VOID target="PKG-000003" reason="..."/>
    </BATCH>
    <FINAL batch="B0001" pot="POT-07" cycle="C-0001" .../>

Attribute values are quoted.  They may contain raw ``<`` / ``>`` (which is
what shreds a naive ``<[^>]*>`` regex), XML entities (``&lt; &gt; &amp;
&quot; &#39; &#NN; &#xHH;``) and backslash escapes (``\\" \\n \\t \\r
\\xHH \\uHHHH``).

Decoding runs only after the complete quoted value has been gathered, so an
entity or escape split across feed boundaries is restored exactly once and
every chunking scheme yields byte-identical records.
"""

from __future__ import annotations

NAMED_ENTITIES = {
    "lt": "<",
    "gt": ">",
    "amp": "&",
    "quot": '"',
    "apos": "'",
    "nbsp": " ",
    "copy": "©",
    "reg": "®",
    "deg": "°",
    "mdash": "—",
    "ndash": "–",
    "hellip": "…",
}

_ESCAPE_SIMPLE = {
    ord("n"): "\n",
    ord("r"): "\r",
    ord("t"): "\t",
    ord("\\"): "\\",
    ord('"'): '"',
    ord("'"): "'",
    ord("0"): "\0",
}

_HEX = frozenset(b"0123456789abcdefABCDEF")


def _is_hex(b: int) -> bool:
    return b in _HEX


def decode_value(raw: bytes) -> str:
    """Decode one complete raw attribute value (UTF-8 literals + entities + escapes).

    The input is the *raw* bytes between the opening and closing quote; it may
    contain arbitrary UTF-8 (Chinese multibyte) as well as ASCII escape
    sequences.  The walk is deterministic and pure, which is what makes split
    equivalence possible.
    """
    out: list[str] = []
    lit = bytearray()
    i = 0
    n = len(raw)

    def flush_lit() -> None:
        if lit:
            out.append(bytes(lit).decode("utf-8", errors="strict"))
            lit.clear()

    while i < n:
        b = raw[i]

        # --- XML / HTML entity: &name; | &#NN; | &#xHH; ---
        if b == 0x26:  # '&'
            semi = raw.find(b";", i + 1, min(n, i + 24))
            if semi != -1:
                body = raw[i + 1:semi]
                ch: str | None = None
                if body[:1] == b"#":
                    num = body[1:]
                    try:
                        if num[:1] == b"x" or num[:1] == b"X":
                            code = int(num[1:], 16)
                        else:
                            code = int(num, 10)
                        if 0 <= code <= 0x10FFFF and not (0xD800 <= code <= 0xDFFF):
                            ch = chr(code)
                    except ValueError:
                        ch = None
                else:
                    ch = NAMED_ENTITIES.get(body.decode("ascii", errors="ignore"))
                if ch is not None:
                    flush_lit()
                    out.append(ch)
                    i = semi + 1
                    continue
            # Not a well-formed entity: treat '&' as a literal byte.
            lit.append(b)
            i += 1
            continue

        # --- Backslash escapes ---
        if b == 0x5C:  # '\\'
            if i + 1 >= n:
                # Trailing lone backslash inside a (complete) value: keep it.
                lit.append(b)
                i += 1
                continue
            e = raw[i + 1]
            simple = _ESCAPE_SIMPLE.get(e)
            if simple is not None:
                flush_lit()
                out.append(simple)
                i += 2
                continue
            if e == ord("x") and i + 3 < n and _is_hex(raw[i + 2]) and _is_hex(raw[i + 3]):
                lit.append(int(raw[i + 2:i + 4], 16))
                i += 4
                continue
            if e == ord("u") and i + 5 < n and all(_is_hex(raw[j]) for j in range(i + 2, i + 6)):
                flush_lit()
                out.append(chr(int(raw[i + 2:i + 6], 16)))
                i += 6
                continue
            if e == ord("U") and i + 9 < n and all(_is_hex(raw[j]) for j in range(i + 2, i + 10)):
                flush_lit()
                out.append(chr(int(raw[i + 2:i + 10], 16)))
                i += 10
                continue
            # Unknown escape: preserve both characters literally.
            lit.append(b)
            lit.append(e)
            i += 2
            continue

        lit.append(b)
        i += 1

    flush_lit()
    return "".join(out)


def legacy_regex_labels(data: bytes) -> list[str]:
    """The old brittle parser, kept only as the regression baseline.

    A naive ``<[^>]+>`` sweep cuts every tag whose quoted attribute value
    contains a raw ``>``.  Returns the fragments it mistakenly produced.
    """
    text = data.decode("utf-8", errors="replace")
    return [m.group(0) for m in __import__("re").finditer(r"<[^>]+>", text)]
