"""スパムテストのオフライン確認（ノード・wallet・WebAPI なし）

* 計画の倍率（plan_rates）、Tx の大きさの見積もり
* 扇出し・扇入れ・単発・probe が、本物の Protocol で有効になること（署名は fake_sign）
* 計画どおりの Tx を合成したチェーン（高さごとのブロック）に流し、
  DB の決定値（indexer と同じ apply_fee_decision）・simulate（独立の集計）・計画の3つが一致すること
* simulate().info() が webapi_core.fee_info() と一致すること（S4 の期待値の確かめ）
* verify で使う階段表（spec_mult）が、閾値ちょうどと前後で正しく、protocol.next_fee_by_kb と一致すること
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from slib import MAGIC, MIN_FEE_BY_KB, SpamAddress, Utxo, decode_tx
from spam import (build_rate_for_epoch, LADDER, QUICK, SCENARIOS, Built, EpochPlan, L, N, Rec, Sim, X, Y, build_fanin,
                  build_fanout, build_single, choose_d0, clip_rate, fake_sign, first_boundary_epoch, pair_need,
                  pair_size_for, pair_vsize, plan_rates, simulate, single_vsize, spec_mult)
from address import Address
from database import Database
from protocol import (MAXIMUM_FEE_BY_KB, Protocol, TxContext, apply_fee_decision, next_fee_by_kb,
                      read_data_stream)
from txobj import Txid

ADDR = SpamAddress("mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA")
SCRIPT = bytes(Address.from_string(ADDR.addr))
COIN = 100_000_000


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.count = 0

    def check(self, cond: bool, msg: str) -> None:
        self.count += 1
        if not cond:
            self.failures.append(msg)
            print(f"  FAIL: {msg}")


# ================================================================================
# 合成チェーン
# ================================================================================

class Chain:
    """高さごとのブロックを作り、本物の Protocol・DB に流す"""

    def __init__(self, db: Database, start: int) -> None:
        self.db = db
        self.proto = Protocol(db, MAGIC)
        self.start = start
        self.blocks: dict[int, list[bytes]] = {}
        self.prevouts: dict[tuple[str, int], tuple[bytes, int]] = {}
        self.recs: list[Rec] = []
        self.processed: set[str] = set()

    def fund(self, value: int) -> Utxo:
        txid = "11" * 32
        self.prevouts[(txid, 0)] = (SCRIPT, value)
        return Utxo(txid, 0, value)

    def add(self, height: int, b: Built, kind: str, epoch: int, rate: int) -> None:
        self.blocks.setdefault(height, []).append(b.raw)
        ins, outs = decode_tx(b.raw)
        for i, (sc, amount) in enumerate(outs):
            self.prevouts[(b.txid, i)] = (sc, amount)
        self.recs.append(Rec(b.txid, kind, ADDR.addr, epoch, b.vsize, b.fee, rate, height, height, True))

    def resolve(self, txid: Txid, n: int) -> tuple[bytes, int]:
        return self.prevouts[(txid.hex(), n)]

    def run(self, last: int) -> None:
        for h in range(self.start, last + 1):
            self.proto.reset_block()
            with self.db.block_transaction():
                for idx, raw in enumerate(self.blocks.get(h, [])):
                    ins, outs = decode_tx(raw)
                    # 入った高さを記録（Rec の高さは add() の高さと同じ）
                    ctx = TxContext(h, idx + 1, Txid.fromhex(_txid(raw)), 1_700_000_000 + h,
                                    list(outs), [(Txid.fromhex(t), v) for t, v, _ in ins],
                                    self.resolve, len(raw))
                    self.proto.process_tx(ctx)
                self.db.insert_block(h, h.to_bytes(32, "big"), self.proto.take_block_vsize())
                apply_fee_decision(self.db, h)


def _txid(raw: bytes) -> str:
    from slib import txid_of
    return txid_of(raw)


def synth(plan: tuple[EpochPlan, ...], start: int) -> tuple[Chain, int, Database, Path]:
    """計画どおりの書き込み・probe を合成して、チェーンに流す。(chain, d0, db, tmpfile) を返す"""
    tmp = Path(tempfile.mkdtemp()) / "selftest.db"
    db = Database(tmp)
    ch = Chain(db, start)
    d0 = choose_d0(start)
    utxo = ch.fund(10_000 * COIN)
    boundary = first_boundary_epoch(plan)
    seq = 1
    for j, p in enumerate(plan):
        window_start = start if j == 0 else d0 + (j - 1) * N + 1
        window_end = d0 + j * N
        rate = build_rate_for_epoch(plan, j)
        h = window_start + 3
        sent = 0
        # 実機と同じ手順：対（扇出し → 2ブロック後に扇入れ）か、単発
        while p.target - sent >= single_vsize() and h < window_end - 12:
            remaining = p.target - sent
            n = pair_size_for(remaining)
            if n >= 10:
                out = build_fanout(ADDR, utxo, n, rate, seq, fake_sign)
                seq += 1
                ch.add(h, out, "fanout", j, rate)
                fin = build_fanin(ADDR, out.txid, n, out.change, rate, seq, fake_sign)
                seq += 1
                ch.add(h + 2, fin, "fanin", j, rate)
                utxo = Utxo(fin.txid, 1, fin.change)
                sent += out.vsize + fin.vsize
                h += 3
            else:
                b = build_single(ADDR, utxo, rate, seq, fake_sign)
                seq += 1
                ch.add(h, b, "single", j, rate)
                utxo = Utxo(b.txid, 1, b.change)
                sent += b.vsize
                h += 1
        if boundary is not None and j == boundary + 1:
            pass
    if boundary is not None:
        d = d0 + boundary * N
        for tip in range(d + 40, d + 56):
            b = build_single(ADDR, utxo, MIN_FEE_BY_KB, seq, fake_sign)
            seq += 1
            ch.add(tip + 1, b, "probe", boundary + 1, MIN_FEE_BY_KB)
            utxo = Utxo(b.txid, 1, b.change)
    last = d0 + (len(plan) - 1) * N + L + 5
    ch.run(last)
    return ch, d0, db, tmp


# ================================================================================
# 確認
# ================================================================================

def check_spec_mult(c: Checker) -> None:
    """階段の境界（閾値ちょうどは1つ下の段）と、protocol.next_fee_by_kb との一致"""
    cases: tuple[tuple[int, tuple[int, int]], ...] = (
        (0, (1, 2)),
        (Y // 5 - 1, (1, 2)), (Y // 5, (7, 10)),
        (Y // 2 - 1, (7, 10)), (Y // 2, (9, 10)),
        (Y - 1, (9, 10)), (Y, (1, 1)),
        (X, (1, 1)), (X + 1, (11, 10)),
        (X * 3 // 2, (11, 10)), (X * 3 // 2 + 1, (3, 2)),
        (2 * X, (3, 2)), (2 * X + 1, (2, 1)),
        (3 * X, (2, 1)), (3 * X + 1, (3, 1)),
        (4 * X, (3, 1)), (4 * X + 1, (4, 1)),
    )
    prev = 10 * MIN_FEE_BY_KB       # 下げが下限で止まらない値
    for used, want in cases:
        got = spec_mult(used)
        c.check(got == want, f"spec_mult({used}) = {got}、期待 {want}")
        rate = next_fee_by_kb(prev, used)
        expect = clip_rate(prev * got[0] // got[1])
        c.check(rate == expect, f"next_fee_by_kb（used={used}）= {rate}、spec_mult では {expect}")


def selftest() -> int:
    c = Checker()
    print("1. 計画の倍率")
    c.check(plan_rates(LADDER) == [MIN_FEE_BY_KB, 2_000_000, 2_000_000, 1_800_000, 1_260_000, MIN_FEE_BY_KB],
            f"LADDER の倍率: {plan_rates(LADDER)}")
    c.check(plan_rates(QUICK) == [MIN_FEE_BY_KB, 2_000_000, 2_000_000, MIN_FEE_BY_KB], f"QUICK の倍率: {plan_rates(QUICK)}")
    c.check(first_boundary_epoch(LADDER) == 1 and first_boundary_epoch(QUICK) == 1, "最初に上がるのはエポック1")
    c.check(max(plan_rates(LADDER)) < MAXIMUM_FEE_BY_KB, "計画は上限に届かない")
    check_spec_mult(c)

    print("2. Tx の大きさ")
    s = single_vsize()
    p500 = pair_vsize(500)
    c.check(200 <= s <= 260, f"単発の vsize: {s}")
    c.check(88_000 <= p500 <= 95_000, f"対（500）の vsize: {p500}")
    fin = build_fanin(ADDR, "ab" * 32, 500, 10 * COIN, MIN_FEE_BY_KB, 1, fake_sign)
    c.check(fin.vsize < 100_000, f"扇入れ（500）の vsize が標準の上限未満: {fin.vsize}")
    for rem in (30_000, 75_000, 91_000, 150_000):
        n = pair_size_for(rem)
        c.check(n == 500 or (pair_vsize(n) <= rem < pair_vsize(n + 1)), f"pair_size_for({rem}) = {n}")
    c.check(pair_size_for(2_000) == 0, "小さい目標では対にしない")
    c.check(pair_need(500, 2_000_000) > pair_need(500, MIN_FEE_BY_KB) > 500 * 78_000, "pair_need は手数料率に比例して増える")

    print("3. 本物の Protocol で有効になるか")
    with tempfile.TemporaryDirectory() as d:
        db = Database(Path(d) / "t.db")
        ch = Chain(db, 1000)
        u = ch.fund(100 * COIN)
        out = build_fanout(ADDR, u, 500, MIN_FEE_BY_KB, 1, fake_sign)
        fin = build_fanin(ADDR, out.txid, 500, out.change, MIN_FEE_BY_KB, 2, fake_sign)
        one = build_single(ADDR, Utxo(fin.txid, 1, fin.change), MIN_FEE_BY_KB, 3, fake_sign)
        ch.add(1001, out, "fanout", 0, MIN_FEE_BY_KB)
        ch.add(1003, fin, "fanin", 0, MIN_FEE_BY_KB)
        ch.add(1004, one, "single", 0, MIN_FEE_BY_KB)
        ch.run(1005)
        for h, b in ((1001, out), (1003, fin), (1004, one)):
            c.check(db.sum_block_vsize(h, h) == b.vsize, f"高さ {h} の Tx が有効で、使用量 {b.vsize} に数えられる（{db.sum_block_vsize(h, h)}）")
        for b in (out, fin, one):
            ins, outs = decode_tx(b.raw)
            st = read_data_stream([sc for sc, _ in outs], MAGIC)
            c.check(st is not None and st[0].message_type == 0x20, "PROFILE_META のデータストリーム")
            c.check(b.fee * 1000 >= MIN_FEE_BY_KB * b.vsize, f"手数料率が MIN 以上: {b.fee * 1000 // b.vsize}")
        db.close()

    for name, plan in SCENARIOS.items():
        print(f"4. 合成チェーン（{name}）：DB・集計・計画の一致")
        start = 2_990_037
        ch, d0, db, _tmp = synth(plan, start)
        last = d0 + (len(plan) - 1) * N + L + 5
        sim = simulate(ch.recs, start, last)
        rates = plan_rates(plan)
        for j, p in enumerate(plan):
            dj = d0 + j * N
            row = db.get_fee_epoch(dj)
            sd = sim.decisions[dj]
            c.check(row is not None and int(row["height"]) == dj, f"{p.label}：決定の行がある")
            if row is not None:
                c.check((int(row["used_vsize"]), int(row["fee_by_kb"])) == (sd.used, sd.rate),
                        f"{p.label}：DB（{int(row['used_vsize'])}, {int(row['fee_by_kb'])}）= 集計（{sd.used}, {sd.rate}）")
            c.check(sd.rate == rates[j], f"{p.label}：集計の決定値 {sd.rate} = 計画 {rates[j]}（使用量 {sd.used}）")
        bad_blocks = [h for h in range(start, last + 1) if db.sum_block_vsize(h, h) != sim.block_used.get(h, 0)]
        c.check(not bad_blocks, f"ブロックごとの使用量が DB と集計で一致（違う高さ: {bad_blocks[:5]}）")
        fb = first_boundary_epoch(plan)
        if fb is not None:
            dd = d0 + fb * N
            for r in ch.recs:
                if r.kind == "probe":
                    hh = r.height
                    assert hh is not None
                    want = hh <= dd + L - 1
                    c.check(sim.valid[r.txid] == want, f"probe（高さ {hh} = D + {hh - dd}）：有効 {sim.valid[r.txid]}、期待 {want}")
                    in_db = db.sum_block_vsize(hh, hh) >= r.vsize
                    c.check(in_db == want, f"probe（高さ {hh}）：DB に数えられた {in_db}、期待 {want}")
        check_info(c, db, sim, ch, d0, plan)
        db.close()

    print(f"\n確認 {c.count} 件、FAIL {len(c.failures)} 件")
    return 1 if c.failures else 0


def check_info(c: Checker, db: Database, sim: Sim, ch: Chain, d0: int, plan: tuple[EpochPlan, ...]) -> None:
    """simulate().info() が webapi_core.fee_info() と一致するか（S4 の期待値）。fastapi が無ければ飛ばす"""
    try:
        import webapi_core as core
    except ImportError:
        print("  （fastapi が無いので /info の期待値の確認は飛ばします）")
        return
    boundary = first_boundary_epoch(plan)
    d = d0 + (boundary or 0) * N
    tips = [d0 + 10, d0 + N - 1, d0 + N, d0 + N + 1, d + 30, d + L - 2, d + L - 1, d + L, d + L + 1, d + N - 1, d + N,
            d0 + (len(plan) - 1) * N + L + 2]
    for tip in tips:
        s = Sim(sim.start, tip, {}, {}, {})
        s = simulate(ch.recs, ch.start, tip)
        want = s.info()
        got = core.fee_info(db, tip).model_dump()
        diff = {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v}
        c.check(not diff, f"/info の期待値（高さ {tip}）：{diff}")


if __name__ == "__main__":
    sys.exit(selftest())
