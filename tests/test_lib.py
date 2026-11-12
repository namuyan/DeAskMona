"""lib.py のテスト"""
from io import BytesIO

import pytest

from lib import (calc_compact_size, encode_compact_size, decode_compact_size, read_exact,
                 sha256d, b58check_encode, b58check_decode, segwit_encode, segwit_decode)


# ---- CompactSize ---------------------------------------------------------------

@pytest.mark.parametrize("n, encoded", [
    (0, "00"),
    (1, "01"),
    (0xfc, "fc"),
    (0xfd, "fdfd00"),
    (0x16a, "fd6a01"),          # 362（1エントリの上限付近）
    (0xffff, "fdffff"),
    (0x10000, "fe00000100"),
    (0xffffffff, "feffffffff"),
    (0x100000000, "ff0000000001000000"),
    (0xffffffffffffffff, "ffffffffffffffffff"),
])
def test_compact_size_roundtrip(n, encoded):
    b = bytes.fromhex(encoded)
    assert encode_compact_size(n) == b
    assert calc_compact_size(n) == len(b)
    s = BytesIO(b)
    assert decode_compact_size(s) == n
    assert s.read() == b""      # 余計に読み進めていない


def test_compact_size_decode_leaves_rest():
    s = BytesIO(bytes.fromhex("fd0001") + b"rest")
    assert decode_compact_size(s) == 0x100
    assert s.read() == b"rest"


@pytest.mark.parametrize("encoded", [
    "fdfc00",               # 0xfc は1バイトで書くべき
    "fd0000",
    "feffff0000",           # 0xffff は fd 形式で書くべき
    "ffffffffff00000000",   # 0xffffffff は fe 形式で書くべき
])
def test_compact_size_rejects_non_canonical(encoded):
    with pytest.raises(ValueError):
        decode_compact_size(BytesIO(bytes.fromhex(encoded)))


@pytest.mark.parametrize("encoded", ["", "fd", "fd01", "fe010000", "ff01020304050607"])
def test_compact_size_rejects_truncated(encoded):
    with pytest.raises(ValueError):
        decode_compact_size(BytesIO(bytes.fromhex(encoded)))


@pytest.mark.parametrize("n", [-1, 0x1_0000_0000_0000_0000])
def test_compact_size_out_of_range(n):
    with pytest.raises(ValueError):
        calc_compact_size(n)
    with pytest.raises(ValueError):
        encode_compact_size(n)


# ---- read_exact ----------------------------------------------------------------

def test_read_exact():
    s = BytesIO(b"abcdef")
    assert read_exact(s, 2) == b"ab"
    assert read_exact(s, 0) == b""
    assert read_exact(s, 4) == b"cdef"
    with pytest.raises(ValueError):
        read_exact(s, 1)


def test_read_exact_short():
    with pytest.raises(ValueError):
        read_exact(BytesIO(b"abc"), 4)


# ---- ハッシュ ----------------------------------------------------------------------

def test_sha256d_known_vectors():
    assert sha256d(b"").hex() == \
        "5df6e0e2761359d30a8275058e299fcc0381534545f55cf43e41983f5d4c9456"
    assert sha256d(b"hello").hex() == \
        "9595c9df90075148eb06860365df33584b75bff782a510c6cd4883a419833d50"


# ---- Base58Check ---------------------------------------------------------------

def test_b58check_roundtrip():
    payload = bytes([0x32]) + bytes(range(20))
    s = b58check_encode(payload)
    assert isinstance(s, str)
    assert s.startswith("M")        # Monacoin メインネット P2PKH (0x32)
    assert b58check_decode(s) == payload


def test_b58check_known_address():
    # 架空のメインネット P2PKH アドレス（チェックサムのみ正しい）
    payload = b58check_decode("MH7fvxCUQijt9gYtK9EE1QC1KBLizdwPpU")
    assert len(payload) == 21 and payload[0] == 0x32


def test_b58check_bad_checksum():
    s = b58check_encode(bytes([0x32]) + bytes(20))
    broken = s[:-1] + ("2" if s[-1] != "2" else "3")
    with pytest.raises(ValueError):
        b58check_decode(broken)


# ---- Bech32（segwit） --------------------------------------------------------------

@pytest.mark.parametrize("prog_len", [20, 32])
def test_segwit_roundtrip(prog_len):
    prog = bytes(range(prog_len))
    s = segwit_encode("mona", 0, prog)
    assert s.startswith("mona1q")
    assert segwit_decode("mona", s) == (0, prog)


def test_segwit_decode_wrong_hrp():
    s = segwit_encode("mona", 0, bytes(20))
    with pytest.raises(ValueError):
        segwit_decode("tmona", s)


def test_segwit_decode_broken_checksum():
    s = segwit_encode("mona", 0, bytes(20))
    broken = s[:-1] + ("q" if s[-1] != "q" else "p")
    with pytest.raises(ValueError):
        segwit_decode("mona", broken)


def test_segwit_encode_invalid_program():
    # witness v0 のプログラムは 20 か 32 バイトのみ
    with pytest.raises(ValueError):
        segwit_encode("mona", 0, bytes(21))