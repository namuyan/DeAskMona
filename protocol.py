"""分散型掲示板プロトコル v1 の処理（仕様 REFERENCE.md 参照）

indexer.py から1Txずつ process_tx() に渡す。
* 無効なTxは黙って無視する（例外にしない）。
* 例外はインフラ側の問題（RPC失敗など）のときだけ。呼び出し側がブロック単位でROLLBACKして再試行する。
* author と fee は RPC（前Txの参照）が必要なので、安い検証を先に済ませてから遅延評価する。
* 手数料率が、そのブロックで要求される fee_by_kb を下回る Tx は、種別を問わず無効。投稿者を求める
  _sender() で判定する（全ハンドラが、安い検証の後に _sender() を呼ぶ）。
* 要求される fee_by_kb は、掲示板の利用量に応じてエポック（960ブロック）ごとに決まる（仕様 1.1）。
  有効になった Tx の vsize をブロックごとに数え（take_block_vsize()）、決定ブロックで
  apply_fee_decision() が次の値を決める。どちらも indexer がブロックのトランザクションの中で呼ぶ。
"""
from __future__ import annotations

import logging
import re
import struct
from dataclasses import dataclass, field
from enum import IntEnum
from functools import cached_property
from io import BytesIO
from typing import Callable, NamedTuple, Optional, Sequence

from address import Address, Container
from database import Database, MAX_POSTS_PER_THREAD
from lib import decode_compact_size, read_exact
from network import Network
from transaction import MINIMUM_FEE_BY_KB
from txobj import Txid, OPRETURN_MAX

log = logging.getLogger(__name__)

# ---- 定数（仕様 第11章） -------------------------------------------------------

PROTO_VER = 1
MAGIC_MAINNET = 0xDEDE
MAGIC_TESTNET_PREFIX = 0xDE
HEADER_SIZE = 6
MAX_BODY_SIZE = 362                 # Header + Body <= 368
POST_DELAY_K = 6                    # THREAD_POST は block_height >= (thread_id >> 6) + K
THREAD_ID_SHIFT = 6                 # thread_id = height << 6 | ブロック内の THREAD_CREATE の通番
MAX_THREADS_PER_BLOCK = 1 << THREAD_ID_SHIFT        # 1ブロックで有効な THREAD_CREATE は64件まで
MAX_THREAD_HEIGHT = (1 << (32 - THREAD_ID_SHIFT)) - 1   # thread_id（uint32）で表せる最大の高さ
MAX_DECODED_SIZE = 8192
# 手数料率の調整（仕様 1.1）。メインネットとテストネットで同じ値
FEE_EPOCH_BLOCKS = 960              # N：エポックの長さ。決定ブロックは高さが N の倍数のブロック
FEE_APPLY_DELAY = 50                # L：決定ブロック S の決定値は S + L から有効
FEE_UP_VBYTES = 200_000             # X：窓の使用量がこれを超えると上げる（超過が大きいほど大きく）
FEE_DOWN_VBYTES = 100_000           # Y：窓の使用量がこれを下回ると下げる（下回りが大きいほど大きく）
MAXIMUM_FEE_BY_KB = MINIMUM_FEE_BY_KB * 100     # 上限（下限は transaction.MINIMUM_FEE_BY_KB）


class FeeStep(NamedTuple):
    """手数料率の段階。窓の使用量 U が基準値（上げは X、下げは Y）の thr_num/thr_den 倍を超える（下げは下回る）と、
    手数料率に mul_num/mul_den を掛ける。比較も掛け算も整数だけで行う"""
    thr_num: int
    thr_den: int
    mul_num: int
    mul_den: int


# 上げの階段（仕様 1.1）。大きい閾値から調べ、最初に超えた段を使う。U > X × thr のとき R × mul
FEE_UP_STEPS = (
    FeeStep(4, 1, 4, 1),        # U > 4X   → ×4
    FeeStep(3, 1, 3, 1),        # U > 3X   → ×3
    FeeStep(2, 1, 2, 1),        # U > 2X   → ×2
    FeeStep(3, 2, 3, 2),        # U > 1.5X → ×1.5
    FeeStep(1, 1, 11, 10),      # U > X    → ×1.1
)
# 下げの階段（仕様 1.1）。小さい閾値から調べ、最初に下回った段を使う。U < Y × thr のとき R × mul。
# Y ≤ U ≤ X は据え置き
FEE_DOWN_STEPS = (
    FeeStep(1, 5, 1, 2),        # U < 0.2Y → ×0.5
    FeeStep(1, 2, 7, 10),       # U < 0.5Y → ×0.7
    FeeStep(1, 1, 9, 10),       # U < Y    → ×0.9
)
TITLE_MAX = 96
KEY_MAX = 252
# 投稿者として認める scriptPubKey の形式（仕様 第1章）。
# Address が受け付ける p2wsh はここで除く（witness v1 以降は Address の段階で無効）
AUTHOR_KINDS = frozenset({"p2pkh", "p2sh", "p2wpkh"})

_HEADER = struct.Struct(">HBBH")    # magic, message_type, proto_ver, body_size（ビッグエンディアン）
_CONTROL = re.compile("[\x00-\x09\x0b-\x1f\x7f]")   # U+000A 以外の制御文字


class MessageType(IntEnum):
    THREAD_CREATE = 0x01
    THREAD_META = 0x02
    THREAD_POST = 0x10
    THREAD_TIPPING = 0x11
    PROFILE_META = 0x20


def make_magic(network: Network, testnet_gen: Optional[int] = None) -> int:
    """このindexerが読む magic。テストネットは世代バイト XX（≠0xDE）が必須。"""
    if network.name == "main":
        return MAGIC_MAINNET
    if testnet_gen is None:
        raise ValueError("testnet requires generation byte XX (BBS_TESTNET_GEN)")
    if not 0 <= testnet_gen <= 0xFF or testnet_gen == 0xDE:
        raise ValueError(f"invalid testnet generation byte: {testnet_gen:#04x}")
    return (MAGIC_TESTNET_PREFIX << 8) | testnet_gen


def make_thread_id(height: int, index: int) -> int:
    """thread_id = height << 6 | index（index はブロック内の有効な THREAD_CREATE の通番 0〜63）"""
    if not 0 <= height <= MAX_THREAD_HEIGHT:
        raise ValueError(f"height out of range for thread_id: {height}")
    if not 0 <= index < MAX_THREADS_PER_BLOCK:
        raise ValueError(f"thread index out of range: {index}")
    return (height << THREAD_ID_SHIFT) | index


def thread_height(thread_id: int) -> int:
    """スレッドが作成されたブロックの高さ"""
    return thread_id >> THREAD_ID_SHIFT


# ---- 手数料率の調整（仕様 1.1） ----------------------------------------------------

def next_fee_by_kb(prev: int, used_vsize: int) -> int:
    """決定ブロックでの新しい手数料率（wat/kB）。prev はひとつ前の決定値、used_vsize は窓の使用量。
    整数の切り捨てだけを使う（indexer ごとに結果が食い違わないように）"""
    rate = prev
    for up in FEE_UP_STEPS:
        if used_vsize * up.thr_den > FEE_UP_VBYTES * up.thr_num:
            rate = prev * up.mul_num // up.mul_den
            break
    else:
        for down in FEE_DOWN_STEPS:
            if used_vsize * down.thr_den < FEE_DOWN_VBYTES * down.thr_num:
                rate = prev * down.mul_num // down.mul_den
                break
    if rate < MINIMUM_FEE_BY_KB:
        return MINIMUM_FEE_BY_KB
    if rate > MAXIMUM_FEE_BY_KB:
        return MAXIMUM_FEE_BY_KB
    return rate


def is_fee_decision_height(height: int) -> bool:
    """決定ブロック（高さが FEE_EPOCH_BLOCKS の倍数）か"""
    return height % FEE_EPOCH_BLOCKS == 0


def last_fee_decision_height(height: int) -> int:
    """height 以下で最大の決定ブロックの高さ"""
    return height - height % FEE_EPOCH_BLOCKS


def fee_by_kb_at(db: Database, height: int) -> int:
    """高さ height のブロックで要求される手数料率 = S + L <= height を満たす最大の決定ブロック S の決定値。
    該当する決定が DB に無ければ（読み始める高さより前など）MINIMUM_FEE_BY_KB"""
    row = db.get_fee_epoch(height - FEE_APPLY_DELAY)
    if row is None:
        return MINIMUM_FEE_BY_KB
    return int(row["fee_by_kb"])


@dataclass(frozen=True)
class FeeDecision:
    height: int         # 決定ブロック S
    used_vsize: int     # 窓（S − N, S] の使用量
    prev: int           # ひとつ前の決定値
    fee_by_kb: int      # 新しい決定値（S + L から有効）


def apply_fee_decision(db: Database, height: int) -> Optional[FeeDecision]:
    """height が決定ブロックなら、窓の使用量から次の手数料率を決めて DB に記録する。
    ブロックの使用量（insert_block() の vsize）を書いた後、同じ block_transaction の中で呼ぶ。
    決定ブロックでなければ None"""
    if not is_fee_decision_height(height):
        return None
    used = db.sum_block_vsize(height - FEE_EPOCH_BLOCKS + 1, height)
    prev_row = db.get_fee_epoch(height - 1)
    prev = MINIMUM_FEE_BY_KB if prev_row is None else int(prev_row["fee_by_kb"])
    rate = next_fee_by_kb(prev, used)
    db.insert_fee_epoch(height, used, rate)
    return FeeDecision(height, used, prev, rate)


# ---- データストリーム（第2章） ---------------------------------------------------

@dataclass(frozen=True)
class Header:
    magic: int
    message_type: int
    proto_ver: int
    body_size: int


def is_candidate_first_output(script: bytes) -> bool:
    """vout 0 が OP_RETURN か m-of-N multisig（m は OP_1〜OP_3）の形か（安いプレフィルタ）"""
    return len(script) > 0 and (script[0] == 0x6A or 0x51 <= script[0] <= 0x53)


def _data_output_payload(script: bytes, is_first: bool) -> Optional[bytes]:
    """データ出力1つ分のバイト列。データ出力でなければ None。"""
    if not script:
        return None
    try:
        c = Container(script)
        data = c.decode_inner_data()
    except ValueError:
        return None
    if c.kind == "opreturn":
        # OP_RETURN は vout 0 のみ、1〜80バイト
        if not is_first or not 1 <= len(data) <= OPRETURN_MAX:
            return None
    # multisig の m は 1〜N（OP_m <= OP_N は Container が検査する）。m の値は問わない
    return data


def read_data_stream(scripts: Sequence[bytes], magic: int) -> Optional[tuple[Header, bytes, int]]:
    """vout 0 から連続するデータ出力を連結し、Header + body_size ちょうどで終わるか検査する。
    連結した長さが Header + body_size を超える（余りがある）ときは無効。
    :returns: (header, body, データ出力の数) / 掲示板のTxでなければ None"""
    buf = bytearray()
    header: Optional[Header] = None
    need = HEADER_SIZE
    for used, script in enumerate(scripts, start=1):
        chunk = _data_output_payload(script, is_first=(used == 1))
        if chunk is None:
            return None
        buf += chunk
        if header is None and len(buf) >= HEADER_SIZE:
            header = Header(*_HEADER.unpack(bytes(buf[:HEADER_SIZE])))
            if header.magic != magic or header.body_size > MAX_BODY_SIZE:
                return None
            need = HEADER_SIZE + header.body_size
        if header is not None and len(buf) >= need:
            if len(buf) > need:
                # Header + body_size より後ろにデータがある（余り）ものは無効（仕様 2.2）
                return None
            return header, bytes(buf[HEADER_SIZE:need]), used
    return None


# ---- 文字列・key-value の復号（第3章） ----------------------------------------------

def decode_text(compress_ver: int, blob: bytes) -> Optional[str]:
    """blob を文字列に復号。無効なら None（空文字は有効、空の可否は呼び出し側で判定）。"""
    if compress_ver != 0 or len(blob) > MAX_DECODED_SIZE:
        return None
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if _CONTROL.search(text):
        return None
    return text


def decode_kv(compress_ver: int, blob: bytes) -> Optional[dict[str, str]]:
    """key-value blob。エントリ = CompactSize(長さ) + key + LF + value。
    同じkeyが2つ以上あれば無効。無効なら None（メッセージ全体が無効）。"""
    if compress_ver != 0 or len(blob) > MAX_DECODED_SIZE:
        return None
    s = BytesIO(blob)
    entries: dict[str, str] = {}
    try:
        while s.tell() < len(blob):
            raw = read_exact(s, decode_compact_size(s))
            nl = raw.find(b"\n")
            if nl < 0:
                return None
            kb, vb = raw[:nl], raw[nl + 1:]
            if not 1 <= len(kb) <= KEY_MAX:
                return None
            k, v = kb.decode("utf-8"), vb.decode("utf-8")
            if _CONTROL.search(k) or _CONTROL.search(v):
                return None
            if k in entries:
                return None
            entries[k] = v
    except ValueError:      # UnicodeDecodeError も ValueError のサブクラス
        return None
    return entries or None


# ---- Tx コンテキスト -------------------------------------------------------------

# (前Txid, vout) -> (scriptPubKey, amount[wat])。取得失敗は例外（無効扱いにしない）
PrevoutResolver = Callable[[Txid, int], tuple[bytes, int]]



@dataclass
class TxContext:
    height: int
    txindex: int
    txid: Txid
    timestamp: int
    outputs: list[tuple[bytes, int]]    # (scriptPubKey, wat)
    inputs: list[tuple[Txid, int]]      # (前Txid, vout)
    resolve_prevout: PrevoutResolver
    vsize: int                          # 仮想サイズ（BIP141）。witness を含まない Tx ではバイト数と同じ
    _prevouts: dict = field(default_factory=dict, init=False, repr=False)

    def prevout(self, i: int) -> tuple[bytes, int]:
        if i not in self._prevouts:
            self._prevouts[i] = self.resolve_prevout(*self.inputs[i])
        return self._prevouts[i]

    @cached_property
    def author(self) -> Optional[bytes]:
        """投稿者 = vin[0] のUTXOの scriptPubKey。AUTHOR_KINDS の形式でなければ None（無効）"""
        script, _ = self.prevout(0)
        try:
            addr = Address(script)
        except ValueError:
            return None
        if addr.kind not in AUTHOR_KINDS:
            return None
        return bytes(addr)

    @cached_property
    def fee(self) -> int:
        return sum(self.prevout(i)[1] for i in range(len(self.inputs))) \
            - sum(amount for _, amount in self.outputs)

    def fee_rate_ok(self, required_fee_by_kb: int) -> bool:
        """手数料率が required_fee_by_kb（wat/kB）以上か（仕様 第1章）。割り算をせず整数だけで比べる"""
        return self.fee * 1000 >= required_fee_by_kb * self.vsize


# ---- メッセージ処理 --------------------------------------------------------------
Handler = Callable[[TxContext, bytes, int], bool]

class Protocol:
    def __init__(self, db: Database, magic: int) -> None:
        self.db = db
        self.magic = magic
        self.dirty_threads: set[int] = set()    # last_pos の再計算が必要なスレッド
        self.block_vsize = 0                    # このブロックで有効になった Tx の vsize の合計
        self._fee_height: Optional[int] = None  # required_fee_by_kb() の結果を覚えている高さ
        self._fee_by_kb = MINIMUM_FEE_BY_KB
        self._handlers: dict[MessageType, Handler] = {
            MessageType.THREAD_CREATE: self._thread_create,
            MessageType.THREAD_META: self._thread_meta,
            MessageType.THREAD_POST: self._thread_post,
            MessageType.THREAD_TIPPING: self._thread_tipping,
            MessageType.PROFILE_META: self._profile_meta,
        }

    def required_fee_by_kb(self, height: int) -> int:
        """高さ height で要求される手数料率（仕様 1.1）。同じ高さの間は DB を読み直さない
        （決定値は、適用より L ブロック前に DB に書かれていて、ブロックの処理中には変わらない）"""
        if self._fee_height != height:
            self._fee_by_kb = fee_by_kb_at(self.db, height)
            self._fee_height = height
        return self._fee_by_kb

    def _sender(self, ctx: TxContext) -> Optional[bytes]:
        """投稿者。手数料率が要求値を下回る Tx と、投稿者の形式が無効な Tx は None（無効）。
        どちらも前Txの参照（RPC）が要るので、各ハンドラは安い検証を済ませてから呼ぶ"""
        if not ctx.fee_rate_ok(self.required_fee_by_kb(ctx.height)):
            return None
        return ctx.author

    def take_dirty_threads(self) -> list[int]:
        """post/tipによりlast_posが変更必要なthread_idを返す"""
        ids = sorted(self.dirty_threads)
        self.dirty_threads.clear()
        return ids

    def take_block_vsize(self) -> int:
        """このブロックで有効になった Tx の vsize の合計を返し、0 に戻す（ブロックの処理の最後に呼ぶ）"""
        v = self.block_vsize
        self.block_vsize = 0
        return v

    def reset_block(self) -> None:
        """ブロックの処理をやり直す前に、途中まで数えた状態を捨てる"""
        self.dirty_threads.clear()
        self.block_vsize = 0
        self._fee_height = None

    def process_tx(self, ctx: TxContext) -> Optional[MessageType]:
        """Txを検証してDBへ反映。反映したら message_type、無効・対象外なら None。
        Txはチェーン順（height, txindex の昇順）で渡すこと。"""
        stream = read_data_stream([s for s, _ in ctx.outputs], self.magic)
        if stream is None:
            return None
        header, body, n_data = stream
        if header.proto_ver != PROTO_VER:
            return None
        try:
            mtype = MessageType(header.message_type)
        except ValueError:
            return None
        handle = self._handlers[mtype]
        if handle(ctx, body, n_data):
            log.debug("applied %s %r", mtype.name, ctx.txid)
            self.block_vsize += ctx.vsize   # 手数料率の調整の使用量（仕様 1.1）は有効な Tx だけ数える
            return mtype
        return None

    # -- 0x01 THREAD_CREATE --
    def _thread_create(self, ctx: TxContext, body: bytes, _n_data: int) -> bool:
        if len(body) < 1:
            return False
        text = decode_text(body[0], body[1:])
        if text is None or "\n" not in text:
            return False
        title, description = text.split("\n", 1)
        if not 1 <= len(title.encode()) <= TITLE_MAX:
            return False
        # description の上限(360 - title)は body_size <= 362 で自動的に満たされる
        if ctx.height > MAX_THREAD_HEIGHT:
            return False
        # 同一ブロックの先着64件まで有効。通番は、このブロックで有効になった THREAD_CREATE の数
        first_id = make_thread_id(ctx.height, 0)
        index = self.db.count_threads_between(first_id, first_id + MAX_THREADS_PER_BLOCK - 1)
        if index >= MAX_THREADS_PER_BLOCK:
            return False
        author = self._sender(ctx)
        if author is None:
            return False
        return self.db.insert_thread(make_thread_id(ctx.height, index), ctx.height, ctx.txindex,
                                     author, bytes(ctx.txid), title, description, ctx.timestamp)

    # -- 0x02 THREAD_META --
    def _thread_meta(self, ctx: TxContext, body: bytes, _n_data: int) -> bool:
        if len(body) < 5:
            return False
        thread_id = int.from_bytes(body[:4], "big")
        entries = decode_kv(body[4], body[5:])
        if entries is None or "title" in entries:
            return False
        thread = self.db.get_thread(thread_id)
        if thread is None:
            return False
        author = self._sender(ctx)
        if author is None or author != bytes(thread["author"]):
            return False
        for k, v in entries.items():
            self.db.insert_thread_meta(thread_id, ctx.height, ctx.txindex,
                                       bytes(ctx.txid), k, v, ctx.timestamp)
        return True

    # -- 0x10 THREAD_POST --
    def _thread_post(self, ctx: TxContext, body: bytes, _n_data: int) -> bool:
        if len(body) < 5:
            return False
        thread_id = int.from_bytes(body[:4], "big")
        text = decode_text(body[4], body[5:])
        if not text:    # None（復号不可）または空
            return False
        if not self.db.thread_exists(thread_id):
            return False
        if ctx.height < thread_height(thread_id) + POST_DELAY_K:
            return False
        if self.db.count_posts(thread_id) >= MAX_POSTS_PER_THREAD:
            return False
        author = self._sender(ctx)
        if author is None:
            return False
        if not self.db.insert_post(thread_id, ctx.height, ctx.txindex, bytes(ctx.txid),
                                   author, text, ctx.fee, ctx.timestamp):
            return False
        self.dirty_threads.add(thread_id)
        return True

    # -- 0x11 THREAD_TIPPING --
    def _thread_tipping(self, ctx: TxContext, body: bytes, n_data: int) -> bool:
        if len(body) < 9:
            return False
        thread_id = int.from_bytes(body[:4], "big")
        stxid = body[4:8]
        comment = decode_text(body[8], body[9:])    # 空は可
        if comment is None:
            return False
        if not self.db.thread_exists(thread_id):
            return False
        # 処理済みのレスは全て現Txより前なので、最古の一致を取れば順序条件も満たす
        target = self.db.get_post_by_stxid(thread_id, stxid)
        if target is None:
            return False
        recipient = bytes(target["author"])
        # 投げ銭先 = 最後のデータ出力の次の出力（vout n_data）。以降は見ない
        if n_data >= len(ctx.outputs):
            return False
        script, amount = ctx.outputs[n_data]
        if amount <= 0 or script != recipient:
            return False
        author = self._sender(ctx)
        if author is None or author == recipient:   # 自己投げ銭は無効
            return False
        if not self.db.insert_tip(thread_id, ctx.height, ctx.txindex, bytes(ctx.txid),
                                  author, amount, recipient, stxid, comment,
                                  ctx.fee, ctx.timestamp):
            return False
        self.dirty_threads.add(thread_id)
        return True

    # -- 0x20 PROFILE_META --
    def _profile_meta(self, ctx: TxContext, body: bytes, _n_data: int) -> bool:
        if len(body) < 1:
            return False
        entries = decode_kv(body[0], body[1:])
        if entries is None:
            return False
        author = self._sender(ctx)
        if author is None:
            return False
        for k, v in entries.items():
            self.db.insert_profile(author, ctx.height, ctx.txindex,
                                   bytes(ctx.txid), k, v, ctx.timestamp)
        return True


__all__ = [
    'MessageType',
    'Protocol',
    'TxContext',
    'PrevoutResolver',
    'FEE_EPOCH_BLOCKS',
    'FEE_APPLY_DELAY',
    'FEE_UP_VBYTES',
    'FEE_DOWN_VBYTES',
    'FEE_UP_STEPS',
    'FEE_DOWN_STEPS',
    'FeeStep',
    'MAXIMUM_FEE_BY_KB',
    'FeeDecision',
    'next_fee_by_kb',
    'is_fee_decision_height',
    'last_fee_decision_height',
    'fee_by_kb_at',
    'apply_fee_decision',
    'AUTHOR_KINDS',
    'THREAD_ID_SHIFT',
    'MAX_THREADS_PER_BLOCK',
    'MAX_THREAD_HEIGHT',
    'make_thread_id',
    'thread_height',
    'make_magic',
    'is_candidate_first_output',
    'read_data_stream',
    'decode_text',
    'decode_kv',
]
