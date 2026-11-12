"""層E（Mpurse の実機確認）の共通部品

* 環境変数を確かめてから、ソース一式（このフォルダの1つ上）を import する。
  network.py は import 時に BBS_NETWORK を読むので、各スクリプトは最初に elib を import すること。
* 他のテストフォルダ（test_c2・test_d）のコードは import しない（テストはフォルダごとに独立させる）。
* メインネット（公開版の Mpurse）とテストネット（テストネット用に整えた Mpurse）の両方で動く。
  BBS_NETWORK で選ぶ。テストネットでは BBS_TESTNET_GEN（世代バイト。例 01）も要る。
  E1 は送信しない（署名だけを確かめる）。
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from typing import Mapping, Optional, Sequence, cast

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def _require_env() -> Optional[int]:
    """テストネットなら世代バイトを返す（メインネットは None）"""
    net = os.environ.get("BBS_NETWORK")
    if net == "main":
        return None
    if net == "test":
        gen = os.environ.get("BBS_TESTNET_GEN")
        if not gen:
            sys.exit("BBS_TESTNET_GEN を設定してください（例: 01）")
        return int(gen, 16)
    sys.exit("BBS_NETWORK=main か BBS_NETWORK=test を設定してください")


TESTNET_GEN = _require_env()
sys.path.insert(0, str(ROOT))

import requests                                         # noqa: E402

import jsonrpc                                          # noqa: E402
from address import Address                             # noqa: E402
from lib import decode_compact_size, read_exact, sha256d  # noqa: E402
from network import get_network                         # noqa: E402
from protocol import make_magic                         # noqa: E402

NETWORK = get_network()
IS_MAIN = NETWORK.name == "main"
NET_LABEL = "メインネット" if IS_MAIN else "テストネット"
MAGIC = make_magic(NETWORK, TESTNET_GEN)                # 0xDEDE / 0xDEXX
# 検証用 DB の開始高。メインネットは本番の開始高（BBS_START_HEIGHT、2026-11-09 決定）、
# テストネットは層C2 の開始高（C2・D のスレッドが DB に入り、既存のスレッドへの書き込みも組める）
START_HEIGHT = 4_156_000 if IS_MAIN else 2_973_369
SUFFIX = "main" if IS_MAIN else f"test_gen{TESTNET_GEN:02x}"
DB_PATH = HERE / f"e_{SUFFIX}.db"   # 層E の検証用 DB（本番の DB とは別）
API = "/api/v1"
COIN = 100_000_000

JsonDict = dict[str, object]


def obj(x: object) -> JsonDict:
    if not isinstance(x, dict):
        raise TypeError(f"JSON のオブジェクトではありません: {x!r}")
    return cast(JsonDict, x)


def arr(x: object) -> list[object]:
    if not isinstance(x, list):
        raise TypeError(f"JSON の配列ではありません: {x!r}")
    return cast(list[object], x)


def num(x: object) -> int:
    if isinstance(x, bool) or not isinstance(x, int):
        raise TypeError(f"整数ではありません: {x!r}")
    return x


def text(x: object) -> str:
    if not isinstance(x, str):
        raise TypeError(f"文字列ではありません: {x!r}")
    return x


def load_json(path: Path) -> Optional[JsonDict]:
    if not path.exists():
        return None
    return obj(json.loads(path.read_text(encoding="utf-8")))


def save_json(path: Path, data: Mapping[str, object]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def mona_to_wat(x: object) -> Optional[int]:
    """MONA の小数（数値か文字列）を wat に。8桁を超える端数・負・数でないものは None"""
    if isinstance(x, bool) or not isinstance(x, (int, float, str)):
        return None
    try:
        d = Decimal(str(x)) * COIN
    except InvalidOperation:
        return None
    if d < 0 or d != d.to_integral_value():
        return None
    return int(d)


# ================================================================================
# 判定の記録（画面とファイルに出す）
# ================================================================================

@dataclass
class Check:
    name: str
    result: str         # "PASS" / "FAIL" / "INFO"
    detail: str = ""

    def to_json(self) -> JsonDict:
        return {"name": self.name, "result": self.result, "detail": self.detail}


class Checks:
    def __init__(self) -> None:
        self.items: list[Check] = []

    def ok(self, name: str, cond: bool, detail: str = "") -> bool:
        self.items.append(Check(name, "PASS" if cond else "FAIL", detail))
        return cond

    def info(self, name: str, detail: str = "") -> None:
        self.items.append(Check(name, "INFO", detail))

    def to_json(self) -> list[object]:
        return [c.to_json() for c in self.items]


# ================================================================================
# ノード
# ================================================================================

def rpc(method: str, params: Optional[Sequence[object]] = None) -> object:
    result: object = jsonrpc.rpc(method, list(params or []))
    return result


def rpc_long(method: str, params: Sequence[object], timeout: float = 900) -> object:
    """時間のかかる RPC（scantxoutset）。jsonrpc.rpc の時間切れ（30秒）では足りないので、同じ接続先に直接送る"""
    payload = json.dumps({"jsonrpc": "1.0", "id": "e1", "method": method, "params": list(params)})
    r = requests.post(jsonrpc.RPC_URL, auth=(jsonrpc.RPC_USER, jsonrpc.RPC_PASSWORD), timeout=timeout,
                      data=payload, headers={"Content-Type": "application/json"})
    body = obj(r.json())
    if body.get("error") is not None:
        raise RuntimeError(body["error"])
    result: object = body.get("result")
    return result


def block_count() -> int:
    return num(rpc("getblockcount"))


# ================================================================================
# Tx（レガシー形式。sequence まで読む）
# ================================================================================

@dataclass(frozen=True)
class TxIn:
    txid: str           # 表示順の hex
    vout: int
    script: bytes
    sequence: int


@dataclass(frozen=True)
class RawTx:
    version: int
    inputs: tuple[TxIn, ...]
    outputs: tuple[tuple[bytes, int], ...]     # (scriptPubKey, wat)
    locktime: int


def parse_tx(raw: bytes) -> RawTx:
    """witness を含まない Tx を読む。形が違えば ValueError（末尾の余りも不可）"""
    s = BytesIO(raw)
    version = int.from_bytes(read_exact(s, 4), "little")
    if raw[4:6] == b"\x00\x01":
        raise ValueError("witness を含む Tx です（P2PKH の署名なら witness は無いはず）")
    ins = []
    for _ in range(decode_compact_size(s)):
        txid = read_exact(s, 32)[::-1].hex()
        vout = int.from_bytes(read_exact(s, 4), "little")
        script = read_exact(s, decode_compact_size(s))
        seq = int.from_bytes(read_exact(s, 4), "little")
        ins.append(TxIn(txid, vout, script, seq))
    outs = []
    for _ in range(decode_compact_size(s)):
        value = int.from_bytes(read_exact(s, 8), "little")
        outs.append((read_exact(s, decode_compact_size(s)), value))
    locktime = int.from_bytes(read_exact(s, 4), "little")
    if s.read(1):
        raise ValueError("locktime の後ろに余りがあります")
    return RawTx(version, tuple(ins), tuple(outs), locktime)


def txid_of(raw: bytes) -> str:
    return sha256d(raw)[::-1].hex()


def address_script(address: str) -> bytes:
    return bytes(Address.from_string(address))


__all__ = [
    "HERE", "ROOT", "TESTNET_GEN", "NETWORK", "IS_MAIN", "NET_LABEL", "MAGIC", "START_HEIGHT", "SUFFIX",
    "DB_PATH", "API", "COIN", "JsonDict",
    "obj", "arr", "num", "text", "load_json", "save_json", "mona_to_wat",
    "Check", "Checks", "rpc", "rpc_long", "block_count",
    "TxIn", "RawTx", "parse_tx", "txid_of", "address_script",
]
