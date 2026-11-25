import hashlib
from io import BytesIO
import base58
import bech32


def calc_compact_size(n: int) -> int:
    """return CompactSize length"""
    if not 0 <= n <= 0xffffffffffffffff:
        raise ValueError("CompactSize value out of range")

    if n < 0xfd:
        return 1
    elif n <= 0xffff:
        return 3
    elif n <= 0xffffffff:
        return 5
    return 9

def encode_compact_size(n: int) -> bytes:
    if n < 0:
        raise ValueError("compact_size cannot be negative")

    if n < 0xfd:
        return bytes([n])
    elif n <= 0xffff:
        return b"\xfd" + n.to_bytes(2, 'little')
    elif n <= 0xffffffff:
        return b"\xfe" + n.to_bytes(4, 'little')
    elif n <= 0xffffffffffffffff:
        return b"\xff" + n.to_bytes(8, 'little')
    else:
        raise ValueError("compact_size too large")

def decode_compact_size(s: BytesIO) -> int:
    """decode CompactSize from stream and return value"""

    prefix_data = read_exact(s,1)
    if len(prefix_data) != 1:
        raise ValueError("CompactSize data is empty")

    prefix = prefix_data[0]

    if prefix < 0xfd:
        return prefix
    elif prefix == 0xfd:
        size = 2
        minimum = 0xfd
    elif prefix == 0xfe:
        size = 4
        minimum = 0x10000
    else:
        size = 8
        minimum = 0x100000000

    data = read_exact(s, size)
    if len(data) != size:
        raise ValueError(f"Truncated CompactSize: {len(data)}<{size}")

    value = int.from_bytes(data, "little")
    if value < minimum:
        raise ValueError(f"Non-canonical CompactSize: {value}<{minimum}")
    return value

def sha256d(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()

def b58check_encode(payload: bytes) -> str:
    return base58.b58encode_check(payload).decode()

def b58check_decode(s: str) -> bytes:
    # チェックサム不正はValueError
    return base58.b58decode_check(s)

def segwit_encode(hrp: str, ver: int, prog: bytes) -> str:
    s = bech32.encode(hrp, ver, list(prog))
    if s is None:
        raise ValueError("invalid witness program")
    return s

def segwit_decode(hrp: str, s: str) -> tuple[int, bytes]:
    ver, prog = bech32.decode(hrp, s)
    if ver is None or prog is None:
        raise ValueError("invalid segwit address")
    return ver, bytes(prog)

def read_exact(s: BytesIO, n: int) -> bytes:
    b = s.read(n)
    if len(b) != n:
        raise ValueError(f"unexpected end of stream: need {n}, got {len(b)}")
    return b


__all__ = [
    'calc_compact_size',
    'encode_compact_size',
    'decode_compact_size',
    'sha256d',
    'segwit_encode',
    'segwit_decode',
    'b58check_encode',
    'b58check_decode',
    'read_exact',
]