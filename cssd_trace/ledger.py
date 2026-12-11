"""Compact incremental ledger for the CSSD trace stream.

The ledger keeps only the business state the station actually needs:

* 128 batch/pot records (``BATCH`` / ``FINAL`` labels);
* 4,250 package records with their instrument items (slotted objects, no DOM);
* a small dedupe set for control-message ids;
* pending mutations that arrive before their target package (out-of-order
  revision/void insertion);
* the ordered list of sterilization final-review boundaries.

There is deliberately no whole-label tree.  Package state follows the hard
gate::

    DRAFT     -- packing label seen; visible on the work preview only
    AVAILABLE -- its batch received a FINAL confirmation and it is not void
    REVISED   -- a post-FINAL revision touched it; held until re-confirmation
    VOID      -- a VOID label (before or after FINAL); never inventory
    ISSUED    -- signed out by the dispensing station (deducted once)

Only ``AVAILABLE`` packages count as usable sterile inventory.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .parser import Event

DRAFT = "DRAFT"
AVAILABLE = "AVAILABLE"
REVISED = "REVISED"
VOID = "VOID"
ISSUED = "ISSUED"

_BATCH_OPEN = "OPEN"
_BATCH_REVIEWED = "REVIEWED"


@dataclass(slots=True)
class Item:
    iid: str
    name: str
    spec: str
    qty: int


@dataclass(slots=True)
class Pkg:
    pid: str
    bid: str
    pot: str
    seq: int
    table: str
    operator: str
    ts: str
    note: str
    mid: str
    items: list[Item] = field(default_factory=list)
    state: str = DRAFT
    rev_seq: int = 0          # highest applied revision sequence
    revision_count: int = 0
    void_reason: str = ""
    created_off: int = 0      # start offset of <PACK>
    ready_off: int = 0        # exclusive end offset of </PACK> (preview ready)
    issued_order: str = ""


@dataclass(slots=True)
class Batch:
    bid: str
    pot: str
    sterilizer: str
    cycle: str
    ts: str
    mid: str
    state: str = _BATCH_OPEN
    final_off: int = -1
    final_mid: str = ""
    final_count: int = 0
    pkg_ids: list[str] = field(default_factory=list)
    reviewer: str = ""


class Ledger:
    def __init__(self) -> None:
        self.batches: dict[str, Batch] = {}
        self.pkgs: dict[str, Pkg] = {}
        # Mutations seen before their target PACK: pid -> ordered (kind, Event).
        self.pending: dict[str, list[tuple[str, Event]]] = {}
        self.seen_control_mid: set[str] = set()
        # (exclusive end offset of FINAL tag, batch id, mid)
        self.boundaries: list[tuple[int, str, str]] = []
        self.first_preview: tuple[str, int, int] | None = None
        self.applied_offset = 0
        self.change_seq = 0
        self.counts: dict[str, int] = {}
        # Context stacks while events are dispatched.
        self._batch_stack: list[str] = []
        self._pkg_stack: list[Pkg] = []
        self._audit: list[tuple[str, str, str, int]] = []

    # ------------------------------------------------------------ dispatch
    def handle(self, ev: Event) -> None:
        # Applied offset is the frame-complete boundary for self-closing / end
        # events; for a container start the opening offset is the marker.
        if ev.kind == "start" and not ev.self_closing:
            self.applied_offset = ev.start
        else:
            self.applied_offset = ev.end
        # Count labels (element starts) only: a container's end tag is the same
        # label's closing delimiter, not a second label.
        if ev.kind == "start":
            self.counts[ev.name] = self.counts.get(ev.name, 0) + 1

        name = ev.name
        if ev.kind == "start":
            if name == "BATCH":
                self._on_batch_start(ev)
            elif name == "PACK":
                self._on_pack_start(ev)
            elif name == "ITEM" and ev.self_closing:
                self._on_item(ev)
            elif name == "REV" and ev.self_closing:
                self._on_rev(ev)
            elif name == "VOID" and ev.self_closing:
                self._on_void(ev)
            elif name == "FINAL" and ev.self_closing:
                self._on_final(ev)
            # Unknown/container labels are ignored at ledger level; the parser
            # still carries them for equivalence.
        elif ev.kind == "end":
            if name == "PACK":
                self._on_pack_end(ev)
            elif name == "BATCH":
                if self._batch_stack:
                    self._batch_stack.pop()
            # Other closing tags need no business action.

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _a(ev: Event, key: str, default: str = "") -> str:
        for k, v in ev.attrs:
            if k == key:
                return v
        return default

    def _bump(self) -> None:
        self.change_seq += 1

    def _on_batch_start(self, ev: Event) -> None:
        bid = self._a(ev, "id")
        b = self.batches.get(bid)
        if b is None:
            b = Batch(
                bid=bid,
                pot=self._a(ev, "pot"),
                sterilizer=self._a(ev, "sterilizer"),
                cycle=self._a(ev, "cycle"),
                ts=self._a(ev, "ts"),
                mid=self._a(ev, "mid"),
            )
            self.batches[bid] = b
            self._bump()
        else:
            # Replayed/duplicate BATCH: refresh header fields only.
            b.pot = self._a(ev, "pot", b.pot)
        self._batch_stack.append(bid)

    def _on_pack_start(self, ev: Event) -> None:
        pid = self._a(ev, "id")
        bid = self._a(ev, "bid") or (self._batch_stack[-1] if self._batch_stack else "")
        p = self.pkgs.get(pid)
        if p is None:
            p = Pkg(
                pid=pid,
                bid=bid,
                pot=self._a(ev, "pot"),
                seq=int(self._a(ev, "seq", "0") or 0),
                table=self._a(ev, "table"),
                operator=self._a(ev, "operator"),
                ts=self._a(ev, "ts"),
                note=self._a(ev, "note"),
                mid=self._a(ev, "mid"),
                created_off=ev.start,
            )
            self.pkgs[pid] = p
            if bid and bid in self.batches:
                self.batches[bid].pkg_ids.append(pid)
            self._bump()
        self._pkg_stack.append(p)

    def _on_item(self, ev: Event) -> None:
        if not self._pkg_stack:
            return
        p = self._pkg_stack[-1]
        iid = self._a(ev, "id")
        if any(it.iid == iid for it in p.items):
            return  # idempotent against replayed ITEM frames
        p.items.append(
            Item(
                iid=iid,
                name=self._a(ev, "name"),
                spec=self._a(ev, "spec"),
                qty=int(self._a(ev, "qty", "1") or 1),
            )
        )

    def _on_pack_end(self, ev: Event) -> None:
        if not self._pkg_stack:
            return
        p = self._pkg_stack.pop()
        p.ready_off = ev.end
        if self.first_preview is None:
            self.first_preview = (p.pid, p.created_off, p.ready_off)
        # Replay mutations that queued before this PACK label arrived.
        queued = self.pending.pop(p.pid, None)
        if queued:
            for kind, mev in queued:
                if kind == "rev":
                    self._apply_rev(p, mev)
                else:
                    self._apply_void(p, mev)
            self._bump()

    # ------------------------------------------------------------ mutations
    def _control_seen(self, ev: Event) -> bool:
        mid = self._a(ev, "mid")
        if not mid:
            return False
        if mid in self.seen_control_mid:
            return True
        self.seen_control_mid.add(mid)
        return False

    def _on_rev(self, ev: Event) -> None:
        if self._control_seen(ev):
            return
        target = self._a(ev, "target")
        p = self.pkgs.get(target)
        if p is None:
            self.pending.setdefault(target, []).append(("rev", ev))
            return
        self._apply_rev(p, ev)
        self._bump()

    def _apply_rev(self, p: Pkg, ev: Event) -> None:
        try:
            rev = int(self._a(ev, "rev", "0") or 0)
        except ValueError:
            rev = 0
        # Version reconciliation: an older revision arriving late is ignored
        # (the stream's byte order still defines arrival; this also makes
        # replay idempotent when the same mutation is re-applied).
        if rev <= p.rev_seq and p.rev_seq != 0:
            return
        p.rev_seq = rev
        p.revision_count += 1
        op = self._a(ev, "op", "set")
        field = self._a(ev, "field", "note")
        value = self._a(ev, "value")
        if op == "item_qty":
            iid = self._a(ev, "item")
            for it in p.items:
                if it.iid == iid:
                    try:
                        it.qty = int(value)
                    except ValueError:
                        pass
                    break
        else:
            if field in ("note", "operator", "table", "pot", "ts"):
                setattr(p, field, value)
        self._audit.append(("REV", p.pid, f"r{rev}", ev.end))
        # A revision landing after final review pulls the package out of the
        # usable pool until the batch is re-confirmed by a new FINAL.
        if p.state == AVAILABLE:
            p.state = REVISED

    def _on_void(self, ev: Event) -> None:
        if self._control_seen(ev):
            return
        target = self._a(ev, "target")
        p = self.pkgs.get(target)
        if p is None:
            self.pending.setdefault(target, []).append(("void", ev))
            return
        self._apply_void(p, ev)
        self._bump()

    def _apply_void(self, p: Pkg, ev: Event) -> None:
        if p.state == VOID:
            return
        p.state = VOID
        p.void_reason = self._a(ev, "reason")
        self._audit.append(("VOID", p.pid, p.void_reason, ev.end))

    def _on_final(self, ev: Event) -> None:
        if self._control_seen(ev):
            return
        bid = self._a(ev, "batch")
        b = self.batches.get(bid)
        if b is None:
            b = Batch(
                bid=bid,
                pot=self._a(ev, "pot"),
                sterilizer="",
                cycle=self._a(ev, "cycle"),
                ts=self._a(ev, "ts"),
                mid=self._a(ev, "mid"),
            )
            self.batches[bid] = b
        b.state = _BATCH_REVIEWED
        b.final_off = ev.end
        b.final_mid = self._a(ev, "mid")
        b.final_count += 1
        b.reviewer = self._a(ev, "reviewer")
        if self._a(ev, "pot"):
            b.pot = self._a(ev, "pot")
        self.boundaries.append((ev.end, bid, b.final_mid))
        # THE gate: only now do valid, non-void packages enter usable stock.
        # A re-confirmation after a post-FINAL revision clears REVISED back to
        # AVAILABLE; DRAFT packages from a late pack are admitted here too.
        # VOID stays void and ISSUED stays signed out (never resurrected).
        for pid in b.pkg_ids:
            p = self.pkgs.get(pid)
            if p is None:
                continue
            if p.state in (DRAFT, REVISED):
                p.state = AVAILABLE
        self._bump()

    # ------------------------------------------------------------ queries
    def available_pids(self) -> list[str]:
        return sorted(p.pid for p in self.pkgs.values() if p.state == AVAILABLE)

    def preview_pids(self) -> list[str]:
        """Work-screen preview: every package still in DRAFT/REVISED-ish
        pre-final state.  Drafts only -- never usable inventory."""
        return sorted(p.pid for p in self.pkgs.values() if p.state == DRAFT)

    def state_counts(self) -> dict[str, int]:
        c: dict[str, int] = {}
        for p in self.pkgs.values():
            c[p.state] = c.get(p.state, 0) + 1
        return c

    def assert_invariant(self) -> None:
        """Hard invariant used by the gates: every AVAILABLE package belongs to
        a REVIEWED batch and is not void."""
        for p in self.pkgs.values():
            if p.state == AVAILABLE:
                b = self.batches.get(p.bid)
                if b is None or b.state != _BATCH_REVIEWED:
                    raise AssertionError(f"{p.pid} AVAILABLE without FINAL batch {p.bid}")
                if p.state == VOID:
                    raise AssertionError(f"{p.pid} somehow AVAILABLE+VOID")

    def deduct(self, pids: list[str], order_no: str) -> None:
        """Dispensing deduction: mark packages ISSUED exactly once per order."""
        for pid in pids:
            p = self.pkgs[pid]
            if p.state != AVAILABLE:
                raise AssertionError(f"deduct {pid} in state {p.state}")
            p.state = ISSUED
            p.issued_order = order_no
        self._bump()

    # ------------------------------------------------------- equivalence dump
    def canonical(self) -> tuple:
        """Order-independent compact snapshot used by split-equivalence and
        resume-rebuild comparisons."""
        batches = tuple(
            sorted(
                (
                    b.bid, b.pot, b.sterilizer, b.cycle, b.ts, b.mid, b.state,
                    b.final_off, b.final_mid, b.final_count, b.reviewer,
                    tuple(b.pkg_ids),
                )
                for b in self.batches.values()
            )
        )
        pkgs = tuple(
            sorted(
                (
                    p.pid, p.bid, p.pot, p.seq, p.table, p.operator, p.ts, p.note,
                    p.mid, p.state, p.rev_seq, p.revision_count, p.void_reason,
                    p.created_off, p.ready_off, p.issued_order,
                    tuple((it.iid, it.name, it.spec, it.qty) for it in p.items),
                )
                for p in self.pkgs.values()
            )
        )
        return (
            batches,
            pkgs,
            tuple(self.boundaries),
            tuple(sorted(self.seen_control_mid)),
            dict(sorted(self.counts.items())),
            self.first_preview,
            self.applied_offset,
            self.change_seq,
        )

    # ------------------------------------------------------- checkpoint I/O
    def export_committed(self) -> dict:
        """Serialise the compact table at a FINAL boundary for route-B
        checkpoints.  Includes all business state seen so far (the table is
        tiny by design); the resume drill measures the rescanned fragment."""
        return {
            "batches": [
                {
                    "bid": b.bid, "pot": b.pot, "sterilizer": b.sterilizer,
                    "cycle": b.cycle, "ts": b.ts, "mid": b.mid, "state": b.state,
                    "final_off": b.final_off, "final_mid": b.final_mid,
                    "final_count": b.final_count, "reviewer": b.reviewer,
                    "pkg_ids": list(b.pkg_ids),
                }
                for b in self.batches.values()
            ],
            "pkgs": [
                {
                    "pid": p.pid, "bid": p.bid, "pot": p.pot, "seq": p.seq,
                    "table": p.table, "operator": p.operator, "ts": p.ts,
                    "note": p.note, "mid": p.mid, "state": p.state,
                    "rev_seq": p.rev_seq, "revision_count": p.revision_count,
                    "void_reason": p.void_reason, "created_off": p.created_off,
                    "ready_off": p.ready_off, "issued_order": p.issued_order,
                    "items": [
                        {"iid": it.iid, "name": it.name, "spec": it.spec, "qty": it.qty}
                        for it in p.items
                    ],
                }
                for p in self.pkgs.values()
            ],
            "boundaries": list(self.boundaries),
            "seen_control_mid": sorted(self.seen_control_mid),
            "counts": dict(self.counts),
            "first_preview": self.first_preview,
            "applied_offset": self.applied_offset,
            "change_seq": self.change_seq,
        }

    def load_committed(self, d: dict) -> None:
        self.batches.clear()
        self.pkgs.clear()
        self.pending.clear()
        self.seen_control_mid = set(d.get("seen_control_mid", ()))
        self.boundaries = [tuple(x) for x in d.get("boundaries", ())]
        self.counts = dict(d.get("counts", {}))
        fp = d.get("first_preview")
        self.first_preview = tuple(fp) if fp else None
        self.applied_offset = d.get("applied_offset", 0)
        self.change_seq = d.get("change_seq", 0)
        for bd in d["batches"]:
            self.batches[bd["bid"]] = Batch(
                bid=bd["bid"], pot=bd["pot"], sterilizer=bd["sterilizer"],
                cycle=bd["cycle"], ts=bd["ts"], mid=bd["mid"], state=bd["state"],
                final_off=bd["final_off"], final_mid=bd["final_mid"],
                final_count=bd["final_count"], reviewer=bd.get("reviewer", ""),
                pkg_ids=list(bd["pkg_ids"]),
            )
        for pd in d["pkgs"]:
            p = Pkg(
                pid=pd["pid"], bid=pd["bid"], pot=pd["pot"], seq=pd["seq"],
                table=pd["table"], operator=pd["operator"], ts=pd["ts"],
                note=pd["note"], mid=pd["mid"], state=pd["state"],
                rev_seq=pd["rev_seq"], revision_count=pd["revision_count"],
                void_reason=pd["void_reason"], created_off=pd["created_off"],
                ready_off=pd["ready_off"], issued_order=pd.get("issued_order", ""),
                items=[Item(**it) for it in pd["items"]],
            )
            self.pkgs[p.pid] = p


class Consumer:
    """Drives one :class:`LabelParser` and one :class:`Ledger` together."""

    def __init__(self, ledger: Ledger | None = None, parser: LabelParser | None = None) -> None:
        self.parser = parser or LabelParser()
        self.ledger = ledger or Ledger()

    def feed(self, data: bytes):
        # Stream events straight into the ledger so a very large chunk never
        # retains a whole-chunk event batch (memory stays chunk-size-free).
        return self.parser.feed(data, on_event=self.ledger.handle)

    def feed_byte(self, b: int):
        return self.parser.feed_byte(b, on_event=self.ledger.handle)

    def finish(self) -> None:
        self.parser.finish()

    @property
    def offset(self) -> int:
        return self.parser.offset
