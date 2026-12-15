"""txobj.py のテスト"""
import pytest

from txobj import (KEY_PAYLOAD, OPRETURN_MAX, MAX_KEYS, OutputLayout,
                   txout_serialized_size, opreturn_script_size, make_opreturn_script,
                   multisig_script_size, make_multisig_script,
                   plan_output_layout, split_output_data, Txid)

MAX_STREAM = OPRETURN_MAX + MAX_KEYS * KEY_PAYLOAD     # 368


# ---- 出力サイズ ----------------------------------------------------------------------

@pytest.mark.parametrize("script_len, expected", [(0, 9), (25, 34), (252, 261), (253, 264)])
def test_txout_serialized_size(script_len, expected):
    assert txout_serialized_size(script_len) == expected


# ---- OP_RETURN ---------------------------------------------------------------------

@pytest.mark.parametrize("n", [1, 75, 76, 80])
def test_make_opreturn_script(n):
    data = bytes(range(n))
    s = make_opreturn_script(data)
    assert s[0] == 0x6A
    if n <= 75:
        assert s[1] == n and s[2:] == data          # 直接push
    else:
        assert s[1:3] == bytes([0x4C, n]) and s[3:] == data   # OP_PUSHDATA1
    assert len(s) == opreturn_script_size(n)


def test_make_opreturn_script_too_long():
    with pytest.raises(ValueError):
        make_opreturn_script(bytes(81))


def test_make_opreturn_script_empty():
    with pytest.raises(ValueError):
        make_opreturn_script(b"")


@pytest.mark.parametrize("n", [0, 81, -1])
def test_opreturn_script_size_out_of_range(n):
    with pytest.raises(ValueError):
        opreturn_script_size(n)


# ---- マルチシグ -------------------------------------------------------------------------

@pytest.mark.parametrize("n", [1, 2, 3])
def test_make_multisig_script(n):
    keys = [bytes([i]) * 32 for i in range(n)]
    s = make_multisig_script(keys)
    assert s[0] == 0x51                     # OP_1
    assert s[-2] == 0x50 + n and s[-1] == 0xAE
    for i, k in enumerate(keys):
        off = 1 + 34 * i
        assert s[off] == 0x21               # 33バイトpush
        assert s[off + 1] in (0x02, 0x03)   # エンコーダは 02/03
        assert s[off + 2: off + 34] == k
    assert len(s) == multisig_script_size(n)


@pytest.mark.parametrize("n", [0, 4])
def test_multisig_key_count_range(n):
    with pytest.raises(ValueError):
        multisig_script_size(n)
    with pytest.raises(ValueError):
        make_multisig_script([bytes(32)] * n)


@pytest.mark.parametrize("length", [31, 33])
def test_multisig_key_length(length):
    with pytest.raises(ValueError):
        make_multisig_script([bytes(length)])


# ---- レイアウト計画 ----------------------------------------------------------------------

@pytest.mark.parametrize("n", range(1, MAX_STREAM + 1))
def test_plan_output_layout_exact_fit(n: int):
    """1〜368バイトの全長を、余りなく表現できる（仕様 2.1）"""
    layout = plan_output_layout(n)
    assert 0 <= layout.opreturn_len <= OPRETURN_MAX
    assert all(1 <= c <= 3 for c in layout.key_counts)
    assert len(layout.key_counts) <= 3
    assert layout.opreturn_len + sum(layout.key_counts) * KEY_PAYLOAD == n


@pytest.mark.parametrize("n", range(1, MAX_STREAM + 1))
def test_plan_output_layout_size_matches_built_scripts(n: int):
    layout = plan_output_layout(n)
    data = bytes(i & 0xFF for i in range(n))
    op, groups = split_output_data(data, layout)
    size = 0
    if op:
        size += txout_serialized_size(len(make_opreturn_script(op)))
    for g in groups:
        size += txout_serialized_size(len(make_multisig_script(g)))
    assert size == layout.size


@pytest.mark.parametrize("n", range(1, MAX_STREAM + 1))
def test_plan_output_layout_is_minimal(n: int):
    """全候補（OP_RETURN の長さ×鍵の総数、鍵は3個ずつ詰める）の中で最小サイズ"""
    layout = plan_output_layout(n)
    best = None
    for keys in range(MAX_KEYS + 1):
        op = n - keys * KEY_PAYLOAD
        if not 0 <= op <= OPRETURN_MAX:
            continue
        counts, r = [], keys
        while r:
            counts.append(min(r, 3))
            r -= counts[-1]
        size = sum(txout_serialized_size(multisig_script_size(c)) for c in counts)
        if op:
            size += txout_serialized_size(opreturn_script_size(op))
        best = size if best is None else min(best, size)
    assert layout.size == best


def test_plan_output_layout_examples():
    assert plan_output_layout(26) == OutputLayout(26, (), 8 + 1 + 28)   # 仕様 第6章の例
    assert plan_output_layout(80).key_counts == ()
    big = plan_output_layout(MAX_STREAM)
    assert big.opreturn_len == 80 and big.key_counts == (3, 3, 3)


@pytest.mark.parametrize("n", [0, -1, MAX_STREAM + 1, 1000])
def test_plan_output_layout_out_of_range(n):
    with pytest.raises(ValueError):
        plan_output_layout(n)


# ---- データ分割 ------------------------------------------------------------------------

def test_split_output_data():
    layout = OutputLayout(10, (3, 1), 0)
    data = bytes(range(10 + 4 * 32))
    op, groups = split_output_data(data, layout)
    assert op == data[:10]
    assert [len(g) for g in groups] == [3, 1]
    assert op + b"".join(k for g in groups for k in g) == data


def test_split_output_data_length_mismatch():
    layout = plan_output_layout(100)
    with pytest.raises(ValueError):
        split_output_data(bytes(99), layout)


# ---- Txid ----------------------------------------------------------------------

HEX = "49fcf731" + "11" * 24 + "abcdef00"


def test_txid_fromhex_reverses():
    t = Txid.fromhex(HEX)
    assert len(t) == 32
    assert bytes(t) == bytes.fromhex(HEX)[::-1]     # 内部は反転
    assert t.hex() == HEX                            # 表示は RPC 表記


def test_txid_short():
    t = Txid.fromhex(HEX)
    assert t.short == bytes.fromhex("49fcf731")
    assert t.short_hex() == "49fcf731"
    assert t.short == bytes(t)[:-5:-1]


def test_txid_repr():
    assert repr(Txid.fromhex(HEX)) == "TX:" + HEX


@pytest.mark.parametrize("s", ["00" * 31, "00" * 33, "", "00" * 31 + " 0", "zz" * 32, "+0" * 32])
def test_txid_fromhex_bad_length(s):
    with pytest.raises(ValueError):
        Txid.fromhex(s)


@pytest.mark.parametrize("n", [0, 31, 33])
def test_txid_requires_32_bytes(n):
    with pytest.raises(ValueError):
        Txid(bytes(n))


def test_txid_is_bytes_and_hashable():
    a, b = Txid.fromhex(HEX), Txid.fromhex(HEX)
    assert a == b and hash(a) == hash(b)
    assert isinstance(a, bytes)
