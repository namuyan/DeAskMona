"""手数料率の調整（仕様 1.1）のテスト

* 純粋関数（next_fee_by_kb など）
* database.py の block.vsize と fee_epoch
* apply_fee_decision()（窓の境界、読み始める高さが窓の途中、reorg）
* Protocol：要求値の切り替わり（S + L − 1 / S + L）と、有効な Tx だけ使用量に数えること
Protocol の Tx は PROFILE_META（スレッドが要らない）で作る。
"""
import sqlite3
import struct

import pytest

from database import Database
from protocol import (FEE_APPLY_DELAY, FEE_DOWN_VBYTES, FEE_EPOCH_BLOCKS, FEE_UP_VBYTES,
                      MAXIMUM_FEE_BY_KB, FeeDecision, MessageType, Protocol, TxContext,
                      apply_fee_decision, fee_by_kb_at, is_fee_decision_height,
                      last_fee_decision_height, next_fee_by_kb)
from transaction import MINIMUM_FEE_BY_KB
from txobj import Txid

MAGIC = 0xDEDE
A = b"\x76\xa9\x14" + b"\xaa" * 20 + b"\x88\xac"     # P2PKH
N = FEE_EPOCH_BLOCKS
L = FEE_APPLY_DELAY
S = N * 4_330                                       # 決定ブロック（4,156,800）
VSIZE = 200


# ================================================================================
# 定数と純粋関数
# ================================================================================

def test_constants():
    assert (N, L, FEE_UP_VBYTES, FEE_DOWN_VBYTES) == (960, 50, 600_000, 300_000)
    assert MAXIMUM_FEE_BY_KB == MINIMUM_FEE_BY_KB * 100 == 100_000_000
    assert N > L        # 決定待ちの値が同時に2つ以上できない


@pytest.mark.parametrize("prev, used, expected", [
    (MINIMUM_FEE_BY_KB, FEE_UP_VBYTES + 1, 1_100_000),          # X を超えると上げる
    (MINIMUM_FEE_BY_KB, FEE_UP_VBYTES, MINIMUM_FEE_BY_KB),      # U = X は据え置き
    (2_000_000, FEE_UP_VBYTES, 2_000_000),
    (2_000_000, FEE_DOWN_VBYTES, 2_000_000),                    # U = Y は据え置き
    (2_000_000, FEE_DOWN_VBYTES - 1, 1_800_000),                # Y を下回ると下げる
    (2_000_000, 0, 1_800_000),
    (MINIMUM_FEE_BY_KB, 0, MINIMUM_FEE_BY_KB),                  # MIN で止まる
    (1_000_009, 0, MINIMUM_FEE_BY_KB),                          # 900,008 → MIN
    (1_000_001, FEE_UP_VBYTES + 1, 1_100_001),                  # 切り捨て（1,100,001.1）
    (1_234_567, 0, 1_111_110),                                  # 切り捨て（1,111,110.3）
    (1_464_100, FEE_UP_VBYTES + 1, 1_610_510),
    (95_000_000, FEE_UP_VBYTES + 1, MAXIMUM_FEE_BY_KB),         # 104,500,000 → MAX
    (MAXIMUM_FEE_BY_KB, 10 ** 9, MAXIMUM_FEE_BY_KB),
    (MAXIMUM_FEE_BY_KB, 0, 90_000_000),
])
def test_next_fee_by_kb(prev, used, expected):
    assert next_fee_by_kb(prev, used) == expected


def test_next_fee_by_kb_sequence():
    """上げ続けると 1,000,000 → 1,100,000 → 1,210,000 → 1,331,000 → 1,464,100（仕様の例）"""
    rate, seen = MINIMUM_FEE_BY_KB, []
    for _ in range(4):
        rate = next_fee_by_kb(rate, FEE_UP_VBYTES + 1)
        seen.append(rate)
    assert seen == [1_100_000, 1_210_000, 1_331_000, 1_464_100]


def test_reaches_max_in_about_48_epochs():
    rate, n = MINIMUM_FEE_BY_KB, 0
    while rate < MAXIMUM_FEE_BY_KB:
        rate = next_fee_by_kb(rate, FEE_UP_VBYTES + 1)
        n += 1
    assert n == 49      # 48回で約97倍、49回目で上限に当たる


@pytest.mark.parametrize("height, decision, last", [
    (0, True, 0), (1, False, 0), (N - 1, False, 0), (N, True, N), (S, True, S), (S + 1, False, S),
    (S + N - 1, False, S),
])
def test_decision_height(height, decision, last):
    assert is_fee_decision_height(height) is decision
    assert last_fee_decision_height(height) == last


# ================================================================================
# database.py
# ================================================================================

@pytest.fixture
def db(tmp_path):
    with Database(tmp_path / "t.db") as d:
        yield d


def put_blocks(db, heights, vsize=0):
    with db.block_transaction():
        for h in heights:
            db.insert_block(h, h.to_bytes(32, "big"), vsize)


def test_sum_block_vsize(db):
    with db.block_transaction():
        db.insert_block(10, bytes(32), 100)
        db.insert_block(11, b"\x01" * 32, 0)
        db.insert_block(12, b"\x02" * 32, 7)
    assert db.sum_block_vsize(10, 12) == 107
    assert db.sum_block_vsize(11, 12) == 7
    assert db.sum_block_vsize(1, 9) == 0         # DB に無いブロックは 0
    assert db.sum_block_vsize(0, 100) == 107


def test_get_fee_epoch(db):
    assert db.get_fee_epoch(10 ** 9) is None
    with db.block_transaction():
        db.insert_fee_epoch(N, 700_000, 1_100_000)
        db.insert_fee_epoch(2 * N, 0, 1_000_000)
    assert db.get_fee_epoch(N - 1) is None
    row = db.get_fee_epoch(N)
    assert (row["height"], row["used_vsize"], row["fee_by_kb"]) == (N, 700_000, 1_100_000)
    assert db.get_fee_epoch(2 * N - 1)["height"] == N
    assert db.get_fee_epoch(2 * N + 5)["height"] == 2 * N


def test_insert_fee_epoch_twice_fails(db):
    with db.block_transaction():
        db.insert_fee_epoch(N, 0, MINIMUM_FEE_BY_KB)
    with pytest.raises(sqlite3.IntegrityError):
        with db.block_transaction():
            db.insert_fee_epoch(N, 0, MINIMUM_FEE_BY_KB)


def test_rollback_removes_fee_epoch_and_block_vsize(db):
    put_blocks(db, range(N - 2, N + 3), vsize=10)
    with db.block_transaction():
        db.insert_fee_epoch(N, 30, MINIMUM_FEE_BY_KB)
    with db.block_transaction():
        db.rollback_to(N - 1)
    assert db.get_fee_epoch(N) is None
    assert db.sum_block_vsize(0, 10 ** 9) == 20


def test_fee_by_kb_at_boundary(db):
    """R(S) は S + L から有効。S + L − 1 ではひとつ前の値（無ければ MIN）"""
    assert fee_by_kb_at(db, S + L) == MINIMUM_FEE_BY_KB      # 決定が1件も無い
    with db.block_transaction():
        db.insert_fee_epoch(S, 700_000, 1_100_000)
        db.insert_fee_epoch(S + N, 700_000, 1_210_000)
    assert fee_by_kb_at(db, S) == MINIMUM_FEE_BY_KB
    assert fee_by_kb_at(db, S + L - 1) == MINIMUM_FEE_BY_KB
    assert fee_by_kb_at(db, S + L) == 1_100_000
    assert fee_by_kb_at(db, S + N + L - 1) == 1_100_000
    assert fee_by_kb_at(db, S + N + L) == 1_210_000


# ================================================================================
# apply_fee_decision()
# ================================================================================

def decide(db, height):
    with db.block_transaction():
        return apply_fee_decision(db, height)


def test_not_decision_height(db):
    assert decide(db, S + 1) is None
    assert db.get_fee_epoch(10 ** 9) is None


def test_window_boundary(db):
    """窓は (S − N, S]。S − N のブロックは前の窓、S − N + 1 と S は今の窓"""
    with db.block_transaction():
        db.insert_block(S - N, bytes(32), FEE_UP_VBYTES)          # 前の窓
        db.insert_block(S - N + 1, b"\x01" * 32, FEE_UP_VBYTES // 2)
        db.insert_block(S, b"\x02" * 32, FEE_UP_VBYTES // 2)
    assert decide(db, S) == FeeDecision(S, FEE_UP_VBYTES, MINIMUM_FEE_BY_KB, MINIMUM_FEE_BY_KB)  # X ちょうどは据え置き


def test_window_includes_decision_block(db):
    with db.block_transaction():
        db.insert_block(S - 1, bytes(32), FEE_UP_VBYTES)
        db.insert_block(S, b"\x02" * 32, 1)
    d = decide(db, S)
    assert (d.used_vsize, d.fee_by_kb) == (FEE_UP_VBYTES + 1, 1_100_000)
    assert fee_by_kb_at(db, S + L) == 1_100_000


def test_uses_previous_decision(db):
    with db.block_transaction():
        db.insert_fee_epoch(S - N, 0, 5_000_000)
        db.insert_block(S, bytes(32), 0)
    d = decide(db, S)
    assert (d.prev, d.fee_by_kb) == (5_000_000, 4_500_000)


def test_start_mid_window(db):
    """読み始める高さが窓の途中でも、それより前は使用量 0・決定値 MIN とみなす"""
    start = S - 10
    put_blocks(db, range(start, S + 1), vsize=FEE_UP_VBYTES // 10)
    d = decide(db, S)
    assert (d.used_vsize, d.prev, d.fee_by_kb) == (FEE_UP_VBYTES + FEE_UP_VBYTES // 10,
                                                    MINIMUM_FEE_BY_KB, 1_100_000)


def test_reorg_across_decision_block(db):
    """決定ブロックをまたいで巻き戻し、別の内容で進め直すと、決定も作り直される"""
    with db.block_transaction():
        db.insert_block(S - 1, bytes(32), FEE_UP_VBYTES)
        db.insert_block(S, b"\x01" * 32, 1)
        apply_fee_decision(db, S)
    assert fee_by_kb_at(db, S + L) == 1_100_000
    with db.block_transaction():
        db.rollback_to(S - 2)
    with db.block_transaction():
        db.insert_block(S - 1, b"\x03" * 32, 0)
        db.insert_block(S, b"\x04" * 32, 0)
        apply_fee_decision(db, S)
    assert fee_by_kb_at(db, S + L) == MINIMUM_FEE_BY_KB


# ================================================================================
# Protocol
# ================================================================================

def profile_ctx(height, txindex=1, fee=VSIZE * MINIMUM_FEE_BY_KB // 1000, vsize=VSIZE) -> TxContext:
    entry = b"name\nx"
    body = b"\x00" + bytes([len(entry)]) + entry
    data = struct.pack(">HBBH", MAGIC, MessageType.PROFILE_META, 1, len(body)) + body
    script = bytes([0x6A, len(data)]) + data
    txid = Txid.fromhex(f"{height:016x}{txindex:08x}".ljust(64, "f"))
    return TxContext(height, txindex, txid, 1_700_000_000, [(script, 0)],
                     [(Txid.fromhex("ab" * 32), 0)], lambda _t, _n: (A, fee), vsize)


@pytest.fixture
def proto(db):
    with db.block_transaction():
        db.insert_fee_epoch(S, FEE_UP_VBYTES + 1, 2_000_000)
    return Protocol(db, MAGIC)


def apply(db, proto, c):
    with db.block_transaction():
        return proto.process_tx(c)


@pytest.mark.parametrize("height, fee, valid", [
    (S + L - 1, VSIZE * 1_000, True),           # まだ MIN
    (S + L, VSIZE * 1_000, False),              # 2,000,000 wat/kB が要る
    (S + L, VSIZE * 2_000 - 1, False),
    (S + L, VSIZE * 2_000, True),
])
def test_required_fee_switches_at_s_plus_l(db, proto, height, fee, valid):
    assert proto.required_fee_by_kb(height) == (MINIMUM_FEE_BY_KB if height < S + L else 2_000_000)
    assert (apply(db, proto, profile_ctx(height, fee=fee)) is not None) is valid


def test_block_vsize_counts_valid_only(db, proto):
    h = S + 1
    assert apply(db, proto, profile_ctx(h, 1, vsize=200)) == MessageType.PROFILE_META
    assert apply(db, proto, profile_ctx(h, 2, fee=1, vsize=300)) is None       # 手数料不足
    assert apply(db, proto, profile_ctx(h, 3, fee=250_000, vsize=250)) == MessageType.PROFILE_META
    assert proto.take_block_vsize() == 450
    assert proto.take_block_vsize() == 0


def test_reset_block(db, proto):
    apply(db, proto, profile_ctx(S + 1))
    proto.dirty_threads.add(1)
    proto.reset_block()
    assert (proto.block_vsize, proto.dirty_threads) == (0, set())
