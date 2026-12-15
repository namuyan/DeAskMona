"""webapi_core.py のテスト（FastAPI なしで、本物の Database と Protocol を使う）

* 読み取り：DB の行がレスポンスの表記（アドレス・txid・stxid・色）に正しく変換されること
* TX組み立て：作った未署名Txを本物の Protocol に通し、indexer が有効と判定すること
* 検査：仕様（WEB_API.md 5.2・5.3・6章）のエラーとステータスコード
"""
import hashlib
from decimal import Decimal
import struct
import threading
import time
from typing import Optional

import pytest
from pydantic import ValidationError

import webapi_core as core
from address import Address, ScriptSig
from database import Database, MAX_POSTS_PER_THREAD
from network import MAINNET
from protocol import POST_DELAY_K, MessageType, Protocol, TxContext
from transaction import MINIMUM_FEE_BY_KB, build_unsigned_tx, decode_binary_tx
from txobj import Txid

MAGIC = 0xDEDE
CFG = core.ApiConfig(network=MAINNET, magic=MAGIC)
H = 3_500_000                   # スレッドを作ったブロックの高さ
T = H << 6                      # そのスレッドの thread_id（height << 6 | 通番）
T2 = (H + 1) << 6               # 2つ目のスレッド（高さ H+1 で作成）
T0 = 1_760_000_000


def user(name: str) -> Address:
    return Address.p2pkh_from_hash160(hashlib.sha256(name.encode()).digest()[:20])


YANG, BOSSHI, MOCHA, RADEO = (user(n) for n in ("yang", "bosshi", "mocha", "radeo"))
P2WPKH = Address.p2wpkh_from_hash160(bytes(20))


def tx_n(n: int) -> Txid:
    return Txid(hashlib.sha256(n.to_bytes(8, "big")).digest())


def pos(height: int, txindex: int) -> int:
    return (height << 20) | txindex


def utxos(*values: int, owner_seed: int = 0) -> list[dict]:
    return [{"txid": tx_n(10_000 + owner_seed * 100 + i).hex(), "vout": i, "value": v}
            for i, v in enumerate(values)]


COIN = 100_000_000


class UtxoNode:
    """gettxout だけに答えるノードの偽物。utxos[(txid, vout)] = (金額 wat, scriptPubKey)。
    calls に問い合わせを記録する"""

    def __init__(self, utxos: dict[tuple[str, int], tuple[int, bytes]]) -> None:
        self.utxos = dict(utxos)
        self.calls: list[tuple[str, list[object]]] = []

    def __call__(self, method: str, params: list[object]) -> object:
        self.calls.append((method, params))
        assert method == "gettxout", method
        txid, vout, include_mempool = params
        assert include_mempool is True
        v = self.utxos.get((str(txid), int(str(vout))))
        if v is None:
            return None
        value, script = v
        return {"bestblock": "00" * 32, "confirmations": 3, "value": Decimal(value) / COIN,
                "scriptPubKey": {"hex": script.hex()}, "coinbase": False}


def node_for(req: core.BuildRequest) -> UtxoNode:
    """リクエストの申告どおりの UTXO を持つノード（申告が正しい場合）"""
    owner = bytes(Address.from_string(req.address))
    return UtxoNode({(u.txid, u.vout): (u.value, owner) for u in req.utxos})


# ================================================================================
# DB の準備
# ================================================================================

def make_board_db(path):
    """T（高さ H）: yang のスレッド（レス2件・投げ銭2件）、T2（高さ H+1）: radeo のスレッド（レスなし）"""
    with Database(path) as w:
        with w.block_transaction():
            for h in range(H, H + 10):
                w.insert_block(h, bytes([h % 256]) * 32, 0)
            assert w.insert_thread(T, H, 1, bytes(YANG), tx_n(1), "雑談スレ", "なんでも", T0)
            w.insert_thread_meta(T, H + 1, 1, tx_n(2), "tags", "雑談,初心者", T0)
            w.insert_thread_meta(T, H + 1, 1, tx_n(2), "homepage", "", T0)     # 削除済み
            assert w.insert_thread(T2, H + 1, 2, bytes(RADEO), tx_n(3), "2つ目", "", T0 + 90)
            w.insert_profile(bytes(BOSSHI), H + 2, 1, tx_n(4), "name", "ぼっし", T0)
            w.insert_profile(bytes(BOSSHI), H + 2, 1, tx_n(4), "bio", "", T0)
            w.insert_profile(bytes(MOCHA), H + 2, 2, tx_n(5), "name", "もか", T0)
            w.insert_profile(bytes(MOCHA), H + 3, 1, tx_n(6), "name", "", T0)  # 名前を削除
            assert w.insert_post(T, H + 6, 1, tx_n(7), bytes(BOSSHI), "こんにちは", 1000, T0 + 540)
            assert w.insert_post(T, H + 6, 2, tx_n(8), bytes(MOCHA), "どうも", 2000, T0 + 540)
            assert w.insert_tip(T, H + 7, 1, tx_n(9), bytes(MOCHA), 100_000, bytes(BOSSHI),
                                tx_n(7).short, "", 300, T0 + 630)
            assert w.insert_tip(T, H + 8, 1, tx_n(10), bytes(RADEO), 50_000, bytes(BOSSHI),
                                tx_n(7).short, "いいね", 400, T0 + 720)
            w.update_thread_pos([T])
    return path


@pytest.fixture
def db_path(tmp_path):
    return make_board_db(tmp_path / "bbs.db")


@pytest.fixture
def db(db_path):
    with Database(db_path, readonly=True) as d:
        yield d


# ================================================================================
# 読み取り
# ================================================================================

class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def polled(rpc, cfg=CFG, **kw) -> core.NodeStatus:
    """ノードを1回確かめた NodeStatus（webapi.create_app と同じ depth）。裏のスレッドは使わない"""
    node = core.NodeStatus(rpc, depth=cfg.confirmations + core.SYNC_TOLERANCE, **kw)
    node.refresh()
    return node


def info_of(db, rpc, cfg=CFG):
    return core.get_info(db, cfg, polled(rpc, cfg))


def test_info(db):
    r = info_of(db, FakeRpc())
    assert (r.network, r.magic, r.height, r.k, r.max_posts) == ("main", "dede", H + 9, 6, 1000)
    assert r.blockhash == block_hash(H + 9)
    assert (r.dust, r.min_fee_by_kb) == (78_000, 1_000_000)
    assert r.node == core.NodeInfo(height=H + 9, blockhash=block_hash(H + 9), initial_block_download=False)
    assert (r.behind, r.sync) == (0, "synced")


@pytest.mark.parametrize("kw, behind, sync", [
    ({"tip": H + 10}, 1, "synced"),                         # 新しいブロックの直後（許容幅 1）
    ({"tip": H + 11}, 2, "syncing"),
    ({"tip": H + 5000}, 4991, "syncing"),
    ({"tip": H + 10, "ibd": True}, 1, "node_syncing"),
    ({"hashes": {H + 9: "ee" * 32}}, 0, "syncing"),         # 同じ高さでハッシュが違う（reorg の処理待ち）
    ({"tip": H + 10, "hashes": {H + 9: "ee" * 32}}, 1, "syncing"),  # 末尾のブロックがノードのチェーンに無い
    ({"tip": H + 8}, 0, "synced"),                          # indexer が監視より先行（B-6）。H+8 のハッシュで比べる
    ({"tip": H + 8, "hashes": {H + 8: "ee" * 32}}, 0, "syncing"),   # ノードの方が短く、別の枝（reorg の処理待ち）
    ({"tip": H + 7}, 0, "syncing"),                         # ノードが許容幅より遅れている
])
def test_info_sync_states(db, kw, behind, sync):
    r = info_of(db, FakeRpc(**kw))
    assert (r.behind, r.sync) == (behind, sync)
    assert r.height == H + 9 and r.node is not None


def test_info_node_unreachable(db):
    r = info_of(db, FakeRpc(tip=None))
    assert (r.height, r.node, r.behind, r.sync) == (H + 9, None, None, "unknown")


@pytest.mark.parametrize("bad", [None, "x", {"blocks": "1", "bestblockhash": "ab" * 32},
                                 {"blocks": 1, "bestblockhash": "zz"}, {"blocks": True, "bestblockhash": "ab" * 32},
                                 {"blocks": 1, "bestblockhash": "ab" * 32, "initialblockdownload": "no"}])
def test_info_node_malformed(db, bad):
    r = info_of(db, lambda method, params: bad)
    assert (r.node, r.sync) == (None, "unknown")


def test_info_confirmations(db):
    """indexer が confirmations ブロック手前で止めている。比べるのはノードの同じ高さのハッシュ"""
    cfg = core.ApiConfig(network=MAINNET, magic=MAGIC, confirmations=2)
    rpc = FakeRpc(tip=H + 11)
    r = info_of(db, rpc, cfg)
    assert (r.behind, r.sync) == (0, "synced")
    assert ("getblockhash", [H + 9]) in rpc.calls
    assert info_of(db, FakeRpc(tip=H + 13), cfg).sync == "syncing"          # 2ブロック遅れ
    assert info_of(db, FakeRpc(tip=H + 11, hashes={H + 9: "ee" * 32}), cfg).sync == "syncing"
    assert info_of(db, FakeRpc(tip=H + 9), cfg).behind == 0                  # 末尾より先にいても 0


def test_info_empty_db(tmp_path):
    """indexer がまだ1ブロックも処理していなくても 200（同期の進み具合を見せるため）"""
    Database(tmp_path / "e.db").close()
    with Database(tmp_path / "e.db", readonly=True) as d:
        r = info_of(d, FakeRpc())
    assert (r.height, r.blockhash, r.behind, r.sync) == (None, None, None, "syncing")
    assert r.node is not None and r.node.height == H + 9


def methods(rpc) -> list[str]:
    return [m for m, _ in rpc.calls]


def test_node_status_reads_without_rpc():
    """読み取り（snapshot・tip・hash_at）は RPC を呼ばない。確かめる前は不明"""
    rpc = FakeRpc()
    node = core.NodeStatus(rpc)
    assert node.tip() is None and node.hash_at(H + 9) is None and rpc.calls == []
    node.refresh()
    assert methods(rpc) == ["getblockchaininfo", "getblockhash"]        # 末尾の1つ手前（depth=1）だけ引く
    assert rpc.calls[1] == ("getblockhash", [H + 8])
    for _ in range(5):
        assert node.tip().height == H + 9
        assert (node.hash_at(H + 9), node.hash_at(H + 8)) == (block_hash(H + 9), block_hash(H + 8))
    assert len(rpc.calls) == 2
    assert node.hash_at(H + 7) is None and node.hash_at(H + 10) is None and node.hash_at(-1) is None


def test_node_status_refetches_hashes_only_when_tip_changes():
    rpc = FakeRpc()
    node = core.NodeStatus(rpc, depth=3)
    node.refresh()
    assert [p for m, p in rpc.calls if m == "getblockhash"] == [[H + 6], [H + 7], [H + 8]]
    rpc.calls.clear()
    node.refresh()                                                      # 末尾が同じ：ハッシュは使い回す
    assert methods(rpc) == ["getblockchaininfo"]
    rpc.calls.clear()
    rpc.tip = H + 10
    node.refresh()                                                      # 末尾が変わった：引き直す
    assert [p for m, p in rpc.calls if m == "getblockhash"] == [[H + 7], [H + 8], [H + 9]]
    assert node.hash_at(H + 10) == block_hash(H + 10) and node.hash_at(H + 6) is None
    rpc.calls.clear()
    rpc.hashes = {H + 10: "ee" * 32}                                     # 同じ高さで末尾のハッシュが変わった（reorg）
    node.refresh()
    assert node.tip().blockhash == "ee" * 32
    assert len([m for m in methods(rpc) if m == "getblockhash"]) == 3


def test_node_status_retries_missing_hash():
    """引けなかった高さは、末尾が同じでも次の確認で引き直す"""
    fail = {"on": True}
    base = FakeRpc()

    def rpc(method, params):
        if method == "getblockhash" and fail["on"]:
            raise ConnectionError("refused")
        return base(method, params)

    node = core.NodeStatus(rpc)
    node.refresh()
    assert node.tip() is not None and node.hash_at(H + 8) is None
    fail["on"] = False
    node.refresh()
    assert node.hash_at(H + 8) == block_hash(H + 8)


def test_node_status_failure_and_recovery():
    rpc = FakeRpc(tip=None)
    node = core.NodeStatus(rpc)
    node.refresh()
    assert node.tip() is None and node.hash_at(H + 9) is None
    rpc.tip = H + 9
    node.refresh()
    assert node.tip().height == H + 9
    rpc.tip = None
    node.refresh()                                                      # 失敗したら前の結果は使わない
    assert node.tip() is None


def test_node_status_stale():
    """最後の確認から stale_after 秒を過ぎたら不明（裏のスレッドが止まったときの保険）"""
    clock = Clock()
    node = core.NodeStatus(FakeRpc(), stale_after=60.0, clock=clock)
    node.refresh()
    clock.now += 60.0
    assert node.tip() is not None
    clock.now += 0.1
    assert node.tip() is None and node.snapshot() == core.NodeSnapshot(None)
    node.refresh()
    assert node.tip() is not None


def test_node_status_slow_rpc_keeps_previous():
    """RPC に時間がかかっている間は、前の結果を返し続ける（読み取りは待たない）"""
    base = FakeRpc()
    gate = threading.Event()
    entered = threading.Event()

    def rpc(method, params):
        if method == "getblockchaininfo" and base.tip == H + 10:
            entered.set()
            gate.wait(5)
        return base(method, params)

    node = core.NodeStatus(rpc)
    node.refresh()
    base.tip = H + 10
    t = threading.Thread(target=node.refresh)
    t.start()
    assert entered.wait(5)
    t0 = time.monotonic()
    assert node.tip().height == H + 9                                   # 確認の途中：前の結果
    assert time.monotonic() - t0 < 0.5
    gate.set()
    t.join(5)
    assert node.tip().height == H + 10


def test_node_status_snapshot_is_consistent(db):
    """sync_status は1つのスナップショットから末尾とハッシュを取る"""
    node = polled(FakeRpc(tip=H + 10))
    snap = node.snapshot()
    assert snap.tip is not None and snap.hash_at(H + 9) == block_hash(H + 9)
    assert core.sync_status(db, CFG, node).sync == "synced"


def test_node_status_background_thread():
    rpc = FakeRpc()
    node = core.NodeStatus(rpc, interval=0.01)
    assert not node.running
    node.start()
    try:
        assert node.running
        assert node.tip() is not None and node.tip().height == H + 9   # start() は最初の確認を待つ
        rpc.tip = H + 10
        deadline = time.monotonic() + 5
        while node.tip().height != H + 10 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert node.tip().height == H + 10
        node.start()                                                    # 2回目は何もしない
    finally:
        node.stop()
    assert not node.running
    n = len(rpc.calls)
    time.sleep(0.05)
    assert len(rpc.calls) == n                                          # 止めた後は問い合わせない
    node.start()                                                        # 止めた後にもう一度始められる
    try:
        assert node.running
    finally:
        node.stop()


def test_node_status_start_does_not_wait_forever():
    """ノードが応答しなくても、start() は first_wait 秒で戻る"""
    gate = threading.Event()

    def rpc(method, params):
        gate.wait(5)
        raise ConnectionError("timeout")

    node = core.NodeStatus(rpc)
    t0 = time.monotonic()
    node.start(first_wait=0.1)
    try:
        assert time.monotonic() - t0 < 2
        assert node.tip() is None
    finally:
        gate.set()
        node.stop()


def test_node_status_thread_survives_unexpected_error():
    calls = {"n": 0}

    def rpc(method, params):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ZeroDivisionError("bug")                              # 想定外の例外
        return FakeRpc()(method, params)

    node = core.NodeStatus(rpc, interval=0.01)
    node.start(first_wait=0)
    try:
        deadline = time.monotonic() + 5
        while node.tip() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert node.tip() is not None and node.running
    finally:
        node.stop()


def test_node_status_getblockhash_failure(db):
    """末尾より前のハッシュが引けなければ、確かめられないので syncing"""
    def rpc(method, params):
        if method == "getblockchaininfo":
            return {"blocks": H + 10, "bestblockhash": block_hash(H + 10)}
        raise ConnectionError("refused")
    r = info_of(db, rpc)
    assert (r.behind, r.sync) == (1, "syncing")


@pytest.mark.parametrize("kw, needle", [
    ({"tip": None}, "ノードに接続できない"),
    ({"ibd": True}, "ノードが同期中"),
    ({"tip": H + 15}, "あと 6 ブロック"),
    ({"hashes": {H + 9: "ee" * 32}}, "reorg"),
    ({"tip": H + 7}, "ノードが indexer より遅れている"),
])
def test_require_synced_rejects(db, kw, needle):
    st = core.sync_status(db, CFG, polled(FakeRpc(**kw)))
    with pytest.raises(core.ApiError) as e:
        core.require_synced(st)
    assert e.value.status == 503 and needle in e.value.detail


def test_require_synced_empty_db(tmp_path):
    Database(tmp_path / "e.db").close()
    with Database(tmp_path / "e.db", readonly=True) as d:
        st = core.sync_status(d, CFG, polled(FakeRpc()))
    with pytest.raises(core.ApiError) as e:
        core.require_synced(st)
    assert e.value.status == 503 and "1ブロックも" in e.value.detail


@pytest.mark.parametrize("tip", [H + 9, H + 10])
def test_require_synced_passes(db, tip):
    core.require_synced(core.sync_status(db, CFG, polled(FakeRpc(tip=tip))))


def test_threads(db):
    r = core.list_threads(db, None, 20)
    assert [t.thread_id for t in r.threads] == [T, T2]         # T は投げ銭が最新
    t = r.threads[0]
    assert (t.title, t.description, t.created_at) == ("雑談スレ", "なんでも", T0)
    assert (t.post_count, t.tip_total, t.fee_total) == (2, 150_000, 3700)
    assert t.last_pos == pos(H + 8, 1)
    page2 = core.list_threads(db, t.last_pos, 20)
    assert [x.thread_id for x in page2.threads] == [T2]
    assert r.threads[1].description == ""


def test_thread_detail(db):
    d = core.get_thread_detail(db, T)
    assert d.meta == {"tags": "雑談,初心者"}                    # description と削除済みは meta に入れない
    assert d.description == "なんでも"
    assert d.txid == tx_n(1).hex()
    assert d.author == YANG.encode()
    assert d.authors == {YANG.encode(): core.AuthorInfo(name=None, color=core.color_of(bytes(YANG)))}
    assert (d.state, d.postable_height) == ("open", H + POST_DELAY_K)
    assert core.postable_height(T | 5) == H + POST_DELAY_K           # 通番があっても作成ブロックの高さから


def test_thread_detail_missing(db):
    with pytest.raises(core.ApiError) as e:
        core.get_thread_detail(db, 1)
    assert e.value.status == 404


@pytest.mark.parametrize("latest, count, state", [
    (H + 4, 0, "waiting"),          # 次のブロック H+5 < H+K
    (H + 5, 0, "open"),             # 次のブロック H+6 = H+K
    (H + 100, 999, "open"),
    (H + 100, 1000, "full"),
    (H + 4, 1000, "full"),
])
def test_thread_state(latest, count, state):
    assert core.thread_state(T, count, latest) == state


def test_color():
    script = bytes(YANG)
    assert core.color_of(script) == "#" + hashlib.sha256(script).hexdigest()[:6]


def test_posts(db):
    r = core.list_posts(db, T, None, None, 50)
    assert [p.no for p in r.posts] == [1, 2]
    p1, p2 = r.posts
    assert (p1.txid, p1.stxid, p1.author, p1.body, p1.fee) == \
        (tx_n(7).hex(), tx_n(7).hex()[:8], BOSSHI.encode(), "こんにちは", 1000)
    assert (p1.tip_total, p2.tip_total) == (150_000, 0)
    assert p1.pos == pos(H + 6, 1)
    assert r.authors[BOSSHI.encode()].name == "ぼっし"
    assert r.authors[MOCHA.encode()].name is None              # 削除済みは null
    assert r.authors[MOCHA.encode()].color == core.color_of(bytes(MOCHA))
    assert [p.no for p in core.list_posts(db, T, p2.pos, None, 50).posts] == [1]
    assert [p.no for p in core.list_posts(db, T, None, p1.pos, 50).posts] == [2]
    assert core.list_posts(db, T2, None, None, 50) == core.PostsResponse(posts=[], authors={})


@pytest.mark.parametrize("args, status", [
    ((T, 1, 1, 50), 422),           # before_pos と after_pos の同時指定
    ((1, None, None, 50), 404),
])
def test_posts_errors(db, args, status):
    with pytest.raises(core.ApiError) as e:
        core.list_posts(db, *args)
    assert e.value.status == status


def test_post_by_stxid(db):
    r = core.get_post(db, T, tx_n(8).hex()[:8])
    assert (r.post.no, r.post.body) == (2, "どうも")
    assert set(r.authors) == {MOCHA.encode()}
    for stxid, status in [("00000000", 404), ("zz", 422)]:
        with pytest.raises(core.ApiError) as e:
            core.get_post(db, T, stxid)
        assert e.value.status == status


def test_user(db):
    r = core.get_user(db, BOSSHI.encode())
    assert r.profile == {"name": "ぼっし"}                     # 空文字（削除）の bio は除外
    assert (r.tip_sent_total, r.tip_received_total) == (0, 150_000)
    assert r.color == core.color_of(bytes(BOSSHI))
    empty = core.get_user(db, P2WPKH.encode())
    assert (empty.profile, empty.tip_sent_total, empty.tip_received_total) == ({}, 0, 0)


def test_user_invalid_address(db):
    for bad in ("mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA", "not-an-address"):     # テストネットのアドレス
        with pytest.raises(core.ApiError) as e:
            core.get_user(db, bad)
        assert e.value.status == 422


def test_user_tips(db):
    r = core.list_user_tips(db, BOSSHI.encode(), None, 25)
    assert [(t.direction, t.counterparty, t.amount) for t in r.tips] == [
        ("received", RADEO.encode(), 50_000), ("received", MOCHA.encode(), 100_000)]
    assert r.tips[0].thread_title == "雑談スレ"
    assert r.tips[0].comment == "いいね"
    assert r.tips[0].target_stxid == tx_n(7).hex()[:8]
    assert set(r.authors) == {RADEO.encode(), MOCHA.encode()}
    sent = core.list_user_tips(db, MOCHA.encode(), None, 25)
    assert [(t.direction, t.counterparty) for t in sent.tips] == [("sent", BOSSHI.encode())]
    older = core.list_user_tips(db, BOSSHI.encode(), r.tips[0].pos, 25)
    assert [t.amount for t in older.tips] == [100_000]


# ================================================================================
# TX組み立て：作ったTxを本物の Protocol に通す
# ================================================================================

def apply(db_path, res: core.BuildResponse, sender: Address, values: list[int],
          height: int, txindex: int = 5) -> MessageType:
    """未署名Txを、height のブロックに入ったものとして indexer の Protocol で処理する"""
    ins, outs = decode_binary_tx(bytes.fromhex(res.unsigned_tx))
    prev = {(bytes(txid), vout): v for (txid, vout, _, _), v in zip(ins, values)}
    ctx = TxContext(height, txindex, Txid(hashlib.sha256(res.unsigned_tx.encode()).digest()),
                    T0 + 9999, [(bytes(s), a) for s, a in outs],
                    [(txid, vout) for txid, vout, _, _ in ins],
                    lambda txid, vout: (bytes(sender), prev[(bytes(txid), vout)]),
                    res.fee * 1000 // MINIMUM_FEE_BY_KB)     # vsize = builder の見積もり（署名後の最大サイズ）
    with Database(db_path) as w:
        proto = Protocol(w, MAGIC)
        with w.block_transaction():
            mtype = proto.process_tx(ctx)
            w.update_thread_pos(proto.take_dirty_threads())
    assert mtype is not None, "indexer が無効と判定した"
    return mtype


def test_build_thread_create(db_path, db):
    req = core.ThreadCreateRequest(address=YANG.encode(), utxos=utxos(COIN),
                                   title="新スレ", description="説明\n2行目")
    res = core.build_thread_create(db, CFG, req, node_for(req))
    assert apply(db_path, res, YANG, [COIN], height=H + 20) == MessageType.THREAD_CREATE
    with Database(db_path, readonly=True) as d:
        t = d.get_thread((H + 20) << 6)
        assert (t["title"], t["description"], bytes(t["author"])) == ("新スレ", "説明\n2行目", bytes(YANG))
    assert res.inputs_used == 1 and res.tip_amount == 0
    assert res.total_cost == res.fee + res.dust_total


def test_build_thread_meta(db_path, db):
    req = core.ThreadMetaRequest(address=YANG.encode(), utxos=utxos(COIN), thread_id=T,
                                 meta={"description": "新しい説明", "tags": " a , b,c "})
    res = core.build_thread_meta(db, CFG, req, node_for(req))
    assert apply(db_path, res, YANG, [COIN], height=H + 20) == MessageType.THREAD_META
    d = core.get_thread_detail(db, T)
    assert (d.description, d.meta) == ("新しい説明", {"tags": "a,b,c"})   # tags は空白を除いて保存


def test_build_thread_meta_delete_with_empty(db_path, db):
    req = core.ThreadMetaRequest(address=YANG.encode(), utxos=utxos(COIN), thread_id=T,
                                 meta={"tags": ""})
    apply(db_path, core.build_thread_meta(db, CFG, req, node_for(req)), YANG, [COIN], height=H + 20)
    assert core.get_thread_detail(db, T).meta == {}


def test_build_thread_post(db_path, db):
    req = core.ThreadPostRequest(address=RADEO.encode(), utxos=utxos(COIN), thread_id=T,
                                 body="3つ目 >>" + tx_n(7).hex()[:8])
    res = core.build_thread_post(db, CFG, req, node_for(req))
    assert apply(db_path, res, RADEO, [COIN], height=H + 20) == MessageType.THREAD_POST
    posts = core.list_posts(db, T, None, None, 50).posts
    assert [p.no for p in posts] == [1, 2, 3] and posts[-1].author == RADEO.encode()


def test_build_thread_post_max_body(db_path, db):
    body = "あ" * 113 + "x"                                     # 340バイト
    req = core.ThreadPostRequest(address=RADEO.encode(), utxos=utxos(COIN), thread_id=T, body=body)
    res = core.build_thread_post(db, CFG, req, node_for(req))
    assert res.data_size == 6 + 5 + 340
    apply(db_path, res, RADEO, [COIN], height=H + 20)


def test_build_thread_tipping(db_path, db):
    req = core.ThreadTippingRequest(address=YANG.encode(), utxos=utxos(COIN), thread_id=T,
                                    target_stxid=tx_n(8).hex()[:8].upper(), target_txid=tx_n(8).hex(),
                                    amount=78_000)
    res = core.build_thread_tipping(db, CFG, req, node_for(req))
    assert (res.tip_amount, res.total_cost) == (78_000, res.fee + res.dust_total + 78_000)
    _, outs = decode_binary_tx(bytes.fromhex(res.unsigned_tx))
    assert outs[1] == (MOCHA, 78_000)                          # データ出力の直後が投げ銭先
    assert apply(db_path, res, YANG, [COIN], height=H + 20) == MessageType.THREAD_TIPPING
    assert core.list_posts(db, T, None, None, 50).posts[1].tip_total == 78_000


def test_build_profile_meta(db_path, db):
    profile = {"name": "やん", "bio": "よろしく\nね", "icon": "🐈", "url1": "https://example.com/a?b=c",
               "url2": ""}
    req = core.ProfileMetaRequest(address=YANG.encode(), utxos=utxos(COIN), profile=profile)
    res = core.build_profile_meta(db, CFG, req, node_for(req))
    assert apply(db_path, res, YANG, [COIN], height=H + 20) == MessageType.PROFILE_META
    assert core.get_user(db, YANG.encode()).profile == {
        "name": "やん", "bio": "よろしく\nね", "icon": "🐈", "url1": "https://example.com/a?b=c"}


# ---- UTXO の選び方 ----

def test_utxo_selection_uses_largest_first(db):
    req = core.ThreadPostRequest(address=RADEO.encode(), thread_id=T, body="x",
                                 utxos=utxos(100_000, 5 * COIN, 200_000))
    res = core.build_thread_post(db, CFG, req, node_for(req))
    ins, _ = decode_binary_tx(bytes.fromhex(res.unsigned_tx))
    assert res.inputs_used == 1 and ins[0][1] == 1             # 5 MONA の UTXO だけ
    assert ins[0][2] == ScriptSig(bytes(RADEO))                # 仮の scriptSig は送信元の scriptPubKey


def test_utxo_selection_adds_inputs_until_enough(db):
    req = core.ThreadPostRequest(address=RADEO.encode(), thread_id=T, body="x",
                                 utxos=utxos(*([200_000] * 5)))
    res = core.build_thread_post(db, CFG, req, node_for(req))
    assert 1 < res.inputs_used < 5


def test_insufficient_funds(db):
    req = core.ThreadPostRequest(address=RADEO.encode(), thread_id=T, body="x",
                                 utxos=utxos(100_000, 50_000))
    with pytest.raises(core.ApiError) as e:
        core.build_thread_post(db, CFG, req, node_for(req))
    assert e.value.status == 400


# ---- リクエストの形式（Pydantic → 422） ----

@pytest.mark.parametrize("kw", [
    {"address": P2WPKH.encode()},                                       # P2PKH 以外
    {"address": "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA"},                   # テストネットのアドレス
    {"utxos": []},
    {"utxos": utxos(COIN) * 2},                                         # 同じ UTXO の重複
    {"utxos": [{"txid": "ab", "vout": 0, "value": 1}]},
    {"utxos": [{"txid": "ab" * 32, "vout": 0, "value": -1}]},
    {"comment": "コメント"},                                            # 未定義のフィールド
])
def test_request_format_errors(kw):
    base = {"address": YANG.encode(), "utxos": utxos(COIN), "thread_id": H, "body": "x"}
    with pytest.raises(ValidationError):
        core.ThreadPostRequest(**{**base, **kw})


def test_request_accepts_uppercase_hex():
    req = core.ThreadTippingRequest(address=YANG.encode(), thread_id=T, target_stxid="ABCDEF01",
                                    target_txid="ABCDEF01" + "CD" * 28,
                                    amount=78_000, utxos=[{"txid": "AB" * 32, "vout": 0, "value": 1}])
    assert (req.target_stxid, req.utxos[0].txid) == ("abcdef01", "ab" * 32)
    assert req.target_txid == "abcdef01" + "cd" * 28


# ---- 種別ごとの検査（400 / 404 / 409） ----

def err(fn, *args) -> int:
    with pytest.raises(core.ApiError) as e:
        fn(*args)
    return e.value.status


@pytest.mark.parametrize("title, desc", [
    ("", ""),
    ("あ" * 31, ""),                         # 31文字
    ("𠀋" * 25, ""),                         # 25文字だが 100バイト
    ("改行\nあり", ""),
    ("タブ\tあり", ""),
    ("t", "制御\x07文字"),
    ("t", "\ud800"),                          # UTF-8 にできない
    ("t", "あ" * 120),                        # データ長が 368 を超える
])
def test_thread_create_invalid(title, desc, db):
    req = core.ThreadCreateRequest(address=YANG.encode(), utxos=utxos(COIN), title=title, description=desc)
    assert err(core.build_thread_create, db, CFG, req, node_for(req)) == 400


def test_thread_create_title_limits(db):
    ok = core.ThreadCreateRequest(address=YANG.encode(), utxos=utxos(COIN), title="あ" * 30, description="")
    assert core.build_thread_create(db, CFG, ok, node_for(ok)).data_size == 6 + 1 + 90 + 1


@pytest.mark.parametrize("address, meta, status", [
    (RADEO, {"description": "乗っ取り"}, 409),                 # 作成者ではない
    (YANG, {"title": "変更"}, 400),                             # title は変更不可（ホワイトリスト外）
    (YANG, {"homepage": "http://x"}, 400),
    (YANG, {"tags": "a,,b"}, 400),
    (YANG, {"tags": "a,b,a"}, 400),
    (YANG, {"tags": "1,2,3,4,5,6"}, 400),
    (YANG, {"tags": "a\nb"}, 400),
])
def test_thread_meta_invalid(db, address, meta, status):
    req = core.ThreadMetaRequest(address=address.encode(), utxos=utxos(COIN), thread_id=T, meta=meta)
    assert err(core.build_thread_meta, db, CFG, req, node_for(req)) == status


def test_thread_meta_missing_thread(db):
    req = core.ThreadMetaRequest(address=YANG.encode(), utxos=utxos(COIN), thread_id=1,
                                 meta={"description": "x"})
    assert err(core.build_thread_meta, db, CFG, req, node_for(req)) == 404


@pytest.mark.parametrize("thread_id, body, status", [
    (T, "", 400),
    (T, "あ" * 114, 400),                    # 342バイト
    (T, "制御\x00文字", 400),
    (1, "x", 404),
])
def test_thread_post_invalid(db, thread_id, body, status):
    req = core.ThreadPostRequest(address=RADEO.encode(), utxos=utxos(COIN), thread_id=thread_id, body=body)
    assert err(core.build_thread_post, db, CFG, req, node_for(req)) == status


def test_thread_post_waiting_and_full(tmp_path):
    path = tmp_path / "w.db"
    with Database(path) as w:
        with w.block_transaction():
            w.insert_block(H, bytes(32), 0)
            w.insert_thread(T, H, 1, bytes(YANG), tx_n(1), "t", "", T0)
            w.insert_block(H + 1, bytes(32), 0)
            w.insert_thread(T2, H + 1, 1, bytes(YANG), tx_n(2), "t2", "", T0)
            for i in range(MAX_POSTS_PER_THREAD):
                w.insert_post(T, H + 1, 10 + i, tx_n(100 + i), bytes(RADEO), "x", 0, T0)
    with Database(path, readonly=True) as d:
        for tid in (T, T2):                 # T は1000件、T2 は K ブロック経っていない
            req = core.ThreadPostRequest(address=RADEO.encode(), utxos=utxos(COIN), thread_id=tid, body="x")
            assert err(core.build_thread_post, d, CFG, req, node_for(req)) == 409
        assert core.get_thread_detail(d, T).state == "full"
        assert core.get_thread_detail(d, T2).state == "waiting"


@pytest.mark.parametrize("address, thread_id, stxid, amount, status", [
    (YANG, T, tx_n(8).hex()[:8], 77_999, 400),                 # dust 未満
    (MOCHA, T, tx_n(8).hex()[:8], 78_000, 400),                # 自分のポスト
    (YANG, T, "00000000", 78_000, 404),                        # 対象なし
    (YANG, 1, tx_n(8).hex()[:8], 78_000, 404),                 # スレッドなし
])
def test_thread_tipping_invalid(db, address, thread_id, stxid, amount, status):
    req = core.ThreadTippingRequest(address=address.encode(), utxos=utxos(COIN), thread_id=thread_id,
                                    target_stxid=stxid, target_txid=stxid + tx_n(8).hex()[8:],
                                    amount=amount)
    assert err(core.build_thread_tipping, db, CFG, req, node_for(req)) == status


@pytest.mark.parametrize("profile", [
    {"nickname": "x"},
    {"name": "あ" * 16},                     # 16文字
    {"name": "𠀋" * 13},                     # 13文字だが 52バイト
    {"name": "改行\nあり"},
    {"icon": "😀😀"},
    {"icon": "あ"},
    {"url1": "javascript:alert(1)"},
    {"url2": "ftp://example.com"},
    {"url1": "https://example.com/\"onmouseover"},
    {"bio": "制御\x1b文字"},
])
def test_profile_invalid(profile, db):
    req = core.ProfileMetaRequest(address=YANG.encode(), utxos=utxos(COIN), profile=profile)
    assert err(core.build_profile_meta, db, CFG, req, node_for(req)) == 400


def test_profile_empty_values_delete_any_key(db):
    req = core.ProfileMetaRequest(address=YANG.encode(), utxos=utxos(COIN),
                                  profile={k: "" for k in core.PROFILE_KEYS})
    core.build_profile_meta(db, CFG, req, node_for(req))


@pytest.mark.parametrize("url, ok", [
    ("https://example.com", True),
    ("http://example.com:8080/path?q=1#f", True),
    ("HTTPS://Example.com", True),
    ("https://ja.wikipedia.org/wiki/モナコイン", True),
    ("https://", False),
    ("https:///path", False),
    ("https:example.com", False),
    ("//example.com", False),
    ("javascript:alert(1)", False),
    ("data:text/html,x", False),
    ("https://good.example@evil.example", False),
    ("https://example.com/a b", False),
    ("https://example.com/　", False),
    ("https://example.com/<script>", False),
    ("https://example.com\\@evil", False),
    ("https://example.com:99999", False),
    ("", False),
])
def test_is_valid_url(url, ok):
    assert core.is_valid_url(url) is ok


# ================================================================================
# broadcast
# ================================================================================

FAKE_SIG = bytes([0x30, 69]) + bytes(69) + b"\x01"          # DER 風の署名 + sighash（72バイト）
FAKE_PUB = b"\x02" + bytes(32)
SIGNED_SCRIPT = ScriptSig(bytes([len(FAKE_SIG)]) + FAKE_SIG + bytes([33]) + FAKE_PUB)
UNCOMPRESSED_SCRIPT = ScriptSig(bytes([len(FAKE_SIG)]) + FAKE_SIG + bytes([65]) + b"\x04" + bytes(64))


def signed_tx(data: bytes, sig: ScriptSig = SIGNED_SCRIPT) -> str:
    """署名済みと同じ形の Tx（署名の中身は検証しない）"""
    return build_unsigned_tx([(tx_n(1), 0, sig, COIN)], YANG, data).binary.hex()


def board_data(magic: int = MAGIC) -> bytes:
    return core.encode_message(magic, MessageType.THREAD_POST, T.to_bytes(4, "big") + b"\x00hello")


def block_hash(height: int) -> str:
    """make_board_db と同じ、高さ height のブロックハッシュ（RPC 表記）"""
    return bytes([height % 256]).hex() * 32


class FakeRpc:
    """ノードの RPC の偽物。
    * getblockchaininfo / getblockhash：末尾 tip のチェーン（既定は make_board_db の末尾 H+9 ＝ 同期済み）。
      tip が None ならノードに接続できない（ConnectionError）。hashes で特定の高さのハッシュを差し替える（reorg）
    * getrawtransaction：known にある txid ならその Tx の hex（中身は使わない）、無ければノードと同じエラー
    * それ以外（sendrawtransaction）：result を返す。exc があればそれを投げる"""

    def __init__(self, result: object = "ab" * 32, exc: object = None, tip: Optional[int] = H + 9,
                 ibd: bool = False, hashes: Optional[dict[int, str]] = None,
                 known: Optional[set[str]] = None) -> None:
        self.calls: list[tuple[str, list[object]]] = []
        self.result = result
        self.exc = exc
        self.tip = tip
        self.ibd = ibd
        self.hashes = dict(hashes or {})
        self.known = set(known or ())

    def hash(self, height: int) -> str:
        return self.hashes.get(height, block_hash(height))

    def __call__(self, method: str, params: list[object]) -> object:
        self.calls.append((method, params))
        if method in ("getblockchaininfo", "getblockhash"):
            if self.tip is None:
                raise ConnectionError("connection refused")
            if method == "getblockchaininfo":
                return {"chain": "main", "blocks": self.tip, "bestblockhash": self.hash(self.tip),
                        "initialblockdownload": self.ibd}
            h = params[0]
            if not isinstance(h, int) or not 0 <= h <= self.tip:
                raise RuntimeError({"code": -8, "message": "Block height out of range"})
            return self.hash(h)
        if method == "gettxout":
            return None         # 入力の金額は引けない（broadcast の手数料率の検査は行わない）
        if method == "getrawtransaction":
            if params[0] in self.known:
                return "0100000000"
            raise RuntimeError({"code": -5, "message": "No such mempool or blockchain transaction. "
                                                       "Use gettransaction for wallet transactions."})
        if isinstance(self.exc, BaseException):
            raise self.exc
        return self.result

    def sent(self) -> list[tuple[str, list[object]]]:
        """sendrawtransaction の呼び出しだけ"""
        return [c for c in self.calls if c[0] == "sendrawtransaction"]

    def calls_without_utxo(self) -> list[tuple[str, list[object]]]:
        """gettxout（手数料率の検査のための入力の照会）を除いた呼び出し"""
        return [c for c in self.calls if c[0] != "gettxout"]


def test_broadcast_ok(db):
    rpc = FakeRpc()
    tx = signed_tx(board_data())
    r = core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=tx.upper()), rpc)
    assert r.txid == "ab" * 32
    assert rpc.calls_without_utxo() == [("sendrawtransaction", [tx])]


@pytest.mark.parametrize("tx", [
    "00" * 20,                                                  # 解析できない
    signed_tx(board_data()) + "00",                             # 末尾の余り
    signed_tx(board_data(), ScriptSig(b"")),                    # 未署名
    signed_tx(board_data(), ScriptSig(bytes(YANG))),            # 未署名（build の仮の scriptSig のまま）
    signed_tx(board_data(magic=0xDE01)),                        # 別の掲示板（magic 違い）
    signed_tx(struct.pack(">HBBH", MAGIC, 0x99, 1, 1) + b"x"),   # 未定義の message_type
    signed_tx(struct.pack(">HBBH", MAGIC, 0x10, 2, 1) + b"x"),   # 未来の proto_ver
    signed_tx(struct.pack(">HBBH", MAGIC, 0x10, 1, 363) + bytes(26)),   # body_size > 362
    signed_tx(board_data() + b"\x00"),                          # Header + body_size より後ろにデータがある（余り）
    signed_tx(b"hello world"),                                  # 掲示板のデータではない
])
def test_broadcast_rejected_before_rpc(tx, db):
    rpc = FakeRpc()
    with pytest.raises(core.ApiError) as e:
        core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=tx), rpc)
    assert e.value.status == 400
    assert rpc.calls == []


@pytest.mark.parametrize("scripts", [
    [UNCOMPRESSED_SCRIPT],
    [SIGNED_SCRIPT, UNCOMPRESSED_SCRIPT],        # 1つでも非圧縮なら拒否する
])
def test_broadcast_rejects_uncompressed_pubkey(scripts, db):
    """非圧縮の公開鍵は、手数料の見積もりが足りず最低手数料率を下回りうるので、ノードに送らない"""
    inputs = [(tx_n(i + 1), 0, sig, COIN) for i, sig in enumerate(scripts)]
    tx = build_unsigned_tx(inputs, YANG, board_data()).binary.hex()
    rpc = FakeRpc()
    with pytest.raises(core.ApiError) as e:
        core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=tx), rpc)
    assert e.value.status == 400
    assert "非圧縮" in e.value.detail
    assert rpc.calls == []


def test_broadcast_accepts_compressed_pubkeys(db):
    """圧縮鍵（02／03 で始まる33バイト）の入力は、複数あっても送る"""
    other = ScriptSig(bytes([len(FAKE_SIG)]) + FAKE_SIG + bytes([33]) + b"\x03" + bytes(32))
    inputs = [(tx_n(1), 0, SIGNED_SCRIPT, COIN), (tx_n(2), 0, other, COIN)]
    tx = build_unsigned_tx(inputs, YANG, board_data()).binary.hex()
    rpc = FakeRpc()
    assert core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=tx), rpc).txid == "ab" * 32


def test_broadcast_too_large():
    with pytest.raises(ValidationError):
        core.BroadcastRequest(signed_tx="00" * (core.MAX_SIGNED_TX_BYTES + 1))


def test_broadcast_node_rejects(db):
    rpc = FakeRpc(exc=RuntimeError({"code": -26, "message": "min relay fee not met"}))
    with pytest.raises(core.ApiError) as e:
        core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=signed_tx(board_data())), rpc)
    assert e.value.status == 400 and "min relay fee not met" in e.value.detail


def test_broadcast_node_unreachable(db):
    rpc = FakeRpc(exc=ConnectionError("refused"))
    with pytest.raises(core.ApiError) as e:
        core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=signed_tx(board_data())), rpc)
    assert e.value.status == 503


# ---- 同じ Tx がすでにノードにあるときの拒否（層D の D3 r4：二重投稿の防止） ----

MISSING = RuntimeError({"code": -25, "message": "bad-txns-inputs-missingorspent"})


def test_txid_of_raw():
    tx = bytes.fromhex(signed_tx(board_data()))
    assert core.txid_of_raw(tx) == hashlib.sha256(hashlib.sha256(tx).digest()).digest()[::-1].hex()


@pytest.mark.parametrize("message", [
    "bad-txns-inputs-missingorspent",                   # 承認済みで、出力がすべて使われている（r4）
    "Transaction already in block chain",               # 承認済みで、出力が残っている（r3）
    "txn-already-in-mempool",
])
def test_broadcast_rejected_but_known_is_success(message, db):
    tx = signed_tx(board_data())
    txid = core.txid_of_raw(bytes.fromhex(tx))
    rpc = FakeRpc(exc=RuntimeError({"code": -25, "message": message}), known={txid})
    r = core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=tx), rpc)
    assert r.txid == txid
    assert rpc.calls_without_utxo() == [("sendrawtransaction", [tx]), ("getrawtransaction", [txid, False])]


def test_broadcast_rejected_and_unknown_is_400(db):
    """入力を別の Tx に使われた（r5）：ノードにその txid は無いので、拒否の理由をそのまま返す"""
    tx = signed_tx(board_data())
    rpc = FakeRpc(exc=MISSING, known={"cd" * 32})
    with pytest.raises(core.ApiError) as e:
        core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=tx), rpc)
    assert e.value.status == 400 and e.value.detail == "ノードが拒否しました: bad-txns-inputs-missingorspent"
    assert [m for m, _ in rpc.calls_without_utxo()] == ["sendrawtransaction", "getrawtransaction"]


@pytest.mark.parametrize("lookup_error", [ConnectionError("refused"), RuntimeError({"code": -1, "message": "x"}),
                                          None])
def test_broadcast_lookup_failure_keeps_rejection(lookup_error, db):
    """照会に失敗した（または変な値が返った）ら、元の拒否（400）を返す"""
    tx = signed_tx(board_data())

    def rpc(method, params):
        if method == "sendrawtransaction":
            raise MISSING
        if lookup_error is None:
            return {"unexpected": True}
        raise lookup_error

    with pytest.raises(core.ApiError) as e:
        core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=tx), rpc)
    assert e.value.status == 400 and "missingorspent" in e.value.detail


# ================================================================================
# FABLE_REPORT への対処
# ================================================================================

# ---- A-1：同じ stxid のレスが複数あるときの投げ銭 ----

DUP_OLD = Txid.fromhex("deadbeef" + "01" * 28)      # 先のレス（同じ stxid の最古）
DUP_NEW = Txid.fromhex("deadbeef" + "02" * 28)      # 後のレス


def add_dup_posts(db_path, old_author: Address, new_author: Address) -> None:
    with Database(db_path) as w:
        with w.block_transaction():
            w.insert_block(H + 10, bytes(32), 0)
            assert w.insert_post(T, H + 10, 1, DUP_OLD, bytes(old_author), "先", 0, T0)
            assert w.insert_post(T, H + 10, 2, DUP_NEW, bytes(new_author), "後", 0, T0)
            w.update_thread_pos([T])


def tip_req(target: Txid, address: Address = YANG) -> core.ThreadTippingRequest:
    return core.ThreadTippingRequest(address=address.encode(), utxos=utxos(COIN), thread_id=T,
                                     target_stxid=target.hex()[:8], target_txid=target.hex(), amount=78_000)


def test_tipping_duplicate_stxid_other_author(db_path):
    add_dup_posts(db_path, RADEO, MOCHA)
    with Database(db_path, readonly=True) as d:
        req = tip_req(DUP_NEW)
        with pytest.raises(core.ApiError) as e:
            core.build_thread_tipping(d, CFG, req, node_for(req))
        assert e.value.status == 409 and "別の投稿者のレスが先にある" in e.value.detail
        # 最古のレスへは投げ銭できる
        req = tip_req(DUP_OLD)
        res = core.build_thread_tipping(d, CFG, req, node_for(req))
        _, outs = decode_binary_tx(bytes.fromhex(res.unsigned_tx))
        assert outs[1] == (RADEO, 78_000)


def test_tipping_duplicate_stxid_same_author(db_path):
    """受取人が同じでも、累計が別のレスに付くので紛らわしい。同じく 409"""
    add_dup_posts(db_path, MOCHA, MOCHA)
    with Database(db_path, readonly=True) as d:
        req = tip_req(DUP_NEW)
        with pytest.raises(core.ApiError) as e:
            core.build_thread_tipping(d, CFG, req, node_for(req))
        assert e.value.status == 409
        assert e.value.detail == "同じ stxid のレスが先にあるため、このレスには投げ銭できません"


def test_tipping_target_txid_checks(db):
    # target_txid の先頭が target_stxid と違う
    req = core.ThreadTippingRequest(address=YANG.encode(), utxos=utxos(COIN), thread_id=T,
                                    target_stxid=tx_n(8).hex()[:8], target_txid=tx_n(7).hex(), amount=78_000)
    assert err(core.build_thread_tipping, db, CFG, req, node_for(req)) == 422
    # stxid は一致するレスがあるが、その txid のレスは無い
    other = tx_n(8).hex()[:8] + "00" * 28
    req = core.ThreadTippingRequest(address=YANG.encode(), utxos=utxos(COIN), thread_id=T,
                                    target_stxid=other[:8], target_txid=other, amount=78_000)
    assert err(core.build_thread_tipping, db, CFG, req, node_for(req)) == 404


# ---- A-3：UTXO の金額と持ち主をノードで確かめる ----

def post_req(*values: int) -> core.ThreadPostRequest:
    return core.ThreadPostRequest(address=RADEO.encode(), thread_id=T, body="x", utxos=utxos(*values))


def test_utxo_verified_only_for_used_inputs(db):
    req = post_req(5 * COIN, 100_000, 200_000)
    node = node_for(req)
    core.build_thread_post(db, CFG, req, node)
    assert node.calls == [("gettxout", [req.utxos[0].txid, 0, True])]     # 使う 5 MONA の1つだけ


def test_utxo_underreported_value_is_rejected(db):
    """申告（1 MONA）が実際（100 MONA）より小さいと、差額が手数料になるので組み立てない"""
    req = post_req(COIN)
    node = UtxoNode({(req.utxos[0].txid, 0): (100 * COIN, bytes(RADEO))})
    with pytest.raises(core.ApiError) as e:
        core.build_thread_post(db, CFG, req, node)
    assert e.value.status == 409 and "金額がノードと一致しません" in e.value.detail


@pytest.mark.parametrize("utxo, status, needle", [
    (None, 409, "使用済み"),
    ((COIN, bytes(YANG)), 409, "のものではありません"),
    ((COIN // 2, bytes(RADEO)), 409, "金額がノードと一致しません"),
])
def test_utxo_mismatch(db, utxo, status, needle):
    req = post_req(COIN)
    node = UtxoNode({} if utxo is None else {(req.utxos[0].txid, 0): utxo})
    with pytest.raises(core.ApiError) as e:
        core.build_thread_post(db, CFG, req, node)
    assert e.value.status == status and needle in e.value.detail


@pytest.mark.parametrize("failure, status", [
    (ConnectionError("refused"), 503),
    (RuntimeError({"code": -1, "message": "x"}), 503),
    ({"value": "abc", "scriptPubKey": {"hex": "00"}}, 503),          # 金額の形が変
    ({"value": Decimal("0.000000001"), "scriptPubKey": {"hex": "00"}}, 503),   # wat に満たない端数
    ({"value": Decimal(1)}, 503),                                   # scriptPubKey が無い
    ([1, 2], 503),
])
def test_utxo_lookup_failure(db, failure, status):
    def rpc(method, params):
        if isinstance(failure, BaseException):
            raise failure
        return failure
    assert err(core.build_thread_post, db, CFG, post_req(COIN), rpc) == status


def test_rpc_value_to_wat():
    assert core._rpc_value_to_wat(Decimal("1.23456789")) == 123_456_789
    assert core._rpc_value_to_wat(0) == 0
    assert core._rpc_value_to_wat(0.5) == 50_000_000
    for bad in (True, None, "x", Decimal("-1"), Decimal("0.000000001")):
        with pytest.raises(ValueError):
            core._rpc_value_to_wat(bad)


# ---- B-9：お釣りが dust 未満なら、お釣りを作らず端数を手数料にする ----

def _probe_fee(db) -> int:
    """5 MONA の1入力でのレスの手数料（お釣りあり）"""
    req = post_req(5 * COIN)
    return core.build_thread_post(db, CFG, req, node_for(req)).fee


def test_build_without_change(db_path, db):
    value = _probe_fee(db) + 78_000 - 1            # お釣りが dust に1 wat 足りない
    req = post_req(value)
    res = core.build_thread_post(db, CFG, req, node_for(req))
    assert res.change == 0 and res.fee == value      # 端数はすべて手数料
    _, outs = decode_binary_tx(bytes.fromhex(res.unsigned_tx))
    assert len(outs) == 1 and outs[0][1] == 0        # OP_RETURN だけ
    assert apply(db_path, res, RADEO, [value], height=H + 20) == MessageType.THREAD_POST


def test_build_prefers_adding_input_over_dropping_change(db):
    """入力を1つ足せばお釣りを作れるなら、端数を捨てずに入力を足す"""
    value = _probe_fee(db) + 78_000 - 1
    req = post_req(value, 250_000)                  # 2つ目（小さい方）を足せばお釣りを作れる
    res = core.build_thread_post(db, CFG, req, node_for(req))
    assert res.inputs_used == 2 and res.change >= 78_000
    # 足しても手数料の増分に届かないなら、1入力でお釣りなし
    req = post_req(value, 100_000)
    res = core.build_thread_post(db, CFG, req, node_for(req))
    assert res.inputs_used == 1 and res.change == 0


def test_build_response_change(db):
    req = post_req(5 * COIN)
    res = core.build_thread_post(db, CFG, req, node_for(req))
    assert res.change == 5 * COIN - res.fee - res.dust_total


# ---- B-2：巨大な整数は 422 ----

@pytest.mark.parametrize("model, field, value", [
    ("utxo", "value", core.MAX_WAT + 1),
    ("utxo", "value", 2 ** 64),
    ("tip", "amount", core.MAX_WAT + 1),
    ("tip", "amount", 2 ** 64),
])
def test_huge_integers_are_422(model, field, value):
    with pytest.raises(ValidationError):
        if model == "utxo":
            core.Utxo(txid="ab" * 32, vout=0, value=value)
        else:
            core.ThreadTippingRequest(address=YANG.encode(), utxos=utxos(COIN), thread_id=T,
                                      target_stxid="ab" * 4, target_txid="ab" * 32, amount=value)


def test_max_values_are_accepted():
    assert core.Utxo(txid="ab" * 32, vout=0, value=core.MAX_WAT).value == core.MAX_WAT
    assert core.MAX_POS == 2 ** 63 - 1


# ---- スレッド作成の結果（A-4：負けた THREAD_CREATE の検出） ----

def create_tx_hex(magic: int = MAGIC, mtype: MessageType = MessageType.THREAD_CREATE) -> str:
    body = b"\x00t\n" if mtype == MessageType.THREAD_CREATE else T.to_bytes(4, "big") + b"\x00hello"
    return signed_tx(core.encode_message(magic, mtype, body))


class StatusNode:
    """getrawtransaction（verbose）と getblockheader に答えるノードの偽物"""

    def __init__(self, tx_hex: Optional[str], blockhash: Optional[str] = None, height: int = 0) -> None:
        self.tx_hex = tx_hex
        self.blockhash = blockhash
        self.height = height

    def __call__(self, method: str, params: list[object]) -> object:
        if method == "getrawtransaction":
            if self.tx_hex is None:
                raise RuntimeError({"code": -5, "message": "No such mempool or blockchain transaction."})
            r: dict[str, object] = {"hex": self.tx_hex}
            if self.blockhash is not None:
                r["blockhash"] = self.blockhash
            return r
        if method == "getblockheader":
            assert params == [self.blockhash, True]
            return {"hash": self.blockhash, "height": self.height}
        if method in ("getblockchaininfo", "getblockhash"):     # webapi のノード監視（ここでは使わない）
            raise ConnectionError("not used")
        raise AssertionError(method)


def status(db, txid: str, node) -> core.ThreadCreateStatus:
    return core.get_thread_create_status(db, CFG, txid, node)


def test_status_created(db):
    r = status(db, tx_n(1).hex(), StatusNode(None))
    assert (r.status, r.thread_id, r.height) == ("created", T, H)


def test_status_unknown_and_pending(db):
    txid = "cd" * 32
    assert status(db, txid, StatusNode(None)).status == "unknown"
    assert status(db, txid, StatusNode(create_tx_hex())).status == "pending"                 # mempool
    # ブロックに入ったが indexer がまだ処理していない（DB の末尾は H+9）
    r = status(db, txid, StatusNode(create_tx_hex(), block_hash(H + 10), H + 10))
    assert (r.status, r.height) == ("pending", H + 10)
    # DB にあるブロックとハッシュが違う（reorg の処理待ち）
    assert status(db, txid, StatusNode(create_tx_hex(), "ee" * 32, H + 5)).status == "pending"


def test_status_invalid(db):
    r = status(db, "cd" * 32, StatusNode(create_tx_hex(), block_hash(H + 5), H + 5))
    assert (r.status, r.thread_id, r.height) == ("invalid", None, H + 5)


def test_status_block_full(tmp_path):
    path = make_board_db(tmp_path / "full.db")
    with Database(path) as w:
        with w.block_transaction():
            for i in range(64):
                assert w.insert_thread(((H + 5) << 6) | i, H + 5, 10 + i, bytes(YANG), tx_n(500 + i),
                                       f"t{i}", "", T0)
    with Database(path, readonly=True) as d:
        r = status(d, "cd" * 32, StatusNode(create_tx_hex(), block_hash(H + 5), H + 5))
        assert r.status == "block_full"


@pytest.mark.parametrize("tx_hex", [
    create_tx_hex(magic=0xDE01),                                    # 別の掲示板
    create_tx_hex(mtype=MessageType.THREAD_POST),                   # スレッド作成ではない
    "0100000000",                                                   # 解析できない
])
def test_status_not_a_thread_create(db, tx_hex):
    assert err(core.get_thread_create_status, db, CFG, "cd" * 32, StatusNode(tx_hex)) == 404


def test_status_other_proto_ver(db):
    body = b"\x00t\n"
    data = struct.pack(">HBBH", MAGIC, int(MessageType.THREAD_CREATE), core.PROTO_VER + 1, len(body)) + body
    assert err(core.get_thread_create_status, db, CFG, "cd" * 32, StatusNode(signed_tx(data))) == 404


def test_status_rpc_error_other_than_not_found(db):
    """「Tx が無い」（-5）以外の RPC エラー（起動直後の -28 など）は unknown にせず 503"""
    def warmup(method, params):
        raise RuntimeError({"code": -28, "message": "Loading block index..."})
    assert err(core.get_thread_create_status, db, CFG, "cd" * 32, warmup) == 503

    def odd(method, params):
        raise RuntimeError("no code")
    assert err(core.get_thread_create_status, db, CFG, "cd" * 32, odd) == 503


def test_status_node_unreachable(db):
    def rpc(method, params):
        raise ConnectionError("refused")
    assert err(core.get_thread_create_status, db, CFG, "cd" * 32, rpc) == 503


class CountingNode(StatusNode):
    """StatusNode に、getrawtransaction を呼ばれた回数を数える機能を足したもの"""

    def __init__(self, tx_hex: Optional[str], blockhash: Optional[str] = None, height: int = 0) -> None:
        super().__init__(tx_hex, blockhash, height)
        self.calls = 0

    def __call__(self, method: str, params: list[object]) -> object:
        if method == "getrawtransaction":
            self.calls += 1
        return super().__call__(method, params)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_status_cache_skips_rpc_within_ttl(db):
    clock = FakeClock()
    cache = core.ThreadCreateStatusCache(ttl=5.0, clock=clock)
    node = CountingNode(None)
    txid = "cd" * 32
    assert core.get_thread_create_status(db, CFG, txid, node, cache).status == "unknown"
    assert core.get_thread_create_status(db, CFG, txid, node, cache).status == "unknown"
    assert node.calls == 1
    clock.now += 5.1                                    # 期限切れ
    node.tx_hex = create_tx_hex()                       # その間に mempool に届いた
    assert core.get_thread_create_status(db, CFG, txid, node, cache).status == "pending"
    assert node.calls == 2


def test_status_cache_does_not_hide_created(db):
    cache = core.ThreadCreateStatusCache()
    txid = tx_n(1).hex()
    cache.put(txid, core.ThreadCreateStatus(txid=txid, status="pending", thread_id=None, height=None))
    r = core.get_thread_create_status(db, CFG, txid, CountingNode(None), cache)
    assert (r.status, r.thread_id) == ("created", T)    # DB を先に見る


def test_status_cache_keeps_404_but_not_503(db):
    cache = core.ThreadCreateStatusCache()
    node = CountingNode(create_tx_hex(mtype=MessageType.THREAD_POST))
    for _ in range(2):
        assert err(core.get_thread_create_status, db, CFG, "cd" * 32, node, cache) == 404
    assert node.calls == 1

    calls = 0

    def down(method, params):
        nonlocal calls
        calls += 1
        raise ConnectionError("refused")
    for _ in range(2):
        assert err(core.get_thread_create_status, db, CFG, "ef" * 32, down, cache) == 503
    assert calls == 2


def test_status_cache_max_entries():
    cache = core.ThreadCreateStatusCache(max_entries=3)
    for i in range(5):
        txid = f"{i:064x}"
        cache.put(txid, core.ThreadCreateStatus(txid=txid, status="unknown", thread_id=None, height=None))
    assert len(cache) == 3
    assert cache.get(f"{0:064x}") is None                # 古いものから捨てる
    assert cache.get(f"{4:064x}") is not None


# ================================================================================
# 未承認の予告（mempool。WEB_API.md 4.9）
# ================================================================================

def thread_body(title: str, description: str = "") -> bytes:
    return b"\x00" + title.encode() + b"\n" + description.encode()


def post_body(thread_id: int, text: str) -> bytes:
    return thread_id.to_bytes(4, "big") + b"\x00" + text.encode()


class MempoolNode:
    """getrawmempool と getrawtransaction（verbose）だけに答えるノードの偽物。
    * pool[txid] = 受け取った時刻。txs[txid] = getrawtransaction の応答（親Tx も入れる）
    * down なら接続できない（ConnectionError）。missing の txid は、ノードと同じエラー（RuntimeError）
    calls に問い合わせを記録する"""

    def __init__(self) -> None:
        self.pool: dict[str, int] = {}
        self.txs: dict[str, dict] = {}
        self.down = False
        self.missing: set[str] = set()
        self.calls: list[tuple[str, list[object]]] = []
        self._n = 0

    def __call__(self, method: str, params: list[object]) -> object:
        self.calls.append((method, params))
        if self.down:
            raise ConnectionError("connection refused")
        if method == "getrawmempool":
            assert params == [True]
            return {t: {"time": tm, "vsize": 300} for t, tm in self.pool.items()}
        assert method == "getrawtransaction" and params[1] is True, (method, params)
        txid = str(params[0])
        if txid in self.missing or txid not in self.txs:
            raise RuntimeError({"code": -5, "message": "No such mempool or blockchain transaction."})
        return self.txs[txid]

    def _txid(self) -> str:
        self._n += 1
        return tx_n(50_000 + self._n).hex()

    def add_parent(self, owner_script: bytes) -> str:
        """owner_script への出力を vout 0 に持つ前Tx（チェーン上）"""
        txid = self._txid()
        self.txs[txid] = {"txid": txid, "vin": [{"coinbase": "00"}],
                          "vout": [{"n": 0, "value": Decimal(1), "scriptPubKey": {"hex": owner_script.hex()}}]}
        return txid

    def add(self, author_script: bytes, mtype: MessageType, body: bytes, when: int = T0,
            magic: int = MAGIC, in_pool: bool = True) -> str:
        """author の書き込み（掲示板の Tx）を mempool に入れる。データ出力はサイトの組み立てと同じもの"""
        parent = self.add_parent(author_script)
        # データ出力だけを使う（入力の scriptSig とお釣り先は何でもよい）
        res = build_unsigned_tx([(Txid.fromhex(parent), 0, ScriptSig(bytes(YANG)), COIN)], YANG,
                                core.encode_message(magic, mtype, body))
        _, outs = decode_binary_tx(res.binary)
        txid = self._txid()
        self.txs[txid] = {"txid": txid, "vin": [{"txid": parent, "vout": 0, "scriptSig": {"hex": ""}}],
                          "vout": [{"n": i, "value": Decimal(v) / COIN, "scriptPubKey": {"hex": bytes(s).hex()}}
                                   for i, (s, v) in enumerate(outs)]}
        if in_pool:
            self.pool[txid] = when
        return txid


def pending_of(node: MempoolNode, **kw) -> core.PendingStatus:
    p = core.PendingStatus(node, MAGIC, **kw)
    p.refresh()
    return p


def test_pending_threads_and_posts(db):
    node = MempoolNode()
    th = node.add(bytes(MOCHA), MessageType.THREAD_CREATE, thread_body("新スレ", "説明\n2行目"), when=T0 + 20)
    po = node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, "未承認のレス"), when=T0 + 10)
    r = core.pending_response(db, pending_of(node))
    assert r.available and r.rev == 1
    assert r.threads == [core.PendingThread(txid=th, author=MOCHA.encode(), title="新スレ",
                                            description="説明\n2行目", first_seen=T0 + 20)]
    assert r.posts == [core.PendingPost(txid=po, thread_id=T, author=BOSSHI.encode(), body="未承認のレス",
                                        first_seen=T0 + 10)]
    assert r.authors == {MOCHA.encode(): core.AuthorInfo(name=None, color=core.color_of(bytes(MOCHA))),
                         BOSSHI.encode(): core.AuthorInfo(name="ぼっし", color=core.color_of(bytes(BOSSHI)))}


def test_pending_ignores_other_txs(db):
    node = MempoolNode()
    node.add(bytes(YANG), MessageType.THREAD_CREATE, thread_body("別の magic"), magic=0xDE01)
    node.add(bytes(YANG), MessageType.PROFILE_META, b"\x00" + core.encode_kv([("name", "x")]))
    node.add(bytes(YANG), MessageType.THREAD_TIPPING, post_body(T, "")[:4] + tx_n(7).short + b"\x00")
    node.add(bytes(YANG), MessageType.THREAD_CREATE, b"\x00title-without-newline")    # 無効
    node.add(bytes(YANG), MessageType.THREAD_POST, post_body(T, ""))                  # 本文が空
    node.add(bytes.fromhex("0020" + "00" * 32), MessageType.THREAD_POST, post_body(T, "P2WSH"))  # 投稿者になれない
    plain = node.add_parent(bytes(YANG))
    node.pool[plain] = T0                                                              # 掲示板ではない Tx
    p = pending_of(node)
    r = core.pending_response(db, p)
    assert r.available and r.threads == [] and r.posts == []
    # 一度調べた Tx は覚えていて、次の確認では getrawtransaction を打たない
    n = len(node.calls)
    p.refresh()
    assert node.calls[n:] == [("getrawmempool", [True])]


def test_pending_posts_filtered_by_thread_state(db_path):
    t3 = (H + 9) << 6                   # 末尾のブロックで作ったスレッド（次のブロックでは K 未満）
    with Database(db_path) as w:
        with w.block_transaction():
            assert w.insert_thread(t3, H + 9, 1, bytes(YANG), tx_n(30), "新しいスレ", "", T0)
    node = MempoolNode()
    node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, "ok"))
    node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T2 + 5, "存在しないスレッド"))
    node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(t3, "まだ書き込めない"))   # waiting
    with Database(db_path, readonly=True) as d:
        assert [p.body for p in core.pending_response(d, pending_of(node)).posts] == ["ok"]
    # 1000件に達したスレッドへのレスも出さない
    with Database(db_path) as w:
        with w.block_transaction():
            for i in range(MAX_POSTS_PER_THREAD - 2):
                assert w.insert_post(T, H + 9, 100 + i, tx_n(100_000 + i), bytes(BOSSHI), "x", 0, T0)
    with Database(db_path, readonly=True) as d:
        assert core.pending_response(d, pending_of(node)).posts == []


def test_pending_skips_already_indexed(db):
    """indexer がすでに取り込んだ Tx（mempool の確認が数秒遅れる間）は出さない"""
    p = core.PendingStatus(MempoolNode(), MAGIC)
    p._publish(True, (core.PendingThreadTx(tx_n(1).hex(), bytes(YANG), T0, "雑談スレ", ""),
                      core.PendingPostTx(tx_n(7).hex(), bytes(BOSSHI), T0, T, "こんにちは"),
                      core.PendingPostTx(tx_n(99).hex(), bytes(BOSSHI), T0, T, "新しいレス")))
    r = core.pending_response(db, p)
    assert r.threads == [] and [x.txid for x in r.posts] == [tx_n(99).hex()]


def test_pending_rev_and_forget(db):
    node = MempoolNode()
    p = pending_of(node)
    assert (p.snapshot().available, p.snapshot().rev) == (True, 1)      # 空でも確かめられた
    p.refresh()
    assert p.snapshot().rev == 1                                         # 変化なし
    a = node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, "a"))
    p.refresh()
    assert p.snapshot().rev == 2 and [x.txid for x in p.snapshot().items] == [a]
    del node.pool[a]                                                     # ブロックに入った
    p.refresh()
    assert p.snapshot().rev == 3 and p.snapshot().items == ()
    assert a not in p._seen                                              # mempool から消えたら忘れる
    # /info にも同じ版が出る
    assert core.get_info(db, CFG, polled(FakeRpc()), p).pending_rev == 3
    assert core.get_info(db, CFG, polled(FakeRpc())).pending_rev == 0


def test_pending_node_down_and_stale():
    node = MempoolNode()
    clock = Clock()
    p = pending_of(node, clock=clock, stale_after=60.0)
    node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, "a"))
    p.refresh()
    assert p.snapshot().available and len(p.snapshot().items) == 1
    node.down = True
    p.refresh()
    snap = p.snapshot()
    assert (snap.available, snap.items) == (False, ()) and snap.rev == 3
    node.down = False
    p.refresh()
    assert p.snapshot().available and len(p.snapshot().items) == 1
    clock.now += 61                                                      # 裏のスレッドが止まった
    assert p.snapshot().available is False and p.snapshot().items == ()


def test_pending_unknown_before_first_poll(db):
    r = core.pending_response(db, core.PendingStatus(MempoolNode(), MAGIC))
    assert (r.available, r.rev, r.threads, r.posts) == (False, 0, [], [])


def test_pending_retries_after_rpc_error():
    """getrawtransaction が一時的に失敗した Tx は覚えず、次の確認で調べ直す"""
    node = MempoolNode()
    a = node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, "a"))
    node.missing.add(a)
    p = pending_of(node)
    assert p.snapshot().items == () and a not in p._seen
    node.missing.clear()
    p.refresh()
    assert [x.txid for x in p.snapshot().items] == [a]


def test_pending_new_per_poll_limit():
    node = MempoolNode()
    txids = [node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, f"{i}"), when=T0 + i)
             for i in range(5)]
    p = pending_of(node, new_per_poll=2)
    assert [x.txid for x in p.snapshot().items] == txids[:2]             # 古いものから
    p.refresh()
    p.refresh()
    assert [x.txid for x in p.snapshot().items] == txids


def test_pending_max_items(db, monkeypatch):
    monkeypatch.setattr(core, "PENDING_MAX_ITEMS", 2)
    node = MempoolNode()
    txids = [node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, f"{i}"), when=T0 + i)
             for i in range(4)]
    r = core.pending_response(db, pending_of(node))
    assert [x.txid for x in r.posts] == txids[2:]                        # 新しいものを残す
    assert list(r.authors) == [BOSSHI.encode()]


def test_pending_background_thread():
    node = MempoolNode()
    node.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, "a"))
    p = core.PendingStatus(node, MAGIC, interval=0.01)
    p.start(first_wait=2.0)
    try:
        assert p.running and len(p.snapshot().items) == 1
    finally:
        p.stop()
    assert not p.running
