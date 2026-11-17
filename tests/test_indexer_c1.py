"""層C1：Monacoind の RPC だけをフェイクにした indexer 結合テスト

本物を使うもの : indexer.Indexer / protocol.Protocol / database.Database（tmp_path の SQLite ファイル）
                 transaction.build_unsigned_tx（Tx の組み立て。Mpurse に渡すのと同じ形）
偽物にするもの : indexer.rpc だけ（FakeNode が monacoind の getblockcount / getblockhash /
                 getblock(verbosity 2) / getrawtransaction(verbose) を真似る）

テストの流れ
  1. FakeNode にユーザーのTxを積み、mine() でブロックにする（Txは build_unsigned_tx で作り、
     monacoind の JSON と同じ形に変換。結果は JSON 文字列を往復させてから indexer に渡す）
  2. 本物の Indexer.sync() を走らせ、SQLite に書かれた結果を Database の読み取り関数と
     SQL で確認する
  3. reorg・障害・再起動のあとは「最初から作り直したDB」と全テーブルを比較する
     （どんな経路をたどっても、同じチェーンからは同じDBになること）
"""
import hashlib
import json
import sqlite3
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional, Sequence

import pytest

import indexer
from address import Address, ScriptSig
from database import Database
from indexer import Indexer
from lib import encode_compact_size, sha256d
from protocol import Protocol, POST_DELAY_K
from transaction import MINIMUM_FEE_BY_KB, build_unsigned_tx, decode_binary_tx
from txobj import Txid, make_opreturn_script, make_multisig_script

START = 3_500_000            # BBS_START_HEIGHT 相当。この高さでスレッド（thread_id = START << 6）を作る
MAGIC = 0xDEDE               # mainnet（conftest で BBS_NETWORK=main）
COIN = 100_000_000
RAW_VSIZE = 250              # send_raw が作る偽の Tx の vsize（既定の手数料は最低手数料率ちょうど）
BLOCK_TIME = 1_760_000_000   # START の block time。以降 90秒ずつ
TABLES = ("block", "thread", "thread_meta", "post", "tip", "profile")


def user(name: str) -> Address:
    return Address.p2pkh_from_hash160(hashlib.sha256(name.encode()).digest()[:20])


YANG, BOSSHI, MOCHA, RADEO = (user(n) for n in ("yang", "bosshi", "mocha", "radeo"))
MINER = user("miner")


# ================================================================================
# メッセージの組み立て（仕様どおりにテスト側で書く。protocol.py の関数は使わない）
# ================================================================================

def message(mtype: int, body: bytes, magic: int = MAGIC, ver: int = 1) -> bytes:
    return struct.pack(">HBBH", magic, mtype, ver, len(body)) + body


def kv_blob(pairs: Sequence[tuple[str, str]]) -> bytes:
    out = b""
    for k, v in pairs:
        entry = k.encode() + b"\n" + v.encode()
        out += encode_compact_size(len(entry)) + entry
    return out


def tid4(thread_id: int) -> bytes:
    return thread_id.to_bytes(4, "big")


def m_thread_create(title: str, desc: str, **kw) -> bytes:
    return message(0x01, b"\x00" + (title + "\n" + desc).encode(), **kw)


def m_thread_meta(thread_id: int, pairs, **kw) -> bytes:
    return message(0x02, tid4(thread_id) + b"\x00" + kv_blob(pairs), **kw)


def m_post(thread_id: int, text: str, **kw) -> bytes:
    return message(0x10, tid4(thread_id) + b"\x00" + text.encode(), **kw)


def m_tip(thread_id: int, stxid: bytes, comment: str = "", **kw) -> bytes:
    return message(0x11, tid4(thread_id) + stxid + b"\x00" + comment.encode(), **kw)


def m_profile(pairs, **kw) -> bytes:
    return message(0x20, b"\x00" + kv_blob(pairs), **kw)


# ================================================================================
# フェイク monacoind
# ================================================================================

@dataclass(frozen=True)
class Utxo:
    txid: Txid
    vout: int
    script: bytes
    amount: int     # wat


@dataclass
class Sent:
    """ノードに送ったTx。mine() されると height / txindex が入る"""
    json: dict
    inputs: list
    outputs: list   # [(script, wat)]
    height: Optional[int] = None
    txindex: Optional[int] = None

    @property
    def txid(self) -> Txid:
        return Txid.fromhex(self.json["txid"])

    @property
    def fee(self) -> int:
        return sum(u.amount for u in self.inputs) - sum(a for _, a in self.outputs)

    @property
    def change(self) -> Utxo:
        script, amount = self.outputs[-1]
        return Utxo(self.txid, len(self.outputs) - 1, script, amount)

    @property
    def pos(self) -> int:
        return (self.height << 20) | self.txindex


class RpcError(RuntimeError):
    """jsonrpc.rpc() と同じく RuntimeError(error オブジェクト) を投げる"""
    def __init__(self, code: int, message: str) -> None:
        super().__init__({"code": code, "message": message})


def _tx_json(txid: Txid, vin: list, outputs: list, raw: bytes = b"", vsize: int = 0) -> dict:
    return {
        "txid": txid.hex(),
        "hex": raw.hex(),
        "vsize": vsize,
        "vin": vin,
        "vout": [{"value": amount / COIN, "n": n, "scriptPubKey": {"hex": bytes(s).hex()}}
                 for n, (s, amount) in enumerate(outputs)],
    }


def _vin(u: Utxo) -> dict:
    return {"txid": u.txid.hex(), "vout": u.vout,
            "scriptSig": {"hex": bytes(u.script).hex()}, "sequence": 0xFFFFFFFF}


class FakeNode:
    """monacoind（txindex=1）の代わり。チェーンは START から始まる"""

    def __init__(self, base: int = START) -> None:
        self.base = base
        self.chain: list[dict] = []          # chain[i] は高さ base + i のブロック
        self.txs: dict[str, dict] = {}       # getrawtransaction で引けるTx
        self.pending: list[Sent] = []
        self.calls: list[tuple[str, list]] = []
        self.hook: Optional[Callable[[str, list], None]] = None
        self._faults: list[list] = []
        self._seq = 0
        self._branch = 0                     # invalidate のたびに変え、別のブロックハッシュにする
        self.lock = threading.RLock()

    # ---- RPC -------------------------------------------------------------------

    def rpc(self, method: str, params=None):
        params = list(params or [])
        if self.hook:
            self.hook(method, params)
        with self.lock:
            self.calls.append((method, params))
            for f in self._faults:
                if f[0] == method:
                    if f[1] == 0:
                        self._faults.remove(f)
                        raise f[2]
                    f[1] -= 1
                    break
            result = getattr(self, "_rpc_" + method)(*params)
            # 本物と同じく JSON を経由させる（共有オブジェクトを渡さない・型を JSON に限る）
            return json.loads(json.dumps(result))

    def _rpc_getblockcount(self) -> int:
        return self.tip

    def _rpc_getblockchaininfo(self) -> dict:
        return {"blocks": self.tip, "bestblockhash": self.chain[-1]["hash"] if self.chain else "00" * 32,
                "initialblockdownload": False}

    def _rpc_getblockhash(self, height: int) -> str:
        if not self.base <= height <= self.tip:
            raise RpcError(-8, "Block height out of range")
        return self.chain[height - self.base]["hash"]

    def _rpc_getblock(self, blockhash: str, verbosity: int = 1) -> dict:
        assert verbosity == 2, "indexer は verbosity 2 で呼ぶ"
        for b in self.chain:
            if b["hash"] == blockhash:
                return b
        raise RpcError(-5, "Block not found")

    def _rpc_getrawtransaction(self, txid: str, verbose: bool = False) -> dict:
        assert verbose is True, "indexer は verbose で呼ぶ"
        if txid not in self.txs:
            raise RpcError(-5, "No such mempool or blockchain transaction")
        return self.txs[txid]

    # ---- テスト操作 ---------------------------------------------------------------

    @property
    def tip(self) -> int:
        return self.base + len(self.chain) - 1

    def fail(self, method: str, skip: int = 0, exc: Optional[Exception] = None) -> None:
        """method の呼び出しを skip 回は通し、次の1回だけ例外にする"""
        self._faults.append([method, skip, exc or ConnectionError(f"{method}: connection refused")])

    def count(self, method: str, first_param=None) -> int:
        return sum(1 for m, p in self.calls
                   if m == method and (first_param is None or p[0] == first_param))

    def _unique(self) -> bytes:
        self._seq += 1
        return self._seq.to_bytes(8, "little")

    def fund(self, owner: Address, amount: int = 10 * COIN) -> Utxo:
        """START より前に確定済みの資金Tx。getrawtransaction でのみ引ける"""
        txid = Txid(sha256d(b"fund" + self._unique()))
        prev = Utxo(Txid(sha256d(b"older" + self._unique())), 0, b"", 0)
        self.txs[txid.hex()] = _tx_json(txid, [_vin(prev)], [(owner, amount)])
        return Utxo(txid, 0, bytes(owner), amount)

    def send(self, sender: Address, data: bytes, pay: Sequence[tuple[Address, int]] = (),
             utxos: Optional[list[Utxo]] = None, change: Optional[Address] = None) -> Sent:
        """build_unsigned_tx で作ったTxを pending に積む（未署名Txの scriptSig は前出力のscript）"""
        utxos = utxos or [self.fund(sender)]
        res = build_unsigned_tx([(u.txid, u.vout, ScriptSig(u.script), u.amount) for u in utxos],
                                change or sender, data, list(pay))
        _, outs = decode_binary_tx(res.binary)
        outputs = [(bytes(s), a) for s, a in outs]
        # vsize は builder の見積もり（署名後の最大サイズ）。手数料率はちょうど最低手数料率になる
        return self._queue(Txid(sha256d(res.binary)), utxos, outputs, res.binary, res.size)

    def send_raw(self, sender: Address, outputs: list[tuple[bytes, int]],
                 fee: Optional[int] = None, vsize: int = RAW_VSIZE) -> Sent:
        """出力を手で並べたTx（お釣りは最後に自動で足す）。fee を省くと、vsize に対する最低手数料"""
        if fee is None:
            fee = vsize * MINIMUM_FEE_BY_KB // 1000
        u = self.fund(sender)
        outputs = list(outputs) + [(bytes(sender), u.amount - sum(a for _, a in outputs) - fee)]
        return self._queue(Txid(sha256d(b"raw" + self._unique())), [u], outputs, vsize=vsize)

    def send_payment(self, sender: Address, to: Address, amount: int) -> Sent:
        return self.send_raw(sender, [(bytes(to), amount)])

    def _queue(self, txid: Txid, utxos: list[Utxo], outputs: list, raw: bytes = b"",
               vsize: int = RAW_VSIZE) -> Sent:
        s = Sent(_tx_json(txid, [_vin(u) for u in utxos], outputs, raw, vsize), utxos, outputs)
        self.pending.append(s)
        return s

    def mine(self, order: Optional[list[Sent]] = None, coinbase_data: Optional[bytes] = None) -> int:
        """pending（または order の順）を1ブロックにする。coinbase は txindex 0"""
        with self.lock:
            height = self.tip + 1
            sents = self.pending if order is None else order
            self.pending = [s for s in self.pending if s not in sents]
            cb_outs = [(MINER, 10 * COIN)]
            if coinbase_data is not None:
                cb_outs.insert(0, (make_opreturn_script(coinbase_data), 0))
            coinbase = _tx_json(Txid(sha256d(b"coinbase" + self._unique())),
                                [{"coinbase": height.to_bytes(4, "little").hex(),
                                  "sequence": 0xFFFFFFFF}], cb_outs)
            txs = [coinbase] + [s.json for s in sents]
            for i, s in enumerate(sents, start=1):
                s.height, s.txindex = height, i
            prev = self.chain[-1]["hash"] if self.chain else sha256d(b"before start")[::-1].hex()
            bh = sha256d(bytes.fromhex(prev) + height.to_bytes(8, "little")
                         + bytes([self._branch]) + b"".join(bytes.fromhex(t["txid"]) for t in txs))
            self.chain.append({
                "hash": bh[::-1].hex(), "height": height, "previousblockhash": prev,
                "time": BLOCK_TIME + (height - self.base) * 90, "tx": txs,
            })
            for t in txs:
                self.txs[t["txid"]] = t
            return height

    def mine_until(self, height: int) -> None:
        while self.tip < height:
            self.mine([])

    def invalidate_from(self, height: int) -> None:
        """monacoind の invalidateblock と同じく height 以降を捨てる（以後の mine は別の枝）"""
        with self.lock:
            for b in self.chain[height - self.base:]:
                for t in b["tx"]:
                    self.txs.pop(t["txid"], None)
            del self.chain[height - self.base:]
            self._branch += 1

    def block_time(self, height: int) -> int:
        return self.chain[height - self.base]["time"]


# ================================================================================
# 環境（本物の Database / Protocol / Indexer）
# ================================================================================

class Env:
    def __init__(self, path: Path, **kw) -> None:
        self.path = path
        self._open(**kw)

    def _open(self, **kw) -> None:
        self.db = Database(self.path)
        self.indexer = Indexer(self.db, Protocol(self.db, MAGIC), start_height=START, **kw)

    def reopen(self, **kw) -> None:
        """indexer の再起動（プロセスを立ち上げ直したのと同じ）"""
        self.db.close()
        self._open(**kw)

    def sync(self) -> int:
        return self.indexer.sync()

    def close(self) -> None:
        self.db.close()


@pytest.fixture
def node(monkeypatch):
    n = FakeNode()
    monkeypatch.setattr(indexer, "rpc", n.rpc)
    indexer._fetch_tx.cache_clear()
    yield n
    indexer._fetch_tx.cache_clear()


@pytest.fixture
def env(tmp_path, node):
    e = Env(tmp_path / "bbs.db")
    yield e
    e.close()


def dump(path: Path) -> dict[str, list[tuple]]:  # type: ignore[return-value]
    con = sqlite3.connect(str(path))
    d: dict[str, list[tuple]] = {}
    try:
        d = {t: sorted(con.execute(f"SELECT * FROM {t}").fetchall()) for t in TABLES}
    finally:
        con.close()
    return d


def rebuild(node: FakeNode, path: Path) -> dict:
    """node の現在のチェーンを空のDBから indexer にかけた結果（比較の基準）"""
    node.hook = None
    with Database(path) as db:
        Indexer(db, Protocol(db, MAGIC), start_height=START).sync()
    return dump(path)


def assert_consistent(path: Path, node: Optional[FakeNode] = None) -> None:
    """どのタイミングで止まっても成り立つべき性質"""
    con = sqlite3.connect(str(path))
    try:
        heights = [r[0] for r in con.execute("SELECT height FROM block ORDER BY height")]
        latest = heights[-1] if heights else START - 1
        assert heights == list(range(START, latest + 1)), "block が連続していない"
        if node is not None:
            for h, bh in con.execute("SELECT height, blockhash FROM block"):
                assert bh == bytes.fromhex(node.chain[h - START]["hash"]), f"{h} が別の枝"
        # 書きかけのブロックが残っていない
        for table, col in (("thread", "height"), ("thread_meta", "height"), ("post", "height"),
                           ("tip", "height"), ("profile", "height")):
            top = con.execute(f"SELECT MAX({col}) FROM {table}").fetchone()[0]
            assert top is None or top <= latest, f"{table} に {latest} より上の行"
        # last_pos = max(作成, 最新レス, 最新チップ)
        for tid, height, txindex, last_pos in con.execute(
                "SELECT thread_id, height, txindex, last_pos FROM thread"):
            assert tid >> 6 == height, f"thread {tid} の height"
            cands = [(height << 20) | txindex]
            for table in ("post", "tip"):
                cands += [(h << 20) | i for h, i in con.execute(
                    f"SELECT height, txindex FROM {table} WHERE thread_id = ?", (tid,))]
            assert last_pos == max(cands), f"thread {tid} の last_pos"
    finally:
        con.close()


def as_dict(rows) -> dict:
    return {r["k"]: r["v"] for r in rows}


def tips_of(db: Database, thread_id: int) -> list:
    """スレッドの投げ銭（取り込み順）。Database.get_tips() は API で使わないので削除した"""
    return db._conn.execute("SELECT * FROM tip WHERE thread_id = ? ORDER BY height, txindex",
                            (thread_id,)).fetchall()


# ================================================================================
# シナリオ（2つのスレッド・プロフィール・レス・投げ銭、無効なTxを混ぜる）
# ================================================================================

T, T2 = START << 6, (START + 2) << 6       # thread_id = height << 6 | 通番
T_SECOND = T | 1                            # START の2つ目のスレッド
LONG_TEXT = "あ" * 110       # 本文 330 bytes → Tx全体 341 bytes（OP_RETURN + マルチシグ3出力）


def build_board(node: FakeNode) -> SimpleNamespace:
    r = SimpleNamespace()
    # START: スレ作成。同じブロックの2件目は通番1のスレッドになる。普通の送金は対象外
    r.create = node.send(YANG, m_thread_create("雑談スレ", "なんでもどうぞ"))
    r.create_second = node.send(BOSSHI, m_thread_create("同じブロックの2つ目", ""))
    r.payment = node.send_payment(RADEO, MOCHA, COIN)
    node.mine()
    # +1: プロフィールとスレッドのメタ（作成者以外のメタは無効）
    r.prof_yang = node.send(YANG, m_profile([("name", "やん"), ("bio", "よろしく")]))
    r.prof_mocha = node.send(MOCHA, m_profile([("name", "もか")]))
    r.meta = node.send(YANG, m_thread_meta(T, [("description", "説明を更新"),
                                              ("homepage", "http://example.com")]))
    r.meta_hijack = node.send(RADEO, m_thread_meta(T, [("homepage", "http://evil.example")]))
    node.mine()
    # +2: 2つ目のスレッド
    r.create2 = node.send(RADEO, m_thread_create("2つ目のスレ", ""))
    node.mine()
    node.mine_until(START + POST_DELAY_K - 2)
    # +5: K 未満のレスは無効
    r.post_early = node.send(BOSSHI, m_post(T, "早すぎ"))
    node.mine()
    # +6: レス2件と、同じブロックの後ろの投げ銭
    r.post1 = node.send(BOSSHI, m_post(T, "こんにちは"))
    r.post2 = node.send(MOCHA, m_post(T, LONG_TEXT))
    r.tip1 = node.send(MOCHA, m_tip(T, r.post1.txid.short), pay=[(BOSSHI, 100_000)])
    node.mine()
    # +7: 自己投げ銭・宛先違いは無効。プロフィールの bio を空文字で削除
    r.tip_self = node.send(BOSSHI, m_tip(T, r.post1.txid.short), pay=[(BOSSHI, 100_000)])
    r.tip_wrong = node.send(RADEO, m_tip(T, r.post2.txid.short), pay=[(BOSSHI, 50_000)])
    r.tip2 = node.send(RADEO, m_tip(T, r.post2.txid.short, "いいね"), pay=[(MOCHA, 50_000)])
    r.prof_del = node.send(YANG, m_profile([("bio", "")]))
    node.mine()
    # +8: 2つ目のブロックのスレッドへのレス（作成 START + 2、+K = START + 8）
    r.post_t2 = node.send(RADEO, m_post(T2, "2つ目への書き込み"))
    node.mine()
    return r


@pytest.fixture
def board(node, env):
    r = build_board(node)
    assert env.sync() == 9
    return r


def test_board_blocks(board, env, node):
    assert env.db.get_latest_block()["height"] == START + 8
    for h in range(START, START + 9):
        assert env.db.get_block_hash(h) == bytes.fromhex(node.chain[h - START]["hash"])
    assert_consistent(env.path, node)


def test_board_resync_is_noop(board, env, tmp_path):
    before = dump(env.path)
    assert env.sync() == 0
    assert dump(env.path) == before


def test_board_threads(board, env, node):
    newest = env.db.get_newest_threads()
    assert [t["thread_id"] for t in newest] == [T2, T, T_SECOND]     # 最新レスの新しい順
    t = env.db.get_thread(T)
    assert (t["title"], t["description"]) == ("雑談スレ", "説明を更新")
    assert bytes(t["author"]) == bytes(YANG)
    assert bytes(t["txid"]) == bytes(board.create.txid)
    assert t["txindex"] == board.create.txindex == 1
    assert t["timestamp"] == node.block_time(START)
    assert t["height"] == START
    # 集計：有効なレス2件・投げ銭2件だけ
    assert (t["post_count"], t["tip_total"]) == (2, 150_000)
    assert t["fee_total"] == board.post1.fee + board.post2.fee + board.tip1.fee + board.tip2.fee
    t2 = env.db.get_thread(T2)
    assert (t2["title"], t2["description"], bytes(t2["author"])) == ("2つ目のスレ", "", bytes(RADEO))
    ts = env.db.get_thread(T_SECOND)
    assert (ts["title"], bytes(ts["author"]), ts["height"]) == ("同じブロックの2つ目", bytes(BOSSHI), START)
    assert bytes(ts["txid"]) == bytes(board.create_second.txid)


def test_board_last_pos(board, env):
    assert env.db.get_thread(T)["last_pos"] == board.tip2.pos
    assert env.db.get_thread(T2)["last_pos"] == board.post_t2.pos


def test_board_thread_meta(board, env):
    assert as_dict(env.db.get_thread_meta(T)) == {
        "description": "説明を更新", "homepage": "http://example.com"}
    assert as_dict(env.db.get_thread_meta(T2)) == {"description": ""}


def test_board_posts(board, env, node):
    posts = env.db.get_posts(T)
    assert [p["body"] for p in posts] == ["こんにちは", LONG_TEXT]
    for p, sent, author in zip(posts, (board.post1, board.post2), (BOSSHI, MOCHA)):
        assert bytes(p["author"]) == bytes(author)
        assert bytes(p["txid"]) == bytes(sent.txid)
        assert (p["height"], p["txindex"]) == (sent.height, sent.txindex)
        assert p["fee"] == sent.fee > 0
        assert p["timestamp"] == node.block_time(sent.height)
    assert [p["no"] for p in posts] == [1, 2]
    # stxid（表示順の先頭8文字）と、レスごとの投げ銭の合計
    assert [p["stxid_hex"].lower() for p in posts] == [s.json["txid"][:8] for s in (board.post1, board.post2)]
    assert [p["tip_total"] for p in posts] == [100_000, 50_000]
    assert len(board.post2.outputs) == 4 + 1         # データ出力4つ + お釣り
    assert [p["body"] for p in env.db.get_posts(T2)] == ["2つ目への書き込み"]


def test_board_tips(board, env):
    tips = tips_of(env.db, T)
    assert len(tips) == 2
    t1, t2 = tips
    assert (bytes(t1["author"]), bytes(t1["target"]), t1["amount"], t1["body"]) == \
        (bytes(MOCHA), bytes(BOSSHI), 100_000, "")
    assert bytes(t1["target_stxid"]) == board.post1.txid.short
    assert t1["fee"] == board.tip1.fee
    assert (bytes(t2["author"]), bytes(t2["target"]), t2["amount"], t2["body"]) == \
        (bytes(RADEO), bytes(MOCHA), 50_000, "いいね")
    # stxid はテキスト表示の先頭4bytes（バイト順の取り違えがないこと）
    assert bytes(t2["target_stxid"]).hex() == board.post2.json["txid"][:8]
    assert [bytes(t["txid"]) for t in env.db.get_tip_history(BOSSHI)] == \
        [bytes(board.tip1.txid)]
    # MOCHA は送った（tip1）と受け取った（tip2）が同じ時系列に並ぶ
    assert [bytes(t["txid"]) for t in env.db.get_tip_history(MOCHA)] == \
        [bytes(board.tip2.txid), bytes(board.tip1.txid)]
    assert env.db.get_tip_totals(MOCHA).sent == 100_000
    assert env.db.get_tip_totals(MOCHA).received == 50_000


def test_board_profiles(board, env):
    assert as_dict(env.db.get_latest_profile(YANG)) == {"name": "やん", "bio": ""}
    assert as_dict(env.db.get_latest_profile(MOCHA)) == {"name": "もか"}
    assert env.db.get_latest_profile(BOSSHI) == []
    assert env.db.get_profile_values([bytes(YANG), bytes(MOCHA), bytes(BOSSHI)], ["name"]) == \
        {bytes(YANG): {"name": "やん"}, bytes(MOCHA): {"name": "もか"}}


def test_board_invalid_txs_left_no_rows(board, env):
    """無効・対象外のTxはどのテーブルにも残らない"""
    d = dump(env.path)
    invalid = (board.payment, board.meta_hijack, board.post_early,
               board.tip_self, board.tip_wrong)
    txids = {bytes(s.txid) for s in invalid}
    for table in ("thread", "thread_meta", "post", "tip", "profile"):
        con = sqlite3.connect(str(env.path))
        rows = con.execute(f"SELECT txid FROM {table}").fetchall()
        con.close()
        assert not txids & {bytes(r[0]) for r in rows}, table
    assert 'post' in d, env.path
    assert len(d["post"]) == 3 and len(d["tip"]) == 2 and len(d["thread"]) == 3, d


def test_board_cheap_checks_before_rpc(board, node):
    """前Txを引く前に落とせるTxは getrawtransaction を呼ばない"""
    for s in (board.payment, board.post_early):
        assert node.count("getrawtransaction", s.inputs[0].txid.hex()) == 0
    # 有効なレスでは vin の前Tx を1回だけ引く（author と fee で共用）
    assert node.count("getrawtransaction", board.post1.inputs[0].txid.hex()) == 1


# ================================================================================
# データ出力のレイアウト（build_unsigned_tx が作る形をそのまま読めるか）
# ================================================================================

@pytest.fixture
def thread_ready(node, env):
    """スレッド T を作り、レスが有効になる高さの直前まで進める"""
    node.send(YANG, m_thread_create("t", "d"))
    node.mine()
    node.mine_until(START + POST_DELAY_K - 1)


@pytest.mark.parametrize("size, first, n_data", [
    (12, 0x6A, 1),       # 最小のレス（本文1文字）
    (80, 0x6A, 1),       # OP_RETURN の上限ちょうど
    (81, 0x6A, 2),       # OP_RETURN + マルチシグ
    (96, 0x51, 1),       # マルチシグ(3鍵)だけ。OP_RETURN なし
    (200, 0x6A, 3),
    (368, 0x6A, 4),      # 最大: OP_RETURN 80 + マルチシグ 3×96
])
def test_layout_roundtrip(thread_ready, node, env, size, first, n_data):
    text = "x" * (size - 11)
    sent = node.send(BOSSHI, m_post(T, text))
    node.mine()
    env.sync()
    assert sent.outputs[0][0][0] == first
    assert len(sent.outputs) == n_data + 1
    assert [p["body"] for p in env.db.get_posts(T)] == [text]


def test_layout_payment_between_data_outputs(thread_ready, node, env):
    """データ出力の間に通常の送金があると連結できず無効"""
    data = m_post(T, "y" * 100)                                   # 111 bytes
    keys = [data[47 + i * 32: 47 + (i + 1) * 32] for i in range(2)]
    outputs = [(make_opreturn_script(data[:47]), 0),
               (bytes(MOCHA), 100_000),
               (make_multisig_script(keys), 78_000)]
    node.send_raw(BOSSHI, outputs)
    valid = node.send(BOSSHI, m_post(T, "y" * 100))              # 同じ内容の正しい形
    node.mine()
    env.sync()
    assert [bytes(p["txid"]) for p in env.db.get_posts(T)] == [bytes(valid.txid)]


def test_layout_wrong_magic_ignored(thread_ready, node, env):
    node.send(BOSSHI, m_post(T, "テストネット世代1", magic=0xDE01))
    node.send(BOSSHI, m_post(T, "未来のバージョン", ver=2))
    node.mine()
    env.sync()
    assert env.db.get_posts(T) == []


def test_fee_rate_boundary(thread_ready, node, env):
    """最低手数料率ちょうどは有効、1 wat 不足は無効（getblock の vsize で判定する）"""
    outputs = [(make_opreturn_script(m_post(T, "boundary")), 0)]
    ok = node.send_raw(BOSSHI, outputs)                                   # 既定 = 最低手数料ちょうど
    node.send_raw(BOSSHI, outputs, fee=RAW_VSIZE * MINIMUM_FEE_BY_KB // 1000 - 1)
    node.mine()
    env.sync()
    assert [bytes(p["txid"]) for p in env.db.get_posts(T)] == [bytes(ok.txid)]


def test_fee_rate_uses_vsize(thread_ready, node, env):
    """同じ手数料でも vsize が大きければ手数料率が足りない"""
    outputs = [(make_opreturn_script(m_post(T, "vsize")), 0)]
    node.send_raw(BOSSHI, outputs, fee=RAW_VSIZE * MINIMUM_FEE_BY_KB // 1000, vsize=RAW_VSIZE + 1)
    node.mine()
    env.sync()
    assert env.db.get_posts(T) == []


def test_coinbase_message_ignored(node, env):
    node.mine([], coinbase_data=m_thread_create("coinbase", ""))
    assert env.sync() == 1
    assert env.db.get_thread(START) is None
    assert node.count("getrawtransaction") == 0


# ================================================================================
# 前Txの参照（author = vin[0] の持ち主、fee = 入力 - 出力）
# ================================================================================

def test_parent_in_same_block_not_fetched(thread_ready, node, env):
    """同じブロック内の親Txは getblock の JSON から引き、RPC を使わない"""
    first = node.send(YANG, m_profile([("name", "やん")]))
    child = node.send(YANG, m_post(T, "親は同じブロック"), utxos=[first.change])
    node.mine()
    env.sync()
    assert node.count("getrawtransaction", first.txid.hex()) == 0
    (p,) = env.db.get_posts(T)
    assert bytes(p["author"]) == bytes(YANG) and p["fee"] == child.fee


def test_parent_in_previous_block_fetched(thread_ready, node, env):
    first = node.send(YANG, m_profile([("name", "やん")]))
    node.mine()
    child = node.send(YANG, m_post(T, "親は前のブロック"), utxos=[first.change])
    node.mine()
    env.sync()
    assert node.count("getrawtransaction", first.txid.hex()) == 1
    assert env.db.get_posts(T)[0]["fee"] == child.fee


def test_author_is_owner_of_vin0(thread_ready, node, env):
    """入力を混ぜても投稿者は vin[0]。fee は全入力から計算する"""
    sent = node.send(MOCHA, m_post(T, "混ぜた入力"),
                     utxos=[node.fund(MOCHA, COIN), node.fund(YANG, 3 * COIN)], change=YANG)
    node.mine()
    env.sync()
    (p,) = env.db.get_posts(T)
    assert bytes(p["author"]) == bytes(MOCHA)
    assert p["fee"] == sent.fee and len(sent.inputs) == 2


def test_amounts_exact_in_wat(thread_ready, node, env):
    """JSON の value（float）から wat への変換で1watもずれない。
    0.29 * 1e8 = 28999999.999999996 のように、素朴な変換では切り捨てでずれる金額を使う"""
    post = node.send(BOSSHI, m_post(T, "対象"), utxos=[node.fund(BOSSHI, 29_000_000)])
    node.mine()
    tip = node.send(MOCHA, m_tip(T, post.txid.short), pay=[(BOSSHI, 57_000_000)],
                    utxos=[node.fund(MOCHA, 115_000_000)])
    node.mine()
    env.sync()
    assert env.db.get_posts(T)[0]["fee"] == post.fee
    t = tips_of(env.db, T)[0]
    assert (t["amount"], t["fee"]) == (57_000_000, tip.fee)


def test_tip_and_post_order_in_same_block(thread_ready, node, env):
    """同じブロックでは txindex 順。対象レスより前の投げ銭は無効、後ろは有効"""
    post = node.send(BOSSHI, m_post(T, "対象"))
    before = node.send(MOCHA, m_tip(T, post.txid.short), pay=[(BOSSHI, 1)])
    after = node.send(MOCHA, m_tip(T, post.txid.short), pay=[(BOSSHI, 2)])
    node.mine(order=[before, post, after])
    env.sync()
    assert [(t["txindex"], t["amount"]) for t in tips_of(env.db, T)] == [(after.txindex, 2)]
    assert env.db.get_thread(T)["last_pos"] == after.pos


# ================================================================================
# 投稿者の形式（仕様 第1章：P2PKH / P2SH / P2WPKH のみ。P2WSH は無効）
# ================================================================================

def script_user(kind: str, name: str) -> Address:
    h = hashlib.sha256(name.encode()).digest()
    return Address({"p2sh": b"\xa9\x14" + h[:20] + b"\x87",
                    "p2wpkh": b"\x00\x14" + h[:20],
                    "p2wsh": b"\x00\x20" + h}[kind])


NEST = script_user("p2sh", "nest")           # p2sh-segwit を想定（scriptPubKey は P2SH）
SEG = script_user("p2wpkh", "seg")           # bech32（tmona1q… / mona1q…）
WSH = script_user("p2wsh", "wsh")            # 投稿者として無効


def test_author_forms(thread_ready, node, env):
    """P2SH・P2WPKH の投稿者は有効、P2WSH は全メッセージで無効"""
    T3 = (START + POST_DELAY_K) << 6     # この高さの最初の有効なスレッド
    # T+K: スレッド作成（P2WSH が先でも無効なので、次の SEG の作成が有効）とレス・プロフィール
    c_wsh = node.send(WSH, m_thread_create("wsh のスレ", ""))
    c_seg = node.send(SEG, m_thread_create("seg のスレ", "bech32"))
    p_nest = node.send(NEST, m_post(T, "p2sh から"))
    p_seg = node.send(SEG, m_post(T, "p2wpkh から"))
    p_wsh = node.send(WSH, m_post(T, "p2wsh から"))
    prof_seg = node.send(SEG, m_profile([("name", "せぐ")]))
    prof_wsh = node.send(WSH, m_profile([("name", "wsh")]))
    node.mine()
    # T+K+1: 投げ銭と、vin[1] が P2WSH のレス（投稿者は vin[0]）・作成者のメタ
    tip_ok = node.send(NEST, m_tip(T, p_seg.txid.short), pay=[(SEG, 100_000)])
    tip_wsh = node.send(WSH, m_tip(T, p_nest.txid.short), pay=[(NEST, 100_000)])
    mixed = node.send(YANG, m_post(T, "vin[1] は p2wsh"),
                      utxos=[node.fund(YANG), node.fund(WSH)])
    meta_seg = node.send(SEG, m_thread_meta(T3, [("description", "更新")]))
    node.mine()
    env.sync()

    t3 = env.db.get_thread(T3)
    assert t3 is not None and bytes(t3["txid"]) == bytes(c_seg.txid)
    assert bytes(t3["author"]) == bytes(SEG) and t3["description"] == "更新"
    assert [(p["body"], bytes(p["author"])) for p in env.db.get_posts(T)] == [
        ("p2sh から", bytes(NEST)), ("p2wpkh から", bytes(SEG)), ("vin[1] は p2wsh", bytes(YANG))]
    assert env.db.get_posts(T)[-1]["fee"] == mixed.fee
    tips = tips_of(env.db, T)
    assert [(bytes(t["txid"]), bytes(t["author"]), bytes(t["target"])) for t in tips] == \
        [(bytes(tip_ok.txid), bytes(NEST), bytes(SEG))]
    assert as_dict(env.db.get_latest_profile(SEG)) == {"name": "せぐ"}
    assert env.db.get_latest_profile(WSH) == []
    # 無効なTxはどのテーブルにも残らない
    bad = {bytes(s.txid) for s in (c_wsh, p_wsh, prof_wsh, tip_wsh)}
    for table in ("thread", "thread_meta", "post", "tip", "profile"):
        con = sqlite3.connect(str(env.path))
        rows = con.execute(f"SELECT txid FROM {table}").fetchall()
        con.close()
        assert not bad & {bytes(r[0]) for r in rows}, table
    assert prof_seg.height == START + POST_DELAY_K


# ================================================================================
# reorg
# ================================================================================

def test_reorg_replaces_posts_tips_profiles(board, node, env, tmp_path):
    node.invalidate_from(START + 6)
    node.send(MOCHA, m_post(T, "別の歴史"))
    node.mine()
    node.mine_until(START + 10)
    assert env.sync() == 5
    assert [p["body"] for p in env.db.get_posts(T)] == ["別の歴史"]
    assert tips_of(env.db, T) == []
    assert env.db.get_posts(T2) == []
    assert env.db.get_thread(T2)["last_pos"] == board.create2.pos      # 作成位置に戻る
    assert as_dict(env.db.get_latest_profile(YANG))["bio"] == "よろしく"  # 削除も巻き戻る
    assert_consistent(env.path, node)
    assert dump(env.path) == rebuild(node, tmp_path / "fresh.db")


def test_reorg_at_start_height(board, node, env, tmp_path):
    """スレッド作成ブロックごと入れ替わる（start_height まで全て巻き戻す）"""
    node.invalidate_from(START)
    node.send(BOSSHI, m_thread_create("新しい枝のスレ", "x"))
    node.mine()
    env.sync()
    t = env.db.get_thread(T)
    assert (t["title"], bytes(t["author"])) == ("新しい枝のスレ", bytes(BOSSHI))
    assert env.db.get_thread(T2) is None
    assert env.db.get_latest_profile(YANG) == []
    assert_consistent(env.path, node)
    assert dump(env.path) == rebuild(node, tmp_path / "fresh.db")


def test_reorg_same_length(board, node, env, tmp_path):
    """高さは同じで末尾のハッシュだけ変わる"""
    node.invalidate_from(START + 8)
    node.mine([])
    assert env.sync() == 1
    assert env.db.get_posts(T2) == []
    assert dump(env.path) == rebuild(node, tmp_path / "fresh.db")


def test_node_rewinds_without_new_blocks(board, node, env, tmp_path):
    """ノードの末尾が下がっただけ（invalidateblock・-reindex の途中など）では巻き戻さずに待つ（A-2）。
    ノードの末尾のブロックは DB と同じなので「遅れているだけ」と区別できない。
    新しい枝が DB の末尾より伸びた時点で、分岐点まで巻き戻して追いつく"""
    before = dump(env.path)
    node.invalidate_from(START + 7)
    assert env.sync() == 0
    assert env.db.get_latest_block()["height"] == START + 8
    assert dump(env.path) == before
    # 新しい枝が伸びる
    node.mine_until(START + 9)
    assert env.sync() == 3                  # START+7..START+9
    assert env.db.get_latest_block()["height"] == START + 9
    assert [t["amount"] for t in tips_of(env.db, T)] == [100_000]
    assert_consistent(env.path, node)
    assert dump(env.path) == rebuild(node, tmp_path / "fresh.db")


def test_reorg_while_syncing(node, env, tmp_path):
    """sync の途中でチェーンが入れ替わる → いったん止まり、次の sync で追いつく"""
    build_board(node)

    def hook(method, params):
        # START+7 を取りに来た時点で、START+6 以降を別の枝に差し替える
        if method == "getblockhash" and params == [START + 7] and node.hook:
            node.hook = None
            node.invalidate_from(START + 6)
            node.send(RADEO, m_post(T, "割り込んだ枝"))
            node.mine()
            node.mine_until(START + 9)
    node.hook = hook
    assert env.sync() == 7                   # START..START+6 で止まる（START+7 は親が合わない）
    assert_consistent(env.path)
    assert env.sync() == 4                   # START+6 を巻き戻して START+6..START+9
    assert [p["body"] for p in env.db.get_posts(T)] == ["割り込んだ枝"]
    assert_consistent(env.path, node)
    assert dump(env.path) == rebuild(node, tmp_path / "fresh.db")


# ================================================================================
# 障害・再起動・進め方の違い（結果は常に「作り直したDB」と一致する）
# ================================================================================

@pytest.mark.parametrize("method, skip", [
    ("getblockcount", 0),
    ("getblockhash", 3),
    ("getblock", 6),             # START+6（レスと投げ銭のあるブロック）の取得で失敗
    ("getrawtransaction", 5),    # ブロックの途中で前Txが引けない
])
def test_rpc_failure_then_retry(node, env, tmp_path, method, skip):
    build_board(node)
    node.fail(method, skip=skip)
    with pytest.raises(ConnectionError):
        env.sync()
    assert_consistent(env.path, node)        # 失敗したブロックは丸ごと無い
    env.sync()
    assert env.db.get_latest_block()["height"] == node.tip
    assert dump(env.path) == rebuild(node, tmp_path / "fresh.db")


def test_unknown_parent_tx_is_error_not_invalid(thread_ready, node, env):
    """前Txが引けないのは無効ではなく障害（txindex=0 のノードなど）。ブロックを確定させない"""
    sent = node.send(BOSSHI, m_post(T, "親が見つからない"))
    node.txs.pop(sent.inputs[0].txid.hex())
    node.mine()
    with pytest.raises(RuntimeError):
        env.sync()
    assert env.db.get_latest_block()["height"] == node.tip - 1
    assert env.db.get_posts(T) == []


def test_restart_resumes(node, env, tmp_path):
    build_board(node)
    node.invalidate_from(START + 5)          # まず START+4 までのチェーンで動かす
    assert env.sync() == 5
    env.reopen()                             # 再起動（Protocol の状態も作り直し）
    node.send(BOSSHI, m_post(T, "再起動後"))
    node.mine_until(START + 7)
    node.mine()
    assert env.sync() == 4                   # START+5 から再開
    assert [p["body"] for p in env.db.get_posts(T)] == ["再起動後"]
    assert dump(env.path) == rebuild(node, tmp_path / "fresh.db")


def test_block_by_block_equals_bulk(node, env, tmp_path):
    """1ブロックずつ追いかけても、一括で処理しても同じ結果"""
    build_board(node)
    target = rebuild(node, tmp_path / "bulk.db")
    chain = node.chain[:]
    node.invalidate_from(START)
    for b in chain:                          # 同じブロックを1つずつ戻していく
        node.chain.append(b)
        for t in b["tx"]:
            node.txs[t["txid"]] = t
        assert env.sync() == 1
    assert dump(env.path) == target


def test_confirmations(node, tmp_path):
    build_board(node)
    e = Env(tmp_path / "conf.db", confirmations=2)
    try:
        assert e.sync() == 7                 # START .. START+6
        assert [t["amount"] for t in tips_of(e.db, T)] == [100_000]
        node.mine_until(START + 10)
        assert e.sync() == 2                 # START+7, START+8
        assert len(tips_of(e.db, T)) == 2
    finally:
        e.close()


def test_run_loop_recovers_and_follows(node, tmp_path, monkeypatch):
    """run() をスレッドで動かし、RPC障害から復帰して新しいブロックにも追従する"""
    monkeypatch.setattr(indexer, "RETRY_INTERVAL", 0.01)
    path = tmp_path / "run.db"
    build_board(node)
    node.fail("getblock", skip=2)
    stop = threading.Event()
    errors = []

    def worker():
        try:
            with Database(path) as db:       # SQLite の接続は使うスレッドで作る
                Indexer(db, Protocol(db, MAGIC), START, stop=stop).run(poll_interval=0.01)
        except BaseException as e:           # pragma: no cover
            errors.append(e)

    def latest():
        if not path.exists():
            return None
        con = sqlite3.connect(str(path))
        try:
            return con.execute("SELECT MAX(height) FROM block").fetchone()[0]
        except sqlite3.OperationalError:
            return None
        finally:
            con.close()

    def wait_for(height):
        deadline = time.monotonic() + 10
        while latest() != height:
            assert time.monotonic() < deadline, f"timeout waiting for {height}"
            time.sleep(0.01)

    th = threading.Thread(target=worker)
    th.start()
    try:
        wait_for(START + 8)
        node.send(MOCHA, m_post(T, "動作中に追加"))
        node.mine()
        wait_for(START + 9)
    finally:
        stop.set()
        th.join(5)
    assert not th.is_alive() and errors == []
    with Database(path) as db:
        assert [p["body"] for p in db.get_posts(T)][-1] == "動作中に追加"
    assert_consistent(path, node)
