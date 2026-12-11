"""Incremental, chunk-boundary-safe nested-label state machine.

The parser is a single deterministic byte lexer.  It never builds a DOM/tree:
it emits :class:`Event` objects for start/end tags as soon as each tag is
complete, carrying absolute stream offsets and fully decoded attribute values.

State carried between :meth:`LabelParser.feed` calls covers every possible
split hazard named in the task:

* empty fragments (``feed(b"")`` is a no-op);
* one byte per call and cuts at any position;
* a quote / quoted value crossing blocks;
* an entity (``&lt;``) or escape (``\\u4e2d`` / ``\\"``) crossing blocks --
  the raw value buffer simply persists;
* a UTF-8 Chinese sequence split across blocks -- raw bytes are decoded only
  when the attribute closes, by which time the sequence is whole;
* an unclosed residual tail at ``finish()`` -- it is reported as incomplete and
  never emitted as a record.

Because all offsets are absolute and decoding is buffered per attribute,
feeding one whole buffer, one byte at a time, or any partition produces the
same event sequence with the same offsets.
"""

from __future__ import annotations

from dataclasses import dataclass

from .wire import decode_value

# Lexer states
S_DATA = 0          # outside any tag, scanning for '<'
S_TAG_OPEN = 1      # consumed '<', deciding name / '/'
S_TAG_NAME = 2      # reading a start-tag name
S_END_NAME = 3      # reading an end-tag name ('</name')
S_ATTR_NAME = 4     # reading an attribute name
S_ATTR_EQ = 5       # after attr name, skipping to '=' / quote
S_ATTR_VAL = 6      # inside a quoted attribute value
S_TAG_AFTER = 7     # after a closed quote, skipping whitespace before / or >
S_SELF_SLASH = 8    # saw '/' in a start tag, waiting for '>'

_WS = frozenset(b" \t\r\n")
_NAME_FIRST = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_:")
_NAME_CHAR = _NAME_FIRST | frozenset(b"0123456789.-")


@dataclass(frozen=True, slots=True)
class Event:
    """One parsed label event.

    ``kind`` is ``"start"`` or ``"end"``.  For a self-closing tag only a
    ``start`` event with ``self_closing=True`` is emitted.  ``start`` is the
    absolute offset of the opening ``<``; ``end`` is the exclusive offset just
    past the closing ``>``.
    """

    kind: str
    name: str
    attrs: tuple[tuple[str, str], ...]
    start: int
    end: int
    self_closing: bool = False

    def key(self) -> tuple:
        return (self.kind, self.name, self.attrs, self.start, self.end, self.self_closing)


class LabelParser:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        # Absolute byte offset of the next unprocessed byte.
        self.offset: int = 0
        self.state: int = S_DATA
        # Position of the '<' that opened the current tag.
        self.tag_start: int = 0
        self.name_buf = bytearray()
        self.attr_name_buf = bytearray()
        self.val_buf = bytearray()
        self.attrs: list[tuple[str, str]] = []
        self.quote: int = ord('"')
        # Set when the last value byte was a backslash that itself must be
        # treated as escaping the next byte -- this is the cross-block
        # ``'\\' | '"'`` hazard.
        self.escape_pending: bool = False
        # Element names currently open (nesting stack), for end-tag matching.
        self.stack: list[str] = []
        # Diagnostics about the tail left under parse at finish().
        self.tail_incomplete: bool = False
        self.tail_state: int | None = None
        self.tail_bytes: int = 0

    # ------------------------------------------------------------------ feed
    def feed(self, data: bytes | bytearray | memoryview, on_event=None):
        """Feed one arbitrary chunk.

        With no ``on_event`` callback the completed events are returned as a
        list (used by equivalence tests).  With a callback the parser streams
        each completed event to it immediately and returns ``None``; this is
        the production path that keeps peak resident memory independent of
        chunk/burst size (no per-chunk event batch is retained).
        """
        if not data:
            return [] if on_event is None else None
        data = bytes(data)
        events: list[Event] | None = [] if on_event is None else None
        base = self.offset
        n = len(data)
        i = 0
        st = self.state

        def emit(ev: Event) -> None:
            if events is not None:
                events.append(ev)
            else:
                on_event(ev)

        while i < n:
            b = data[i]
            abs_pos = base + i

            if st == S_DATA:
                if b == 0x3C:  # '<'
                    self.tag_start = abs_pos
                    self.name_buf.clear()
                    self.attrs = []
                    st = S_TAG_OPEN
                i += 1
                continue

            if st == S_TAG_OPEN:
                if b == 0x2F:  # '/' -> end tag
                    self.name_buf.clear()
                    st = S_END_NAME
                    i += 1
                    continue
                if b in _NAME_FIRST:
                    self.name_buf.append(b)
                    st = S_TAG_NAME
                    i += 1
                    continue
                # Malformed '<' followed by junk: resync to data, drop '<'.
                st = S_DATA
                i += 1
                continue

            if st == S_TAG_NAME:
                if b in _NAME_CHAR:
                    self.name_buf.append(b)
                    i += 1
                    continue
                if b == 0x3E:  # '>'
                    self._emit_start(emit, base + i + 1, False)
                    st = S_DATA
                    i += 1
                    continue
                if b == 0x2F:  # '/>'
                    st = S_SELF_SLASH
                    i += 1
                    continue
                if b in _WS:
                    self.attr_name_buf.clear()
                    st = S_ATTR_NAME
                    i += 1
                    continue
                # Lenient: keep unusual name bytes.
                self.name_buf.append(b)
                i += 1
                continue

            if st == S_END_NAME:
                if b in _NAME_CHAR:
                    self.name_buf.append(b)
                    i += 1
                    continue
                if b in _WS:
                    i += 1
                    continue
                if b == 0x3E:
                    name = self.name_buf.decode("ascii", errors="replace")
                    end = base + i + 1
                    emit(Event("end", name, (), self.tag_start, end))
                    if self.stack and self.stack[-1] == name:
                        self.stack.pop()
                    elif name in self.stack:
                        # Mismatched nesting: pop through the matching name.
                        while self.stack and self.stack[-1] != name:
                            self.stack.pop()
                        if self.stack:
                            self.stack.pop()
                    st = S_DATA
                    i += 1
                    continue
                # Unexpected byte inside end name; treat as name continuation.
                self.name_buf.append(b)
                i += 1
                continue

            if st == S_ATTR_NAME:
                if b in _WS:
                    i += 1
                    continue
                if b in _NAME_CHAR:
                    self.attr_name_buf.append(b)
                    i += 1
                    continue
                if b == 0x3D:  # '='
                    self.val_buf.clear()
                    self.escape_pending = False
                    st = S_ATTR_EQ
                    i += 1
                    continue
                if b == 0x3E:
                    # Bare attribute without value: emit tag with what we have.
                    self._emit_start(emit, base + i + 1, False)
                    st = S_DATA
                    i += 1
                    continue
                # Start of an attribute name (we may have entered on a ws).
                self.attr_name_buf.clear()
                if b in _NAME_FIRST:
                    self.attr_name_buf.append(b)
                i += 1
                continue

            if st == S_ATTR_EQ:
                if b in _WS:
                    i += 1
                    continue
                if b == 0x22 or b == 0x27:  # opening quote
                    self.quote = b
                    self.val_buf.clear()
                    self.escape_pending = False
                    st = S_ATTR_VAL
                    i += 1
                    continue
                if b == 0x3D:
                    i += 1
                    continue
                # Missing quote: treat current byte as value start? Our
                # grammar always quotes; resync leniently into value.
                self.quote = 0x22
                self.val_buf.clear()
                self.val_buf.append(b)
                st = S_ATTR_VAL
                i += 1
                continue

            if st == S_ATTR_VAL:
                if self.escape_pending:
                    # Previous byte was a backslash: this byte is content,
                    # even if it is the quote character that would close.
                    self.val_buf.append(b)
                    self.escape_pending = False
                    i += 1
                    continue
                if b == 0x5C:  # backslash escape introducer
                    self.val_buf.append(b)
                    self.escape_pending = True
                    i += 1
                    continue
                if b == self.quote:
                    # Closing quote: decode and store the attribute.
                    aname = self.attr_name_buf.decode("ascii", errors="replace")
                    aval = decode_value(bytes(self.val_buf))
                    self.attrs.append((aname, aval))
                    self.val_buf.clear()
                    self.escape_pending = False
                    st = S_TAG_AFTER
                    i += 1
                    continue
                self.val_buf.append(b)
                i += 1
                continue

            if st == S_TAG_AFTER:
                if b in _WS:
                    i += 1
                    continue
                if b == 0x3E:
                    self._emit_start(emit, base + i + 1, False)
                    st = S_DATA
                    i += 1
                    continue
                if b == 0x2F:
                    st = S_SELF_SLASH
                    i += 1
                    continue
                # Next attribute name starts here.
                self.attr_name_buf.clear()
                if b in _NAME_FIRST:
                    self.attr_name_buf.append(b)
                st = S_ATTR_NAME
                i += 1
                continue

            if st == S_SELF_SLASH:
                if b in _WS:
                    i += 1
                    continue
                if b == 0x3E:
                    self._emit_start(emit, base + i + 1, True)
                    st = S_DATA
                    i += 1
                    continue
                # Malformed '/x'; fall back to attribute-name scanning.
                self.attr_name_buf.clear()
                if b in _NAME_FIRST:
                    self.attr_name_buf.append(b)
                st = S_ATTR_NAME
                i += 1
                continue

            # Unreachable fallback
            st = S_DATA
            i += 1

        self.state = st
        self.offset = base + n
        return events

    def feed_byte(self, b: int, on_event=None):
        """Convenience for strict one-byte-at-a-time pumping."""
        return self.feed(bytes((b,)), on_event=on_event)

    def _emit_start(self, emit, end_exclusive: int, self_closing: bool) -> None:
        name = self.name_buf.decode("ascii", errors="replace")
        attrs = tuple(self.attrs)
        emit(Event("start", name, attrs, self.tag_start, end_exclusive, self_closing))
        if self_closing:
            # Self-closing labels are leaves (ITEM etc.): no stack push.
            pass
        else:
            self.stack.append(name)
        # Clear per-tag accumulators; attrs tuple is owned by the event.
        self.name_buf.clear()
        self.attrs = []
        self.attr_name_buf.clear()
        self.val_buf.clear()
        self.escape_pending = False

    def finish(self) -> list[Event]:
        """End-of-stream: close nothing.

        A tag left open (quote, name, ``<`` with no ``>``) is an unclosed
        residual tail: it is recorded in :attr:`tail_incomplete` and yields no
        event, so a truncated final fragment can never become a record.
        """
        self.tail_incomplete = self.state != S_DATA or bool(
            self.name_buf or self.attr_name_buf or self.val_buf or self.escape_pending
        )
        self.tail_state = self.state if self.tail_incomplete else None
        self.tail_bytes = 0
        return []

    # ------------------------------------------------------------- utilities
    def snapshot_state(self) -> dict:
        """Compact serializable lexer state (used by resume drills)."""
        return {
            "offset": self.offset,
            "state": self.state,
            "tag_start": self.tag_start,
            "name": bytes(self.name_buf),
            "attr_name": bytes(self.attr_name_buf),
            "val": bytes(self.val_buf),
            "attrs": list(self.attrs),
            "quote": self.quote,
            "escape_pending": self.escape_pending,
            "stack": list(self.stack),
        }

    def restore_state(self, s: dict) -> None:
        self.offset = s["offset"]
        self.state = s["state"]
        self.tag_start = s["tag_start"]
        self.name_buf = bytearray(s["name"])
        self.attr_name_buf = bytearray(s["attr_name"])
        self.val_buf = bytearray(s["val"])
        self.attrs = [tuple(a) for a in s["attrs"]]
        self.quote = s["quote"]
        self.escape_pending = s["escape_pending"]
        self.stack = list(s["stack"])
