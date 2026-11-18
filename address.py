import hashlib
from network import get_network
from lib import b58check_encode, b58check_decode, segwit_encode, segwit_decode
from typing import Optional, Iterator
from enum import Enum

"""
# key type
P2PKH	pubkey_hash (20 bytes)
P2SH	script_hash (20 bytes)
P2WPKH	witness_program (20 bytes)
P2WSH	witness_program (32 bytes)
OP_RETURN	data (bytes)
MULTISIG	m, n, pubkeys
UNKNOWN	raw_script

# key format
P2PKH	76 A9 14 [20] 88 AC	25
P2SH	A9 14 [20] 87	23
P2WPKH	00 14 [20]	22
P2WSH	00 20 [32]	34
OP_RETURN	6A [PUSHDATA]	可変
Multisig	OP_m [pubkeys] OP_n AE	可変
"""

net = get_network()


class ScriptType(Enum):
    P2PKH = 1
    P2SH = 2
    P2WPKH = 3
    P2WSH = 4
    OP_RETURN = 5
    MULTISIG = 6
    NON_STANDARD = 7


class ScriptPubkey(bytes):
    """byte body is scriptPubKey bytes
    サブクラスは _classify だけ実装する"""

    def __new__(cls, script: bytes):
        script = bytes(script)
        if cls._classify(script) is None:
            raise ValueError(f"not a {cls.__name__}: {script.hex()}")
        return super().__new__(cls, script)

    @staticmethod
    def _classify(s: bytes) -> Optional[str]:
        raise NotImplementedError

    @property
    def kind(self) -> str:
        kind = self._classify(self)
        if kind is None:
            raise ValueError(f"not a {type(self).__name__}")
        return kind

    def __repr__(self) -> str:
        return f"{self.kind}:{self.hex()}"


class Address(ScriptPubkey):
    """byte body is scriptPubKey bytes"""

    @staticmethod
    def _classify(s: bytes):
        n = len(s)
        if n == 25 and s[:3] == b"\x76\xa9\x14" and s[23:] == b"\x88\xac":
            return "p2pkh"
        if n == 23 and s[:2] == b"\xa9\x14" and s[22] == 0x87:
            return "p2sh"
        if n == 22 and s[:2] == b"\x00\x14":
            return "p2wpkh"
        if n == 34 and s[:2] == b"\x00\x20":
            return "p2wsh"
        # "witness_unknown"  v1以降（taprootなど）
        return None

    @property
    def program(self) -> bytes:
        """hash160 / witness program part"""
        k = self.kind
        if k == "p2pkh":
            return bytes(self[3:23])
        elif k == "p2sh":
            return bytes(self[2:22])
        elif k in ("p2wpkh", "p2wsh"):
            return bytes(self[2:])
        else:
            raise AssertionError(f"unhandled kind: {k}")

    @classmethod
    def p2pkh_from_hash160(cls, h: bytes):
        if len(h) != 20:
            raise ValueError(f"hash160 must be 20 bytes not {len(h)}bytes")
        return cls(b"\x76\xa9\x14" + h + b"\x88\xac")

    @classmethod
    def p2wpkh_from_hash160(cls, h: bytes):
        if len(h) != 20:
            raise ValueError(f"hash160 must be 20 bytes not {len(h)}bytes")
        return cls(b"\x00\x14" + h)

    @classmethod
    def from_pubkey(cls, pubkey: bytes, segwit: bool = False):
        h = hashlib.new("ripemd160", hashlib.sha256(pubkey).digest()).digest()
        return cls.p2wpkh_from_hash160(h) if segwit else cls.p2pkh_from_hash160(h)

    @classmethod
    def from_string(cls, s: str):
        low = s.lower()
        if low.startswith(net.hrp + "1"):
            # error if you put different network hrp
            ver, prog = segwit_decode(net.hrp, s)
            if ver != 0:
                raise ValueError(f"unsupported witness version: {ver}!=0")
            if len(prog) not in (20, 32):
                raise ValueError(f"invalid witness program length {len(prog)}")
            # note: deny taproot witness address
            # op = b"\x00" if ver == 0 else bytes([0x50 + ver])
            # return cls(op + bytes([len(prog)]) + prog)
            return cls(b"\x00" + bytes([len(prog)]) + prog)

        payload = b58check_decode(s)
        if len(payload) != 21:
            raise ValueError(f"invalid payload length: {len(payload)} != 21")

        v, h = payload[0], payload[1:]

        if v == net.p2pkh:
            return cls(b"\x76\xa9\x14" + h + b"\x88\xac")
        if v in net.p2sh_versions:
            return cls(b"\xa9\x14" + h + b"\x87")
        raise ValueError(f"unknown version byte: {v:#04x}")

    # --- 表示 ---
    def encode(self) -> str:
        k = self.kind
        if k == "p2pkh":
            return b58check_encode(bytes([net.p2pkh]) + self.program)
        elif k == "p2sh":
            return b58check_encode(bytes([net.p2sh_versions[0]]) + self.program)
        else:
            ver = 0 if self[0] == 0 else self[0] - 0x50
            return segwit_encode(net.hrp, ver, self.program)

    def __repr__(self) -> str:
        return self.encode()


class Container(ScriptPubkey):
    """データ格納用: OP_RETURN / bare multisig(1〜3鍵, 圧縮鍵のみ)"""

    @staticmethod
    def _classify(s: bytes):
        if len(s) == 0:
            return None  # empty pubkey reject mempool but accept chain
        if s[0] == 0x6a:
            return "opreturn"
        n = (len(s) - 3) // 34  # number of keys
        if (1 <= n <= 3 and len(s) == 3 + 34 * n
                and 0x51 <= s[0] <= 0x50 + n          # OP_m
                and s[-2] == 0x50 + n                  # OP_n
                and s[-1] == 0xAE                      # OP_CHECKMULTISIG
                and all(s[1 + 34 * i] == 0x21 for i in range(n))):
            return "multisig"
        return None

    def decode_inner_data(self) -> bytes:
        if self.kind == "opreturn":
            if len(self) == 1:
                return b""
            op = self[1]
            if op <= 0x4b:  # 直接push
                start, ln = 2, op
            elif op == 0x4c and len(self) >= 3:  # PUSHDATA1: 長さは[2], データは[3:]
                start, ln = 3, self[2]
            else:
                raise ValueError("unsupported OP_RETURN push")
            data = bytes(self[start:])
            if len(data) != ln:
                raise ValueError(f"OP_RETURN length mismatch {len(data)}!={ln}")
            return data
        # multisig: 各鍵 [0x21][prefix 1byte][32bytes data] の data 部分だけ連結
        n = self[-2] - 0x50
        return b"".join(self[1 + 34 * i + 2: 1 + 34 * i + 34] for i in range(n))


class Nonstandard(ScriptPubkey):
    @staticmethod
    def _classify(s: bytes):
        return "nonstandard"


def decode_script_pubkey(script: bytes) -> ScriptPubkey:
    script = bytes(script)
    for cls in (Address, Container):
        if cls._classify(script) is not None:
            return cls(script)
    return Nonstandard(script)


def iter_pushes(script: bytes) -> Iterator[bytes]:
    """scriptをbyte列に分解"""
    i = 0
    n = len(script)
    while i < n:
        op = script[i]
        i += 1
        if op == 0x00:
            yield b""
            continue
        if 0x51 <= op <= 0x60:                 # OP_1..OP_16
            yield bytes([op - 0x50])
            continue
        if 1 <= op <= 0x4b:
            ln = op
        elif op in (0x4c, 0x4d, 0x4e):
            w = {0x4c: 1, 0x4d: 2, 0x4e: 4}[op]
            if i + w > n:
                raise ValueError("truncated push length")
            ln = int.from_bytes(script[i:i + w], "little")
            i += w
        else:
            raise ValueError(f"non-push opcode {op:#04x} in scriptSig")
        if i + ln > n:
            raise ValueError("truncated push data")
        yield bytes(script[i:i + ln])
        i += ln


class ScriptSig(bytes):
    """inputのscript signature"""

    def __new__(cls, script: bytes):
        """allow empty signature"""
        return super().__new__(cls, bytes(script))

    @staticmethod
    def _is_der_sig(b: bytes) -> bool:
        """DER + sighash 1byte"""
        return len(b) >= 9 and b[0] == 0x30 and b[1] == len(b) - 3

    @staticmethod
    def _is_pubkey(b: bytes) -> bool:
        return (len(b) == 33 and b[0] in (2, 3)) or (len(b) == 65 and b[0] == 4)

    @property
    def pushes(self) -> list:
        return list(iter_pushes(self))

    @property
    def kind(self) -> str:
        if not self:
            return "empty"          # 未署名 or segwit
        try:
            p = self.pushes
        except ValueError:
            return "unknown"
        if len(p) == 2 and self._is_der_sig(p[0]) and self._is_pubkey(p[1]):
            return "p2pkh"
        return "unknown"

    def _require_p2pkh(self):
        if self.kind != "p2pkh":
            raise ValueError(f"scriptSig kind is {self.kind}, not p2pkh")

    @property
    def signature(self) -> bytes:        # DER部のみ
        self._require_p2pkh()
        return self.pushes[0][:-1]

    @property
    def sighash_type(self) -> int:
        self._require_p2pkh()
        return self.pushes[0][-1]

    @property
    def pubkey(self) -> bytes:
        self._require_p2pkh()
        return self.pushes[1]

    @property
    def address(self) -> Address:
        """do not validate pubkey"""
        return Address.from_pubkey(self.pubkey)

    def __repr__(self) -> str:
        return 'Sig:' + self.hex()


__all__ = [
    'ScriptPubkey',
    'Address',
    'Container',
    'Nonstandard',
    'decode_script_pubkey',
    'ScriptSig',
]