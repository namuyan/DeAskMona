import re

from lib import calc_compact_size
from dataclasses import dataclass
from typing import SupportsIndex, Union


KEY_PAYLOAD = 32            # 33bytes key = prefix(1byte) + 32bytes of data
KEYS_PER_OUTPUT = 3         # bare multisig key limit
MAX_MULTISIG_OUTPUTS = 3    # # bare multisig output limit
MAX_KEYS = KEYS_PER_OUTPUT * MAX_MULTISIG_OUTPUTS
OPRETURN_MAX = 80
DIRECT_PUSH_MAX = 75


def txout_serialized_size(script_len: int) -> int:
    """output_size = Amount (8 bytes) + Script length + Script"""
    return 8 + calc_compact_size(script_len) + script_len


def opreturn_script_size(data_len: int) -> int:
    if not 1 <= data_len <= OPRETURN_MAX:
        raise ValueError(f"OP_RETURN data length must be 1 to {OPRETURN_MAX} not {data_len}")
    # OP_RETURN + Push opcode + Data
    push_len = 1 if data_len <= DIRECT_PUSH_MAX else 2
    return 1 + push_len + data_len


def make_opreturn_script(data: bytes) -> bytes:
    n = len(data)
    base = bytearray()

    if n > OPRETURN_MAX:
        raise ValueError("OP_RETURN data exceeds 80 bytes")
    if n == 0:
        # 長さ0の push（6A 00）はデータ出力ではない（仕様 2.1）
        raise ValueError("OP_RETURN data must not be empty")

    base.append(0x6a)  # OP_RETURN
    if DIRECT_PUSH_MAX < n:
        base.append(0x4c)  # OP_PUSHDATA1
    base.append(n)  # length
    base.extend(data)  # data
    return bytes(base)


def multisig_script_size(key_count: int) -> int:
    if not (1 <= key_count <= KEYS_PER_OUTPUT):
        raise ValueError("key_count must be 1 to 3 not %d" % key_count)

    # OP_1 + N * (PUSH33 + 33 bytes) + OP_N + CHECKMULTISIG
    return 1 + key_count * 34 + 2


def make_multisig_script(keys: list[bytes]) -> bytes:
    n = len(keys)
    base = bytearray()

    if not 1 <= n <= KEYS_PER_OUTPUT:
        raise ValueError("Invalid key count")

    base.append(0x51)  # OP_1

    for key in keys:
        if len(key) != KEY_PAYLOAD:
            raise ValueError("Invalid key payload length")
        base += b'\x21\x02' + key  # 33bytes pubkey push
    base.append(0x50 + n)  # OP_N 1~3
    base.append(0xae)  # OP_CHECKMULTISIG
    return bytes(base)


@dataclass(frozen=True)
class OutputLayout:
    opreturn_len: int
    key_counts: tuple[int, ...]   # Number of keys per multisig output
    size: int                     # Total output size after serialization


def plan_output_layout(data_len: int) -> OutputLayout:
    """Determine the smallest layout based on the data length"""
    if data_len <= 0:
        raise ValueError("data_len must be positive")

    best = None
    for total_keys in range(MAX_KEYS + 1):
        opreturn_len = data_len - total_keys * KEY_PAYLOAD
        # OP_RETURN must contain 0 to 80 bytes
        if not 0 <= opreturn_len <= OPRETURN_MAX:
            continue

        counts = []
        remaining = total_keys
        while remaining > 0:
            n = min(remaining, KEYS_PER_OUTPUT)
            counts.append(n)
            remaining -= n

        size = sum(txout_serialized_size(multisig_script_size(n)) for n in counts)
        if 0 < opreturn_len:
            size += txout_serialized_size(opreturn_script_size(opreturn_len))

        if best is None or size < best.size:
            best = OutputLayout(opreturn_len, tuple(counts), size)

    if best is None:
        raise ValueError("Data exceeds maximum capacity")
    return best


def split_output_data(data: bytes, layout: OutputLayout) -> tuple[bytes, list[list[bytes]]]:
    """Distribute data according to the OutputLayout
    :returns: opreturn_data, multisig_output_groups"""
    data = bytes(data)
    expected = layout.opreturn_len + sum(layout.key_counts) * KEY_PAYLOAD
    if len(data) != expected:
        raise ValueError(f"data length {len(data)} does not match layout ({expected})")

    opreturn_data = data[:layout.opreturn_len]
    pos = layout.opreturn_len
    groups = []
    for count in layout.key_counts:
        group = [data[pos + i * KEY_PAYLOAD: pos + (i + 1) * KEY_PAYLOAD]
                 for i in range(count)]
        groups.append(group)
        pos += count * KEY_PAYLOAD
    return opreturn_data, groups


_TXID_HEX = re.compile(r"[0-9a-fA-F]{64}")


class Txid(bytes):
    """内部バイトオーダーのTXID（32bytes）"""

    def __new__(cls, data: Union[bytes, bytearray, memoryview]) -> "Txid":
        if len(data) != 32:
            raise ValueError(f"TXID must be 32 bytes not {len(data)}")
        return super().__new__(cls, data)

    @classmethod
    def fromhex(cls, s: str) -> "Txid":
        """表示順の hex 64桁から作る。bytes.fromhex と違い、空白は受け付けない"""
        if _TXID_HEX.fullmatch(s) is None:
            raise ValueError("TXID must be 32 bytes hex string")
        return cls(bytes.fromhex(s)[::-1])

    @property
    def short(self) -> bytes:
        """表示HEXの先頭4bytes（内部バイナリの末尾4bytesを反転）"""
        return bytes(self[::-1][:4])  # = self[:-5:-1]

    def short_hex(self) -> str:
        return self.short.hex()

    def hex(self, sep: Union[str, bytes, None] = None, bytes_per_sep: SupportsIndex = 1) -> str:
        """HEXテキスト（逆順）。引数は bytes.hex と同じ"""
        reversed_bytes = bytes(self)[::-1]
        if sep is None:
            return reversed_bytes.hex()
        return reversed_bytes.hex(sep, bytes_per_sep)

    def __repr__(self) -> str:
        return 'TX:'+self.hex()


__all__ = [
    'OPRETURN_MAX',
    'txout_serialized_size',
    'make_opreturn_script',
    'make_multisig_script',
    'OutputLayout',
    'plan_output_layout',
    'split_output_data',
    'Txid',
]