"""WebAPI の手数料率（仕様 1.1）のテスト：/info の fee、TX組み立ての fee_by_kb、broadcast の検査"""
from decimal import Decimal
from typing import Optional

import pytest

import webapi_core as core
from database import Database
from protocol import FEE_APPLY_DELAY, FEE_EPOCH_BLOCKS
from test_webapi_core import CFG, COIN, YANG, board_data, node_for, signed_tx, utxos
from transaction import decode_binary_tx

N = FEE_EPOCH_BLOCKS
L = FEE_APPLY_DELAY
S = N * 4_330           # 決定ブロック


def make_db(path, top: int, vsize: int = 0, epochs: Optional[dict[int, int]] = None) -> Database:
    """S − 2 から top までのブロック（各 vsize）と、手数料率の決定 epochs（高さ -> fee_by_kb）"""
    db = Database(path)
    with db.block_transaction():
        for h in range(S - 2, top + 1):
            db.insert_block(h, h.to_bytes(32, "big"), vsize)
        for h, rate in (epochs or {}).items():
            db.insert_fee_epoch(h, 0, rate)
    return db


@pytest.fixture
def path(tmp_path):
    return tmp_path / "fee.db"


# ---- fee_info ----

def test_fee_info_estimate(path):
    """決定値が適用済みなら、次の決定は窓の使用量からの予想（next_fee_fixed = false）"""
    h = S + 100
    with make_db(path, h, vsize=7_000, epochs={S: 2_000_000}) as db:
        f = core.fee_info(db, h)
    assert f.fee_by_kb == 2_000_000
    assert f.epoch_used_vsize == 7_000 * 100 and f.epoch_end == S + N
    assert (f.next_fee_by_kb, f.next_fee_fixed) == (6_000_000, False)      # 700,000 > 3X（X = 200,000）なので ×3
    assert (f.next_fee_from, f.next_fee_in) == (S + N + L, S + N + L - (h + 1))


def test_fee_info_pending(path):
    """決定済みでまだ適用されていない値があれば、それが次の値（next_fee_fixed = true）"""
    h = S + 10
    with make_db(path, h, epochs={S - N: 1_500_000, S: 2_000_000}) as db:
        f = core.fee_info(db, h)
        assert core.build_fee_by_kb(db) == 2_000_000          # 高い方で組み立てる
    assert (f.fee_by_kb, f.next_fee_by_kb, f.next_fee_fixed) == (1_500_000, 2_000_000, True)
    assert (f.next_fee_from, f.next_fee_in) == (S + L, S + L - (h + 1))
    assert (f.epoch_end, f.epoch_used_vsize) == (S + N, 0)


def test_fee_info_pending_lower(path):
    """下がる予定なら、組み立ては現在の値のまま"""
    with make_db(path, S + 10, epochs={S - N: 2_000_000, S: 1_800_000}) as db:
        assert core.build_fee_by_kb(db) == 2_000_000


def test_fee_info_applies_at_next_block(path):
    """height + 1 = S + L なら、決定値は次のブロックで有効（待ちではない）"""
    h = S + L - 1
    with make_db(path, h, epochs={S: 2_000_000}) as db:
        f = core.fee_info(db, h)
        assert core.build_fee_by_kb(db) == 2_000_000
    assert (f.fee_by_kb, f.next_fee_fixed, f.next_fee_from) == (2_000_000, False, S + N + L)


def test_fee_info_on_decision_block(path):
    """indexer の末尾が決定ブロック S のとき、窓は空から数え直す"""
    with make_db(path, S, vsize=1_000, epochs={S: 1_100_000}) as db:
        f = core.fee_info(db, S)
    assert (f.epoch_used_vsize, f.epoch_end, f.next_fee_fixed, f.next_fee_from) == (0, S + N, True, S + L)


# ---- list_fee_rates（/feerates） ----

def test_fee_rates_latest(path):
    """先頭は窓の途中の予想。決定済みは新しい順で、prev はひとつ前の決定値（最古は下限）"""
    h = S + 100
    epochs = {S - 2 * N: 1_100_000, S - N: 1_210_000, S: 1_089_000}
    with make_db(path, h, vsize=7_000, epochs=epochs) as db:
        r = core.list_fee_rates(db, None, 30)
    assert [(e.height, e.fixed, e.prev_fee_by_kb, e.fee_by_kb) for e in r.epochs] == [
        (S + N, False, 1_089_000, 3_267_000),       # 700,000 > 3X なので ×3 の予想
        (S, True, 1_210_000, 1_089_000),
        (S - N, True, 1_100_000, 1_210_000),
        (S - 2 * N, True, 1_000_000, 1_100_000),    # 最古の決定の prev は下限
    ]
    assert r.epochs[0].used_vsize == 7_000 * 100
    assert (r.epochs[1].effective_from, r.epochs[1].effective_to) == (S + L, S + N + L - 1)


def test_fee_rates_estimate_matches_info(path):
    """窓の途中の予想は、/info の予想（next_fee_fixed = false）と同じ"""
    h = S + 100
    with make_db(path, h, vsize=7_000, epochs={S: 2_000_000}) as db:
        f = core.fee_info(db, h)
        e = core.list_fee_rates(db, None, 1).epochs
    assert len(e) == 1 and not f.next_fee_fixed
    assert (e[0].fee_by_kb, e[0].used_vsize, e[0].effective_from) == (f.next_fee_by_kb, f.epoch_used_vsize,
                                                                         f.next_fee_from)


def test_fee_rates_paging(path):
    """limit は予想の1件も含む。before_height を付けると予想は出ず、それより前の決定だけ。
    ページの最後の prev も、次のページの先頭の値と一致する"""
    epochs = {S - k * N: 1_000_000 + k * 1_000 for k in range(5)}
    with make_db(path, S + 1, epochs=epochs) as db:
        p1 = core.list_fee_rates(db, None, 3).epochs
        p2 = core.list_fee_rates(db, p1[-1].height, 3).epochs
        p3 = core.list_fee_rates(db, p2[-1].height, 3).epochs
        assert core.list_fee_rates(db, S + N + 1, 2).epochs[0].fixed is False   # 予想より後ろを指定
    assert [e.height for e in p1] == [S + N, S, S - N]
    assert [e.height for e in p2] == [S - 2 * N, S - 3 * N, S - 4 * N]
    assert p3 == []
    assert p1[-1].prev_fee_by_kb == p2[0].fee_by_kb
    assert p2[-1].prev_fee_by_kb == 1_000_000
    assert all(e.fixed for e in p1[1:] + p2)


def test_fee_rates_empty_db(path):
    with Database(path) as db:
        assert core.list_fee_rates(db, None, 30).epochs == []


# ---- TX組み立て ----

def test_build_uses_fee_by_kb(path):
    with make_db(path, S + 10, epochs={S: 2_000_000}) as db:
        req = core.ProfileMetaRequest(address=YANG.encode(), utxos=utxos(COIN), profile={"name": "やん"})
        res = core.build_profile_meta(db, CFG, req, node_for(req))
    assert res.fee_by_kb == 2_000_000
    raw = bytes.fromhex(res.unsigned_tx)
    _, outs = decode_binary_tx(raw)
    assert res.fee == COIN - sum(a for _, a in outs)
    signed_size = len(raw) - 25 + 108       # 仮の scriptSig（P2PKH 25バイト）を署名後の最大108バイトに
    assert res.fee == 2_000 * signed_size


# ---- broadcast ----

class Node:
    """gettxout（入力の金額）と sendrawtransaction に答える"""

    def __init__(self, value: Optional[int]) -> None:
        self.value = value
        self.calls: list[str] = []

    def __call__(self, method: str, params: list[object]) -> object:
        self.calls.append(method)
        if method == "gettxout":
            if self.value is None:
                return None
            return {"value": Decimal(self.value) / COIN, "scriptPubKey": {"hex": bytes(YANG).hex()}}
        assert method == "sendrawtransaction"
        return "ab" * 32


def test_broadcast_fee_rate_ok(path):
    with make_db(path, S + 10) as db:
        node = Node(COIN)
        assert core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=signed_tx(board_data())), node).txid
    assert node.calls == ["gettxout", "sendrawtransaction"]


def test_broadcast_fee_rate_too_low(path):
    """MIN で組み立てた Tx は、要求値が上がった後のブロックでは無効になるので送らない"""
    with make_db(path, S + L - 1, epochs={S: 2_000_000}) as db:
        node = Node(COIN)
        with pytest.raises(core.ApiError) as e:
            core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=signed_tx(board_data())), node)
    assert e.value.status == 400 and "手数料率が足りません" in e.value.detail
    assert "2000000 wat/kB" in e.value.detail
    assert node.calls == ["gettxout"]


def test_broadcast_fee_rate_unknown_inputs_skips_check(path):
    """入力の金額を引けなければ確かめず、ノードに任せる（承認済みの同じ Tx の再送など）"""
    with make_db(path, S + L - 1, epochs={S: 2_000_000}) as db:
        node = Node(None)
        core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=signed_tx(board_data())), node)
    assert node.calls == ["gettxout", "sendrawtransaction"]


def test_broadcast_fee_rate_uses_next_block(path):
    """要求値は indexer の末尾の次のブロック。決定値が有効になる1つ前なら MIN で足りる"""
    with make_db(path, S + L - 2, epochs={S: 2_000_000}) as db:
        node = Node(COIN)
        core.broadcast(db, CFG, core.BroadcastRequest(signed_tx=signed_tx(board_data())), node)
    assert node.calls[-1] == "sendrawtransaction"
