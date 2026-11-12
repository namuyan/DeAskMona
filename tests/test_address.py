"""address.py のテスト（メインネット前提。テストネットは address.net を差し替えて確認）"""
import hashlib

import pytest

import address
from address import (Address, Container, Nonstandard, ScriptSig,
                     decode_script_pubkey, iter_pushes)
from network import MAINNET, TESTNET

H20 = bytes(range(20))
H32 = bytes(range(32))
P2PKH = b"\x76\xa9\x14" + H20 + b"\x88\xac"
P2SH = b"\xa9\x14" + H20 + b"\x87"
P2WPKH = b"\x00\x14" + H20
P2WSH = b"\x00\x20" + H32
P2TR = b"\x51\x20" + H32      # witness v1（無効）


@pytest.fixture
def testnet(monkeypatch):
    monkeypatch.setattr(address, "net", TESTNET)


def multisig(n_keys: int, m: int = 1, prefix: int = 0x02, push: int = 0x21) -> bytes:
    keys = b"".join(bytes([push, prefix]) + bytes([i]) * 32 for i in range(n_keys))
    return bytes([0x50 + m]) + keys + bytes([0x50 + n_keys, 0xAE])


# ---- Address: 分類 -----------------------------------------------------------------

@pytest.mark.parametrize("script, kind, program", [
    (P2PKH, "p2pkh", H20),
    (P2SH, "p2sh", H20),
    (P2WPKH, "p2wpkh", H20),
    (P2WSH, "p2wsh", H32),
])
def test_address_kinds(script, kind, program):
    a = Address(script)
    assert a.kind == kind
    assert a.program == program
    assert bytes(a) == script


@pytest.mark.parametrize("script", [
    P2TR,                                   # Taproot 以降は無効（仕様 第1章）
    b"",
    P2PKH[:-1],
    P2PKH + b"\x00",
    b"\x76\xa9\x14" + H20 + b"\x88\xad",    # 末尾が CHECKSIG でない
    b"\xa9\x14" + H20 + b"\x88",
    b"\x00\x15" + H20 + b"\x00",
    b"\x6a\x01\x00",                        # OP_RETURN
    multisig(1),
])
def test_address_rejects(script):
    with pytest.raises(ValueError):
        Address(script)


# ---- Address: 文字列との変換（メインネット） ------------------------------------------------

def test_from_string_known_mainnet_p2pkh():
    a = Address.from_string("MH7fvxCUQijt9gYtK9EE1QC1KBLizdwPpU")
    assert a.kind == "p2pkh"
    assert a.encode() == "MH7fvxCUQijt9gYtK9EE1QC1KBLizdwPpU"
    assert repr(a) == "MH7fvxCUQijt9gYtK9EE1QC1KBLizdwPpU"


@pytest.mark.parametrize("script, head", [(P2PKH, "M"), (P2SH, "P"), (P2WPKH, "mona1q"),
                                          (P2WSH, "mona1q")])
def test_encode_roundtrip_mainnet(script, head):
    s = Address(script).encode()
    assert s.startswith(head)
    assert Address.from_string(s) == script


def test_from_string_legacy_p2sh_version():
    """旧形式の P2SH（0x05, '3'始まり）は入力として受け付け、出力は新形式（0x37）"""
    from lib import b58check_encode
    old = b58check_encode(bytes([0x05]) + H20)
    assert old.startswith("3")
    a = Address.from_string(old)
    assert a == P2SH
    assert a.encode().startswith("P")


def test_from_string_bech32_uppercase():
    s = Address(P2WPKH).encode()
    assert Address.from_string(s.upper()) == P2WPKH


def test_from_string_rejects_taproot():
    from lib import segwit_encode
    s = segwit_encode("mona", 1, H32)
    with pytest.raises(ValueError):
        Address.from_string(s)


def test_from_string_rejects_other_network():
    from lib import b58check_encode
    with pytest.raises(ValueError):
        Address.from_string(b58check_encode(bytes([0x6F]) + H20))   # テストネット P2PKH
    from lib import segwit_encode
    with pytest.raises(ValueError):
        Address.from_string(segwit_encode("tmona", 0, H20))


@pytest.mark.parametrize("payload_len", [20, 22])
def test_from_string_bad_payload_length(payload_len):
    from lib import b58check_encode
    with pytest.raises(ValueError):
        Address.from_string(b58check_encode(bytes([0x32]) + bytes(payload_len - 1)))


def test_from_string_bad_checksum():
    s = "MH7fvxCUQijt9gYtK9EE1QC1KBLizdwPpV"
    with pytest.raises(ValueError):
        Address.from_string(s)


# ---- Address: テストネット ------------------------------------------------------------

def test_from_string_known_testnet_p2pkh(testnet):
    s = "mnUf419p5Gz8VuPJ5UNwrwodAKdJBhfZ9G"
    a = Address.from_string(s)
    assert a.kind == "p2pkh"
    assert a.encode() == s


@pytest.mark.parametrize("script, head", [(P2SH, "p"), (P2WPKH, "tmona1q")])
def test_encode_roundtrip_testnet(testnet, script, head):
    s = Address(script).encode()
    assert s.startswith(head)
    assert Address.from_string(s) == script


# ---- Address: 生成 -------------------------------------------------------------------

def test_from_hash160():
    assert Address.p2pkh_from_hash160(H20) == P2PKH
    assert Address.p2wpkh_from_hash160(H20) == P2WPKH
    with pytest.raises(ValueError):
        Address.p2pkh_from_hash160(bytes(19))
    with pytest.raises(ValueError):
        Address.p2wpkh_from_hash160(bytes(21))


def test_from_pubkey():
    pub = b"\x02" + bytes(32)
    h = hashlib.new("ripemd160", hashlib.sha256(pub).digest()).digest()
    assert Address.from_pubkey(pub) == b"\x76\xa9\x14" + h + b"\x88\xac"
    assert Address.from_pubkey(pub, segwit=True) == b"\x00\x14" + h


# ---- Container ----------------------------------------------------------------

@pytest.mark.parametrize("data", [b"\x01", bytes(75)])
def test_container_opreturn_direct_push(data):
    c = Container(bytes([0x6A, len(data)]) + data)
    assert c.kind == "opreturn"
    assert c.decode_inner_data() == data


@pytest.mark.parametrize("n", [76, 80])
def test_container_opreturn_pushdata1(n):
    data = bytes(range(n))
    c = Container(bytes([0x6A, 0x4C, n]) + data)
    assert c.decode_inner_data() == data


def test_container_opreturn_empty():
    assert Container(b"\x6a").decode_inner_data() == b""
    assert Container(b"\x6a\x00").decode_inner_data() == b""


@pytest.mark.parametrize("script", [
    b"\x6a\x05abcd",                # 長さが足りない
    b"\x6a\x03abcd",                # 余計なバイト
    b"\x6a\x4c",                    # PUSHDATA1 の長さが無い
    b"\x6a\x4c\x03ab",
    b"\x6a\x4d\x01\x00a",           # PUSHDATA2 は未対応
    b"\x6a\x51",                    # push 以外
])
def test_container_opreturn_malformed(script):
    c = Container(script)
    with pytest.raises(ValueError):
        c.decode_inner_data()


@pytest.mark.parametrize("n", [1, 2, 3])
def test_container_multisig(n):
    c = Container(multisig(n))
    assert c.kind == "multisig"
    assert c.decode_inner_data() == b"".join(bytes([i]) * 32 for i in range(n))


def test_container_multisig_ignores_key_prefix():
    """公開鍵の先頭1バイトは値を問わず無視する（仕様 2.1）"""
    for prefix in (0x02, 0x03, 0x00, 0xFF):
        assert Container(multisig(2, prefix=prefix)).decode_inner_data() == \
            bytes(32) + bytes([1]) * 32


def test_container_multisig_m_gt_1_is_classified():
    """Container は m<=n を許す（1-of-N の制限は protocol 側で行う）"""
    assert Container(multisig(3, m=2)).kind == "multisig"


@pytest.mark.parametrize("script", [
    multisig(3, m=4),                       # m > n
    multisig(2, push=0x41),                 # 65バイト鍵の push
    multisig(1)[:-1] + b"\xad",             # CHECKMULTISIGVERIFY
    multisig(1)[:-2] + b"\x52\xae",         # OP_n と鍵の数が合わない
    multisig(1) + b"\x00",
    b"\x51" + b"\x21" + bytes(33) * 4 + b"\x54\xae",  # 4鍵
    P2PKH,
])
def test_container_rejects(script):
    with pytest.raises(ValueError):
        Container(script)


def test_container_empty_script_raises():
    """空の scriptPubKey はデータ出力ではない（他の非コンテナと同じく ValueError）"""
    with pytest.raises(ValueError):
        Container(b"")


# ---- decode_script_pubkey --------------------------------------------------------

@pytest.mark.parametrize("script, cls", [
    (P2PKH, Address), (P2WSH, Address),
    (b"\x6a\x01\x00", Container), (multisig(2), Container),
    (P2TR, Nonstandard), (b"\x00", Nonstandard),
])
def test_decode_script_pubkey(script, cls):
    obj = decode_script_pubkey(script)
    assert type(obj) is cls
    assert bytes(obj) == script


def test_decode_script_pubkey_empty():
    """空の scriptPubKey は mempool には入らないがブロックには入りうる → Nonstandard"""
    obj = decode_script_pubkey(b"")
    assert type(obj) is Nonstandard
    assert bytes(obj) == b""


# ---- iter_pushes -------------------------------------------------------------------

def test_iter_pushes():
    script = (b"\x00" + b"\x51" + b"\x60" + b"\x02ab"
              + b"\x4c\x03xyz" + b"\x4d\x02\x00hi" + b"\x4e\x01\x00\x00\x00z")
    assert list(iter_pushes(script)) == [b"", b"\x01", b"\x10", b"ab", b"xyz", b"hi", b"z"]


def test_iter_pushes_empty():
    assert list(iter_pushes(b"")) == []


@pytest.mark.parametrize("script", [b"\x03ab", b"\x4c", b"\x4d\x01", b"\x4c\x05abc", b"\xac"])
def test_iter_pushes_errors(script):
    with pytest.raises(ValueError):
        list(iter_pushes(script))


# ---- ScriptSig ----------------------------------------------------------------------

SIG = b"\x30\x06" + bytes(6) + b"\x01"      # DER(最小形) + SIGHASH_ALL
PUB = b"\x02" + bytes(range(32))


def push(b: bytes) -> bytes:
    return bytes([len(b)]) + b


def test_scriptsig_p2pkh():
    s = ScriptSig(push(SIG) + push(PUB))
    assert s.kind == "p2pkh"
    assert s.signature == SIG[:-1]
    assert s.sighash_type == 0x01
    assert s.pubkey == PUB
    assert s.address == Address.from_pubkey(PUB)


def test_scriptsig_uncompressed_pubkey():
    pub = b"\x04" + bytes(64)
    assert ScriptSig(push(SIG) + push(pub)).kind == "p2pkh"


def test_scriptsig_empty():
    s = ScriptSig(b"")
    assert s.kind == "empty"
    with pytest.raises(ValueError):
        _ = s.pubkey


@pytest.mark.parametrize("script", [
    push(SIG),                                  # push が1つ
    push(SIG) + push(PUB) + push(b"x"),         # 3つ
    push(b"\x31" + SIG[1:]) + push(PUB),        # DER でない
    push(SIG) + push(b"\x05" + bytes(32)),      # 鍵の形でない
    b"\x03ab",                                  # 壊れた push
    P2PKH,                                      # 未署名Txに入る scriptPubKey
])
def test_scriptsig_unknown(script):
    s = ScriptSig(script)
    assert s.kind == "unknown"
    with pytest.raises(ValueError):
        _ = s.signature


def test_scriptsig_repr():
    assert repr(ScriptSig(b"\x01\x02")) == "Sig:0102"


def test_mainnet_is_default():
    assert address.net is MAINNET