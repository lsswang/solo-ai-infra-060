"""Deterministic generation of the CSSD stress corpus and hazard samples.

Canonical stress corpus (exact counts, asserted by the verifier through the
real parser):

* 128 ``BATCH`` nested wrapper labels  (one per sterilization pot cycle)
* 4,250 ``PACK`` package labels
* 21,274 ``ITEM`` nested instrument labels
* 640 ``REV`` revision labels (interleaved after their target package)
* 180 ``VOID`` labels (180 distinct packages)
* 128 ``FINAL`` sterilization-review labels
= 26,600 nested labels in total.

A deliberately unclosed residual tail is appended after the last FINAL to
exercise the incomplete-tail path (it is not part of the 26,600).

The generator also builds :func:`tricky_stream`, a small stream that packs
every split hazard into a few hundred bytes so the all-position cut tests are
fast and exhaustive.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# ---- exact scale constants -------------------------------------------------
N_BATCH = 128
N_PACK = 4250
N_REV = 640
N_VOID = 180
N_FINAL = N_BATCH
# Non-item elements = 128 + 4250 + 640 + 180 + 128 = 5326.
# Target total 26600 -> ITEM = 21274 = 4226*5 + 24*6.
N_ITEM = 21274
EXPECTED_TOTAL_LABELS = 26600
N_SIX_ITEM_PACKS = 24  # exactly 24 packages carry 6 items, the rest 5


def _lcg(seed: int):
    state = seed
    while True:
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        yield state % 100000


_INSTRUMENTS = [
    ("止血钳", "钳类", "直头"),
    ("止血钳", "钳类", "弯头"),
    ("手术剪", "剪类", "直尖"),
    ("手术剪", "剪类", "弯圆"),
    ("组织镊", "镊类", "无钩"),
    ("敷料镊", "镊类", "有齿"),
    ("持针器", "持针类", "细头"),
    ("血管钳", "钳类", "蚊式"),
    ("布巾钳", "钳类", "标准"),
    ("拉钩", "拉钩类", "直角"),
    ("甲状腺拉钩", "拉钩类", "双头"),
    ("骨凿", "凿类", "平口"),
    ("骨锤", "锤类", "小号"),
    ("咬骨钳", "钳类", "双关节"),
    ("吸引头", "管路类", "金属"),
    ("缝合针", "针类", "圆针 4-0"),
    ("手术刀", "刀类", "23号"),
    ("刀柄", "刀类", "3号"),
    ("量尺", "量具", "15cm"),
    ("换药碗", "容器类", "不锈钢"),
]

_OPERATORS = ["王秀兰", "李建国", "张敏", "陈志强", "刘芳", "赵海涛", "孙丽", "周明"]
_REVIEWERS = ["终审-钱主任", "终审-吴护士长", "终审-郑质控"]
_TABLES = ["PACK-T01", "PACK-T02", "PACK-T03", "PACK-T04", "PACK-T05", "PACK-T06"]
_STERILIZERS = ["STER-01", "STER-02", "STER-03", "STER-04"]
_POTS = [f"POT-{i:02d}" for i in range(1, 33)]  # 32 pots, batches reuse


def wire_encode(text: str, mode: str) -> bytes:
    """Encode a decoded attribute value into wire bytes for one encoding mode.

    ``raw``        : UTF-8 literal, including raw ``<``/``>`` (quote-safe for
                     our state machine, fatal for the legacy regex).
    ``entity``     : special chars become XML entities; some Chinese becomes
                     numeric character entities.
    ``backslash``  : quotes/angle/Chinese become backslash escapes.
    """
    if mode == "raw":
        return text.encode("utf-8")
    if mode == "entity":
        out = bytearray()
        for ch in text:
            if ch == "&":
                out += b"&amp;"
            elif ch == "<":
                out += b"&lt;"
            elif ch == ">":
                out += b"&gt;"
            elif ch == '"':
                out += b"&quot;"
            elif ord(ch) > 127 and (ord(ch) % 3 == 0):
                out += f"&#x{ord(ch):X};".encode("ascii")
            else:
                out += ch.encode("utf-8")
        return bytes(out)
    if mode == "backslash":
        out = bytearray()
        for ch in text:
            if ch == "\\":
                out += b"\\\\"
            elif ch == '"':
                out += b'\\"'
            elif ch == "\n":
                out += b"\\n"
            elif ch == "\t":
                out += b"\\t"
            elif ch == "<":
                out += b"\\x3c"
            elif ch == ">":
                out += b"\\x3e"
            elif ord(ch) > 127:
                out += f"\\u{ord(ch):04X}".encode("ascii")
            else:
                out += ch.encode("utf-8")
        return bytes(out)
    raise ValueError(mode)


class FrameWriter:
    """Tiny tag builder that appends frames to one byte buffer."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def raw(self, b: bytes) -> "FrameWriter":
        self.buf += b
        return self

    def tag(self, name: str, attrs: list[tuple[str, str]], *, close: bool = True,
            self_closing: bool = False, encode: dict[str, str] | None = None) -> None:
        """Append ``<name k="v" ...>`` (or ``/>``).

        ``encode`` maps attribute name -> encoding mode for its value.  Values
        not listed are emitted as raw UTF-8 (ids, codes, timestamps).
        """
        encode = encode or {}
        self.buf += b"<" + name.encode("ascii")
        for k, v in attrs:
            mode = encode.get(k, "raw")
            vb = wire_encode(v, mode)
            self.buf += b' ' + k.encode("ascii") + b'="' + vb + b'"'
        self.buf += b"/>" if self_closing else b">"
        if close and not self_closing:
            # Caller is responsible for the matching close via end().
            pass

    def end(self, name: str) -> None:
        self.buf += b"</" + name.encode("ascii") + b">"

    def text(self, s: str) -> None:
        self.buf += s.encode("utf-8")

    def bytes(self) -> bytes:
        return bytes(self.buf)


@dataclass
class CorpusManifest:
    total_labels: int
    counts: dict[str, int]
    n_packages: int
    n_items: int
    voided_pids: tuple[str, ...]
    expected_available: int
    batch_pkg_counts: tuple[tuple[str, int, int], ...]  # bid, total, non-void
    first_pid: str
    size_bytes: int
    residual_tail: bytes


@dataclass
class _PkgPlan:
    pid: str
    bid: str
    pot: str
    seq: int
    operator: str
    table: str
    ts: str
    note: str
    note_mode: str
    items: list[tuple[str, str, str, int, str]]  # iid,name,spec,qty,spec_mode
    voided: bool = False
    void_reason: str = ""
    revs: list[dict] = field(default_factory=list)


def _note_for(global_idx: int, rnd) -> tuple[str, str]:
    """Return (semantic decoded note, wire encoding mode).

    The returned string is what the station must display after restoration;
    :func:`wire_encode` turns it into the on-the-wire representation for the
    chosen mode.  Thus ``entity``/``backslash`` modes genuinely exercise
    entity/escape restoration end to end.
    """
    kind = global_idx % 13
    pid = f"PKG-{global_idx + 1:06d}"
    if kind == 0:
        return f"包装完好 规格a>b<c 含尖括号 {pid}", "raw"
    if kind == 1:
        return f"止血钳<直型> 剪刀&镊 实体还原 {pid}", "entity"
    if kind == 2:
        return f"中文数字实体 中文追溯 {pid}", "entity"  # every 3rd Han -> &#x..;
    if kind == 3:
        return f'破损"需重包 <OK> 中文 {pid}', "backslash"
    if kind == 4:
        return f"多层包装 外袋完整 指示卡变色合格 {pid}", "raw"
    if kind == 5:
        return f"加急台 含 <针> 与 >剪< 混排 {pid}", "raw"
    if kind == 6:
        return f"规范名称：钳<类>&夹子 校验&通过 {pid}", "entity"
    if kind == 7:
        return f"备注：回车\n与制表\t分隔 {pid}", "backslash"
    if kind == 8:
        return f"科室：手术室一 器械包 清点齐全 {pid}", "raw"
    if kind == 9:
        return f'引号转义 "已封包" 反斜杠\\结尾 {pid}', "backslash"
    if kind == 10:
        return f"Unicode：中文手术包 {pid}", "backslash"
    if kind == 11:
        return f"实体混合 a<b>c&d 原始 x>y<z {pid}", "entity"
    return f"常规打包 重量合格 标签清晰 {pid}", "raw"


def build_corpus(seed: int = 20261210) -> tuple[bytes, CorpusManifest]:
    rnd = _lcg(seed)
    w = FrameWriter()

    # --- package allocation across batches: 26 batches x34, 102 x33 ------
    pkg_index = 0
    plans_by_batch: list[list[_PkgPlan]] = []
    void_pool: list[str] = []
    rev_specs: list[dict] = []

    # Pre-pick 180 distinct void targets via a deterministic permutation-ish LCG.
    void_targets: set[int] = set()
    v = _lcg(seed + 7)
    while len(void_targets) < N_VOID:
        void_targets.add(next(v) % N_PACK)
    void_reasons = [
        "包装破损需重新灭菌",
        "湿包判定作废",
        "标签信息与实物不符",
        "化学指示卡未达标",
        "包内器械缺失",
        "封包胶带松脱",
    ]

    # Pre-plan revisions: 640 across packages; per-target rev sequence kept.
    rev_per_pkg: dict[int, int] = {}
    r = _lcg(seed + 13)
    for ridx in range(N_REV):
        target = next(r) % N_PACK
        rev_per_pkg[target] = rev_per_pkg.get(target, 0) + 1
        rev_no = rev_per_pkg[target]
        op = "item_qty" if (ridx % 10) < 3 else "set"
        rev_specs.append({"ridx": ridx, "target": target, "rev": rev_no, "op": op})

    # Map global pkg index -> plan
    plans: list[_PkgPlan] = []
    six_set = {i * 179 + 7 for i in range(N_SIX_ITEM_PACKS)}  # 24 distinct indices
    for bi in range(N_BATCH):
        count = 34 if bi < 26 else 33
        batch_plans: list[_PkgPlan] = []
        bid = f"B{bi + 1:04d}"
        pot = _POTS[bi % len(_POTS)]
        sterilizer = _STERILIZERS[bi % len(_STERILIZERS)]
        cycle = f"CY-{bi + 1:04d}"
        bts = f"2026-12-10T{8 + (bi // 12):02d}:{bi % 60:02d}:00"

        for seq in range(1, count + 1):
            gi = pkg_index
            pid = f"PKG-{gi + 1:06d}"
            note, note_mode = _note_for(gi, rnd)
            n_items = 6 if gi in six_set else 5
            items: list[tuple[str, str, str, int, str]] = []
            for k in range(n_items):
                name, itype, spec_base = _INSTRUMENTS[(gi * 3 + k * 7) % len(_INSTRUMENTS)]
                iid = f"INS-{gi + 1:05d}-{k + 1}"
                qty = 1 + ((gi + k) % 3)
                # Inject raw/entity angle hazards into specs deterministically.
                if (gi + k) % 5 == 0:
                    spec = f"{spec_base} 规格>18cm <标准"
                    spec_mode = "raw"
                elif (gi + k) % 5 == 1:
                    spec = f"{spec_base}<细> 尺寸&校验"
                    spec_mode = "entity"
                else:
                    spec = f"{spec_base} {itype}"
                    spec_mode = "raw"
                items.append((iid, name, spec, qty, spec_mode))

            p = _PkgPlan(
                pid=pid, bid=bid, pot=pot, seq=seq,
                operator=_OPERATORS[gi % len(_OPERATORS)],
                table=_TABLES[gi % len(_TABLES)],
                ts=f"2026-12-10T{7 + (gi % 12):02d}:{(gi * 7) % 60:02d}:{(gi * 13) % 60:02d}",
                note=note, note_mode=note_mode, items=items,
                voided=gi in void_targets,
                void_reason=void_reasons[gi % len(void_reasons)] if gi in void_targets else "",
            )
            batch_plans.append(p)
            plans.append(p)
            pkg_index += 1
        plans_by_batch.append(batch_plans)

    # Attach revision specs to their target plans (in ridx order; rev numbers
    # per target were assigned in that same order -> monotonic arrival).
    for spec in rev_specs:
        p = plans[spec["target"]]
        if spec["op"] == "item_qty":
            k = spec["ridx"] % len(p.items)
            iid = p.items[k][0]
            new_qty = 1 + (spec["ridx"] % 9)
            p.revs.append({
                "mid": f"M-R-{spec['ridx'] + 1:05d}",
                "rev": spec["rev"], "op": "item_qty", "item": iid,
                "value": str(new_qty), "field": "qty",
                "value_mode": "raw",
            })
        else:
            ridx = spec["ridx"]
            if ridx % 3 == 0:
                value = f"修订备注 r{spec['rev']} 含<尖>与>角 {p.pid}"
                mode = "entity"
            elif ridx % 3 == 1:
                value = f"rev{spec['rev']} 中文修订完成 {p.pid}"
                mode = "backslash"
            else:
                value = f"修订备注 r{spec['rev']} 常规更正 {p.pid}"
                mode = "raw"
            p.revs.append({
                "mid": f"M-R-{ridx + 1:05d}",
                "rev": spec["rev"], "op": "set", "field": "note",
                "value": value, "value_mode": mode,
            })

    # --- emit the merged-by-batch sequential stream -----------------------
    counts = {"BATCH": 0, "PACK": 0, "ITEM": 0, "REV": 0, "VOID": 0, "FINAL": 0}
    batch_pkg_counts: list[tuple[str, int, int]] = []
    voided_pids: list[str] = []

    for bi, batch_plans in enumerate(plans_by_batch):
        bid = f"B{bi + 1:04d}"
        pot = _POTS[bi % len(_POTS)]
        w.tag("BATCH", [
            ("id", bid), ("pot", pot),
            ("sterilizer", _STERILIZERS[bi % len(_STERILIZERS)]),
            ("cycle", f"CY-{bi + 1:04d}"),
            ("ts", f"2026-12-10T{8 + (bi // 12):02d}:{bi % 60:02d}:00"),
            ("mid", f"M-B-{bi + 1:04d}"),
        ])
        counts["BATCH"] += 1
        n_nonvoid = 0
        for p in batch_plans:
            w.tag("PACK", [
                ("id", p.pid), ("bid", p.bid), ("pot", p.pot),
                ("seq", str(p.seq)), ("table", p.table),
                ("operator", p.operator), ("ts", p.ts),
                ("note", p.note), ("mid", f"M-P-{p.pid.split('-')[1]}"),
            ], encode={"note": p.note_mode})
            counts["PACK"] += 1
            for (iid, name, spec, qty, spec_mode) in p.items:
                w.tag("ITEM", [
                    ("id", iid), ("name", name), ("type", "器械"),
                    ("spec", spec), ("qty", str(qty)),
                ], self_closing=True, encode={"name": "raw", "spec": spec_mode})
                counts["ITEM"] += 1
            w.end("PACK")

            # Interleave the package's revisions right after its close.
            for rv in p.revs:
                w.tag("REV", [
                    ("mid", rv["mid"]), ("target", p.pid),
                    ("rev", str(rv["rev"])), ("op", rv["op"]),
                    ("field", rv["field"]),
                    ("item", rv.get("item", "")),
                    ("value", rv["value"]),
                    ("ts", p.ts),
                ], self_closing=True, encode={"value": rv["value_mode"]})
                counts["REV"] += 1

            if p.voided:
                w.tag("VOID", [
                    ("mid", f"M-V-{len(voided_pids) + 1:04d}"),
                    ("target", p.pid), ("reason", p.void_reason),
                    ("ts", p.ts),
                ], self_closing=True, encode={"reason": "raw"})
                counts["VOID"] += 1
                voided_pids.append(p.pid)
            else:
                n_nonvoid += 1

        w.end("BATCH")
        w.tag("FINAL", [
            ("mid", f"M-F-{bi + 1:04d}"), ("batch", bid), ("pot", pot),
            ("cycle", f"CY-{bi + 1:04d}"),
            ("reviewer", _REVIEWERS[bi % len(_REVIEWERS)]),
            ("ts", f"2026-12-10T{10 + (bi // 20):02d}:{bi % 60:02d}:30"),
        ], self_closing=True)
        counts["FINAL"] += 1
        batch_pkg_counts.append((bid, len(batch_plans), n_nonvoid))
        w.raw(b"\n")

    # --- unclosed residual tail: truncated tag + split entity/Chinese ------
    # Deliberately ends inside a Chinese UTF-8 sequence and an entity/quote;
    # the parser must report an incomplete tail and emit no record for it.
    residual = (
        b'<REV mid="M-TAIL-0001" target="PKG-000001" rev="99" op="set" '
        b'field="note" value="\xe6\xae\x8b\xe5\xb0\xbe &amp; \xe4\xb8\xad'
    )
    w.raw(residual)

    data = w.bytes()
    manifest = CorpusManifest(
        total_labels=EXPECTED_TOTAL_LABELS,
        counts=counts,
        n_packages=N_PACK,
        n_items=N_ITEM,
        voided_pids=tuple(voided_pids),
        expected_available=N_PACK - N_VOID,
        batch_pkg_counts=tuple(batch_pkg_counts),
        first_pid=plans[0].pid,
        size_bytes=len(data),
        residual_tail=residual,
    )
    return data, manifest


def tricky_stream() -> bytes:
    """The authoritative hazard sample: hand-built wire bytes.

    See :func:`tricky_stream_explicit` for the exact byte layout; kept as the
    short canonical name used by the test/verifier suite.
    """
    return tricky_stream_explicit()


def tricky_stream_explicit() -> bytes:
    """Hand-built hazard sample with exact wire byte sequences.

    The first PACK note deliberately mixes:

    * raw ``<`` and ``>`` inside the quoted value (regex killer);
    * a split-able entity ``&lt;`` / ``&gt;`` / ``&amp;``;
    * a backslash-escaped quote split across feeds (``\\`` then ``"``);
    * ``\\x3c`` and ``\\u4e2d\\u6587`` escapes;
    * a Chinese UTF-8 sequence that can be split on its byte boundaries.
    """
    return (
        b'<BATCH id="BT" pot="POT-T" mid="M-BT">'
        b'<PACK id="PKG-T1" bid="BT" pot="POT-T" seq="1" operator="\xe7\x8e\x8b\xe7\xa7\x80\xe5\x85\xb0"'
        b' note="raw:<a>b>c | ent:&lt;x&gt;&amp;y | esc:\\x3c\\u4e2d\\u6587 | q:\\"end">'
        b'<ITEM id="IT-T1" name="\xe6\xad\xa2\xe8\xa1\x80\xe9\x92\xb3" spec="\xe7\x9b\xb4\xe5\xa4\xb4&gt;18cm" qty="2"/>'
        b'</PACK>'
        b'<REV mid="M-RT1" target="PKG-T1" rev="2" op="set" field="note" '
        b'value="\xe4\xbf\xae\xe8\xae\xa2 &lt;ok&gt; &#x4e2d;"/>'
        b'<VOID mid="M-VT1" target="PKG-T2" reason="\xe6\x9c\xaa\xe8\xa7\x81\xe5\x88\xb0\xe7\x9a\x84\xe5\x8c\x85"/>'
        b'<PACK id="PKG-T2" bid="BT" pot="POT-T" seq="2" operator="\xe6\x9d\x8e\xe5\xbb\xba\xe5\x9b\xbd" note="\xe7\xac\xac\xe4\xba\x8c\xe4\xb8\xaa\xe5\x8c\x85">'
        b'</PACK>'
        b'</BATCH>'
        b'<FINAL mid="M-FT1" batch="BT" pot="POT-T" cycle="CY-T" reviewer="\xe9\x92\xb1\xe4\xb8\xbb\xe4\xbb\xbb"/>'
        b'<PACK id="PKG-TAIL" note="\xe6\xae\x8b\xe5\xb0\xbe &lt; '  # unclosed quote + entity fragment
    )


def scripted_scenario_segments() -> list[tuple[str, bytes]]:
    """Named append-only segments for the dispensing-station scenario.

    Segment boundaries are complete frame boundaries, so a consumer can be
    advanced phase by phase and a dispenser projection pinned to a phase.
    """
    segs: list[tuple[str, bytes]] = []

    def frame(name: str, attrs: list[tuple[str, str]], sc: bool = True,
              enc: dict[str, str] | None = None) -> bytes:
        fw = FrameWriter()
        fw.tag(name, attrs, self_closing=sc, encode=enc)
        return fw.bytes()

    # Phase 1: all packing labels + interleaved mutations, NO final yet.
    p1 = FrameWriter()
    p1.tag("BATCH", [("id", "B1"), ("pot", "POT-1"), ("sterilizer", "ST-1"),
                     ("cycle", "CY-1"), ("mid", "M-B1")])
    # Surgery S1 / OR-01 packages A1 A2 A3; A3 will be voided inside phase 1.
    p1.tag("PACK", [("id", "A1"), ("bid", "B1"), ("pot", "POT-1"), ("seq", "1"),
                    ("table", "T1"), ("operator", "王秀兰"), ("ts", "t1"),
                    ("note", "手术一台器械 含>尖<")], encode={"note": "raw"})
    p1.tag("ITEM", [("id", "A1-I1"), ("name", "止血钳"), ("spec", "直头"), ("qty", "2")],
           self_closing=True)
    p1.end("PACK")
    p1.tag("PACK", [("id", "A2"), ("bid", "B1"), ("pot", "POT-1"), ("seq", "2"),
                    ("table", "T1"), ("operator", "李建国"), ("ts", "t2"),
                    ("note", "手术一台器械 修订前")])
    p1.tag("ITEM", [("id", "A2-I1"), ("name", "手术剪"), ("spec", "直尖"), ("qty", "1")],
           self_closing=True)
    p1.end("PACK")
    p1.tag("REV", [("mid", "M-R-A2-1"), ("target", "A2"), ("rev", "1"), ("op", "set"),
                   ("field", "note"), ("value", "A2 打包修订 rev1 <已核>")],
           self_closing=True, encode={"value": "entity"})
    p1.tag("PACK", [("id", "A3"), ("bid", "B1"), ("pot", "POT-1"), ("seq", "3"),
                    ("table", "T1"), ("operator", "张敏"), ("ts", "t3"),
                    ("note", "手术一台 将作废包")])
    p1.tag("ITEM", [("id", "A3-I1"), ("name", "组织镊"), ("spec", "无钩"), ("qty", "1")],
           self_closing=True)
    p1.end("PACK")
    p1.tag("VOID", [("mid", "M-V-A3"), ("target", "A3"),
                    ("reason", "湿包作废"), ("ts", "t4")], self_closing=True)
    p1.end("BATCH")

    # Adjacent OR-02 batch B2 / POT-2 (clean).
    p1.tag("BATCH", [("id", "B2"), ("pot", "POT-2"), ("sterilizer", "ST-2"),
                     ("cycle", "CY-2"), ("mid", "M-B2")])
    p1.tag("PACK", [("id", "D1"), ("bid", "B2"), ("pot", "POT-2"), ("seq", "1"),
                    ("table", "T2"), ("operator", "刘芳"), ("ts", "t5"),
                    ("note", "隔壁手术间 OR-02")])
    p1.tag("ITEM", [("id", "D1-I1"), ("name", "持针器"), ("spec", "细头"), ("qty", "1")],
           self_closing=True)
    p1.end("PACK")
    p1.tag("PACK", [("id", "D2"), ("bid", "B2"), ("pot", "POT-2"), ("seq", "2"),
                    ("table", "T2"), ("operator", "刘芳"), ("ts", "t6"),
                    ("note", "隔壁手术间 OR-02 第二包")])
    p1.tag("ITEM", [("id", "D2-I1"), ("name", "血管钳"), ("spec", "蚊式"), ("qty", "4")],
           self_closing=True)
    p1.end("PACK")
    p1.end("BATCH")

    # Bio-lock scenario batch B3 / POT-3, package L1 for OR-03.
    p1.tag("BATCH", [("id", "B3"), ("pot", "POT-3"), ("sterilizer", "ST-3"),
                     ("cycle", "CY-3"), ("mid", "M-B3")])
    p1.tag("PACK", [("id", "L1"), ("bid", "B3"), ("pot", "POT-3"), ("seq", "1"),
                    ("table", "T3"), ("operator", "陈志强"), ("ts", "t7"),
                    ("note", "生物监测隔离锅 POT-3")])
    p1.tag("ITEM", [("id", "L1-I1"), ("name", "敷料镊"), ("spec", "有齿"), ("qty", "2")],
           self_closing=True)
    p1.end("PACK")
    p1.end("BATCH")

    # Missing-schedule scenario batch B4 / POT-4, package M1 for OR-04 (no appt).
    p1.tag("BATCH", [("id", "B4"), ("pot", "POT-4"), ("sterilizer", "ST-4"),
                     ("cycle", "CY-4"), ("mid", "M-B4")])
    p1.tag("PACK", [("id", "M1"), ("bid", "B4"), ("pot", "POT-4"), ("seq", "1"),
                    ("table", "T4"), ("operator", "赵海涛"), ("ts", "t8"),
                    ("note", "OR-04 无排期")])
    p1.tag("ITEM", [("id", "M1-I1"), ("name", "拉钩"), ("spec", "直角"), ("qty", "1")],
           self_closing=True)
    p1.end("PACK")
    p1.end("BATCH")

    # Schedule-removal scenario batch B5 / POT-5, package W1 for OR-06.
    p1.tag("BATCH", [("id", "B5"), ("pot", "POT-5"), ("sterilizer", "ST-1"),
                     ("cycle", "CY-5"), ("mid", "M-B5")])
    p1.tag("PACK", [("id", "W1"), ("bid", "B5"), ("pot", "POT-5"), ("seq", "1"),
                    ("table", "T5"), ("operator", "孙丽"), ("ts", "t9"),
                    ("note", "OR-06 排期可撤")])
    p1.tag("ITEM", [("id", "W1-I1"), ("name", "骨凿"), ("spec", "平口"), ("qty", "1")],
           self_closing=True)
    p1.end("PACK")
    p1.end("BATCH")

    # Delayed batch B0 / POT-0 for the final-state-transition ("终审变态") case.
    p1.tag("BATCH", [("id", "B0"), ("pot", "POT-0"), ("sterilizer", "ST-2"),
                     ("cycle", "CY-0"), ("mid", "M-B0")])
    p1.tag("PACK", [("id", "Z1"), ("bid", "B0"), ("pot", "POT-0"), ("seq", "1"),
                    ("table", "T6"), ("operator", "周明"), ("ts", "t10"),
                    ("note", "延迟终审包 Z1 归 OR-05")])
    p1.tag("ITEM", [("id", "Z1-I1"), ("name", "缝合针"), ("spec", "圆针 4-0"), ("qty", "3")],
           self_closing=True)
    p1.end("PACK")
    p1.end("BATCH")
    segs.append(("phase1_packs_only", p1.bytes()))

    # Phase 2: FINAL for B1..B5 (B0 deliberately withheld).
    p2 = FrameWriter()
    for bid, pot, cyc, mid in [
        ("B1", "POT-1", "CY-1", "M-F-B1"),
        ("B2", "POT-2", "CY-2", "M-F-B2"),
        ("B3", "POT-3", "CY-3", "M-F-B3"),
        ("B4", "POT-4", "CY-4", "M-F-B4"),
        ("B5", "POT-5", "CY-5", "M-F-B5"),
    ]:
        p2.tag("FINAL", [("mid", mid), ("batch", bid), ("pot", pot),
                         ("cycle", cyc), ("reviewer", "钱主任"), ("ts", "t20")],
               self_closing=True)
    segs.append(("phase2_finals_B1-B5", p2.bytes()))

    # Phase 3a: post-FINAL revision of A2 -> must pull it to REVISED/hold.
    p3a = FrameWriter()
    p3a.tag("REV", [("mid", "M-R-A2-2"), ("target", "A2"), ("rev", "2"),
                    ("op", "set"), ("field", "note"),
                    ("value", "A2 终审后修订 rev2 需重新确认"), ("ts", "t30")],
            self_closing=True)
    segs.append(("phase3a_postfinal_rev_A2", p3a.bytes()))

    # Phase 3b: re-confirmation FINAL for B1 -> A2 returns to AVAILABLE.
    p3b = FrameWriter()
    p3b.tag("FINAL", [("mid", "M-F-B1-R2"), ("batch", "B1"), ("pot", "POT-1"),
                      ("cycle", "CY-1-R2"), ("reviewer", "吴护士长"), ("ts", "t31")],
            self_closing=True)
    segs.append(("phase3b_reconfirm_B1", p3b.bytes()))

    # Phase 4: delayed FINAL for B0 -> Z1 becomes available (state transition).
    p4 = FrameWriter()
    p4.tag("FINAL", [("mid", "M-F-B0"), ("batch", "B0"), ("pot", "POT-0"),
                     ("cycle", "CY-0"), ("reviewer", "郑质控"), ("ts", "t40")],
           self_closing=True)
    segs.append(("phase4_final_B0", p4.bytes()))

    return segs
