"""CSSD sterile-package dispensing station (无菌包发放台).

The station reads the ledger's final-reviewed available inventory through an
explicit read projection and, for every issue request, re-verifies in order:

1. idempotent request key (a retried/redelivered request returns the original
   sign-out order and never deducts twice — 断点续传不重扣);
2. projection freshness against the live ledger (an old projection "jams":
   :data:`STALE_PROJECTION` until :meth:`Dispenser.refresh`);
3. OR appointment schedule for the room / surgery / date;
4. every requested package's trace state (not final / void / post-revision
   hold);
5. the biological-monitoring isolation lock attached to the package's pot.

Only a fully accepted request creates an immutable, append-only sign-out order
(领包单) and deducts the packages once.  Every denial leaves inventory and the
order book untouched.  Historical orders are frozen records retrievable by
number and can never be mutated through the store.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .ledger import AVAILABLE, DRAFT, REVISED, VOID, ISSUED, Ledger

# Result codes
ISSUED = "ISSUED"
DUPLICATE = "DUPLICATE"
STALE_PROJECTION = "STALE_PROJECTION"
DENY_NOT_FINAL = "DENY_NOT_FINAL"
DENY_VOID = "DENY_VOID"
DENY_REVISED = "DENY_REVISED"
DENY_UNKNOWN = "DENY_UNKNOWN_PACKAGE"
DENY_ALREADY_ISSUED = "DENY_ALREADY_ISSUED"
DENY_BIO_LOCK = "DENY_BIO_LOCK"
DENY_NO_SCHEDULE = "DENY_NO_SCHEDULE"


@dataclass(frozen=True, slots=True)
class Appointment:
    room: str
    surgery_id: str
    date: str
    note: str = ""


class ScheduleBook:
    """手术间预约排期 (room appointment schedule), keyed exactly."""

    def __init__(self) -> None:
        self._appts: dict[tuple[str, str, str], Appointment] = {}

    def add(self, room: str, surgery_id: str, date: str, note: str = "") -> Appointment:
        a = Appointment(room=room, surgery_id=surgery_id, date=date, note=note)
        self._appts[(room, surgery_id, date)] = a
        return a

    def remove(self, room: str, surgery_id: str, date: str) -> bool:
        return self._appts.pop((room, surgery_id, date), None) is not None

    def active(self, room: str, surgery_id: str, date: str) -> Appointment | None:
        return self._appts.get((room, surgery_id, date))

    def count(self) -> int:
        return len(self._appts)


@dataclass(frozen=True, slots=True)
class BioLock:
    pot: str
    reason: str
    since: str


class BioLockRegistry:
    """生物监测隔离锁, attached to a sterilizer pot (锅)."""

    def __init__(self) -> None:
        self._locks: dict[str, BioLock] = {}

    def lock(self, pot: str, reason: str = "生物监测未合格隔离", since: str = "") -> BioLock:
        lk = BioLock(pot=pot, reason=reason, since=since)
        self._locks[pot] = lk
        return lk

    def unlock(self, pot: str) -> bool:
        return self._locks.pop(pot, None) is not None

    def is_locked(self, pot: str) -> bool:
        return pot in self._locks

    def get(self, pot: str) -> BioLock | None:
        return self._locks.get(pot)


@dataclass(frozen=True, slots=True)
class OrderLine:
    pid: str
    bid: str
    pot: str
    note: str
    version: int
    items: tuple[tuple[str, str, str, int], ...]


@dataclass(frozen=True, slots=True)
class SignOrder:
    """Immutable historical 领包单.  Frozen: field assignment raises."""

    order_no: str
    req_id: str
    room: str
    surgery_id: str
    date: str
    created_seq: int
    lines: tuple[OrderLine, ...]
    status: str = "ISSUED"


class OrderStore:
    """Append-only sign-out order book; orders are read-only by number."""

    def __init__(self) -> None:
        self._by_no: dict[str, SignOrder] = {}
        self._by_req: dict[str, str] = {}
        self._seq = 0

    def create(self, req_id: str, room: str, surgery_id: str, date: str,
               lines: list[OrderLine]) -> SignOrder:
        if req_id in self._by_req:
            raise ValueError(f"request {req_id} already ordered")
        self._seq += 1
        order_no = f"SO-{self._seq:06d}"
        order = SignOrder(
            order_no=order_no, req_id=req_id, room=room, surgery_id=surgery_id,
            date=date, created_seq=self._seq, lines=tuple(lines),
        )
        self._by_no[order_no] = order
        self._by_req[req_id] = order_no
        return order

    def get(self, order_no: str) -> SignOrder | None:
        return self._by_no.get(order_no)

    def by_request(self, req_id: str) -> SignOrder | None:
        no = self._by_req.get(req_id)
        return self._by_no.get(no) if no else None

    def all_orders(self) -> tuple[SignOrder, ...]:
        return tuple(self._by_no[n] for n in sorted(self._by_no))

    def __len__(self) -> int:
        return len(self._by_no)


@dataclass(frozen=True, slots=True)
class IssueRequest:
    req_id: str
    room: str
    surgery_id: str
    date: str
    pkg_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class IssueResult:
    code: str
    order: SignOrder | None = None
    reasons: tuple[str, ...] = ()
    projection_offset: int = -1

    @property
    def ok(self) -> bool:
        return self.code in (ISSUED, DUPLICATE)


@dataclass(frozen=True, slots=True)
class Projection:
    """Immutable read model of final-reviewed available inventory."""

    offset: int
    change_seq: int
    views: tuple[tuple[str, str, str, str, int, tuple[tuple[str, str, str, int], ...]], ...]

    def by_pid(self) -> dict[str, tuple]:
        return {v[0]: v for v in self.views}

    @classmethod
    def from_ledger(cls, ledger: Ledger) -> "Projection":
        views = []
        for p in ledger.pkgs.values():
            if p.state != AVAILABLE:
                continue
            views.append((
                p.pid, p.bid, p.pot, p.note, p.rev_seq,
                tuple((it.iid, it.name, it.spec, it.qty) for it in p.items),
            ))
        views.sort(key=lambda v: v[0])
        return cls(offset=ledger.applied_offset, change_seq=ledger.change_seq,
                   views=tuple(views))


class Dispenser:
    def __init__(self, ledger: Ledger, schedule: ScheduleBook, locks: BioLockRegistry,
                 orders: OrderStore | None = None) -> None:
        self.ledger = ledger
        self.schedule = schedule
        self.locks = locks
        self.orders = orders if orders is not None else OrderStore()
        self.proj: Projection | None = None

    def refresh(self) -> Projection:
        """Rebuild the read projection from the current ledger boundary."""
        self.proj = Projection.from_ledger(self.ledger)
        return self.proj

    def issue(self, req: IssueRequest) -> IssueResult:
        # 1) Idempotent replay: a retried request after a break returns the
        #    original order and must not deduct inventory a second time.
        existing = self.orders.by_request(req.req_id)
        if existing is not None:
            return IssueResult(DUPLICATE, order=existing,
                               reasons=("request already fulfilled",),
                               projection_offset=self.proj.offset if self.proj else -1)

        # 2) Freshness: the station must not issue against a consumed old
        #    projection.  This is the "消费旧投影卡壳" response.
        if self.proj is None:
            self.refresh()
        assert self.proj is not None
        if self.proj.offset != self.ledger.applied_offset or \
                self.proj.change_seq != self.ledger.change_seq:
            return IssueResult(
                STALE_PROJECTION,
                reasons=(f"projection@{self.proj.offset}/chg{self.proj.change_seq} "
                         f"behind ledger@{self.ledger.applied_offset}/chg{self.ledger.change_seq}; "
                         f"call refresh()",),
                projection_offset=self.proj.offset,
            )

        # 3) OR appointment schedule.
        appt = self.schedule.active(req.room, req.surgery_id, req.date)
        if appt is None:
            return IssueResult(DENY_NO_SCHEDULE,
                               reasons=(f"no active appointment for {req.room}/{req.surgery_id}/{req.date}",),
                               projection_offset=self.proj.offset)

        views = self.proj.by_pid()

        # 4) Trace-state + bio-lock re-verification for every package on the
        #    sign list.  The first hard failure decides the response code;
        #    no state is mutated on any denial.
        lines: list[OrderLine] = []
        for pid in req.pkg_ids:
            p = self.ledger.pkgs.get(pid)
            if p is None:
                return IssueResult(DENY_UNKNOWN, reasons=(f"unknown package {pid}",),
                                   projection_offset=self.proj.offset)
            b = self.ledger.batches.get(p.bid)

            if p.state == VOID:
                return IssueResult(DENY_VOID,
                                   reasons=(f"{pid}: voided ({p.void_reason})",),
                                   projection_offset=self.proj.offset)
            if p.state == REVISED:
                return IssueResult(
                    DENY_REVISED,
                    reasons=(f"{pid}: post-final revision r{p.rev_seq} pending re-confirmation",),
                    projection_offset=self.proj.offset)
            if p.state == ISSUED:
                return IssueResult(
                    DENY_ALREADY_ISSUED,
                    reasons=(f"{pid}: already signed out on {p.issued_order}",),
                    projection_offset=self.proj.offset)
            if p.state == DRAFT or b is None or b.state != "REVIEWED":
                return IssueResult(
                    DENY_NOT_FINAL,
                    reasons=(f"{pid}: trace stream has no sterilization FINAL "
                             f"for batch {p.bid} (state={p.state}) -- preview only",),
                    projection_offset=self.proj.offset)
            if pid not in views:
                return IssueResult(DENY_NOT_FINAL,
                                   reasons=(f"{pid}: absent from final-reviewed projection",),
                                   projection_offset=self.proj.offset)
            if self.locks.is_locked(p.pot):
                lk = self.locks.get(p.pot)
                return IssueResult(
                    DENY_BIO_LOCK,
                    reasons=(f"{pid}: pot {p.pot} carries biological-monitoring isolation lock"
                             f" ({lk.reason if lk else 'locked'})",),
                    projection_offset=self.proj.offset)

            v = views[pid]
            lines.append(OrderLine(
                pid=pid, bid=p.bid, pot=p.pot, note=p.note, version=p.rev_seq,
                items=v[5],
            ))

        # 5) All gates pass: create the immutable order and deduct once.
        order = self.orders.create(req.req_id, req.room, req.surgery_id, req.date, lines)
        self.ledger.deduct(list(req.pkg_ids), order.order_no)
        # The station's own deduction advances the ledger change sequence;
        # refresh the projection so the next request is never stale.
        self.refresh()
        return IssueResult(ISSUED, order=order, projection_offset=self.proj.offset)
