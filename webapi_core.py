"""WebAPI の中身（FastAPI に依存しない部分）。仕様は WEB_API.md

webapi.py（FastAPI のルーティング）から呼ぶ。ここだけでテストできるよう、HTTP の枠組みには依存しない。
* リクエスト・レスポンスのモデル（Pydantic）
* 読み取り：DB の行をレスポンスに変換する（アドレス・txid の表記、色、空文字の除外）
* 同期の状態：indexer の末尾とノードの末尾を比べる（/info に載せ、TX組み立ての前にも確かめる）。
  ノードの末尾は裏のスレッドが定期的に確かめ（NodeStatus）、リクエストはその結果を読むだけ
* TX組み立て：プロトコルと UI の制限を検査し、メッセージを符号化して未署名Txを作る。
  使う UTXO はノード（gettxout）で金額と持ち主を確かめる（クライアントの申告を信じない）
* スレッド作成の結果：作成Tx の txid から、スレッドになったか・無効だったかを返す
* 未承認の予告：mempool にある THREAD_CREATE と THREAD_POST の、確定している情報（txid・投稿者・本文など）。
  裏のスレッドが定期的に mempool を読み（PendingStatus）、リクエストはその結果を読むだけ
* 手数料率：次のブロックで要求される値（仕様 1.1）を /info に載せ、TX組み立てに使う。broadcast でも確かめる。
  直近のエポックの決定の履歴（/feerates）も返す
* broadcast：4段階の検査（と手数料率の検査）のあと sendrawtransaction。拒否されても、同じ Tx がノードにあれば成功として返す
HTTP のエラーは ApiError(status, detail) で表し、webapi.py が {"detail": ...} に変換する。
"""
import hashlib
import logging
from decimal import Decimal, InvalidOperation
import re
import sqlite3
import struct
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Annotated, Callable, Iterable, Literal, Mapping, Optional, Sequence, Union
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from address import Address, ScriptSig
from database import MAX_POSTS_PER_THREAD, Database
from emoji_checker import is_single_emoji
from lib import encode_compact_size, sha256d
from network import Network
from protocol import (AUTHOR_KINDS, FEE_APPLY_DELAY, FEE_DOWN_VBYTES, FEE_EPOCH_BLOCKS, FEE_UP_VBYTES,
                      HEADER_SIZE, MAX_BODY_SIZE, MAX_THREADS_PER_BLOCK, MAXIMUM_FEE_BY_KB, POST_DELAY_K,
                      PROTO_VER, TITLE_MAX, MessageType, decode_text, fee_by_kb_at, last_fee_decision_height,
                      make_thread_id, next_fee_by_kb, read_data_stream, thread_height)
from transaction import (MINIMUM_AMOUNT, MINIMUM_FEE_BY_KB, InsufficientFundsError,
                         build_unsigned_tx, decode_binary_tx)
from txobj import Txid

# ---- 定数 ---------------------------------------------------------------------

MAX_DATA_SIZE = HEADER_SIZE + MAX_BODY_SIZE     # 368（プロトコル上のデータ長の上限）
POST_TEXT_MAX_BYTES = 340                       # UI：レス本文の上限
TITLE_MAX_CHARS = 30                            # UI：title は30文字かつ96バイト以内
NAME_MAX_CHARS = 15                             # UI：name は15文字かつ48バイト以内
NAME_MAX_BYTES = 48
TAGS_MAX = 5
MAX_UTXOS = 50
MAX_SIGNED_TX_BYTES = 10_000
MAX_POS = 2 ** 63 - 1                           # pos（SQLite の INTEGER の上限）
MAX_WAT = 10_512_000_000_000_000                # 金額の上限（Monacoin の発行上限 105,120,000 MONA）
COIN = 100_000_000
SYNC_TOLERANCE = 1          # 同期済みとみなす遅れ（ブロック）。新しいブロックの直後は indexer が少し遅れるため
NODE_POLL_SECONDS = 3.0     # 裏のスレッドがノードの末尾（getblockchaininfo）を確かめる間隔
NODE_STALE_SECONDS = 60.0   # 最後の確認からこれより経っていれば、ノードの状態は不明（unknown）とする。
                            # RPC の時間切れ（jsonrpc.py の 30秒）＋間隔より長くする（RPC が遅いだけで unknown にしない）
NODE_FIRST_WAIT_SECONDS = 3.0   # 起動時に最初の確認を待つ上限（ノードが応答しなくても起動は止めない）
PENDING_POLL_SECONDS = 5.0      # 裏のスレッドが mempool（getrawmempool）を読む間隔
PENDING_NEW_PER_POLL = 100      # 1回の確認で新しく調べる Tx の上限（mempool が溢れていても RPC を打ちすぎない。残りは次回）
PENDING_MAX_ITEMS = 100         # /pending が返す件数の上限（スレッド・レスそれぞれ。新しいものを残す）

log = logging.getLogger(__name__)

THREAD_META_KEYS = ("description", "tags")
PROFILE_KEYS = ("name", "bio", "icon", "url1", "url2")

_CONTROL = re.compile("[\x00-\x09\x0b-\x1f\x7f]")                 # U+000A 以外の制御文字
_URL_FORBIDDEN = re.compile("[\\s\x00-\x1f\x7f\"'<>`\\\\]")        # 空白・制御文字・HTML/JS で危ない記号
_HEX32 = re.compile("^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ApiConfig:
    """起動時に1回だけ決まる設定"""
    network: Network
    magic: int
    confirmations: int = 0      # indexer と同じ BBS_CONFIRMATIONS（ノードの末尾から何ブロック手前までを処理するか）


class ApiError(Exception):
    """HTTP エラー。webapi.py が status と {"detail": detail} のレスポンスにする"""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


ThreadState = Literal["waiting", "open", "full"]
SyncState = Literal["synced", "syncing", "node_syncing", "unknown"]

# ノードの RPC（jsonrpc.rpc と同じ形）。失敗は RuntimeError（ノードがエラーを返した）か OSError（接続できない）
RpcFunc = Callable[[str, list[object]], object]
_RPC_ERRORS = (RuntimeError, OSError, ValueError, KeyError, TypeError)


# ---- 入力の型 -------------------------------------------------------------------

def _validate_p2pkh_address(s: str) -> str:
    try:
        addr = Address.from_string(s)
    except ValueError as e:
        raise ValueError(f"アドレスとして不正です（ネットワーク違いを含む）: {e}") from None
    if addr.kind != "p2pkh":
        raise ValueError("投稿に使えるのは P2PKH のアドレスだけです")
    return s


def _lower(s: str) -> str:
    return s.lower()


Wat = Annotated[int, Field(ge=0)]
Pos = Annotated[int, Field(ge=0)]
# 入力は上限も付ける（SQLite の INTEGER や 8bytes の金額に収まらない値で 500 にしない）
WatIn = Annotated[int, Field(ge=0, le=MAX_WAT)]
PosIn = Annotated[int, Field(ge=0, le=MAX_POS)]
ThreadId = Annotated[int, Field(ge=0, le=0xFFFFFFFF)]
Hex32 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Stxid = Annotated[str, Field(pattern=r"^[0-9a-f]{8}$")]
# 入力は大文字も受け付けて小文字にそろえる
Hex32In = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$"), AfterValidator(_lower)]
StxidIn = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{8}$"), AfterValidator(_lower)]
P2pkhAddressIn = Annotated[str, AfterValidator(_validate_p2pkh_address)]


# ---- レスポンスのモデル ------------------------------------------------------------

class AuthorInfo(BaseModel):
    name: Optional[str] = Field(description="未設定・削除済みなら null（デフォルト名はクライアントで補う）")
    color: str = Field(description="名前の後ろの●の色 #rrggbb")


AuthorMap = dict[str, AuthorInfo]       # key: address


class NodeInfo(BaseModel):
    height: int = Field(description="ノードの末尾の高さ")
    blockhash: Hex32
    initial_block_download: bool = Field(description="ノード自体が初回同期中")


class FeeInfo(BaseModel):
    """手数料率の調整（仕様 1.1）の現在の状態。height は /info の height（indexer の末尾）"""
    fee_by_kb: Wat = Field(description="次のブロック（height + 1）で要求される手数料率（wat/kB）。TX組み立てに使う")
    next_fee_by_kb: Wat = Field(
        description="次に適用される手数料率。next_fee_fixed が false なら、現在の窓の使用量のまま決まった場合の予想")
    next_fee_fixed: bool = Field(description="true：決定済み（適用待ち）／ false：まだ決定前の予想")
    next_fee_from: int = Field(description="next_fee_by_kb が適用される最初のブロックの高さ")
    next_fee_in: int = Field(description="現在の fee_by_kb が続く残りのブロック数（= next_fee_from − (height + 1)）")
    epoch_end: int = Field(description="次の決定ブロックの高さ（N の倍数）")
    epoch_used_vsize: int = Field(
        description="現在の窓（ひとつ前の決定ブロックの次から height まで）で有効になった掲示板 Tx の vsize の合計")
    up_vbytes: int = Field(description="窓の使用量がこれを超えると上がる（超過が大きいほど大きく上がる。混雑度の目安は epoch_used_vsize ÷ up_vbytes）")
    down_vbytes: int = Field(description="窓の使用量がこれを下回ると下がる（下回りが大きいほど大きく下がる）")
    max_fee_by_kb: Wat = Field(description="手数料率の上限（下限は min_fee_by_kb）")


class FeeEpoch(BaseModel):
    """手数料率の決定1件（仕様 1.1）。height は決定ブロック S（窓は S − N + 1 から S まで）"""
    height: int = Field(description="決定ブロック S の高さ（N の倍数）")
    fixed: bool = Field(description="true：決定済み／ false：窓の途中（used_vsize と fee_by_kb はいまの使用量のまま決まった場合の予想）")
    used_vsize: int = Field(description="窓で有効になった掲示板 Tx の vsize の合計（fixed が false なら途中の値）")
    prev_fee_by_kb: Wat = Field(description="ひとつ前の決定値（R(S − N)）。最古の決定なら下限")
    fee_by_kb: Wat = Field(description="決定値 R(S)（wat/kB）")
    effective_from: int = Field(description="fee_by_kb が適用される最初の高さ（S + L）")
    effective_to: int = Field(description="fee_by_kb が適用される最後の高さ（S + N + L − 1）")


class FeeRatesResponse(BaseModel):
    epochs: list[FeeEpoch] = Field(
        description="height の降順。before_height を指定しなければ、先頭は窓の途中の予想（fixed = false）")


class InfoResponse(BaseModel):
    network: Literal["main", "test"]
    magic: str = Field(description="16進4桁（dede / de01 など）")
    height: Optional[int] = Field(description="indexer が処理した最後のブロック。まだ1つも処理していなければ null")
    blockhash: Optional[Hex32]
    node: Optional[NodeInfo] = Field(description="ノードの末尾。ノードに接続できなければ null")
    behind: Optional[int] = Field(
        description="indexer の遅れ = max(0, node.height − confirmations − height)。どちらかが不明なら null")
    sync: SyncState = Field(
        description="synced：同期済み（TX組み立てができる）／ syncing：indexer が追いついていない・reorg の処理待ち／"
                    "node_syncing：ノード自体が初回同期中／ unknown：ノードに接続できない")
    pending_rev: int = Field(
        0, description="未承認の予告（/pending）の版。内容が変わるたびに増える。変わったときだけ /pending を読み直す")
    k: int
    max_posts: int
    dust: Wat
    min_fee_by_kb: Wat = Field(description="手数料率の下限（wat/kB）。いま要求される値は fee.fee_by_kb")
    fee: Optional[FeeInfo] = Field(
        description="手数料率の状態（仕様 1.1）。indexer がまだ1ブロックも処理していなければ null")


class ThreadSummary(BaseModel):
    thread_id: int
    title: str
    description: str = Field(description="必須 key なので常に存在する（空文字もあり得る）")
    created_at: int
    last_pos: Pos = Field(description="次のページの before_pos に渡す")
    post_count: int
    tip_total: Wat
    fee_total: Wat = Field(description="post と tip の fee の合計")


class ThreadsResponse(BaseModel):
    threads: list[ThreadSummary] = Field(description="last_pos の降順")


class ThreadDetail(ThreadSummary):
    txid: Hex32
    author: str
    meta: dict[str, str] = Field(description="description 以外の key。空文字（削除）は除外")
    state: ThreadState
    postable_height: int = Field(description="(thread_id >> 6) + K。この高さ以降のレスが有効")
    authors: AuthorMap


class Post(BaseModel):
    no: int
    pos: Pos
    txid: Hex32
    stxid: Stxid
    author: str
    body: str
    fee: Wat
    tip_total: Wat
    timestamp: int


class PostsResponse(BaseModel):
    posts: list[Post] = Field(description="常に昇順")
    authors: AuthorMap


class PostResponse(BaseModel):
    post: Post
    authors: AuthorMap


class UserResponse(BaseModel):
    address: str
    color: str
    profile: dict[str, str] = Field(description="空文字（削除）は除外")
    tip_sent_total: Wat
    tip_received_total: Wat


class TipHistoryItem(BaseModel):
    pos: Pos
    txid: Hex32
    direction: Literal["sent", "received"]
    counterparty: str = Field(description="sent なら受け取り主、received なら投げ主")
    amount: Wat
    thread_id: int
    thread_title: str
    target_stxid: Stxid
    comment: str = Field(description="UI では表示しない")
    timestamp: int


class TipsResponse(BaseModel):
    tips: list[TipHistoryItem] = Field(description="pos の降順")
    authors: AuthorMap


# ---- TX組み立てのモデル -------------------------------------------------------------

class Utxo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    txid: Hex32In
    vout: int = Field(ge=0, le=0xFFFFFFFF)
    value: WatIn = Field(description="クライアントの申告。組み立てに使うものはノード（gettxout）で確かめる")


class BuildRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    address: P2pkhAddressIn = Field(description="投稿者＝お釣り先。P2PKH のみ")
    utxos: list[Utxo] = Field(min_length=1, max_length=MAX_UTXOS,
                              description="使ってよい UTXO の候補（すべて address のもの）。選ぶのはサーバー")

    @field_validator("utxos")
    @classmethod
    def _no_duplicate_outpoints(cls, v: list[Utxo]) -> list[Utxo]:
        if len({(u.txid, u.vout) for u in v}) != len(v):
            raise ValueError("同じ UTXO が重複しています")
        return v


class ThreadCreateRequest(BuildRequest):
    title: str
    description: str


class ThreadMetaRequest(BuildRequest):
    thread_id: ThreadId
    meta: dict[str, str] = Field(min_length=1, description="空文字は削除")


class ThreadPostRequest(BuildRequest):
    thread_id: ThreadId
    body: str


class ThreadTippingRequest(BuildRequest):
    thread_id: ThreadId
    target_stxid: StxidIn
    target_txid: Hex32In = Field(description="投げ銭の対象のレスの txid（表示順）。同じ stxid の別のレスと取り違えないため")
    amount: WatIn = Field(description=f"dust（{MINIMUM_AMOUNT} wat）以上")


class ProfileMetaRequest(BuildRequest):
    profile: dict[str, str] = Field(min_length=1, description="空文字は削除")


class BuildResponse(BaseModel):
    unsigned_tx: str = Field(description="未署名Tx の hex。そのまま Mpurse に渡す")
    data_size: int
    fee: Wat
    dust_total: Wat = Field(description="データ出力に載せる額（実質の消費）")
    tip_amount: Wat = Field(description="投げ銭以外は 0")
    total_cost: Wat = Field(description="fee + dust_total + tip_amount")
    change: Wat = Field(description="お釣り。0 ならお釣りの出力が無い（端数は fee に含まれる）")
    inputs_used: int
    fee_by_kb: Wat = Field(description="組み立てに使った手数料率（wat/kB）")


class BroadcastRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    signed_tx: str = Field(pattern=r"^(?:[0-9a-fA-F]{2})+$", max_length=MAX_SIGNED_TX_BYTES * 2)


class BroadcastResponse(BaseModel):
    txid: Hex32


class PendingThread(BaseModel):
    txid: Hex32
    author: str
    title: str
    description: str
    first_seen: int = Field(description="ノードが受け取った時刻（UNIX 秒）。表示の並べ替え用で、チェーン順ではない")


class PendingPost(BaseModel):
    txid: Hex32
    thread_id: int
    author: str
    body: str
    first_seen: int = Field(description="ノードが受け取った時刻（UNIX 秒）。表示の並べ替え用で、チェーン順ではない")


class PendingResponse(BaseModel):
    available: bool = Field(description="false：ノードの mempool を確かめられていない（一覧は空）")
    rev: int = Field(description="/info の pending_rev と同じ版")
    threads: list[PendingThread] = Field(description="未承認の THREAD_CREATE。first_seen の昇順")
    posts: list[PendingPost] = Field(description="未承認の THREAD_POST（書き込める確定済みのスレッドへのもの）。first_seen の昇順")
    authors: AuthorMap


ThreadCreateState = Literal["created", "pending", "block_full", "invalid", "unknown"]


class ThreadCreateStatus(BaseModel):
    txid: Hex32
    status: ThreadCreateState = Field(
        description="created：スレッドになった／ pending：まだ indexer が処理していない（未承認を含む）／"
                    "block_full：同じブロックで先に作成されたスレッドが上限（64件）に達していて無効／"
                    "invalid：ブロックに取り込まれたが、それ以外の理由で無効／ unknown：ノードにこの Tx が無い")
    thread_id: Optional[int] = Field(description="created のときだけ")
    height: Optional[int] = Field(description="取り込まれたブロックの高さ。未承認・不明なら null")


# ---- 表記の変換 -----------------------------------------------------------------

def color_of(script: bytes) -> str:
    """●の色：scriptPubKey の SHA-256 の先頭3バイト"""
    return "#" + hashlib.sha256(bytes(script)).digest()[:3].hex()


def address_of(script: bytes) -> str:
    return Address(bytes(script)).encode()


def txid_hex(txid: bytes) -> str:
    """DB の txid（内部順）を表示順の hex に"""
    return Txid(bytes(txid)).hex()


def _parse_address_param(s: str) -> Address:
    """パスのアドレス（/user/{address}）。投稿者になれる形式（P2PKH / P2SH / P2WPKH、仕様 第1章）だけを受け付ける。
    P2WSH は Address としては読めるが、投稿者にも投げ銭の受取人にもなれないので不正なアドレスとして扱う（422）"""
    try:
        addr = Address.from_string(s)
    except ValueError:
        raise ApiError(422, "アドレスとして不正です（ネットワーク違いを含む）") from None
    if addr.kind not in AUTHOR_KINDS:
        raise ApiError(422, "投稿者になれない形式のアドレスです（使えるのは P2PKH / P2SH / P2WPKH）")
    return addr


def _latest_height(db: Database) -> int:
    latest = db.get_latest_block()
    if latest is None:
        raise ApiError(503, "indexer がまだ1ブロックも処理していません")
    return int(latest["height"])


def _authors(db: Database, scripts: Iterable[bytes]) -> AuthorMap:
    uniq = list(dict.fromkeys(bytes(s) for s in scripts))
    names = db.get_profile_values(uniq, ["name"])
    return {address_of(s): AuthorInfo(name=names.get(s, {}).get("name") or None, color=color_of(s))
            for s in uniq}


def postable_height(thread_id: int) -> int:
    """このスレッドへのレスが有効になる最初の高さ（作成ブロックの高さ ＋ K）"""
    return thread_height(thread_id) + POST_DELAY_K


def thread_state(thread_id: int, post_count: int, latest_height: int) -> ThreadState:
    """書き込みの可否。Tx が取り込まれるのは最新 height + 1 以降なので、その高さで判定する"""
    if post_count >= MAX_POSTS_PER_THREAD:
        return "full"
    if latest_height + 1 < postable_height(thread_id):
        return "waiting"
    return "open"


def _summary(row: sqlite3.Row) -> ThreadSummary:
    return ThreadSummary(
        thread_id=row["thread_id"], title=row["title"], description=row["description"] or "",
        created_at=row["timestamp"], last_pos=row["last_pos"], post_count=row["post_count"],
        tip_total=row["tip_total"], fee_total=row["fee_total"])


def _post(row: sqlite3.Row) -> Post:
    return Post(
        no=row["no"], pos=row["pos"], txid=txid_hex(row["txid"]),
        stxid=str(row["stxid_hex"]).lower(), author=address_of(row["author"]),
        body=row["body"], fee=row["fee"], tip_total=row["tip_total"], timestamp=row["timestamp"])


# ---- ノードの末尾と同期の状態 --------------------------------------------------------

@dataclass(frozen=True)
class NodeTip:
    height: int
    blockhash: str              # 表示順の hex
    initial_block_download: bool


def _parse_tip(info: object) -> NodeTip:
    """getblockchaininfo の結果。形が違えば TypeError / ValueError"""
    if not isinstance(info, dict):
        raise TypeError(f"getblockchaininfo: object ではありません: {info!r}")
    height, bh, ibd = info.get("blocks"), info.get("bestblockhash"), info.get("initialblockdownload", False)
    if isinstance(height, bool) or not isinstance(height, int) or height < 0:
        raise TypeError(f"getblockchaininfo.blocks: {height!r}")
    if not isinstance(bh, str) or not _HEX32.match(bh):
        raise ValueError(f"getblockchaininfo.bestblockhash: {bh!r}")
    if not isinstance(ibd, bool):
        raise TypeError(f"getblockchaininfo.initialblockdownload: {ibd!r}")
    return NodeTip(height, bh, ibd)


@dataclass(frozen=True)
class NodeSnapshot:
    """ある時点のノードの状態。tip が None なら不明（接続できない・まだ確かめていない・古すぎる）。
    hashes は末尾から何ブロックか手前までの、高さ → ブロックハッシュ（末尾を含む。引けなかった高さは無い）"""
    tip: Optional[NodeTip]
    hashes: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({}))

    def hash_at(self, height: int) -> Optional[str]:
        """高さ height のブロックハッシュ。範囲外・引けなかった・不明なら None"""
        if self.tip is None:
            return None
        return self.hashes.get(height)


_UNKNOWN = NodeSnapshot(None)


class _Poller:
    """refresh() を裏のスレッドで interval 秒ごとに呼ぶ（NodeStatus と PendingStatus の共通部分）。
    サブクラスは refresh() を実装し、確認を終えたら self._polled.set() する"""

    _what = "状態"      # ログに出す名前

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._thread: Optional[threading.Thread] = None
        self._stop: Optional[threading.Event] = None
        self._polled = threading.Event()        # 1回以上確かめた

    def refresh(self) -> None:
        raise NotImplementedError

    @property
    def running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def start(self, first_wait: float = NODE_FIRST_WAIT_SECONDS) -> None:
        """裏のスレッドを始め、最初の確認を first_wait 秒まで待つ（ノードが応答しなくても起動は止めない）"""
        if self._thread is not None:
            return
        stop = threading.Event()
        self._stop = stop
        self._thread = threading.Thread(target=self._run, args=(stop,), name=type(self).__name__, daemon=True)
        self._thread.start()
        if first_wait > 0:
            self._polled.wait(first_wait)

    def stop(self, timeout: float = 5.0) -> None:
        """裏のスレッドを止める。RPC の途中なら timeout 秒まで待つ（daemon なので、待ちきれなくても終了は妨げない）"""
        thread, stop = self._thread, self._stop
        self._thread, self._stop = None, None
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout)

    def _run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.refresh()
            except Exception:       # 想定外の例外（バグ）でもスレッドを止めない。古くなれば不明の扱いになる
                log.exception("%sの確認に失敗しました", self._what)
            stop.wait(self._interval)


class NodeStatus(_Poller):
    """ノードの末尾を裏のスレッドで定期的に確かめ、最後の結果（NodeSnapshot）を持つ。
    /info と TX組み立ては snapshot() を読むだけで、RPC を待たない（ノードが一時的に重くても遅くならない）。

    * interval 秒ごとに getblockchaininfo を1回呼ぶ。末尾のハッシュが変わったときだけ、末尾から depth ブロック
      手前までの getblockhash を引き直す（indexer の末尾のハッシュと比べるため。depth = confirmations + 許容幅）
    * RPC が失敗したら不明（tip = None）。時間がかかっているだけなら、終わるまで前の結果を使う
      （RPC の時間切れは短くしない。ノードはときどき重くなるが、ほとんどはそのまま正常に終わるため）
    * 最後の確認から stale_after 秒を過ぎたら不明とする（裏のスレッドが止まったときの保険）
    * start() / stop() は webapi.py の lifespan（起動と終了）で呼ぶ。テストでは refresh() を直接呼んでもよい"""

    _what = "ノードの状態"

    def __init__(self, rpc: RpcFunc, depth: int = SYNC_TOLERANCE, interval: float = NODE_POLL_SECONDS,
                 stale_after: float = NODE_STALE_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if depth < 0:
            raise ValueError(f"depth must be >= 0: {depth}")
        super().__init__(interval)
        self._rpc = rpc
        self._depth = depth
        self._stale_after = stale_after
        self._clock = clock
        self._lock = threading.Lock()           # _snap と _at を守る
        self._poll_lock = threading.Lock()      # refresh() を同時に走らせない
        self._snap: Optional[NodeSnapshot] = None
        self._at: Optional[float] = None        # 最後に確認を終えた時刻

    # ---- 読み取り（RPC を呼ばない） ----

    def snapshot(self) -> NodeSnapshot:
        with self._lock:
            snap, at = self._snap, self._at
        if snap is None or at is None or self._clock() - at > self._stale_after:
            return _UNKNOWN
        return snap

    def tip(self) -> Optional[NodeTip]:
        return self.snapshot().tip

    def hash_at(self, height: int) -> Optional[str]:
        return self.snapshot().hash_at(height)

    # ---- 確認 ----

    def refresh(self) -> None:
        """ノードに問い合わせて、スナップショットを入れ替える"""
        with self._poll_lock:
            with self._lock:
                prev = self._snap
            snap = self._poll(prev)
            with self._lock:
                self._snap, self._at = snap, self._clock()
            self._polled.set()

    def _poll(self, prev: Optional[NodeSnapshot]) -> NodeSnapshot:
        try:
            tip = _parse_tip(self._rpc("getblockchaininfo", []))
        except _RPC_ERRORS:
            return _UNKNOWN
        # 末尾が同じなら、その下のチェーンも同じ。引けた分は使い回し、引けなかった高さだけ引き直す
        same = prev is not None and prev.tip is not None and prev.tip.blockhash == tip.blockhash
        hashes: dict[int, str] = dict(prev.hashes) if same and prev is not None else {}
        hashes[tip.height] = tip.blockhash
        for h in range(max(0, tip.height - self._depth), tip.height):
            if h in hashes:
                continue
            try:
                v = self._rpc("getblockhash", [h])
            except _RPC_ERRORS:
                continue
            if isinstance(v, str) and _HEX32.match(v):
                hashes[h] = v
        return NodeSnapshot(tip, MappingProxyType(hashes))


# ---- 未承認の予告（mempool） -------------------------------------------------------
# 予告は表示のためのもので、厳密さは求めない（ブロックに入っても無効になりうるし、
# mempool から消えたあと indexer が処理するまでの数秒は、どちらにも出ないことがある）

@dataclass(frozen=True)
class PendingThreadTx:
    txid: str                   # 表示順の hex
    author: bytes               # scriptPubKey
    first_seen: int
    title: str
    description: str


@dataclass(frozen=True)
class PendingPostTx:
    txid: str
    author: bytes
    first_seen: int
    thread_id: int
    body: str


PendingTx = Union[PendingThreadTx, PendingPostTx]


@dataclass(frozen=True)
class PendingSnapshot:
    """ある時点の mempool の予告。available が False なら不明（ノードに接続できない・まだ確かめていない・古すぎる）"""
    available: bool
    rev: int
    items: tuple[PendingTx, ...] = ()


class _NotOurs(Exception):
    """この掲示板の予告に出す Tx ではない（形が違う・別の種別・無効と分かる）。結果を覚えて、二度と調べない"""


def _script_of_output(tx: object, n: object) -> bytes:
    """getrawtransaction（verbose）の応答から、vout n の scriptPubKey"""
    if not isinstance(tx, dict) or not isinstance(tx.get("vout"), list):
        raise _NotOurs("getrawtransaction の応答の形が不正です")
    for o in tx["vout"]:
        if isinstance(o, dict) and o.get("n") == n:
            spk = o.get("scriptPubKey")
            if isinstance(spk, dict) and isinstance(spk.get("hex"), str):
                return bytes.fromhex(spk["hex"])
    raise _NotOurs(f"vout {n!r} がありません")


def _parse_pending(rpc: RpcFunc, magic: int, txid: str, first_seen: int) -> PendingTx:
    """mempool の Tx 1件を予告にする。予告に出さないものは _NotOurs。
    RPC が一時的に失敗したら RuntimeError / OSError（覚えずに次の確認で調べ直す）。
    検査は Tx だけで分かるもの（データストリーム・種別・本文・投稿者の形式）に限る。
    スレッドの存在・K・1000件はリクエストのときに DB で確かめる（pending_response）"""
    tx = rpc("getrawtransaction", [txid, True])
    if not isinstance(tx, dict) or not isinstance(tx.get("vout"), list) or not isinstance(tx.get("vin"), list):
        raise _NotOurs("getrawtransaction の応答の形が不正です")
    try:
        scripts = [_script_of_output(tx, i) for i in range(len(tx["vout"]))]
    except ValueError:
        raise _NotOurs("scriptPubKey が16進ではありません") from None
    stream = read_data_stream(scripts, magic)
    if stream is None or stream[0].proto_ver != PROTO_VER:
        raise _NotOurs("この掲示板の Tx ではありません")
    mtype, body = stream[0].message_type, stream[1]
    # 本文の検査（RPC をもう1回打つ投稿者の確認より先に、安い検査を済ませる）
    if mtype == MessageType.THREAD_CREATE:
        text = decode_text(body[0], body[1:]) if body else None
        if text is None or "\n" not in text:
            raise _NotOurs("THREAD_CREATE が無効です")
        title, description = text.split("\n", 1)
        if not 1 <= len(title.encode()) <= TITLE_MAX:
            raise _NotOurs("title が無効です")
    elif mtype == MessageType.THREAD_POST:
        if len(body) < 5:
            raise _NotOurs("THREAD_POST が短すぎます")
        text = decode_text(body[4], body[5:])
        if not text:
            raise _NotOurs("THREAD_POST の本文が無効です")
    else:
        raise _NotOurs("予告に出さない種別です")
    author = _pending_author(rpc, tx["vin"])
    if mtype == MessageType.THREAD_CREATE:
        return PendingThreadTx(txid, author, first_seen, title, description)
    return PendingPostTx(txid, author, first_seen, int.from_bytes(body[:4], "big"), text)


def _pending_author(rpc: RpcFunc, vin: list[object]) -> bytes:
    """投稿者 = vin[0] の前Tx の出力の scriptPubKey（ノードは txindex=1。前Tx が mempool にあっても引ける）"""
    vin0 = vin[0] if vin else None
    if not isinstance(vin0, dict) or not isinstance(vin0.get("txid"), str) or "vout" not in vin0:
        raise _NotOurs("vin[0] がありません（coinbase など）")
    parent = rpc("getrawtransaction", [vin0["txid"], True])
    try:
        author = Address(_script_of_output(parent, vin0["vout"]))
    except ValueError:
        raise _NotOurs("投稿者になれない形式です") from None
    if author.kind not in AUTHOR_KINDS:
        raise _NotOurs("投稿者になれない形式です")
    return bytes(author)


def _parse_mempool(v: object) -> dict[str, int]:
    """getrawmempool（verbose）の応答から txid → 受け取った時刻。形が違えば TypeError / ValueError"""
    if not isinstance(v, dict):
        raise TypeError(f"getrawmempool: object ではありません: {type(v).__name__}")
    out: dict[str, int] = {}
    for txid, entry in v.items():
        if not isinstance(txid, str) or not _HEX32.match(txid):
            raise ValueError(f"getrawmempool: txid が不正です: {txid!r}")
        t = entry.get("time") if isinstance(entry, dict) else None
        out[txid] = t if isinstance(t, int) and not isinstance(t, bool) else 0
    return out


class PendingStatus(_Poller):
    """mempool の THREAD_CREATE と THREAD_POST を、裏のスレッドで定期的に読んで予告として持つ。
    /pending と /info（pending_rev）は snapshot() を読むだけで、RPC を待たない。

    * interval 秒ごとに getrawmempool（verbose）を1回呼ぶ。初めて見た Tx だけ getrawtransaction で調べる
      （掲示板の Tx なら、投稿者を知るために前Tx も引く）。調べた結果は、その Tx が mempool にある間は覚えておく
    * 1回に調べる新しい Tx は new_per_poll 件まで（残りは次の確認で）
    * 予告の中身が変わるたびに rev を増やす（クライアントは /info の pending_rev で変化を知る）
    * getrawmempool が失敗したら不明（available = False）。最後の確認から stale_after 秒を過ぎても不明"""

    _what = "mempool"

    def __init__(self, rpc: RpcFunc, magic: int, interval: float = PENDING_POLL_SECONDS,
                 new_per_poll: int = PENDING_NEW_PER_POLL, stale_after: float = NODE_STALE_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(interval)
        self._rpc = rpc
        self._magic = magic
        self._new_per_poll = new_per_poll
        self._stale_after = stale_after
        self._clock = clock
        self._lock = threading.Lock()           # _snap と _at を守る
        self._poll_lock = threading.Lock()      # refresh() を同時に走らせない
        self._snap = PendingSnapshot(False, 0)
        self._at: Optional[float] = None
        self._seen: dict[str, Optional[PendingTx]] = {}    # 調べた Tx（None は予告に出さないもの）

    def snapshot(self) -> PendingSnapshot:
        with self._lock:
            snap, at = self._snap, self._at
        if at is None or self._clock() - at > self._stale_after:
            return PendingSnapshot(False, snap.rev)
        return snap

    def refresh(self) -> None:
        with self._poll_lock:
            try:
                pool = _parse_mempool(self._rpc("getrawmempool", [True]))
            except _RPC_ERRORS:
                self._publish(False, ())
                return
            # mempool から消えた Tx は忘れる
            self._seen = {t: v for t, v in self._seen.items() if t in pool}
            fresh = sorted((t for t in pool if t not in self._seen), key=lambda t: (pool[t], t))
            for txid in fresh[:self._new_per_poll]:
                try:
                    self._seen[txid] = _parse_pending(self._rpc, self._magic, txid, pool[txid])
                except _NotOurs:
                    self._seen[txid] = None
                except _RPC_ERRORS:
                    continue        # mempool から消えた直後など。次の確認で調べ直す
            items = tuple(sorted((v for v in self._seen.values() if v is not None),
                                 key=lambda v: (v.first_seen, v.txid)))
            self._publish(True, items)

    def _publish(self, available: bool, items: tuple[PendingTx, ...]) -> None:
        with self._lock:
            prev = self._snap
            changed = available != prev.available or items != prev.items
            self._snap = PendingSnapshot(available, prev.rev + 1 if changed else prev.rev, items)
            self._at = self._clock()
        self._polled.set()


@dataclass(frozen=True)
class SyncStatus:
    height: Optional[int]
    blockhash: Optional[str]
    node: Optional[NodeTip]
    behind: Optional[int]
    sync: SyncState


def sync_status(db: Database, cfg: ApiConfig, node: NodeStatus) -> SyncStatus:
    """indexer の末尾（DB）とノードの末尾を比べる。
    * unknown      ：ノードに接続できない
    * node_syncing ：ノード自体が初回同期中
    * syncing      ：indexer がまだ1ブロックも処理していない、遅れが SYNC_TOLERANCE を超えている、
                     または indexer の末尾のブロックがノードのチェーンに無い（reorg の処理待ち）
    * synced       ：それ以外
    ノードの値は1つのスナップショットから取る（末尾とハッシュが別の時点にならないように）。
    indexer がスナップショットより先に進んでいる（最長3秒）ときは、ノードの末尾の高さで比べる
    （DB にはその高さのブロックもあるので、同じチェーンかを確かめられる）"""
    latest = db.get_latest_block()
    height = int(latest["height"]) if latest is not None else None
    blockhash = bytes(latest["blockhash"]).hex() if latest is not None else None   # RPC 表記のバイト列
    snap = node.snapshot()
    tip = snap.tip
    if tip is None:
        return SyncStatus(height, blockhash, None, None, "unknown")
    behind = None if height is None else max(0, tip.height - cfg.confirmations - height)
    state: SyncState
    if tip.initial_block_download:
        state = "node_syncing"
    elif height is None or behind is None or behind > SYNC_TOLERANCE:
        state = "syncing"
    elif not _same_chain(db, snap, height, blockhash):
        state = "syncing"
    else:
        state = "synced"
    return SyncStatus(height, blockhash, tip, behind, state)


def _same_chain(db: Database, snap: NodeSnapshot, height: int, blockhash: Optional[str]) -> bool:
    """indexer の末尾（height, blockhash）が、ノードのチェーンに載っているか。
    indexer の方が高ければ、ノードの末尾の高さのブロックで比べる"""
    tip = snap.tip
    if tip is None:
        return False
    if height <= tip.height:
        return snap.hash_at(height) == blockhash
    if height - tip.height > SYNC_TOLERANCE:
        # ノードの方が大きく遅れている（-reindex の途中など）。ノードの UTXO や mempool も古いので組み立てない
        return False
    ours = db.get_block_hash(tip.height)
    return ours is not None and bytes(ours).hex() == tip.blockhash


def fee_info(db: Database, height: int) -> FeeInfo:
    """indexer の末尾 height の時点の手数料率の状態（仕様 1.1）"""
    nxt = height + 1
    current = fee_by_kb_at(db, nxt)
    last = last_fee_decision_height(height)
    epoch_end = last + FEE_EPOCH_BLOCKS
    used = db.sum_block_vsize(last + 1, height)
    if last + FEE_APPLY_DELAY > nxt:
        # 決定済みで、まだ適用されていない値がある
        nfrom = last + FEE_APPLY_DELAY
        nrate, fixed = fee_by_kb_at(db, nfrom), True
    else:
        # 次の決定（epoch_end）の予想。prev はいま有効な最新の決定値
        nfrom = epoch_end + FEE_APPLY_DELAY
        nrate, fixed = next_fee_by_kb(fee_by_kb_at(db, last + FEE_APPLY_DELAY), used), False
    return FeeInfo(fee_by_kb=current, next_fee_by_kb=nrate, next_fee_fixed=fixed,
                   next_fee_from=nfrom, next_fee_in=nfrom - nxt, epoch_end=epoch_end,
                   epoch_used_vsize=used, up_vbytes=FEE_UP_VBYTES, down_vbytes=FEE_DOWN_VBYTES,
                   max_fee_by_kb=MAXIMUM_FEE_BY_KB)


def _fee_epoch(height: int, fixed: bool, used: int, prev: int, rate: int) -> FeeEpoch:
    return FeeEpoch(height=height, fixed=fixed, used_vsize=used, prev_fee_by_kb=prev, fee_by_kb=rate,
                    effective_from=height + FEE_APPLY_DELAY,
                    effective_to=height + FEE_EPOCH_BLOCKS + FEE_APPLY_DELAY - 1)


def list_fee_rates(db: Database, before_height: Optional[int], limit: int) -> FeeRatesResponse:
    """直近のエポックの手数料率の決定（height の降順）。
    before_height を指定しなければ、先頭に窓の途中の予想（fixed = false）を加える（limit に含める）。
    DB に記録があるのは indexer が読み始めた後の決定だけ。最古の決定の prev_fee_by_kb は下限（仕様 1.1 起点について）"""
    latest = db.get_latest_block()
    if latest is None:
        return FeeRatesResponse(epochs=[])
    height = int(latest["height"])
    epochs: list[FeeEpoch] = []
    last = last_fee_decision_height(height)
    epoch_end = last + FEE_EPOCH_BLOCKS
    if before_height is None or epoch_end < before_height:
        used = db.sum_block_vsize(last + 1, height)
        row = db.get_fee_epoch(last)
        prev = MINIMUM_FEE_BY_KB if row is None else int(row["fee_by_kb"])
        epochs.append(_fee_epoch(epoch_end, False, used, prev, next_fee_by_kb(prev, used)))
    remaining = limit - len(epochs)
    if remaining <= 0:
        return FeeRatesResponse(epochs=epochs)
    # 1件多く読み、最後の1件の prev_fee_by_kb に使う。足りなければそれが最古の決定
    rows = db.get_fee_epochs(before_height, remaining + 1)
    for i, r in enumerate(rows[:remaining]):
        prev = int(rows[i + 1]["fee_by_kb"]) if i + 1 < len(rows) else MINIMUM_FEE_BY_KB
        epochs.append(_fee_epoch(int(r["height"]), True, int(r["used_vsize"]), prev, int(r["fee_by_kb"])))
    return FeeRatesResponse(epochs=epochs)


def build_fee_by_kb(db: Database) -> int:
    """TX組み立てに使う手数料率。次のブロックの要求値と、決定済みでまだ適用されていない値の大きい方
    （組み立ててから取り込まれるまでの間に値が上がり、無効になるのを防ぐ）"""
    height = _latest_height(db)
    fee = fee_info(db, height)
    if fee.next_fee_fixed:
        return max(fee.fee_by_kb, fee.next_fee_by_kb)
    return fee.fee_by_kb


def require_synced(st: SyncStatus) -> None:
    """TX組み立ての前に呼ぶ。同期できていなければ 503。
    indexer が遅れていると、1000件に達したスレッドへの書き込みや、消えたレスへの投げ銭が通ってしまい、手数料が無駄になる"""
    if st.sync == "synced":
        return
    if st.sync == "unknown":
        raise ApiError(503, "ノードに接続できないため、Tx を組み立てられません")
    if st.sync == "node_syncing":
        raise ApiError(503, "ノードが同期中のため、Tx を組み立てられません")
    if st.height is None:
        raise ApiError(503, "indexer が同期中のため、Tx を組み立てられません（まだ1ブロックも処理していません）")
    if st.behind is not None and st.behind > SYNC_TOLERANCE:
        raise ApiError(503, f"indexer が同期中のため、Tx を組み立てられません（あと {st.behind} ブロック）")
    if st.node is not None and st.node.height + SYNC_TOLERANCE < st.height:
        raise ApiError(503, "ノードが indexer より遅れているため、Tx を組み立てられません")
    raise ApiError(503, "indexer が reorg を処理中のため、Tx を組み立てられません")


# ---- 読み取りAPI -----------------------------------------------------------------

def get_info(db: Database, cfg: ApiConfig, node: NodeStatus,
             pending: Optional[PendingStatus] = None) -> InfoResponse:
    st = sync_status(db, cfg, node)
    pending_rev = pending.snapshot().rev if pending is not None else 0
    name: Literal["main", "test"] = "main" if cfg.network.name == "main" else "test"
    tip = st.node
    return InfoResponse(
        network=name, magic=f"{cfg.magic:04x}", height=st.height, blockhash=st.blockhash,
        node=None if tip is None else NodeInfo(height=tip.height, blockhash=tip.blockhash,
                                                initial_block_download=tip.initial_block_download),
        behind=st.behind, sync=st.sync, pending_rev=pending_rev,
        k=POST_DELAY_K, max_posts=MAX_POSTS_PER_THREAD,
        dust=MINIMUM_AMOUNT, min_fee_by_kb=MINIMUM_FEE_BY_KB,
        fee=None if st.height is None else fee_info(db, st.height))


def list_threads(db: Database, before_pos: Optional[int], limit: int) -> ThreadsResponse:
    return ThreadsResponse(threads=[_summary(r) for r in db.get_newest_threads(before_pos, limit)])


def get_thread_detail(db: Database, thread_id: int) -> ThreadDetail:
    row = db.get_thread(thread_id)
    if row is None:
        raise ApiError(404, "スレッドがありません")
    meta = {r["k"]: r["v"] for r in db.get_thread_meta(thread_id)
            if r["k"] != "description" and r["v"] != ""}
    author = bytes(row["author"])
    return ThreadDetail(
        **_summary(row).model_dump(),
        txid=txid_hex(row["txid"]), author=address_of(author), meta=meta,
        state=thread_state(thread_id, row["post_count"], _latest_height(db)),
        postable_height=postable_height(thread_id), authors=_authors(db, [author]))


def list_posts(db: Database, thread_id: int, before_pos: Optional[int],
               after_pos: Optional[int], limit: int) -> PostsResponse:
    if before_pos is not None and after_pos is not None:
        raise ApiError(422, "before_pos と after_pos は同時に指定できません")
    if not db.thread_exists(thread_id):
        raise ApiError(404, "スレッドがありません")
    rows = db.get_posts(thread_id, before_pos=before_pos, after_pos=after_pos, limit=limit)
    return PostsResponse(posts=[_post(r) for r in rows],
                         authors=_authors(db, (r["author"] for r in rows)))


def get_post(db: Database, thread_id: int, stxid: str) -> PostResponse:
    try:
        stxid_bytes = bytes.fromhex(stxid)
    except ValueError:
        raise ApiError(422, "stxid は16進8桁です") from None
    if len(stxid_bytes) != 4:
        raise ApiError(422, "stxid は16進8桁です")
    row = db.get_post_view(thread_id, stxid_bytes)
    if row is None:
        raise ApiError(404, "ポストがありません")
    return PostResponse(post=_post(row), authors=_authors(db, [row["author"]]))


def get_user(db: Database, address: str) -> UserResponse:
    addr = _parse_address_param(address)
    profile = {r["k"]: r["v"] for r in db.get_latest_profile(addr) if r["v"] != ""}
    totals = db.get_tip_totals(addr)
    return UserResponse(address=addr.encode(), color=color_of(addr), profile=profile,
                        tip_sent_total=totals.sent, tip_received_total=totals.received)


def list_user_tips(db: Database, address: str, before_pos: Optional[int],
                   limit: int) -> TipsResponse:
    addr = _parse_address_param(address)
    me = bytes(addr)
    items: list[TipHistoryItem] = []
    others: list[bytes] = []
    for r in db.get_tip_history(me, before_pos=before_pos, limit=limit):
        sent = bytes(r["author"]) == me
        other = bytes(r["target"]) if sent else bytes(r["author"])
        others.append(other)
        items.append(TipHistoryItem(
            pos=r["pos"], txid=txid_hex(r["txid"]), direction="sent" if sent else "received",
            counterparty=address_of(other), amount=r["amount"], thread_id=r["thread_id"],
            thread_title=r["thread_title"], target_stxid=bytes(r["target_stxid"]).hex(),
            comment=r["body"], timestamp=r["timestamp"]))
    return TipsResponse(tips=items, authors=_authors(db, others))


def pending_response(db: Database, pending: PendingStatus) -> PendingResponse:
    """未承認の予告。DB で次を除く（予告なので厳密さは求めない。安く分かるものだけ）：
    * すでに indexer が取り込んだもの（mempool の確認は数秒ごとなので、ブロック直後に重なることがある）
    * レスのうち、確定済みのスレッドが無い・次のブロックで書き込みが有効にならない（waiting）・1000件に達した（full）もの
    件数はそれぞれ PENDING_MAX_ITEMS まで（新しいものを残す）"""
    snap = pending.snapshot()
    latest = db.get_latest_block()
    latest_height = int(latest["height"]) if latest is not None else None
    threads: list[PendingThread] = []
    posts: list[PendingPost] = []
    states: dict[int, Optional[ThreadState]] = {}
    for it in snap.items:
        if isinstance(it, PendingThreadTx):
            if db.get_thread_by_txid(Txid.fromhex(it.txid)) is not None:
                continue
            threads.append(PendingThread(txid=it.txid, author=address_of(it.author), title=it.title,
                                         description=it.description, first_seen=it.first_seen))
            continue
        if it.thread_id not in states:
            row = db.get_thread(it.thread_id)
            states[it.thread_id] = (None if row is None or latest_height is None
                                    else thread_state(it.thread_id, row["post_count"], latest_height))
        if states[it.thread_id] != "open":
            continue
        if db.get_post_by_txid(it.thread_id, Txid.fromhex(it.txid)) is not None:
            continue
        posts.append(PendingPost(txid=it.txid, thread_id=it.thread_id, author=address_of(it.author),
                                 body=it.body, first_seen=it.first_seen))
    threads, posts = threads[-PENDING_MAX_ITEMS:], posts[-PENDING_MAX_ITEMS:]
    shown = {x.txid for x in threads} | {x.txid for x in posts}
    scripts = [it.author for it in snap.items if it.txid in shown]
    return PendingResponse(available=snap.available, rev=snap.rev, threads=threads, posts=posts,
                           authors=_authors(db, scripts))


# ---- メッセージの符号化 ------------------------------------------------------------

def encode_message(magic: int, mtype: MessageType, body: bytes) -> bytes:
    """Header（magic, message_type, proto_ver, body_size）+ body"""
    return struct.pack(">HBBH", magic, int(mtype), PROTO_VER, len(body)) + body


def encode_kv(entries: Sequence[tuple[str, str]]) -> bytes:
    """key-value blob。各エントリ = CompactSize(長さ) + key + LF + value"""
    out = bytearray()
    for k, v in entries:
        entry = k.encode() + b"\n" + v.encode()
        out += encode_compact_size(len(entry)) + entry
    return bytes(out)


def _tid4(thread_id: int) -> bytes:
    return thread_id.to_bytes(4, "big")


# ---- 入力の検査 -----------------------------------------------------------------

def _text(s: str, what: str, *, single_line: bool = False) -> bytes:
    """改行以外の制御文字を含まない文字列を UTF-8 にする。single_line なら改行も不可"""
    if _CONTROL.search(s):
        raise ApiError(400, f"{what}: 改行以外の制御文字は使えません")
    if single_line and "\n" in s:
        raise ApiError(400, f"{what}: 改行は使えません")
    try:
        return s.encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(400, f"{what}: UTF-8 にできない文字を含んでいます") from None


def is_valid_url(s: str) -> bool:
    """http(s) の URL だけを通す（javascript: など、表示で危ないものを弾く）"""
    if not s or _URL_FORBIDDEN.search(s):
        return False
    try:
        u = urlsplit(s)
        host = u.hostname
        _ = u.port                  # 不正なポートは ValueError
    except ValueError:
        return False
    return (u.scheme in ("http", "https")
            and s[:len(u.scheme) + 3].lower() == u.scheme + "://"
            and bool(host)
            and u.username is None and u.password is None)     # https://good@evil の形を弾く


def _normalize_tags(v: str) -> str:
    """カンマ区切り。前後の空白を除き、空・重複は不可、5個まで"""
    if v == "":
        return v
    tags = [t.strip() for t in v.split(",")]
    if any(t == "" for t in tags):
        raise ApiError(400, "tags: 空のタグがあります")
    if len(set(tags)) != len(tags):
        raise ApiError(400, "tags: 同じタグが重複しています")
    if len(tags) > TAGS_MAX:
        raise ApiError(400, f"tags: タグは{TAGS_MAX}個までです")
    return ",".join(tags)


def _check_keys(entries: dict[str, str], allowed: Sequence[str], what: str) -> None:
    bad = [k for k in entries if k not in allowed]
    if bad:
        raise ApiError(400, f"{what}: 使えない key です: {', '.join(bad)}（使えるのは {', '.join(allowed)}）")


def _thread_meta_entries(meta: dict[str, str]) -> list[tuple[str, str]]:
    _check_keys(meta, THREAD_META_KEYS, "meta")
    out: list[tuple[str, str]] = []
    for k, v in meta.items():
        if k == "description":
            _text(v, "description")
        elif k == "tags":
            _text(v, "tags", single_line=True)
            v = _normalize_tags(v)
        out.append((k, v))
    return out


def _profile_entries(profile: dict[str, str]) -> list[tuple[str, str]]:
    _check_keys(profile, PROFILE_KEYS, "profile")
    out: list[tuple[str, str]] = []
    for k, v in profile.items():
        if k == "name":
            b = _text(v, "name", single_line=True)
            if len(v) > NAME_MAX_CHARS or len(b) > NAME_MAX_BYTES:
                raise ApiError(400, f"name は{NAME_MAX_CHARS}文字かつ{NAME_MAX_BYTES}バイト以内です")
        elif k == "bio":
            _text(v, "bio")
        elif k == "icon":
            if v != "" and not is_single_emoji(v):
                raise ApiError(400, "icon は絵文字1個です")
        elif k in ("url1", "url2"):
            if v != "" and not is_valid_url(v):
                raise ApiError(400, f"{k} は http:// または https:// の URL です")
        out.append((k, v))
    return out


# ---- TX組み立て ------------------------------------------------------------------
# 同期の確認（require_synced）は webapi.py が build の前に行う

def _rpc_value_to_wat(value: object) -> int:
    """RPC の金額（MONA。jsonrpc.py は Decimal で返す）を wat に。形が違えば ValueError"""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float, str)):
        raise ValueError(f"金額の形が不正です: {value!r}")
    try:
        d = Decimal(str(value)) * COIN
    except InvalidOperation:
        raise ValueError(f"金額の形が不正です: {value!r}") from None
    if d != d.to_integral_value() or d < 0:
        raise ValueError(f"金額の形が不正です: {value!r}")
    return int(d)


def _verify_utxos(rpc: RpcFunc, sender: Address, utxos: Sequence[Utxo]) -> None:
    """組み立てに使う UTXO を、ノードの gettxout（mempool を含む）で確かめる。
    クライアントの申告した金額が実際より小さいと、差額がすべて手数料になる（P2PKH の署名は入力の金額を
    含まないので、署名もノードも気づかない）。使用済みの UTXO も、送信より前のここで弾ける"""
    for u in utxos:
        where = f"{u.txid}:{u.vout}"
        try:
            out = rpc("gettxout", [u.txid, u.vout, True])
        except OSError:
            raise ApiError(503, "ノードに接続できないため、UTXO を確かめられません") from None
        except _RPC_ERRORS as e:
            raise ApiError(503, f"UTXO を確かめられません（{where}）: {e}") from None
        if out is None:
            raise ApiError(409, f"UTXO {where} は使用済みか、ノードにありません。"
                                "残高を読み直してから、もう一度お試しください")
        try:
            if not isinstance(out, dict):
                raise ValueError(f"gettxout の応答が object ではありません: {out!r}")
            script = out.get("scriptPubKey")
            if not isinstance(script, dict) or not isinstance(script.get("hex"), str):
                raise ValueError("gettxout の応答に scriptPubKey.hex がありません")
            script_hex = str(script["hex"])
            value = _rpc_value_to_wat(out.get("value"))
        except ValueError as e:
            raise ApiError(503, f"UTXO を確かめられません（{where}）: {e}") from None
        if script_hex != bytes(sender).hex():
            raise ApiError(409, f"UTXO {where} は {sender.encode()} のものではありません")
        if value != u.value:
            raise ApiError(409, f"UTXO {where} の金額がノードと一致しません"
                                f"（申告 {u.value} wat、ノード {value} wat）。残高を読み直してください")


def _build(db: Database, cfg: ApiConfig, req: BuildRequest, mtype: MessageType, body: bytes, rpc: RpcFunc,
           pay: Optional[tuple[Address, int]] = None) -> BuildResponse:
    data = encode_message(cfg.magic, mtype, body)
    fee_by_kb = build_fee_by_kb(db)
    if len(data) > MAX_DATA_SIZE:
        raise ApiError(400, f"データが大きすぎます（{len(data)} > {MAX_DATA_SIZE} バイト）")
    sender = Address.from_string(req.address)
    outputs = [pay] if pay is not None else []
    # 金額の大きい順に、足りるまで入力を増やす（入力が増えるほど Tx サイズと手数料も増える）。
    # まずお釣りを作れる組み合わせを探し、どうしても足りないときだけ、お釣りを作らない
    # （端数を手数料にする）組み合わせを探す。入力を1つ足せばお釣りを作れるのに、端数を捨てないように
    cands = sorted(req.utxos, key=lambda u: u.value, reverse=True)
    inputs = [(Txid.fromhex(u.txid), u.vout, ScriptSig(bytes(sender)), u.value) for u in cands]
    for allow_no_change in (False, True):
        for n in range(1, len(inputs) + 1):
            try:
                res = build_unsigned_tx(inputs[:n], sender, data, outputs, fee_by_kb=fee_by_kb,
                                        allow_no_change=allow_no_change)
            except InsufficientFundsError:
                continue
            _verify_utxos(rpc, sender, cands[:n])
            tip_amount = pay[1] if pay is not None else 0
            return BuildResponse(
                unsigned_tx=res.binary.hex(), data_size=len(data), fee=res.fee,
                dust_total=res.dust_total, tip_amount=tip_amount,
                total_cost=res.fee + res.dust_total + tip_amount, change=res.change, inputs_used=n,
                fee_by_kb=fee_by_kb)
    raise ApiError(400, f"残高が足りません（UTXO の候補をすべて使っても、手数料に届きません。"
                        f"お釣りを作る場合の最小額は {MINIMUM_AMOUNT} wat です）")


def build_thread_create(db: Database, cfg: ApiConfig, req: ThreadCreateRequest, rpc: RpcFunc) -> BuildResponse:
    title = _text(req.title, "title", single_line=True)
    if not req.title or len(req.title) > TITLE_MAX_CHARS or len(title) > TITLE_MAX:
        raise ApiError(400, f"title は1〜{TITLE_MAX_CHARS}文字かつ{TITLE_MAX}バイト以内です")
    desc = _text(req.description, "description")
    return _build(db, cfg, req, MessageType.THREAD_CREATE, b"\x00" + title + b"\n" + desc, rpc)


def build_thread_meta(db: Database, cfg: ApiConfig, req: ThreadMetaRequest, rpc: RpcFunc) -> BuildResponse:
    entries = _thread_meta_entries(req.meta)
    thread = db.get_thread(req.thread_id)
    if thread is None:
        raise ApiError(404, "スレッドがありません")
    if bytes(thread["author"]) != bytes(Address.from_string(req.address)):
        raise ApiError(409, "スレッドの説明などを変更できるのは、スレッドの作成者だけです")
    body = _tid4(req.thread_id) + b"\x00" + encode_kv(entries)
    return _build(db, cfg, req, MessageType.THREAD_META, body, rpc)


def build_thread_post(db: Database, cfg: ApiConfig, req: ThreadPostRequest, rpc: RpcFunc) -> BuildResponse:
    text = _text(req.body, "body")
    if not 1 <= len(text) <= POST_TEXT_MAX_BYTES:
        raise ApiError(400, f"本文は1〜{POST_TEXT_MAX_BYTES}バイトです（いま {len(text)} バイト）")
    thread = db.get_thread(req.thread_id)
    if thread is None:
        raise ApiError(404, "スレッドがありません")
    state = thread_state(req.thread_id, thread["post_count"], _latest_height(db))
    if state == "waiting":
        raise ApiError(409, f"このスレッドには高さ {postable_height(req.thread_id)} から書き込めます")
    if state == "full":
        raise ApiError(409, f"このスレッドは{MAX_POSTS_PER_THREAD}件に達しました。新しいスレを建ててください")
    body = _tid4(req.thread_id) + b"\x00" + text
    return _build(db, cfg, req, MessageType.THREAD_POST, body, rpc)


def build_thread_tipping(db: Database, cfg: ApiConfig, req: ThreadTippingRequest,
                         rpc: RpcFunc) -> BuildResponse:
    if req.amount < MINIMUM_AMOUNT:
        raise ApiError(400, f"投げ銭は {MINIMUM_AMOUNT} wat 以上です")
    if not db.thread_exists(req.thread_id):
        raise ApiError(404, "スレッドがありません")
    stxid = bytes.fromhex(req.target_stxid)
    if req.target_txid[:8] != req.target_stxid:
        raise ApiError(422, "target_txid の先頭8桁が target_stxid と一致しません")
    # プロトコルの投げ銭の対象は、同じ stxid のレスのうち最古のもの（仕様 第7章）。
    # 利用者が選んだレス（target_txid）がそれと違えば、別のレス（別の投稿者かもしれない）に送ることになる
    target = db.get_post_by_stxid(req.thread_id, stxid)
    if target is None:
        raise ApiError(404, "投げ銭の対象のポストがありません")
    if txid_hex(target["txid"]) != req.target_txid:
        intended = db.get_post_by_txid(req.thread_id, Txid.fromhex(req.target_txid))
        if intended is None:
            raise ApiError(404, "投げ銭の対象のポストがありません")
        if bytes(intended["author"]) != bytes(target["author"]):
            raise ApiError(409, "同じ stxid の別の投稿者のレスが先にあるため、このレスには投げ銭できません")
        raise ApiError(409, "同じ stxid のレスが先にあるため、このレスには投げ銭できません")
    recipient = Address(bytes(target["author"]))
    if bytes(recipient) == bytes(Address.from_string(req.address)):
        raise ApiError(400, "自分のポストには投げ銭できません")
    body = _tid4(req.thread_id) + stxid + b"\x00"       # comment は UI では付けない
    return _build(db, cfg, req, MessageType.THREAD_TIPPING, body, rpc, pay=(recipient, req.amount))


def build_profile_meta(db: Database, cfg: ApiConfig, req: ProfileMetaRequest, rpc: RpcFunc) -> BuildResponse:
    body = b"\x00" + encode_kv(_profile_entries(req.profile))
    return _build(db, cfg, req, MessageType.PROFILE_META, body, rpc)


# ---- スレッド作成の結果 -------------------------------------------------------------

THREAD_CREATE_STATUS_TTL = 5.0             # DB に無かった結果を覚えておく秒数
THREAD_CREATE_STATUS_MAX_ENTRIES = 1024     # 覚えておく件数の上限（古いものから捨てる）


class ThreadCreateStatusCache:
    """GET /tx/{txid}/thread の結果のうち、DB に無かったもの（pending・unknown・invalid・block_full と 404）を
    数秒だけ覚える。同じ txid の連打で、ノードの RPC（全 RPC が1本のロックで直列）を走らせないため。
    503（ノードの障害）は覚えない。created は DB を先に見るので、覚えた結果に関係なくすぐ返る"""

    def __init__(self, ttl: float = THREAD_CREATE_STATUS_TTL,
                 max_entries: int = THREAD_CREATE_STATUS_MAX_ENTRIES,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._max = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[float, Union[ThreadCreateStatus, ApiError]]] = OrderedDict()

    def get(self, txid: str) -> Union[ThreadCreateStatus, ApiError, None]:
        now = self._clock()
        with self._lock:
            item = self._items.get(txid)
            if item is None:
                return None
            if now - item[0] > self._ttl:
                del self._items[txid]
                return None
            return item[1]

    def put(self, txid: str, value: Union[ThreadCreateStatus, ApiError]) -> None:
        now = self._clock()
        with self._lock:
            self._items[txid] = (now, value)
            self._items.move_to_end(txid)
            while len(self._items) > self._max:
                self._items.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


def get_thread_create_status(db: Database, cfg: ApiConfig, txid: str, rpc: RpcFunc,
                             cache: Optional[ThreadCreateStatusCache] = None) -> ThreadCreateStatus:
    """作成Tx の txid（表示順の hex）から、スレッドになったかを返す。
    1ブロックで有効な THREAD_CREATE は64件まで（仕様 第4章）なので、それを超えた分は無効になる。
    送ったクライアントは、自分の Tx がどちらになったかをこれで知る。
    cache を渡すと、DB に無かった結果を数秒覚え、その間は RPC を呼ばない（WEB_API.md 4.8）"""
    row = db.get_thread_by_txid(Txid.fromhex(txid))
    if row is not None:
        return ThreadCreateStatus(txid=txid, status="created", thread_id=row["thread_id"],
                                  height=row["height"])
    if cache is None:
        return _query_thread_create_status(db, cfg, txid, rpc)
    hit = cache.get(txid)
    if isinstance(hit, ApiError):
        raise ApiError(hit.status, hit.detail)
    if hit is not None:
        return hit
    try:
        result = _query_thread_create_status(db, cfg, txid, rpc)
    except ApiError as e:
        if e.status == 404:
            cache.put(txid, ApiError(e.status, e.detail))
        raise
    cache.put(txid, result)
    return result


def _query_thread_create_status(db: Database, cfg: ApiConfig, txid: str, rpc: RpcFunc) -> ThreadCreateStatus:
    """get_thread_create_status の、DB にスレッドが無かったときの処理（ノードに問い合わせる）"""
    try:
        tx = rpc("getrawtransaction", [txid, True])
    except OSError:
        raise ApiError(503, "ノードに接続できません") from None
    except RuntimeError as e:
        if _rpc_code(e) == RPC_INVALID_ADDRESS_OR_KEY:
            # ノードが知らない（mempool から消えた、まだ届いていないなど。txindex=1 なのでチェーン上なら見つかる）
            return ThreadCreateStatus(txid=txid, status="unknown", thread_id=None, height=None)
        # 起動直後（warmup）など、一時的なエラー。unknown にすると UI が「消えた」と案内してしまう
        raise ApiError(503, f"Tx を確かめられません: {_rpc_message(e)}") from None
    except _RPC_ERRORS as e:
        raise ApiError(503, f"Tx を確かめられません: {e}") from None
    if not isinstance(tx, dict) or not isinstance(tx.get("hex"), str):
        raise ApiError(503, "Tx を確かめられません（getrawtransaction の応答の形が不正です）")
    try:
        _, outputs = decode_binary_tx(bytes.fromhex(str(tx["hex"])))
    except ValueError:
        # witness を含む Tx（サイトで組み立てたものではない）
        raise ApiError(404, "この掲示板のスレッド作成の Tx ではありません") from None
    stream = read_data_stream([bytes(sc) for sc, _ in outputs], cfg.magic)
    if (stream is None or stream[0].message_type != MessageType.THREAD_CREATE
            or stream[0].proto_ver != PROTO_VER):
        # proto_ver が違うものも、この indexer はスレッドにしない（broadcast の検査・indexer と同じ）
        raise ApiError(404, "この掲示板のスレッド作成の Tx ではありません")
    blockhash = tx.get("blockhash")
    if not isinstance(blockhash, str):
        return ThreadCreateStatus(txid=txid, status="pending", thread_id=None, height=None)
    try:
        header = rpc("getblockheader", [blockhash, True])
    except OSError:
        raise ApiError(503, "ノードに接続できません") from None
    except _RPC_ERRORS as e:
        raise ApiError(503, f"ブロックを確かめられません: {e}") from None
    height = header.get("height") if isinstance(header, dict) else None
    if isinstance(height, bool) or not isinstance(height, int):
        raise ApiError(503, "ブロックを確かめられません（getblockheader の応答の形が不正です）")
    ours = db.get_block_hash(height)
    if ours is None or bytes(ours).hex() != blockhash:
        # indexer がまだそのブロックを処理していない（または reorg の処理待ち）
        return ThreadCreateStatus(txid=txid, status="pending", thread_id=None, height=height)
    first_id = make_thread_id(height, 0)
    full = db.count_threads_between(first_id, first_id + MAX_THREADS_PER_BLOCK - 1) >= MAX_THREADS_PER_BLOCK
    return ThreadCreateStatus(txid=txid, status="block_full" if full else "invalid",
                              thread_id=None, height=height)


# ---- broadcast -----------------------------------------------------------------

RPC_INVALID_ADDRESS_OR_KEY = -5     # getrawtransaction：その Tx が無い


def _rpc_code(e: RuntimeError) -> Optional[int]:
    """jsonrpc.rpc が投げる RuntimeError（RPC の error オブジェクト）のエラーコード。形が違えば None"""
    arg = e.args[0] if e.args else None
    if isinstance(arg, dict):
        code = arg.get("code")
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return None


def _rpc_message(e: RuntimeError) -> str:
    arg = e.args[0] if e.args else e
    if isinstance(arg, dict) and "message" in arg:
        return str(arg["message"])
    return str(arg)


def txid_of_raw(raw: bytes) -> str:
    """witness を含まない Tx の txid（表示順の hex）。broadcast は P2PKH の署名済み入力だけを通すので witness は無い"""
    return sha256d(raw)[::-1].hex()


def _known_to_node(rpc: RpcFunc, txid: str) -> bool:
    """ノードがこの txid の Tx を知っているか（mempool か、txindex=1 ならチェーン）。調べられなければ False"""
    try:
        v = rpc("getrawtransaction", [txid, False])
    except _RPC_ERRORS:
        return False
    return isinstance(v, str) and v != ""


def _input_total(rpc: RpcFunc, inputs: Sequence[tuple[Txid, int]]) -> Optional[int]:
    """入力の金額の合計（gettxout。mempool を含む）。1つでも引けなければ None
    （使用済み・未知の入力。ノードの判定に任せる。承認済みの同じ Tx の再送もここで None になる）"""
    total = 0
    for txid, vout in inputs:
        try:
            out = rpc("gettxout", [txid.hex(), vout, True])
            if not isinstance(out, dict):
                return None
            total += _rpc_value_to_wat(out.get("value"))
        except _RPC_ERRORS:
            return None
    return total


def check_fee_rate(db: Database, raw: bytes, inputs: Sequence[tuple[Txid, int]],
                   outputs_total: int, rpc: RpcFunc) -> None:
    """手数料率が次のブロックの要求値（仕様 1.1）以上か。足りなければ 400（indexer に無効とされる Tx を流さない）。
    入力の金額を引けなければ確かめない。vsize は Tx のバイト数（witness を含まない Tx だけを通すため）"""
    total = _input_total(rpc, inputs)
    if total is None:
        return
    latest = db.get_latest_block()
    required = fee_by_kb_at(db, int(latest["height"]) + 1) if latest is not None else MINIMUM_FEE_BY_KB
    fee = total - outputs_total
    if fee * 1000 < required * len(raw):
        actual = max(fee, 0) * 1000 // len(raw)
        raise ApiError(400, f"手数料率が足りません（この Tx は {actual} wat/kB、必要なのは {required} wat/kB）。"
                            "組み立て直してください")


def broadcast(db: Database, cfg: ApiConfig, req: BroadcastRequest, rpc: RpcFunc) -> BroadcastResponse:
    """送る前に4段階を検査する（汎用の送信中継にしない・分かりやすいエラーを返すため）。
    Tx としての正しさはノードが、メッセージの有効性は indexer が判定する。
    同期の状態は問わない（署名済みの Tx は、indexer が遅れていても送ってよい）。

    ノードが拒否しても、同じ Tx（同じ txid）がすでに mempool かチェーンにあれば、成功（同じ txid）を返す。
    承認済みの Tx の出力がすべて使われていると、ノードは「送信済み」ではなく入力の不足
    （bad-txns-inputs-missingorspent）と答える。クライアントはこれを「入力を別の Tx に使われた」と区別できず、
    組み直して再署名し、同じ書き込みを二重に送ってしまう（層D の D3 r4）。txid で照会すれば、どの種別の Tx でも防げる"""
    raw = bytes.fromhex(req.signed_tx)
    # 1. サイズ
    if len(raw) > MAX_SIGNED_TX_BYTES:
        raise ApiError(400, f"Tx が大きすぎます（{len(raw)} > {MAX_SIGNED_TX_BYTES} バイト）")
    # 2. 構造
    try:
        inputs, outputs = decode_binary_tx(raw)
    except ValueError:
        raise ApiError(400, "Tx を解析できません") from None
    # 3. 署名
    if not inputs or any(ScriptSig(sig).kind != "p2pkh" for _, _, sig, _ in inputs):
        raise ApiError(400, "署名されていません")
    # 非圧縮の公開鍵（65バイト）は拒否する。手数料の見積もりは圧縮鍵（scriptSig 最大108バイト）が前提で、
    # 非圧縮鍵では最低手数料率を下回って、indexer に無効とされることがある（手数料と dust が無駄になる）
    if any(len(ScriptSig(sig).pubkey) != 33 for _, _, sig, _ in inputs):
        raise ApiError(400, "非圧縮の公開鍵で署名された入力があります（圧縮鍵のアドレスで署名してください）")
    # 4. この掲示板のデータストリーム
    stream = read_data_stream([bytes(s) for s, _ in outputs], cfg.magic)
    if (stream is None or stream[0].proto_ver != PROTO_VER
            or stream[0].message_type not in {m.value for m in MessageType}):
        raise ApiError(400, "この掲示板の Tx ではありません")
    # 5. 手数料率（入力の金額をノードから引けたときだけ）
    check_fee_rate(db, raw, [(t, n) for t, n, _, _ in inputs], sum(a for _, a in outputs), rpc)
    try:
        txid = rpc("sendrawtransaction", [raw.hex()])
    except RuntimeError as e:
        known = txid_of_raw(raw)
        if _known_to_node(rpc, known):
            return BroadcastResponse(txid=known)
        raise ApiError(400, f"ノードが拒否しました: {_rpc_message(e)}") from None
    except OSError:
        raise ApiError(503, "ノードに接続できません") from None
    return BroadcastResponse(txid=str(txid))


__all__ = [
    'ApiConfig', 'ApiError', 'RpcFunc', 'ThreadState', 'SyncState',
    'AuthorInfo', 'NodeInfo', 'FeeInfo', 'FeeEpoch', 'FeeRatesResponse', 'InfoResponse', 'fee_info',
    'list_fee_rates', 'build_fee_by_kb', 'check_fee_rate', 'ThreadSummary', 'ThreadsResponse', 'ThreadDetail',
    'Post', 'PostsResponse', 'PostResponse', 'UserResponse', 'TipHistoryItem', 'TipsResponse',
    'ThreadCreateState', 'ThreadCreateStatus', 'ThreadCreateStatusCache', 'get_thread_create_status',
    'postable_height',
    'Utxo', 'BuildRequest', 'ThreadCreateRequest', 'ThreadMetaRequest', 'ThreadPostRequest',
    'ThreadTippingRequest', 'ProfileMetaRequest', 'BuildResponse',
    'BroadcastRequest', 'BroadcastResponse',
    'NodeTip', 'NodeSnapshot', 'NodeStatus', 'SyncStatus',
    'PendingThread', 'PendingPost', 'PendingResponse', 'PendingThreadTx', 'PendingPostTx', 'PendingTx',
    'PendingSnapshot', 'PendingStatus', 'pending_response', 'sync_status', 'require_synced', 'SYNC_TOLERANCE',
    'txid_of_raw',
    'get_info', 'list_threads', 'get_thread_detail', 'list_posts', 'get_post',
    'get_user', 'list_user_tips',
    'build_thread_create', 'build_thread_meta', 'build_thread_post', 'build_thread_tipping',
    'build_profile_meta', 'broadcast',
    'encode_message', 'encode_kv', 'is_valid_url', 'color_of', 'thread_state',
]
