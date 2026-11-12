"""transaction.py のテスト（未署名Txの組み立てと解析）"""
import dataclasses

import pytest

from address import Address, Container, ScriptSig
from transaction import (build_unsigned_tx, decode_binary_tx, InsufficientFundsError, TxBuildRes,
                         MINIMUM_FEE_BY_KB, MINIMUM_AMOUNT, SIGNED_P2PKH_SCRIPTSIG_MAX)
from txobj import Txid

CHANGE = Address.from_string("MH7fvxCUQijt9gYtK9EE1QC1KBLizdwPpU")
OTHER = Address(b"\x00\x14" + bytes(range(20)))
PREV = Txid.fromhex("8d462b98afbc6c46d38c186bfe9e93f43b2bb499e18998af67ac26a347b4631e")
BALANCE = 1_2345_6789


def inputs(amount=BALANCE, n=1):
    # 未署名Txの scriptSig には前出力の scriptPubKey を入れる
    return [(PREV, i, CHANGE, amount) for i in range(n)]


def build(*args, **kw) -> bytes:
    return build_unsigned_tx(*args, **kw).binary


def data_of(outputs) -> bytes:
    """デコード結果のデータ出力（Container）を順に連結"""
    out = b""
    for script, _ in outputs:
        if not isinstance(script, Container):
            break
        out += script.decode_inner_data()
    return out


@pytest.mark.parametrize("n", [1, 26, 80, 81, 112, 176, 272, 368])
def test_roundtrip_data(n):
    data = bytes((i * 7) & 0xFF for i in range(n))
    tx = build(inputs(), CHANGE, data)
    ins, outs = decode_binary_tx(tx)
    assert data_of(outs) == data
    # 最後はお釣り
    assert outs[-1][0] == CHANGE
    assert ins == [(PREV, 0, ScriptSig(CHANGE), 0)]


def test_layout_368bytes():
    tx = build(inputs(), CHANGE, b"helloworld" * 36 + b"12345678")
    _, outs = decode_binary_tx(tx)
    kinds = [getattr(s, "kind", None) for s, _ in outs]
    assert kinds == ["opreturn", "multisig", "multisig", "multisig", "p2pkh"]
    assert outs[0][1] == 0                              # OP_RETURN は0
    assert all(a == MINIMUM_AMOUNT for _, a in outs[1:4])  # マルチシグは dust 額


def test_multisig_only_layout_has_no_opreturn():
    # 32バイト×3 = 96: OP_RETURN 80 + 鍵1つ より マルチシグ1出力(3鍵) の方が小さいかは
    # レイアウト計画次第。vout 0 が OP_RETURN でなければマルチシグであること
    tx = build(inputs(), CHANGE, bytes(96))
    _, outs = decode_binary_tx(tx)
    assert isinstance(outs[0][0], Container)


@pytest.mark.parametrize("n", [1, 3])
def test_fee_and_change(n):
    res = build_unsigned_tx(inputs(n=n), CHANGE, bytes(26))
    tx = res.binary
    _, outs = decode_binary_tx(tx)
    fee = n * BALANCE - sum(a for _, a in outs)
    # 見積もりサイズ = 未署名Txの全長 - 仮のscriptSig + 入力ごとに署名済みscriptSigの最大108バイト
    est_size = len(tx) - n * len(CHANGE) + n * SIGNED_P2PKH_SCRIPTSIG_MAX
    assert SIGNED_P2PKH_SCRIPTSIG_MAX == 108
    assert fee == (MINIMUM_FEE_BY_KB * est_size + 999) // 1000
    assert fee > 0
    # 結果のフィールドが実際のTxと一致する
    assert (res.fee, res.size) == (fee, est_size)


@pytest.mark.parametrize("n, dust_outputs", [(26, 0), (80, 0), (81, 1), (96, 1), (368, 3)])
def test_dust_total(n, dust_outputs):
    res = build_unsigned_tx(inputs(), CHANGE, bytes(n))
    _, outs = decode_binary_tx(res.binary)
    multisig = [a for s, a in outs if isinstance(s, Container) and s.kind == "multisig"]
    assert len(multisig) == dust_outputs
    assert res.dust_total == sum(multisig) == dust_outputs * MINIMUM_AMOUNT


def test_result_is_named_only():
    """TxBuildRes は名前で取り出す（タプルのようにアンパック・添字アクセスはできない）"""
    res = build_unsigned_tx(inputs(), CHANGE, bytes(10))
    assert isinstance(res, TxBuildRes)
    with pytest.raises(TypeError):
        _binary, _fee, _size, _dust = res
    with pytest.raises(TypeError):
        res[0]
    with pytest.raises(dataclasses.FrozenInstanceError):
        res.fee = 0


def test_fee_independent_of_placeholder_sig():
    """仮の scriptSig が空でも前出力の scriptPubKey でも、手数料（お釣り）は同じ"""
    empty = [(PREV, 0, ScriptSig(b""), BALANCE)]
    a = decode_binary_tx(build(inputs(), CHANGE, bytes(26)))[1][-1][1]
    b = decode_binary_tx(build(empty, CHANGE, bytes(26)))[1][-1][1]
    assert a == b


def test_higher_fee_rate_reduces_change():
    low = decode_binary_tx(build(inputs(), CHANGE, bytes(26)))[1][-1][1]
    high = decode_binary_tx(build(inputs(), CHANGE, bytes(26),
                                  fee_by_kb=MINIMUM_FEE_BY_KB * 2))[1][-1][1]
    assert high < low


def test_extra_outputs_come_after_data():
    tx = build(inputs(), CHANGE, bytes(26), outputs=[(OTHER, 123_456)])
    _, outs = decode_binary_tx(tx)
    assert len(outs) == 3
    assert outs[1] == (OTHER, 123_456)     # データ出力の直後（投げ銭先の位置）
    assert outs[2][0] == CHANGE


def test_multiple_inputs():
    tx = build(inputs(amount=1_000_000, n=3), CHANGE, bytes(10))
    ins, _ = decode_binary_tx(tx)
    assert [i[1] for i in ins] == [0, 1, 2]


def test_fee_rate_too_low():
    with pytest.raises(ValueError):
        build_unsigned_tx(inputs(), CHANGE, bytes(10), fee_by_kb=MINIMUM_FEE_BY_KB - 1)


def test_insufficient_funds():
    with pytest.raises(InsufficientFundsError):
        build_unsigned_tx(inputs(amount=MINIMUM_AMOUNT), CHANGE, bytes(10))
    assert issubclass(InsufficientFundsError, ValueError)


@pytest.mark.parametrize("n", [0, 369])
def test_data_length_out_of_range(n):
    with pytest.raises(ValueError):
        build_unsigned_tx(inputs(), CHANGE, bytes(n))


def test_version_and_locktime():
    tx = build(inputs(), CHANGE, bytes(10))
    assert tx[:4] == b"\x01\x00\x00\x00"
    assert tx[-4:] == b"\x00\x00\x00\x00"


# ---- decode_binary_tx のエラー（すべて ValueError） ---------------------------------------

def test_decode_rejects_other_version():
    tx = bytearray(build(inputs(), CHANGE, bytes(10)))
    tx[0] = 2
    with pytest.raises(ValueError):
        decode_binary_tx(bytes(tx))


def test_decode_truncated():
    tx = build(inputs(), CHANGE, bytes(10))
    with pytest.raises(ValueError):
        decode_binary_tx(tx[:-5])


def test_decode_trailing_data():
    tx = build(inputs(), CHANGE, bytes(10))
    with pytest.raises(ValueError):
        decode_binary_tx(tx + b"\x00")


# ---- お釣りが dust 未満のとき（allow_no_change、B-9） ------------------------------------

def _exact_balance(data: bytes, outputs=()) -> int:
    """お釣りがちょうど MINIMUM_AMOUNT になる残高"""
    probe = build_unsigned_tx(inputs(), CHANGE, data, list(outputs))
    return BALANCE - probe.change + MINIMUM_AMOUNT


def test_change_at_minimum_is_kept():
    bal = _exact_balance(bytes(10))
    res = build_unsigned_tx(inputs(bal), CHANGE, bytes(10))
    assert res.change == MINIMUM_AMOUNT
    _, outs = decode_binary_tx(res.binary)
    assert outs[-1] == (CHANGE, MINIMUM_AMOUNT)


def test_small_change_is_error_by_default():
    bal = _exact_balance(bytes(10)) - 1
    with pytest.raises(InsufficientFundsError, match=f"最小額は {MINIMUM_AMOUNT} wat"):
        build_unsigned_tx(inputs(bal), CHANGE, bytes(10))


@pytest.mark.parametrize("data_len", [10, 200])       # OP_RETURN だけ／マルチシグあり
def test_small_change_goes_to_fee(data_len):
    data = bytes(data_len)
    bal = _exact_balance(data) - 1
    res = build_unsigned_tx(inputs(bal), CHANGE, data, allow_no_change=True)
    assert res.change == 0
    _, outs = decode_binary_tx(res.binary)
    assert all(isinstance(s, Container) for s, _ in outs)      # お釣りの出力が無い
    assert data_of(outs) == data
    # 余りはすべて手数料（入力 = 出力 + 手数料）
    assert bal == sum(a for _, a in outs) + res.fee
    # 見積もりサイズはお釣りの出力の分だけ小さい
    with_change = build_unsigned_tx(inputs(), CHANGE, data)
    assert res.size == with_change.size - 34
    assert res.fee >= (MINIMUM_FEE_BY_KB * res.size + 999) // 1000


def test_opreturn_only_tx():
    """出力が OP_RETURN 1つだけの Tx（お釣りなし）も組み立てられ、解析できる"""
    data = bytes(10)
    bal = _exact_balance(data) - MINIMUM_AMOUNT       # お釣り 0 相当
    res = build_unsigned_tx(inputs(bal), CHANGE, data, allow_no_change=True)
    _, outs = decode_binary_tx(res.binary)
    assert len(outs) == 1 and outs[0][0].kind == "opreturn" and outs[0][1] == 0
    assert res.fee == bal


def test_tip_without_change_keeps_tip_output():
    """投げ銭の Tx でお釣りが無くても、投げ銭先（データ出力の次）は残る"""
    data = bytes(20)
    bal = _exact_balance(data, [(OTHER, 100_000)]) - 1
    res = build_unsigned_tx(inputs(bal), CHANGE, data, [(OTHER, 100_000)], allow_no_change=True)
    _, outs = decode_binary_tx(res.binary)
    assert outs[-1] == (OTHER, 100_000)
    assert len(outs) == 2


def test_no_change_still_needs_fee():
    """お釣りを作らなくても手数料に届かなければ InsufficientFundsError"""
    data = bytes(10)
    no_change = build_unsigned_tx(inputs(), CHANGE, data, allow_no_change=False).size - 34
    need = (MINIMUM_FEE_BY_KB * no_change + 999) // 1000
    assert build_unsigned_tx(inputs(need), CHANGE, data, allow_no_change=True).fee == need
    with pytest.raises(InsufficientFundsError, match="手数料に 1 wat 足りません"):
        build_unsigned_tx(inputs(need - 1), CHANGE, data, allow_no_change=True)
