"""スパムテストの中身：手数料率の調整（仕様 1.1）を、実チェーン・実ノード・実 indexer・WebAPI で確かめる

構成
* 計画（EpochPlan）：エポックごとの使用量の目標と、狙う倍率。使用量は PROFILE_META の Tx で稼ぐ。
* 送信：1アドレスあたり「扇出し → 扇入れ」の対（約91,000 vB）と、小さい単発の Tx。
* 境界の確認：最初に手数料率が上がる決定ブロック D について、D + L（= 適用の境界）の前後に、
  MIN ちょうどの Tx（probe）と、WebAPI の build・broadcast を使う。
* 集計（simulate）：送った Tx の入った高さと手数料から、決定値を独立に計算し直す。DB・/info と突き合わせる。
状態は state_spam_genXX.json に残り、途中で止めても run で再開できる。

テストネットのブロック間隔は安定しない（2026-12 の実測で平均 89〜131 秒、数秒で次が来ることもある）。そのため
* 新しい対・単発は決定ブロックの SEND_MARGIN ブロック手前で止める（扇入れの承認まで窓に収める）
* 境界の手前では POLL_FAST 秒でポーリングし、S6 は indexer（WebAPI が読む DB）の末尾で判定する
* reorg で入った高さが変わることがあるので、末尾に近い Tx の高さは毎回取り直す
"""
from __future__ import annotations

import struct
import sys
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from slib import (DUST, GEN, HERE, MAGIC, MIN_FEE_BY_KB, POLL, POLL_FAST, ApiServer, JsonDict, SpamAddress, Utxo,
                  arr, block_count, decode_tx, load_json, num, obj, rpc, save_json, send_raw, serialize_tx, sign,
                  sync_db, text, tx_pos, txid_of, unspent)
from address import Address, ScriptSig
from database import Database
from lib import encode_compact_size
from protocol import (FEE_APPLY_DELAY, FEE_DOWN_VBYTES, FEE_EPOCH_BLOCKS, FEE_UP_VBYTES, MAXIMUM_FEE_BY_KB,
                      PROTO_VER, MessageType, next_fee_by_kb)
from transaction import TxBuildRes, build_unsigned_tx
from txobj import Txid

N = FEE_EPOCH_BLOCKS
L = FEE_APPLY_DELAY
X = FEE_UP_VBYTES
Y = FEE_DOWN_VBYTES

BLOCK_SEC_GUESS = 100       # テストネットの平均のブロック間隔の目安（秒。実測 89〜131）。所要時間の表示だけに使う
PAIR_OUTPUTS = 500          # 扇出しの dust 出力の最大数。1対 約91,000 vB（扇入れは 74,000 vB 台で、標準の上限 100,000 vB 未満）
SEND_MARGIN = 120           # 決定ブロックのこれ以上手前までに、新しい対・単発を始める（2 秒間隔のブロックが続いても、扇入れの承認を窓に収めるため）
FIRST_GAP = 200             # 開始高から E0 の決定ブロックまでの最小の間隔（SEND_MARGIN ＋ probe 用 UTXO の準備）
SINGLE_MAX_PER_STEP = 20    # 1回の巡回で送る単発の数（未承認のつながりが 25 件を超えないように）
SPARE_VALUE = 30_000_000    # probe 用の UTXO の額（0.3 MONA）
SPARE_NAMES = ("ok", "bad", "chain", "held")
PROBE_FROM = 40             # probe を送り始める高さ（D + 40）
PROBE_TO = 55               # 送り終わる高さ（D + 55）。D + L（= D + 50）をまたぐ
HOLD_UNTIL = 40             # 組み立て（S5）をこの高さまでに行う（D + 1 〜 D + 40）
FAST_FROM = 8               # D + L − FAST_FROM 〜 D + L + 1 は POLL_FAST で回し、対・単発の送信を休む
BAD_LATE = 5                # S6 の bad を、D + L − 1 を取り逃したときに D + L − 1 + BAD_LATE まで送ってよい
REORG_DEPTH = 6             # 末尾からこのブロック数以内に入った Tx は、毎回入った高さを取り直す
STATE_FILE = HERE / f"state_spam_{GEN}.json"
DB_FILE = HERE / f"spam_{GEN}.db"
REBUILD_DB_FILE = HERE / f"spam_{GEN}_rebuild.db"
API_LOG = HERE / f"spam_{GEN}.api.log"


# ================================================================================
# 計画
# ================================================================================

@dataclass(frozen=True)
class EpochPlan:
    label: str
    check: str                  # 判定の番号（S1 など）
    target: int                 # この窓（ひとつ前の決定ブロックの次から、決定ブロックまで）で書く vsize の目標（vB）
    mult: tuple[int, int]       # 狙う倍率（分子, 分母）


# ラダー：階段の上げ（×2）・据え置き・下げ（×0.9、×0.7、×0.5 → 下限）を1回ずつ確かめる（6エポック）
LADDER = (
    EpochPlan("E0 平常（ほぼ書かない）", "S1", 600, (1, 2)),
    EpochPlan("E1 上げ ×2（2X 超 3X 以下）", "S2", X * 5 // 2, (2, 1)),
    EpochPlan("E2 据え置き（Y 以上 X 以下）", "S7", X * 3 // 4, (1, 1)),
    EpochPlan("E3 下げ ×0.9（0.5Y 以上 Y 未満）", "S8", Y * 3 // 4, (9, 10)),
    EpochPlan("E4 下げ ×0.7（0.2Y 以上 0.5Y 未満）", "S8", Y * 7 // 20, (7, 10)),
    EpochPlan("E5 下げ ×0.5（0.2Y 未満）→ 下限", "S8", 0, (1, 2)),
)
# クイック：上げ（×2）・据え置き・静かな掲示板（×0.5 → 下限）だけ（4エポック）
QUICK = (
    LADDER[0],
    LADDER[1],
    LADDER[2],
    EpochPlan("E3 静か（0.2Y 未満）×0.5 → 下限", "S8", 0, (1, 2)),
)
SCENARIOS: dict[str, tuple[EpochPlan, ...]] = {"ladder": LADDER, "quick": QUICK}


def clip_rate(rate: int) -> int:
    return min(MAXIMUM_FEE_BY_KB, max(MIN_FEE_BY_KB, rate))


def plan_rates(plan: Sequence[EpochPlan]) -> list[int]:
    """狙いどおりに進んだ場合の、各エポックの決定値 R(D_j)"""
    rates: list[int] = []
    prev = MIN_FEE_BY_KB
    for p in plan:
        prev = clip_rate(prev * p.mult[0] // p.mult[1])
        rates.append(prev)
    return rates


def build_rate_for_epoch(plan: Sequence[EpochPlan], j: int) -> int:
    """エポック j の窓の書き込みを組み立てる手数料率の見込み（ひとつ前の決定値。見積もり用）"""
    if j == 0:
        return MIN_FEE_BY_KB
    rates = plan_rates(plan)
    # 窓の前半（D + L まで）はひとつ前の値がまだ有効なので、下がる場合は高い方（前の値）で組み立てる
    return max(rates[j - 1], rates[j - 2] if j >= 2 else MIN_FEE_BY_KB)


def first_boundary_epoch(plan: Sequence[EpochPlan]) -> Optional[int]:
    """手数料率が最初に上がる決定のエポック j（D_j の L ブロック後が適用の境界）"""
    rates = [MIN_FEE_BY_KB] + plan_rates(plan)
    for j in range(len(plan)):
        if rates[j + 1] > rates[j]:
            return j
    return None


# ================================================================================
# メッセージと Tx の組み立て（node を使わない。署名は signer で差し替える）
# ================================================================================

Signer = Callable[[str], str]


def profile_data(seq: int) -> bytes:
    """PROFILE_META（key = spam、value = 通番）のデータストリーム。OP_RETURN 1つに収まる"""
    entry = b"spam\n" + str(seq).encode()
    body = b"\x00" + encode_compact_size(len(entry)) + entry
    return struct.pack(">HBBH", MAGIC, MessageType.PROFILE_META, PROTO_VER, len(body)) + body


@dataclass(frozen=True)
class Built:
    raw: bytes
    txid: str
    fee: int
    vsize: int          # 署名済みの Tx（witness なし）のバイト数 ＝ vsize
    change: int         # お釣りの額。出力の位置は、扇出し以外は vout 1、扇出しは vout n + 1


def _finish(res: TxBuildRes, signer: Signer) -> Built:
    raw = bytes.fromhex(signer(res.binary.hex()))
    return Built(raw, txid_of(raw), res.fee, len(raw), res.change)


def build_single(addr: SpamAddress, utxo: Utxo, rate: int, seq: int, signer: Signer) -> Built:
    """入力1つ・OP_RETURN（PROFILE_META）・お釣りの Tx（約 225 vB）"""
    sender = Address.from_string(addr.addr)
    inputs = [(Txid.fromhex(utxo.txid), utxo.vout, ScriptSig(bytes(sender)), utxo.value)]
    return _finish(build_unsigned_tx(inputs, sender, profile_data(seq), None, fee_by_kb=rate), signer)


def build_fanout(addr: SpamAddress, utxo: Utxo, n: int, rate: int, seq: int, signer: Signer) -> Built:
    """扇出し：OP_RETURN（PROFILE_META）＋ 自分宛て dust（DUST）× n ＋ お釣り。vout 1〜n が dust、n + 1 がお釣り"""
    sender = Address.from_string(addr.addr)
    inputs = [(Txid.fromhex(utxo.txid), utxo.vout, ScriptSig(bytes(sender)), utxo.value)]
    outputs = [(sender, DUST)] * n
    return _finish(build_unsigned_tx(inputs, sender, profile_data(seq), outputs, fee_by_kb=rate), signer)


def build_fanin(addr: SpamAddress, out_txid: str, n: int, change_value: int, rate: int, seq: int,
                signer: Signer) -> Built:
    """扇入れ：扇出しの dust × n とお釣りを入力にし、OP_RETURN（PROFILE_META）とお釣りだけにまとめる"""
    sender = Address.from_string(addr.addr)
    txid = Txid.fromhex(out_txid)
    inputs = [(txid, i, ScriptSig(bytes(sender)), DUST) for i in range(1, n + 1)]
    inputs.append((txid, n + 1, ScriptSig(bytes(sender)), change_value))
    return _finish(build_unsigned_tx(inputs, sender, profile_data(seq), None, fee_by_kb=rate), signer)


def fake_sign(unsigned_hex: str) -> str:
    """見積もり・オフラインのテスト用：署名の代わりに 107 バイトの値を入れる（DER 71〜72 ＋ 圧縮公開鍵 33 ＋ push 2）"""
    ins, outs = decode_tx(bytes.fromhex(unsigned_hex))
    return serialize_tx([(t, v, b"\x01" * 107) for t, v, _ in ins], outs).hex()


_DUMMY_ADDR = SpamAddress("mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA")
_DUMMY_TXID = "ab" * 32


@lru_cache(maxsize=None)
def single_vsize() -> int:
    return build_single(_DUMMY_ADDR, Utxo(_DUMMY_TXID, 0, 10 * 10 ** 8), MIN_FEE_BY_KB, 1, fake_sign).vsize


@lru_cache(maxsize=None)
def pair_vsize(n: int) -> int:
    """扇出し ＋ 扇入れの vsize（見積もり）。n は dust 出力の数"""
    out = build_fanout(_DUMMY_ADDR, Utxo(_DUMMY_TXID, 0, 10 * 10 ** 8), n, MIN_FEE_BY_KB, 1, fake_sign)
    fin = build_fanin(_DUMMY_ADDR, _DUMMY_TXID, n, 5 * 10 ** 8, MIN_FEE_BY_KB, 1, fake_sign)
    return out.vsize + fin.vsize


def pair_need(n: int, rate: int) -> int:
    """扇出しの入力にする UTXO に必要な額（wat）。dust の往復分 ＋ 2つの Tx の手数料 ＋ 余裕"""
    sizes = pair_vsize(n)
    fee = (rate * sizes + 999) // 1000
    return n * DUST + fee + 2 * DUST + fee // 50


def pair_size_for(remaining: int) -> int:
    """remaining（vB）に収まる対の dust 出力の数。小さすぎて対にできなければ 0"""
    if remaining >= pair_vsize(PAIR_OUTPUTS):
        return PAIR_OUTPUTS
    lo, hi = 0, PAIR_OUTPUTS
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if pair_vsize(mid) <= remaining:
            lo = mid
        else:
            hi = mid - 1
    if lo < 10:
        return 0
    return lo


def estimate_cost(plan: Sequence[EpochPlan]) -> list[tuple[str, int, int, int]]:
    """エポックごとの (ラベル, 目標 vB, 見込みの手数料率, 見込みの手数料 wat)。probe・準備は含まない"""
    out: list[tuple[str, int, int, int]] = []
    for j, p in enumerate(plan):
        rate = build_rate_for_epoch(plan, j)
        out.append((p.label, p.target, rate, (rate * p.target + 999) // 1000))
    return out


# ================================================================================
# 状態
# ================================================================================

@dataclass
class Rec:
    """送った Tx の記録。height は承認された高さ（未承認なら None）"""
    txid: str
    kind: str               # single / fanout / fanin / probe / held / split
    addr: str
    epoch: int              # 計画のエポック（送ったときの窓）。split などは -1
    vsize: int
    fee: int
    rate: int               # 組み立てに使った手数料率（wat/kB）
    sent_at: int            # 送ったときの末尾の高さ
    height: Optional[int] = None
    counts: bool = True     # 掲示板の Tx か（split は通常の送金で、使用量に数えない）

    def valid_at(self, required: int) -> bool:
        return self.fee * 1000 >= required * self.vsize


@dataclass
class Pair:
    addr: str
    epoch: int
    n: int
    seq: int
    phase: str              # out（扇出し送信済み）/ in（扇入れ送信済み）/ done
    out_txid: str
    out_change: int
    in_txid: str = ""


@dataclass
class State:
    gen: str
    scenario: str
    addresses: list[str]
    probe_address: str
    start_height: int
    d0: int                                             # 最初の計画の決定ブロック D_0（E0 の窓の終わり）
    txs: list[Rec] = field(default_factory=list)
    pairs: list[Pair] = field(default_factory=list)
    spares: dict[str, str] = field(default_factory=dict)    # ok / bad / chain / held → "txid:vout:value"
    spare_txid: str = ""                                # probe 用の UTXO を作った split の txid
    held_hex: str = ""                                  # S5：boundary の前に組み立てた Tx（署名済み）
    held_rate: int = 0
    spare_hex: dict[str, str] = field(default_factory=dict)     # S6：署名して保留した probe（ok / bad）
    probe_tips: list[int] = field(default_factory=list)
    chain: dict[str, str] = field(default_factory=dict)         # addr → 最後のお釣り "txid:vout:value"
    spent: list[str] = field(default_factory=list)              # 使った outpoint
    seq: int = 1
    events: dict[str, list[str]] = field(default_factory=dict)  # 判定の番号 → 記録（"PASS: ..." / "FAIL: ..." / "SKIP: ..."）
    path: Path = STATE_FILE

    def plan(self) -> tuple[EpochPlan, ...]:
        return SCENARIOS[self.scenario]

    def probe_started(self) -> bool:
        """境界の確認（S3・S5・S6）で probe 用アドレスをすでに使ったか"""
        if self.held_hex or self.spare_hex or self.probe_tips:
            return True
        return any(r.kind in ("probe", "held") for r in self.txs)

    def switch_probe(self, new_addr: str) -> None:
        """probe 用アドレスを差し替える。旧アドレスの UTXO（split の出力）は使わず、新しいアドレスで作り直す。
        旧アドレスの split は通常の送金（counts = False）なので、使用量の集計には影響しない"""
        old = self.probe_address
        self.probe_address = new_addr
        self.spares = {}
        self.spare_txid = ""
        self.chain.pop(old, None)
        self.note("probe", "INFO", f"probe 用アドレスを {old} から {new_addr} に差し替え")

    def decision_height(self, j: int) -> int:
        return self.d0 + j * N

    def note(self, check: str, status: str, detail: str) -> None:
        self.events.setdefault(check, []).append(f"{status}: {detail}")

    def next_seq(self) -> int:
        s = self.seq
        self.seq += 1
        return s

    def save(self) -> None:
        d: JsonDict = {
            "gen": self.gen, "scenario": self.scenario, "addresses": self.addresses,
            "probe_address": self.probe_address, "start_height": self.start_height, "d0": self.d0,
            "txs": [asdict(r) for r in self.txs], "pairs": [asdict(p) for p in self.pairs],
            "spares": dict(self.spares), "spare_txid": self.spare_txid, "held_hex": self.held_hex,
            "held_rate": self.held_rate, "spare_hex": dict(self.spare_hex), "probe_tips": self.probe_tips,
            "chain": dict(self.chain), "spent": self.spent, "seq": self.seq, "events": self.events,
        }
        save_json(self.path, d)

    @classmethod
    def load(cls, path: Path) -> Optional["State"]:
        d = load_json(path)
        if d is None:
            return None
        if text(d["gen"]) != GEN:
            sys.exit(f"{path.name} は世代 {text(d['gen'])} のものです（いまの世代は {GEN}。--gen で合わせてください）")
        st = cls(gen=text(d["gen"]), scenario=text(d["scenario"]),
                 addresses=[text(a) for a in arr(d["addresses"])], probe_address=text(d["probe_address"]),
                 start_height=num(d["start_height"]), d0=num(d["d0"]), path=path)
        st.txs = [Rec(**obj(r)) for r in arr(d["txs"])]         # type: ignore[arg-type]
        st.pairs = [Pair(**obj(p)) for p in arr(d["pairs"])]    # type: ignore[arg-type]
        st.spares = {k: text(v) for k, v in obj(d["spares"]).items()}
        st.spare_txid = text(d["spare_txid"])
        st.held_hex = text(d["held_hex"])
        st.held_rate = num(d["held_rate"])
        st.spare_hex = {k: text(v) for k, v in obj(d["spare_hex"]).items()}
        st.probe_tips = [num(t) for t in arr(d["probe_tips"])]
        st.chain = {k: text(v) for k, v in obj(d["chain"]).items()}
        st.spent = [text(s) for s in arr(d["spent"])]
        st.seq = num(d["seq"])
        st.events = {k: [text(s) for s in arr(v)] for k, v in obj(d["events"]).items()}
        return st


# ================================================================================
# 集計（送った Tx の入った高さと手数料から、決定値を独立に計算し直す）
# ================================================================================

@dataclass(frozen=True)
class SimDecision:
    height: int
    used: int
    prev: int
    rate: int


@dataclass
class Sim:
    start: int
    tip: int
    decisions: dict[int, SimDecision]
    block_used: dict[int, int]              # 高さ → 有効な掲示板 Tx の vsize の合計
    valid: dict[str, bool]                  # txid → 有効か（承認済みのものだけ）

    def required(self, height: int) -> int:
        """高さ height のブロックで要求される手数料率（仕様 1.1 の適用）"""
        best = MIN_FEE_BY_KB
        best_h = -1
        for s, d in self.decisions.items():
            if s + L <= height and s > best_h:
                best, best_h = d.rate, s
        return best

    def used_in(self, first: int, last: int) -> int:
        return sum(v for h, v in self.block_used.items() if first <= h <= last)

    def info(self) -> dict[str, object]:
        """/info の fee の期待値（webapi_core.fee_info と同じ意味）"""
        tip = self.tip
        nxt = tip + 1
        last = tip - tip % N
        used = self.used_in(last + 1, tip)
        epoch_end = last + N
        if last + L > nxt:
            nfrom = last + L
            nrate = self.required(nfrom)
            fixed = True
        else:
            nfrom = epoch_end + L
            nrate = next_fee_by_kb(self.required(last + L), used)
            fixed = False
        return {"fee_by_kb": self.required(nxt), "next_fee_by_kb": nrate, "next_fee_fixed": fixed,
                "next_fee_from": nfrom, "next_fee_in": nfrom - nxt, "epoch_end": epoch_end,
                "epoch_used_vsize": used}


def simulate(recs: Sequence[Rec], start: int, tip: int) -> Sim:
    """承認済みの掲示板 Tx（counts）だけから、窓ごとの使用量と決定値を求める。
    DB（indexer）とは独立に、仕様 1.1 を書き直したもの（next_fee_by_kb だけは protocol.py のものを使う）"""
    sim = Sim(start, tip, {}, {}, {})
    mine = [r for r in recs if r.counts and r.height is not None and start <= r.height <= tip]
    first = ((start + N - 1) // N) * N
    prev = MIN_FEE_BY_KB
    d = first
    while d <= tip:
        used = 0
        for r in mine:
            h = r.height
            assert h is not None
            if d - N < h <= d:
                ok = r.valid_at(sim.required(h))
                sim.valid[r.txid] = ok
                if ok:
                    used += r.vsize
                    sim.block_used[h] = sim.block_used.get(h, 0) + r.vsize
        rate = next_fee_by_kb(prev, used)
        sim.decisions[d] = SimDecision(d, used, prev, rate)
        prev = rate
        d += N
    # 最後の決定より後の窓
    last_d = d - N
    for r in mine:
        h = r.height
        assert h is not None
        if h > last_d:
            ok = r.valid_at(sim.required(h))
            sim.valid[r.txid] = ok
            if ok:
                sim.block_used[h] = sim.block_used.get(h, 0) + r.vsize
    return sim


# ================================================================================
# 実行
# ================================================================================

def op(outpoint_value: str) -> tuple[str, int, int]:
    """"txid:vout:value" → (txid, vout, value)"""
    t, v, a = outpoint_value.split(":")
    return t, int(v), int(a)


def choose_d0(start: int, first_gap: int = FIRST_GAP) -> int:
    """E0 の窓の終わり D_0：start の後の最初の N の倍数で、start から first_gap ブロック以上先にあるもの"""
    d = ((start + N - 1) // N) * N
    if d - start < first_gap:
        d += N
    return d


def refresh_rec_height(r: Rec) -> None:
    """入った高さをノードから取り直す（reorg で外れていれば None に戻す）"""
    p = tx_pos(r.txid)
    if p is None:
        r.height = None
    else:
        r.height = p.height


class Spammer:
    def __init__(self, st: State, api: ApiServer, db_path: Path) -> None:
        self.st = st
        self.api = api
        self.db_path = db_path
        self.tip = 0            # ノードの末尾
        self.db_tip = 0         # indexer（WebAPI が読む DB）の末尾
        self.log_last = ""
        self.info_key: tuple[object, ...] = ()

    # ---- 表示 ----

    def say(self, msg: str) -> None:
        if msg != self.log_last:
            print(msg, flush=True)
            self.log_last = msg

    # ---- 状態の更新 ----

    def refresh_heights(self) -> None:
        """未承認の Tx と、末尾から REORG_DEPTH 以内に入った Tx の高さを取り直す"""
        for r in self.st.txs:
            if r.height is None or r.height > self.tip - REORG_DEPTH:
                refresh_rec_height(r)

    def epoch_of(self, tip: int) -> int:
        """次のブロック（tip + 1）が入る窓のエポック j（D_{j−1} < tip + 1 ≤ D_j）。計画の外なら len(plan)"""
        for j in range(len(self.st.plan())):
            if tip + 1 <= self.st.decision_height(j):
                return j
        return len(self.st.plan())

    def sent_in_epoch(self, j: int) -> int:
        return sum(r.vsize for r in self.st.txs if r.epoch == j and r.counts and r.kind != "probe")

    def committed_in_epoch(self, j: int) -> int:
        """送った分 ＋ 扇出しだけ送って扇入れがまだの対の、扇入れの見込み。
        これを使わないと、扇入れ（対の約 8 割）を数えずに別のアドレスで次の対を始め、目標を大きく超える"""
        out_vsize = {r.txid: r.vsize for r in self.st.txs if r.kind == "fanout"}
        pending = 0
        for p in self.st.pairs:
            if p.epoch == j and p.phase == "out":
                pending += max(0, pair_vsize(p.n) - out_vsize.get(p.out_txid, 0))
        return self.sent_in_epoch(j) + pending

    def build_rate(self) -> int:
        """組み立てに使う手数料率：WebAPI と同じく、いまの値と、決定済みで適用待ちの値の大きい方"""
        info = obj(self.api.ok("/info").get("fee"))
        rate = num(info["fee_by_kb"])
        if info["next_fee_fixed"] is True:
            return max(rate, num(info["next_fee_by_kb"]))
        return rate

    def mark_spent(self, outpoint: str) -> None:
        self.st.spent.append(outpoint)

    def record(self, b: Built, kind: str, addr: str, epoch: int, rate: int, counts: bool = True) -> None:
        self.st.txs.append(Rec(b.txid, kind, addr, epoch, b.vsize, b.fee, rate, self.tip, None, counts))

    # ---- UTXO ----

    def confirmed_utxo(self, addr: str, need: int) -> Optional[Utxo]:
        used = set(self.st.spent)
        cands = unspent(addr, need, used, minconf=1)
        if cands:
            return cands[0]
        return None

    def chain_utxo(self, addr: str, need: int) -> Optional[Utxo]:
        """単発に使う入力。直前の単発・扇入れのお釣り（未承認でもよい）があればそれ、無ければ承認済みの UTXO"""
        c = self.st.chain.get(addr)
        if c is not None:
            t, v, a = op(c)
            if a >= need and f"{t}:{v}" not in self.st.spent:
                return Utxo(t, v, a)
        return self.confirmed_utxo(addr, need)

    # ---- 準備：probe 用の UTXO ----

    def prepare_spares(self) -> bool:
        """probe 用に、probe アドレスの UTXO を SPARE_VALUE × 4 に分ける（通常の送金。掲示板の Tx ではない）。
        承認されたら True"""
        st = self.st
        if st.spares:
            return True
        addr = st.probe_address
        if not st.spare_txid:
            fee = (MIN_FEE_BY_KB * 800 + 999) // 1000
            need = SPARE_VALUE * len(SPARE_NAMES) + fee + DUST
            u = self.confirmed_utxo(addr, need)
            if u is None:
                self.say(f"  資金待ち: {addr} に承認済みの UTXO（{need / 1e8:.3f} MONA 以上）がありません")
                return False
            sender = bytes(Address.from_string(addr))
            outs = [(sender, SPARE_VALUE)] * len(SPARE_NAMES)
            outs.append((sender, u.value - SPARE_VALUE * len(SPARE_NAMES) - fee))
            raw = bytes.fromhex(sign(serialize_tx([(u.txid, u.vout, sender)], outs).hex()))
            txid = send_raw(raw.hex())
            self.mark_spent(u.outpoint)
            st.spare_txid = txid
            st.chain[addr] = f"{txid}:{len(SPARE_NAMES)}:{outs[-1][1]}"
            st.txs.append(Rec(txid, "split", addr, -1, len(raw), fee, MIN_FEE_BY_KB, self.tip, None, False))
            st.save()
            print(f"  probe 用の UTXO を作りました: {txid}")
            return False
        p = tx_pos(st.spare_txid)
        if p is None:
            return False
        for i, name in enumerate(SPARE_NAMES):
            st.spares[name] = f"{st.spare_txid}:{i}:{SPARE_VALUE}"
            self.mark_spent(f"{st.spare_txid}:{i}")      # 対や単発の入力に選ばれないようにする
        st.save()
        return True

    # ---- 単発・対 ----

    def send_singles(self, j: int, addr: str, remaining: int) -> None:
        count = min(remaining // single_vsize(), SINGLE_MAX_PER_STEP)
        rate = self.build_rate()
        for _ in range(count):
            u = self.chain_utxo(addr, 5 * DUST)
            if u is None:
                self.say(f"  資金待ち: {addr} の UTXO が足りません")
                return
            b = build_single(SpamAddress(addr), u, rate, self.st.next_seq(), sign)
            txid = send_raw(b.raw.hex())
            self.mark_spent(u.outpoint)
            self.st.chain[addr] = f"{txid}:1:{b.change}"
            self.record(b, "single", addr, j, rate)
            self.st.save()

    def start_pair(self, j: int, addr: str, n: int, rate: int) -> bool:
        need = pair_need(n, rate)
        u = self.confirmed_utxo(addr, need)
        if u is None:
            self.say(f"  資金待ち: {addr} に承認済みの UTXO（{need / 1e8:.3f} MONA 以上）がありません")
            return False
        seq = self.st.next_seq()
        b = build_fanout(SpamAddress(addr), u, n, rate, seq, sign)
        txid = send_raw(b.raw.hex())
        self.mark_spent(u.outpoint)
        self.record(b, "fanout", addr, j, rate)
        self.st.pairs.append(Pair(addr, j, n, seq, "out", txid, b.change))
        self.st.save()
        print(f"  扇出し: {txid}（dust × {n}、{b.vsize} vB、{rate} wat/kB）")
        return True

    def advance_pairs(self) -> None:
        for pr in self.st.pairs:
            if pr.phase == "out":
                if tx_pos(pr.out_txid) is None:
                    continue
                rate = self.build_rate()
                b = build_fanin(SpamAddress(pr.addr), pr.out_txid, pr.n, pr.out_change, rate,
                                self.st.next_seq(), sign)
                pr.in_txid = send_raw(b.raw.hex())
                for i in range(1, pr.n + 2):
                    self.mark_spent(f"{pr.out_txid}:{i}")
                self.record(b, "fanin", pr.addr, pr.epoch, rate)
                self.st.chain[pr.addr] = f"{pr.in_txid}:1:{b.change}"
                pr.phase = "in"
                self.st.save()
                print(f"  扇入れ: {pr.in_txid}（{b.vsize} vB、{rate} wat/kB）")
            elif pr.phase == "in":
                if tx_pos(pr.in_txid) is not None:
                    pr.phase = "done"
                    self.st.save()

    def write_bulk(self) -> None:
        st = self.st
        j = self.epoch_of(self.tip)
        if j >= len(st.plan()):
            return
        if self.tip + 1 > st.decision_height(j) - SEND_MARGIN:
            return
        remaining = st.plan()[j].target - self.committed_in_epoch(j)
        busy = {p.addr for p in st.pairs if p.phase != "done"}
        free = [a for a in st.addresses if a not in busy]
        if remaining < single_vsize() or not free:
            return
        n = pair_size_for(remaining)
        if n >= 10:
            self.start_pair(j, free[0], n, self.build_rate())
        else:
            self.send_singles(j, free[0], remaining)

    # ---- 境界の確認（S3・S5・S6） ----

    def boundary_height(self) -> Optional[int]:
        j = first_boundary_epoch(self.st.plan())
        if j is None:
            return None
        return self.st.decision_height(j)

    def near_boundary(self) -> bool:
        """D + L − FAST_FROM 〜 D + L + 1 の間か（短い間隔で回し、重い送信を休む）"""
        d = self.boundary_height()
        if d is None:
            return False
        return d + L - FAST_FROM <= self.db_tip <= d + L + 1

    def poll_interval(self) -> float:
        if self.near_boundary():
            return POLL_FAST
        return POLL

    def spare(self, name: str) -> Utxo:
        t, v, a = op(self.st.spares[name])
        return Utxo(t, v, a)

    def boundary(self) -> None:
        st = self.st
        d = self.boundary_height()
        if d is None or not st.spares:
            return
        tip = self.tip
        db_tip = self.db_tip
        # S6 は WebAPI が読む DB の末尾で判定する（broadcast の段階5は「DB の末尾 + 1」の要求値で調べるため）
        # S6 の準備：MIN ちょうどの probe を署名だけして保留する（D + 30 以降）
        if d + 30 <= db_tip <= d + L - 2 and not st.spare_hex:
            self.sign_spares()
        # S6：末尾 D + L − 2 で送れる（次のブロックの要求は MIN）
        if db_tip == d + L - 2 and "ok" in st.spare_hex and not self.has_event("S6", "ok"):
            self.api_broadcast("ok", expect=200)
        if db_tip >= d + L - 1 and not self.has_event("S6", "ok") and not self.has_event("S6", "ok-missed"):
            st.note("S6", "SKIP", f"[ok-missed] 末尾 D + L − 2 = {d + L - 2} を取り逃した"
                                  f"（ポーリングの間に複数のブロックが来た。SPAM_POLL_FAST を短くする）")
            st.save()
        # S6：末尾 D + L − 1 で 400（次のブロックの要求は上がった値）。取り逃したら BAD_LATE ブロックまで送る
        if d + L - 1 <= db_tip <= d + L - 1 + BAD_LATE and "bad" in st.spare_hex \
                and not self.has_event("S6", "bad"):
            self.api_broadcast("bad", expect=400)
        # S3：D + 40 〜 D + 55 の各高さで、MIN ちょうどの probe を1つずつノードに直接送る
        if PROBE_FROM <= tip - d <= PROBE_TO and tip not in st.probe_tips:
            self.send_probe(tip)
        # S5：D + 1 〜 D + 40 の間に WebAPI で組み立て、署名して保留する。fee_by_kb は適用待ちの高い値のはず
        if d + 1 <= tip <= d + HOLD_UNTIL and not st.held_hex:
            self.hold_built(d)
        # S5：D + L + 1 以降に保留した Tx を WebAPI の broadcast で送る
        if tip >= d + L + 1 and st.held_hex and not self.has_event("S5", "sent"):
            self.send_held()

    def has_event(self, check: str, tag: str) -> bool:
        return any(e.startswith(f"{tag}:") or f"[{tag}]" in e for e in self.st.events.get(check, []))

    def hold_built(self, d: int) -> None:
        st = self.st
        u = self.spare("held")
        body = {"address": st.probe_address, "utxos": [u.api()], "profile": {"name": f"spam{st.next_seq()}"}}
        r = self.api.post("/tx/build/profile_meta", body)
        if r.status != 200:
            st.note("S5", "FAIL", f"[build] /tx/build/profile_meta が {r.show()}")
            st.held_hex = "failed"
            st.save()
            return
        res = r.json()
        info = obj(self.api.ok("/info").get("fee"))
        want = max(num(info["fee_by_kb"]), num(info["next_fee_by_kb"]) if info["next_fee_fixed"] is True else 0)
        got = num(res["fee_by_kb"])
        if got == want and got > MIN_FEE_BY_KB:
            st.note("S5", "PASS", f"[build] 適用待ちの高い値で組み立てた fee_by_kb={got}（高さ {self.tip}）")
        else:
            st.note("S5", "FAIL", f"[build] fee_by_kb={got}、期待 {want}（高さ {self.tip}）")
        st.held_hex = sign(text(res["unsigned_tx"]))
        st.held_rate = got
        st.save()

    def send_held(self) -> None:
        st = self.st
        if st.held_hex == "failed":
            return
        r = self.api.post("/tx/broadcast", {"signed_tx": st.held_hex})
        if r.status == 200:
            txid = text(r.json()["txid"])
            raw = bytes.fromhex(st.held_hex)
            ins, outs = decode_tx(raw)
            fee = self.fee_of(ins, outs)
            st.txs.append(Rec(txid, "held", st.probe_address, self.epoch_of(self.tip), len(raw), fee,
                              st.held_rate, self.tip, None, True))
            st.note("S5", "PASS", f"[sent] 保留した Tx を高さ {self.tip} で broadcast（{txid}）")
        else:
            st.note("S5", "FAIL", f"[sent] broadcast が {r.show()}（高さ {self.tip}）")
        st.save()

    def fee_of(self, ins: Sequence[tuple[str, int, bytes]], outs: Sequence[tuple[bytes, int]]) -> int:
        total_in = 0
        for t, v, _ in ins:
            prev = obj(rpc("getrawtransaction", [t, True]))
            total_in += int(round(float(str(obj(arr(prev["vout"])[v])["value"])) * 1e8))
        return total_in - sum(a for _, a in outs)

    def probe_tx(self, name: str, rate: int) -> Built:
        """MIN ちょうどの手数料率の単発（probe）。入力は probe 用の UTXO"""
        u = self.spare(name)
        return build_single(SpamAddress(self.st.probe_address), u, rate, self.st.next_seq(), sign)

    def sign_spares(self) -> None:
        st = self.st
        for name in ("ok", "bad"):
            b = self.probe_tx(name, MIN_FEE_BY_KB)
            st.spare_hex[name] = b.raw.hex()
        st.save()

    def api_broadcast(self, name: str, expect: int) -> None:
        st = self.st
        raw_hex = st.spare_hex[name]
        r = self.api.post("/tx/broadcast", {"signed_tx": raw_hex})
        d = self.boundary_height()
        assert d is not None
        where = f"DB の末尾 {self.db_tip}（D + {self.db_tip - d}）"
        if expect == 200 and r.status == 200:
            raw = bytes.fromhex(raw_hex)
            ins, outs = decode_tx(raw)
            st.txs.append(Rec(text(r.json()["txid"]), "probe", st.probe_address,
                              self.epoch_of(self.tip), len(raw), self.fee_of(ins, outs), MIN_FEE_BY_KB,
                              self.tip, None, True))
            st.note("S6", "PASS", f"[ok] MIN の Tx を {where} で broadcast できた（要求は MIN）")
        elif expect == 400 and r.status == 400 and "手数料率が足りません" in r.detail:
            late = "" if self.db_tip == d + L - 1 else "。D + L − 1 は取り逃したが、要求は上がったまま"
            st.note("S6", "PASS", f"[bad] MIN の Tx を {where} で broadcast すると 400（{r.detail[:60]}）{late}")
        else:
            st.note("S6", "FAIL", f"[{name}] {where}：期待 {expect}、実際 {r.show()}")
        st.save()

    def send_probe(self, tip: int) -> None:
        st = self.st
        c = st.spares["chain"]
        t, v, a = op(c)
        b = build_single(SpamAddress(st.probe_address), Utxo(t, v, a), MIN_FEE_BY_KB, st.next_seq(), sign)
        try:
            txid = send_raw(b.raw.hex())
        except RuntimeError as e:
            st.note("S3", "SKIP", f"[probe] 高さ {tip} の送信が拒否された: {e}")
            st.probe_tips.append(tip)
            st.save()
            return
        st.spares["chain"] = f"{txid}:1:{b.change}"
        st.probe_tips.append(tip)
        self.record(b, "probe", st.probe_address, self.epoch_of(tip), MIN_FEE_BY_KB)
        st.save()

    # ---- /info の確認（S4） ----

    def check_info(self, db_tip: int) -> None:
        st = self.st
        r = self.api.get("/info")
        if r.status != 200:
            return
        body = r.json()
        if body.get("height") != db_tip:
            return
        fee = body.get("fee")
        if not isinstance(fee, dict):
            return
        sim = simulate(st.txs, st.start_height, db_tip).info()
        bad = [f"{k}: 実際 {fee.get(k)}、期待 {v}" for k, v in sim.items() if fee.get(k) != v]
        if bad:
            st.note("S4", "FAIL", f"高さ {db_tip}：" + "；".join(bad))
        else:
            key = (fee.get("fee_by_kb"), fee.get("next_fee_by_kb"), fee.get("next_fee_fixed"), fee.get("epoch_end"))
            if key != self.info_key:
                self.info_key = key
                st.note("S4", "PASS", f"高さ {db_tip}：/info の fee が集計と一致（fee_by_kb={fee.get('fee_by_kb')}、"
                                      f"next_fee_by_kb={fee.get('next_fee_by_kb')}、固定={fee.get('next_fee_fixed')}、"
                                      f"epoch_used_vsize={fee.get('epoch_used_vsize')}）")
        st.save()

    # ---- 1巡 ----

    def step(self) -> bool:
        """1巡する。計画の最後の決定が適用され、すべて承認されたら True"""
        st = self.st
        sync_db(self.db_path, st.start_height)
        self.tip = block_count()
        with Database(self.db_path, readonly=True) as db:
            latest = db.get_latest_block()
        self.db_tip = int(latest["height"]) if latest is not None else 0
        ready = self.prepare_spares()
        if ready:
            # 境界の確認を最初に行う（ブロックが速いときに、末尾の高さを取り逃さないため）
            self.boundary()
        self.refresh_heights()
        if self.db_tip == self.tip:
            self.check_info(self.db_tip)
        # probe 用の UTXO の承認を待つ間も、スパム用アドレスの書き込みは続ける（資金は別のアドレス）
        if not self.near_boundary():
            self.advance_pairs()
            self.write_bulk()
            self.refresh_heights()
        st.save()
        last_d = st.decision_height(len(st.plan()) - 1)
        done = ready and self.tip >= last_d + L + 2 and all(r.height is not None for r in st.txs) \
            and all(p.phase == "done" for p in st.pairs)
        j = self.epoch_of(self.tip)
        label = st.plan()[j].label if j < len(st.plan()) else "終了待ち"
        self.say(f"高さ {self.tip}  {label}  送信済み {self.sent_in_epoch(j) if j < len(st.plan()) else 0}"
                 f" / {st.plan()[j].target if j < len(st.plan()) else 0} vB")
        return done


# ================================================================================
# 検証
# ================================================================================

@dataclass
class Verdict:
    check: str
    status: str         # PASS / FAIL / SKIP
    detail: str


def spec_mult(used: int) -> tuple[int, int]:
    """仕様 1.1 の階段（REFERENCE.md の表を、protocol.py とは別に書き直したもの）。閾値ちょうどは1つ下の段"""
    if used > 4 * X:
        return (4, 1)
    if used > 3 * X:
        return (3, 1)
    if used > 2 * X:
        return (2, 1)
    if used * 2 > 3 * X:
        return (3, 2)
    if used > X:
        return (11, 10)
    if used * 5 < Y:
        return (1, 2)
    if used * 2 < Y:
        return (7, 10)
    if used < Y:
        return (9, 10)
    return (1, 1)


def _direction(mult: tuple[int, int]) -> int:
    """上げ 1、据え置き 0、下げ −1"""
    if mult[0] > mult[1]:
        return 1
    if mult[0] < mult[1]:
        return -1
    return 0


def _summarize(events: Mapping[str, list[str]], check: str) -> list[str]:
    return list(events.get(check, []))


def verify(st: State, db_path: Path, rebuild_path: Path, api: Optional[ApiServer]) -> list[Verdict]:
    """状態ファイル・DB・別の DB・/info から S1〜S9 を判定する"""
    out: list[Verdict] = []
    plan = st.plan()
    tip = block_count()
    sync_db(db_path, st.start_height)
    # reorg で入った高さが変わったものがあり得るので、すべて取り直す
    for r in st.txs:
        refresh_rec_height(r)
    sim = simulate(st.txs, st.start_height, tip)
    with Database(db_path, readonly=True) as db:
        # ---- 決定値：集計と DB が一致するか、狙いの帯に入ったか ----
        by_check: dict[str, list[str]] = {}
        failed: dict[str, list[str]] = {}
        skipped: dict[str, list[str]] = {}
        for j, ep in enumerate(plan):
            dj = st.decision_height(j)
            if dj > tip:
                skipped.setdefault(ep.check, []).append(f"{ep.label}：決定ブロック {dj} に未到達")
                continue
            sd = sim.decisions.get(dj)
            row = db.get_fee_epoch(dj)
            if sd is None or row is None or int(row["height"]) != dj:
                failed.setdefault(ep.check, []).append(f"{ep.label}：決定の行が無い（高さ {dj}）")
                continue
            used_db, rate_db = int(row["used_vsize"]), int(row["fee_by_kb"])
            if (used_db, rate_db) != (sd.used, sd.rate):
                failed.setdefault(ep.check, []).append(
                    f"{ep.label}：DB（used={used_db}、fee_by_kb={rate_db}）≠ 集計（used={sd.used}、fee_by_kb={sd.rate}）")
                continue
            # 仕様の階段を、protocol.py とは別に書いた表（spec_mult）で確かめる
            mult = spec_mult(sd.used)
            want = clip_rate(sd.prev * mult[0] // mult[1])
            if sd.rate != want:
                failed.setdefault(ep.check, []).append(
                    f"{ep.label}：used={sd.used} は ×{mult[0]}/{mult[1]} の段で {want} のはずが fee_by_kb={sd.rate}")
                continue
            got = f"used={sd.used}、×{mult[0]}/{mult[1]}、{sd.prev} → {sd.rate}"
            if mult == ep.mult:
                by_check.setdefault(ep.check, []).append(f"{ep.label}：{got}")
            elif _direction(mult) == _direction(ep.mult) != 0:
                by_check.setdefault(ep.check, []).append(
                    f"{ep.label}：{got}（狙いの ×{ep.mult[0]}/{ep.mult[1]} とは別の段だが、同じ向きの段として確認）")
            else:
                skipped.setdefault(ep.check, []).append(
                    f"{ep.label}：集計と DB は一致したが、狙いの帯から外れた（{got}、狙い ×{ep.mult[0]}/{ep.mult[1]}）。"
                    f"この項目はやり直し")
                continue
        for c in ("S1", "S2", "S7", "S8"):
            if c in failed:
                out.append(Verdict(c, "FAIL", " / ".join(failed[c])))
            elif c in skipped:
                out.append(Verdict(c, "SKIP", " / ".join(skipped[c])))
            elif c in by_check:
                out.append(Verdict(c, "PASS", " / ".join(by_check[c])))
        # ---- S3：probe と、すべての掲示板 Tx の有効・無効 ----
        fb = first_boundary_epoch(plan)
        out.append(_s3(st, sim, db, st.decision_height(fb) if fb is not None else None))
        # ---- S4・S5・S6：run の途中で記録した判定 ----
        for c in ("S4", "S5", "S6"):
            ev = _summarize(st.events, c)
            if not ev:
                out.append(Verdict(c, "SKIP", "記録がありません（その場面を取り逃した）"))
            elif any(e.startswith("FAIL") for e in ev):
                out.append(Verdict(c, "FAIL", " / ".join(e for e in ev if e.startswith("FAIL"))))
            elif c == "S6" and not (any("[ok]" in e for e in ev) and any("[bad]" in e for e in ev)):
                out.append(Verdict(c, "SKIP", "ok・bad の両方は確かめられなかった: " + " / ".join(ev)))
            elif c == "S5" and not (any("[build]" in e for e in ev) and any("[sent]" in e for e in ev)):
                out.append(Verdict(c, "SKIP", "build と broadcast の両方は確かめられなかった: " + " / ".join(ev)))
            else:
                out.append(Verdict(c, "PASS", f"{len(ev)} 件。" + ev[-1][6:]))
        # ---- S9：別の DB で作り直して一致するか、ブロックごとの使用量が集計と一致するか ----
        out.append(_s9(st, sim, db, rebuild_path, tip))
    return out


def _s3(st: State, sim: Sim, db: Database, d: Optional[int]) -> Verdict:
    probes = [r for r in st.txs if r.kind == "probe" and r.height is not None]
    if d is None or not probes:
        return Verdict("S3", "SKIP", "probe がありません")
    before = [r for r in probes if r.height is not None and r.height <= d + L - 1]
    after = [r for r in probes if r.height is not None and r.height >= d + L]
    bad: list[str] = []
    for r in probes:
        h = r.height
        assert h is not None
        expect = r.valid_at(sim.required(h))
        want = MIN_FEE_BY_KB * r.vsize <= r.fee * 1000 and h <= d + L - 1
        if expect != want:
            bad.append(f"{r.txid[:8]}（高さ {h}）：集計の有効 {expect}、境界の期待 {want}")
    # DB に載ったか：有効な probe の vsize の合計が、そのブロックの使用量に含まれる
    for r in probes:
        h = r.height
        assert h is not None
        in_block = db.sum_block_vsize(h, h)
        if sim.valid.get(r.txid) is True and in_block < r.vsize:
            bad.append(f"{r.txid[:8]}（高さ {h}）：有効のはずだが block.vsize={in_block}")
    if bad:
        return Verdict("S3", "FAIL", " / ".join(bad))
    if not before or not after:
        return Verdict("S3", "SKIP", f"境界の前（{len(before)} 件）か後（{len(after)} 件）の probe が無い。"
                                     f"次のエポックでやり直し（D + L = {d + L}）")
    hs = sorted(r.height for r in probes if r.height is not None)
    return Verdict("S3", "PASS", f"probe {len(probes)} 件：D + L − 1 以下で有効、D + L 以上で無効（入った高さ {hs}）")


def _s9(st: State, sim: Sim, db: Database, rebuild_path: Path, tip: int) -> Verdict:
    problems: list[str] = []
    for h in range(st.start_height, tip + 1):
        if db.sum_block_vsize(h, h) != sim.block_used.get(h, 0):
            problems.append(f"高さ {h}：block.vsize={db.sum_block_vsize(h, h)}、集計 {sim.block_used.get(h, 0)}")
            if len(problems) >= 5:
                break
    if problems:
        return Verdict("S9", "FAIL", "ブロックごとの使用量が集計と違う（他の人の Tx が混ざった可能性）: " + " / ".join(problems))
    if rebuild_path.exists():
        rebuild_path.unlink()
    sync_db(rebuild_path, st.start_height)
    with Database(rebuild_path, readonly=True) as db2:
        for h in range(st.start_height, tip + 1):
            a, b = db.get_block_hash(h), db2.get_block_hash(h)
            if a != b or db.sum_block_vsize(h, h) != db2.sum_block_vsize(h, h):
                return Verdict("S9", "FAIL", f"作り直した DB と高さ {h} が違う")
        e1 = [(int(r["height"]), int(r["used_vsize"]), int(r["fee_by_kb"])) for r in db.get_fee_epochs(None, 1000)]
        e2 = [(int(r["height"]), int(r["used_vsize"]), int(r["fee_by_kb"])) for r in db2.get_fee_epochs(None, 1000)]
    if e1 != e2:
        return Verdict("S9", "FAIL", f"fee_epoch が違う: {e1} / {e2}")
    return Verdict("S9", "PASS", f"高さ {st.start_height}〜{tip} の block と fee_epoch（{len(e1)} 件）が作り直した DB と一致")


def report(verdicts: Sequence[Verdict]) -> int:
    """判定を表示して終了コードを返す（0 = 完了・すべて PASS ／ 1 = FAIL あり）。SKIP だけなら 0 だが、やり直しを促す"""
    fails = 0
    skips = 0
    for v in sorted(verdicts, key=lambda v: v.check):
        print(f"  [{v.status}] {v.check}: {v.detail}")
        if v.status == "FAIL":
            fails += 1
        elif v.status == "SKIP":
            skips += 1
    print(f"\n判定: FAIL {fails} 件、SKIP {skips} 件、PASS {len(verdicts) - fails - skips} 件")
    if skips:
        print("SKIP は確かめられなかった項目です。理由を読んで、必要なら次のエポックでやり直してください。")
    return 1 if fails else 0


__all__ = [
    "Built", "EpochPlan", "LADDER", "QUICK", "SCENARIOS", "Pair", "Rec", "Sim", "SimDecision", "Spammer", "State",
    "Verdict", "build_fanin", "build_fanout", "build_single", "choose_d0", "estimate_cost", "fake_sign",
    "first_boundary_epoch", "pair_need", "pair_size_for", "pair_vsize", "plan_rates", "profile_data", "report",
    "simulate", "single_vsize", "verify", "BLOCK_SEC_GUESS", "DB_FILE", "REBUILD_DB_FILE", "API_LOG", "STATE_FILE",
    "N", "L", "X", "Y",
]
