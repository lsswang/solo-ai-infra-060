"""Deprecated whole-tree resident parser — the scheme the task explicitly
rejects for the 32 MiB envelope.

It parses every label into nested :class:`Node` objects with attribute dicts
and child lists and keeps the entire tree alive until the process exits.
This module exists only to measure and report its memory cost against the
streaming state machine.  Production code uses :class:`cssd_trace.parser.LabelParser`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .wire import decode_value


@dataclass
class Node:
    name: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["Node"] = field(default_factory=list)
    start: int = 0
    end: int = 0


class TreeBuilder:
    """Minimal quote-aware tree builder sharing the same lexical grammar."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.i = 0
        self.n = len(data)
        self.roots: list[Node] = []
        self.stack: list[Node] = []
        self.nodes = 0

    def _skip_ws_text(self) -> None:
        while self.i < self.n and self.data[self.i] not in b"<":
            self.i += 1

    def parse(self) -> dict:
        while self.i < self.n:
            self._skip_ws_text()
            if self.i >= self.n:
                break
            if self.data[self.i] != 0x3C:
                self.i += 1
                continue
            start = self.i
            self.i += 1
            if self.data[self.i:self.i + 1] == b"/":
                self.i += 1
                name = self._read_name()
                while self.i < self.n and self.data[self.i] != 0x3E:
                    self.i += 1
                self.i += 1  # '>'
                if self.stack and self.stack[-1].name == name:
                    self.stack.pop()
                continue
            name = self._read_name()
            attrs: dict[str, str] = {}
            self_closing = False
            while self.i < self.n:
                c = self.data[self.i]
                if c in b" \t\r\n":
                    self.i += 1
                    continue
                if c == 0x2F and self.data[self.i + 1:self.i + 2] == b">":
                    self_closing = True
                    self.i += 2
                    break
                if c == 0x3E:
                    self.i += 1
                    break
                aname = self._read_name()
                while self.i < self.n and self.data[self.i] in b" \t\r\n":
                    self.i += 1
                if self.i < self.n and self.data[self.i] == 0x3D:
                    self.i += 1
                    while self.i < self.n and self.data[self.i] in b" \t\r\n":
                        self.i += 1
                    q = self.data[self.i]
                    self.i += 1
                    raw = bytearray()
                    while self.i < self.n and self.data[self.i] != q:
                        if self.data[self.i] == 0x5C and self.i + 1 < self.n:
                            raw.append(self.data[self.i])
                            raw.append(self.data[self.i + 1])
                            self.i += 2
                        else:
                            raw.append(self.data[self.i])
                            self.i += 1
                    self.i += 1  # closing quote
                    attrs[aname] = decode_value(bytes(raw))
            node = Node(name=name, attrs=attrs, start=start, end=self.i)
            self.nodes += 1
            if self.stack:
                self.stack[-1].children.append(node)
            else:
                self.roots.append(node)
            if not self_closing:
                self.stack.append(node)
        return {"roots": self.roots, "nodes": self.nodes}

    def _read_name(self) -> str:
        j = self.i
        while self.i < self.n:
            b = self.data[self.i]
            if b in b" \t\r\n=>/":
                break
            self.i += 1
        return self.data[j:self.i].decode("ascii", errors="replace")


def build_tree(data: bytes) -> dict:
    return TreeBuilder(data).parse()
