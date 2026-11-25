"""indexer.py のテスト

RPC・DB・Protocol はすべて偽物に差し替える（monacoind・SQLite・protocol.py の検証には依存しない）。
"""
import logging
import threading
from contextlib import contextmanager
from decimal import Decimal
from typing import cast

import pytest

import indexer
from indexer import Indexer, to_wat, _make_resolver, _env_int
from database import Database
from protocol import FEE_EPOCH_BLOCKS, MessageType, Protocol
from transaction import MINIMUM_FEE_BY_KB
from txobj import Txid

OPRET = "6a0548656c6c6f"                         # OP_RETURN "Hello"
P2PKH = "76a914" + "aa" * 20 + "88ac"
TX_VSIZE = 250                                   # 偽の getblock が返す Tx の vsize


def h(n: int, fork: str = "") -> str:
    """ブロック高 n のハッシュ（RPC表記）。fork を変えると別チェーンになる"""
    return (fork + f"{n:x}").rjust(64, "0") if not fork else (fork * 64)[:56] + f"{n:08x}"


def txid_hex(height: int, i: int) -> str:
    return f"{height:032x}{i:032x}"


def tx(height: int, i: int, vout0: str | None = OPRET, coinbase: bool = False,
       extra_vouts=()):
    vin = [{"coinbase": "00"}] if coinbase else [{"txid": "ab" * 32, "vout": 0}]
    vout = [{"value": 0.0, "scriptPubKey": {"hex": vout0}}] if vout0 is not None else []
    vout += [{"value": v, "scriptPubKey": {"hex": s}} for s, v in extra_vouts]
    return {"txid": txid_hex(height, i), "vin": vin, "vout": vout, "vsize": TX_VSIZE}


# ---- 偽物 ----------------------------------------------------------------------

class FakeChain:
    """monacoind の代わり。blocks[height] = (hash, block)"""
    def __init__(self, start, end, fork="", fork_from=None, txs_per_block=2):
        self.blocks = {}
        self.calls = []
        self.raw = {}
        self.ibd = False
        for n in range(start, end + 1):
            f = fork if fork_from is not None and n >= fork_from else ""
            self.blocks[n] = self._make(n, f, txs_per_block, fork_from)

    def _make(self, n, f, k, fork_from):
        pf = f if fork_from is not None and n - 1 >= fork_from else ""
        txs = [tx(n, 0, vout0=P2PKH, coinbase=True)] + [tx(n, i) for i in range(1, k)]
        return h(n, f), {"previousblockhash": h(n - 1, pf), "time": 1_700_000_000 + n, "tx": txs}

    def rpc(self, method, params=None):
        self.calls.append((method, params))
        if method == "getblockcount":
            return max(self.blocks)
        if method == "getblockchaininfo":
            return {"blocks": max(self.blocks), "initialblockdownload": self.ibd}
        if method == "getblockhash":
            return self.blocks[params[0]][0]
        if method == "getblock":
            assert params[1] == 2
            for bh, block in self.blocks.values():
                if bh == params[0]:
                    return block
            raise RuntimeError("block not found")
        if method == "getrawtransaction":
            return self.raw[params[0]]
        raise AssertionError(method)


class FakeDB:
    def __init__(self):
        self.blocks = {}
        self.vsizes = {}
        self.fee_epochs = {}        # height -> (used_vsize, fee_by_kb)
        self.in_tx = False
        self.rollbacks = []
        self.thread_pos_calls = []
        self.thread_pos_result = True

    @contextmanager
    def block_transaction(self):
        assert not self.in_tx
        snapshot = (dict(self.blocks), dict(self.vsizes), dict(self.fee_epochs))
        self.in_tx = True
        try:
            yield self
        except BaseException:
            self.blocks, self.vsizes, self.fee_epochs = snapshot
            raise
        finally:
            self.in_tx = False

    def insert_block(self, height, blockhash, vsize):
        assert self.in_tx and height not in self.blocks
        self.blocks[height] = blockhash
        self.vsizes[height] = vsize

    def sum_block_vsize(self, first, last):
        return sum(v for h, v in self.vsizes.items() if first <= h <= last)

    def get_fee_epoch(self, at_or_before):
        hs = [h for h in self.fee_epochs if h <= at_or_before]
        if not hs:
            return None
        n = max(hs)
        used, rate = self.fee_epochs[n]
        return {"height": n, "used_vsize": used, "fee_by_kb": rate}

    def insert_fee_epoch(self, height, used_vsize, fee_by_kb):
        assert self.in_tx and height not in self.fee_epochs
        self.fee_epochs[height] = (used_vsize, fee_by_kb)

    def get_latest_block(self):
        if not self.blocks:
            return None
        n = max(self.blocks)
        return {"height": n, "blockhash": self.blocks[n]}

    def get_block_hash(self, height):
        return self.blocks.get(height)

    def rollback_to(self, height):
        assert self.in_tx
        self.rollbacks.append(height)
        self.blocks = {k: v for k, v in self.blocks.items() if k <= height}
        self.vsizes = {k: v for k, v in self.vsizes.items() if k <= height}
        self.fee_epochs = {k: v for k, v in self.fee_epochs.items() if k <= height}

    def update_thread_pos(self, ids):
        assert self.in_tx
        self.thread_pos_calls.append(list(ids))
        return self.thread_pos_result


class FakeProtocol:
    def __init__(self, result=None, dirty=()):
        self.seen = []
        self.dirty_threads = set()
        self.block_vsize = 0
        self._result = result
        self._dirty = set(dirty)

    def reset_block(self):
        self.dirty_threads.clear()
        self.block_vsize = 0

    def process_tx(self, ctx):
        self.seen.append(ctx)
        self.dirty_threads |= self._dirty
        if self._result is not None:
            self.block_vsize += ctx.vsize
        return self._result

    def take_block_vsize(self):
        v = self.block_vsize
        self.block_vsize = 0
        return v

    def take_dirty_threads(self):
        ids = sorted(self.dirty_threads)
        self.dirty_threads.clear()
        return ids


def make_indexer(db, proto, **kw) -> Indexer:
    """偽物の DB・Protocol を渡す（型チェッカー向けに cast。実行時は何もしない）"""
    return Indexer(cast(Database, db), cast(Protocol, proto), **kw)


@pytest.fixture
def chain(monkeypatch):
    def install(c):
        monkeypatch.setattr(indexer, "rpc", c.rpc)
        indexer._fetch_tx.cache_clear()
        return c
    yield install
    indexer._fetch_tx.cache_clear()


def preload(db, chain_, upto):
    """DB に chain_ の start〜upto のブロックを処理済みとして入れる"""
    for n in sorted(chain_.blocks):
        if n <= upto:
            db.blocks[n] = bytes.fromhex(chain_.blocks[n][0])


# ================================================================================
# to_wat / _env_int
# ================================================================================

@pytest.mark.parametrize("value, wat", [
    (1, 100_000_000), (1.0, 100_000_000), (0.00078, 78_000), (0.00000001, 1),
    (0.1 + 0.2, 30_000_000), (12.5, 1_250_000_000), (Decimal("1.23456789"), 123_456_789),
    (0, 0), (0.0, 0), (210_000_000, 21_000_000_000_000_000),
])
def test_to_wat(value, wat):
    assert to_wat(value) == wat
    assert isinstance(to_wat(value), int)


def test_env_int(monkeypatch):
    monkeypatch.delenv("X_TEST", raising=False)
    with pytest.raises(EnvironmentError):
        _env_int("X_TEST")
    assert _env_int("X_TEST", 7) == 7
    monkeypatch.setenv("X_TEST", "12")
    assert _env_int("X_TEST") == 12
    monkeypatch.setenv("X_TEST", "de")
    assert _env_int("X_TEST", base=16) == 0xDE
    monkeypatch.setenv("X_TEST", "zz")
    with pytest.raises(ValueError):
        _env_int("X_TEST")


# ================================================================================
# 前Txの参照
# ================================================================================

def test_resolver_in_block_without_rpc(chain):
    c = chain(FakeChain(1, 1))
    parent = tx(1, 1, extra_vouts=[(P2PKH, 1.5)])
    resolve = _make_resolver({parent["txid"]: parent})
    assert resolve(Txid.fromhex(parent["txid"]), 1) == (bytes.fromhex(P2PKH), 150_000_000)
    assert c.calls == []


def test_resolver_uses_rpc_and_cache(chain):
    c = chain(FakeChain(1, 1))
    parent = tx(0, 9, extra_vouts=[(P2PKH, 0.5)])
    c.raw[parent["txid"]] = parent
    resolve = _make_resolver({})
    t = Txid.fromhex(parent["txid"])
    assert resolve(t, 1) == (bytes.fromhex(P2PKH), 50_000_000)
    assert resolve(t, 0) == (bytes.fromhex(OPRET), 0)
    assert [m for m, _ in c.calls] == ["getrawtransaction"]     # 2回目はキャッシュ
    assert c.calls[0][1] == [parent["txid"], True]


def test_resolver_rpc_error_propagates(chain):
    chain(FakeChain(1, 1))
    resolve = _make_resolver({})
    with pytest.raises(KeyError):
        resolve(Txid.fromhex("cd" * 32), 0)


# ================================================================================
# _build_context
# ================================================================================

def test_build_context():
    t = tx(10, 3, extra_vouts=[(P2PKH, 0.00078), ("00", 1)])
    resolver = object()
    c = Indexer._build_context(10, 3, t, 1234, resolver)
    assert (c.height, c.txindex, c.timestamp) == (10, 3, 1234)
    assert c.txid == Txid.fromhex(t["txid"]) and c.txid.hex() == t["txid"]
    assert c.outputs == [(bytes.fromhex(OPRET), 0), (bytes.fromhex(P2PKH), 78_000),
                         (b"\x00", 100_000_000)]
    assert c.inputs == [(Txid.fromhex("ab" * 32), 0)]
    assert c.resolve_prevout is resolver
    assert c.vsize == TX_VSIZE      # 最低手数料率の判定に使う（getblock の vsize）


def test_build_context_multisig_first():
    ms = "51" + "21" + "02" + "00" * 32 + "51ae"
    assert Indexer._build_context(1, 1, tx(1, 1, vout0=ms), 0, None) is not None


@pytest.mark.parametrize("t", [
    tx(1, 0, vout0=OPRET, coinbase=True),     # coinbase
    tx(1, 1, vout0=None),                     # 出力なし
    tx(1, 1, vout0=P2PKH),                    # 普通の送金
    tx(1, 1, vout0=""),                       # 空スクリプト
])
def test_build_context_skips(t):
    assert Indexer._build_context(1, 1, t, 0, None) is None


# ================================================================================
# sync
# ================================================================================


def test_sync_records_block_vsize_and_fee_epoch(chain):
    """有効な Tx の vsize をブロックごとに記録し、決定ブロックで手数料率を決める（仕様 1.1）"""
    n = FEE_EPOCH_BLOCKS
    chain(FakeChain(n - 2, n + 1, txs_per_block=3))      # coinbase ＋ 掲示板の Tx 2件
    db = FakeDB()
    make_indexer(db, FakeProtocol(result=MessageType.THREAD_POST), start_height=n - 2).sync()
    assert db.vsizes == {h: 2 * TX_VSIZE for h in range(n - 2, n + 2)}
    assert db.fee_epochs == {n: (3 * 2 * TX_VSIZE, MINIMUM_FEE_BY_KB)}     # 窓 (0, n] のうち DB にある3ブロック


def test_sync_invalid_txs_not_counted(chain):
    chain(FakeChain(1, 2, txs_per_block=3))
    db = FakeDB()
    make_indexer(db, FakeProtocol(result=None), start_height=1).sync()
    assert db.vsizes == {1: 0, 2: 0}
    assert db.fee_epochs == {}


def test_sync_from_empty(chain):
    c = chain(FakeChain(100, 103))
    db, proto = FakeDB(), FakeProtocol()
    assert make_indexer(db, proto, start_height=101).sync() == 3
    assert sorted(db.blocks) == [101, 102, 103]
    assert db.blocks[102] == bytes.fromhex(c.blocks[102][0])
    # coinbase は除外し、残りは高さ・txindex の順に渡す
    assert [(x.height, x.txindex) for x in proto.seen] == [(101, 1), (102, 1), (103, 1)]
    assert proto.seen[0].timestamp == 1_700_000_000 + 101


def test_sync_tx_order_within_block(chain):
    chain(FakeChain(1, 1, txs_per_block=5))
    proto = FakeProtocol()
    make_indexer(FakeDB(), proto, start_height=1).sync()
    assert [x.txindex for x in proto.seen] == [1, 2, 3, 4]


def test_sync_resumes_after_latest(chain):
    c = chain(FakeChain(100, 105))
    db = FakeDB()
    preload(db, c, 103)
    proto = FakeProtocol()
    assert make_indexer(db, proto, start_height=100).sync() == 2
    assert [x.height for x in proto.seen] == [104, 105]


def test_sync_confirmations(chain):
    chain(FakeChain(100, 105))
    db = FakeDB()
    assert make_indexer(db, FakeProtocol(), start_height=100, confirmations=2).sync() == 4
    assert max(db.blocks) == 103


def test_sync_nothing_to_do(chain):
    c = chain(FakeChain(100, 101))
    db = FakeDB()
    preload(db, c, 101)
    assert make_indexer(db, FakeProtocol(), start_height=100).sync() == 0


def test_sync_updates_dirty_threads(chain):
    chain(FakeChain(1, 2, txs_per_block=3))
    db = FakeDB()
    proto = FakeProtocol(result=MessageType.THREAD_POST, dirty={7, 3})
    make_indexer(db, proto, start_height=1).sync()
    assert db.thread_pos_calls == [[3, 7], [3, 7]]


def test_sync_clears_stale_dirty_threads(chain):
    chain(FakeChain(1, 1))
    db = FakeDB()
    proto = FakeProtocol()
    proto.dirty_threads.add(99)          # 前回の失敗で残ったもの
    make_indexer(db, proto, start_height=1).sync()
    assert db.thread_pos_calls == []


def test_sync_thread_pos_failure_rolls_back_block(chain):
    chain(FakeChain(1, 3))
    db = FakeDB()
    db.thread_pos_result = False
    proto = FakeProtocol(dirty={1})
    with pytest.raises(RuntimeError):
        make_indexer(db, proto, start_height=1).sync()
    assert db.blocks == {}               # 失敗したブロックは残らない


def test_sync_protocol_exception_rolls_back_block(chain):
    chain(FakeChain(1, 3))
    db = FakeDB()

    class Boom(FakeProtocol):
        def process_tx(self, ctx):
            if ctx.height == 2:
                raise ConnectionError("rpc")
            return None
    with pytest.raises(ConnectionError):
        make_indexer(db, Boom(), start_height=1).sync()
    assert sorted(db.blocks) == [1]


def test_sync_stop_event(chain):
    chain(FakeChain(1, 10))
    stop = threading.Event()
    db = FakeDB()

    class Stopper(FakeProtocol):
        def process_tx(self, ctx):
            if ctx.height == 3:
                stop.set()
            return None
    assert make_indexer(db, Stopper(), start_height=1, stop=stop).sync() == 3
    assert max(db.blocks) == 3


# ================================================================================
# reorg
# ================================================================================

def test_reorg_rolls_back_to_fork_point(chain):
    old = FakeChain(100, 110)
    new = chain(FakeChain(100, 111, fork="f", fork_from=106))
    db = FakeDB()
    preload(db, old, 110)
    proto = FakeProtocol()
    n = make_indexer(db, proto, start_height=100).sync()
    assert db.rollbacks == [105]
    assert n == 6                                    # 106〜111 を新チェーンで処理
    assert db.blocks[106] == bytes.fromhex(new.blocks[106][0])
    assert db.blocks[111] == bytes.fromhex(new.blocks[111][0])


def test_node_behind_on_same_chain_waits(chain):
    """ノードが遅れているだけ（同じチェーンの途中。-reindex の直後など）なら巻き戻さずに待つ（A-2）"""
    old = FakeChain(100, 110)
    chain(FakeChain(100, 107))                        # 同じチェーンだがノードが107まで
    db = FakeDB()
    preload(db, old, 110)
    assert make_indexer(db, FakeProtocol(), start_height=100).sync() == 0
    assert db.rollbacks == []
    assert max(db.blocks) == 110


def test_node_below_start_height_does_not_clear(chain):
    """ノードの高さが start_height より低くても、全消去しない（A-2）"""
    old = FakeChain(100, 110)
    chain(FakeChain(90, 95))
    db = FakeDB()
    preload(db, old, 110)
    assert make_indexer(db, FakeProtocol(), start_height=100).sync() == 0
    assert db.rollbacks == []
    assert max(db.blocks) == 110


def test_node_in_ibd_does_not_rollback(chain):
    """ノードが初回同期中（initialblockdownload）なら、ハッシュが違っても巻き戻さない"""
    old = FakeChain(100, 110)
    c = chain(FakeChain(100, 105, fork="e", fork_from=103))
    c.ibd = True
    db = FakeDB()
    preload(db, old, 110)
    assert make_indexer(db, FakeProtocol(), start_height=100).sync() == 0
    assert db.rollbacks == []


def test_reorg_to_shorter_chain(chain):
    """ノードがより短い別のチェーンに切り替わった（ノードの末尾のハッシュが DB と違う）なら、分岐点まで巻き戻す"""
    old = FakeChain(100, 110)
    chain(FakeChain(100, 107, fork="e", fork_from=105))
    db = FakeDB()
    preload(db, old, 110)
    make_indexer(db, FakeProtocol(), start_height=100).sync()
    assert db.rollbacks == [104]
    assert max(db.blocks) == 107


def test_waiting_warning_is_logged_once(chain, caplog):
    old = FakeChain(100, 110)
    chain(FakeChain(100, 107))
    db = FakeDB()
    preload(db, old, 110)
    ix = make_indexer(db, FakeProtocol(), start_height=100)
    with caplog.at_level(logging.WARNING, logger="indexer"):
        ix.sync()
        ix.sync()
    assert sum("追いつくのを待ちます" in r.getMessage() for r in caplog.records) == 1


def test_reorg_below_start_height_clears_all(chain):
    old = FakeChain(100, 103)
    chain(FakeChain(100, 103, fork="e", fork_from=100))
    db = FakeDB()
    preload(db, old, 103)
    make_indexer(db, FakeProtocol(), start_height=100).sync()
    assert db.rollbacks == [99]
    assert sorted(db.blocks) == [100, 101, 102, 103]


def test_no_reorg_no_rollback(chain):
    c = chain(FakeChain(100, 105))
    db = FakeDB()
    preload(db, c, 105)
    make_indexer(db, FakeProtocol(), start_height=100).sync()
    assert db.rollbacks == []


def test_chain_changes_during_sync(chain):
    """DB の末尾は一致しているが、次のブロックの previousblockhash が合わない"""
    c = chain(FakeChain(100, 105))
    db = FakeDB()
    preload(db, c, 102)
    db.blocks[102] = b"\x99" * 32                       # 末尾以外の確認は sync 中に行う
    c.blocks[102] = ("99" * 32, c.blocks[102][1])       # _handle_reorg は一致と判定
    assert make_indexer(db, FakeProtocol(), start_height=100).sync() == 0
    assert max(db.blocks) == 102


# ================================================================================
# run
# ================================================================================

def test_run_retries_after_error(monkeypatch):
    stop = threading.Event()
    waits = []
    ix = make_indexer(FakeDB(), FakeProtocol(), start_height=1, stop=stop)
    results = iter([RuntimeError("down"), 3, 0])

    def sync():
        r = next(results)
        if isinstance(r, Exception):
            raise r
        return r

    def wait(t):
        waits.append(t)
        if len(waits) == 2:
            stop.set()
    monkeypatch.setattr(ix, "sync", sync)
    monkeypatch.setattr(stop, "wait", wait)
    ix.run(poll_interval=5)
    # エラー後は RETRY_INTERVAL、処理があれば待たずに再実行、追いついたら poll_interval
    assert waits == [indexer.RETRY_INTERVAL, 5]


def test_run_stops_immediately_when_stopped():
    stop = threading.Event()
    stop.set()
    ix = make_indexer(FakeDB(), FakeProtocol(), start_height=1, stop=stop)
    ix.sync = lambda: pytest.fail("sync should not run")
    ix.run()

def test_repeated_failure_alerts_once_then_periodically(caplog):
    """同じ高さで失敗が続いたら、STUCK_ALERT_FAILURES 回目に ERROR を1回出す（B-3）"""
    db = FakeDB()
    ix = make_indexer(db, FakeProtocol(), start_height=100)
    with caplog.at_level(logging.ERROR, logger="indexer"):
        for _ in range(indexer.STUCK_ALERT_FAILURES - 1):
            ix._record_failure()
        assert not caplog.records
        ix._record_failure()
        assert len(caplog.records) == 1 and "ブロック 100 " in caplog.records[0].getMessage()
        for _ in range(indexer.STUCK_REPEAT_FAILURES - 1):
            ix._record_failure()
        assert len(caplog.records) == 1
        ix._record_failure()
        assert len(caplog.records) == 2
