"""層C2（テストネットに実際にTxを流すテスト）の共通部品

* 環境変数を確かめてから、ソース一式（このフォルダの1つ上）を import する。
  network.py は import 時に BBS_NETWORK を読むため、この順序を崩さないこと。
* Txの組み立ては transaction.build_unsigned_tx（Mpurse に渡すのと同じ形）、
  署名は monacoind の wallet（signrawtransactionwithwallet → testmempoolaccept → sendrawtransaction）。
* 送ったTxは state ファイルに記録する。途中で止めても、再実行すれば続きから再開できる。

環境変数
  BBS_NETWORK=test（必須。main では動かない）
  BBS_TESTNET_GEN   世代バイト（16進。例 01）
  RPC_ADDR / RPC_PORT / RPC_USER / RPC_PASSWORD / RPC_PROTO   jsonrpc.py と同じ
  C2_WALLET         wallet 名（monacoind で複数の wallet を読み込んでいるときだけ）
  C2_POLL           承認待ちのポーリング間隔（秒、既定 15）
"""
from __future__ import annotations

import json
import os
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def _require_env() -> int:
    if os.environ.get("BBS_NETWORK") != "test":
        sys.exit("BBS_NETWORK=test を設定してください（層C2はテストネット専用です）")
    gen = os.environ.get("BBS_TESTNET_GEN")
    if not gen:
        sys.exit("BBS_TESTNET_GEN を設定してください（例: 01）")
    return int(gen, 16)


TESTNET_GEN = _require_env()
sys.path.insert(0, str(ROOT))

import jsonrpc                                                  # noqa: E402
from address import Address, ScriptSig                          # noqa: E402
from indexer import to_wat                                      # noqa: E402
from lib import encode_compact_size                             # noqa: E402
from network import get_network                                 # noqa: E402
from protocol import make_magic                                 # noqa: E402
from transaction import build_unsigned_tx, decode_binary_tx     # noqa: E402
from txobj import Txid                                          # noqa: E402

MAGIC = make_magic(get_network(), TESTNET_GEN)
COIN = 100_000_000
MIN_UTXO = 5_000_000            # 0.05 MONA 未満のUTXOは使わない
POLL = float(os.environ.get("C2_POLL", "15"))
WALLET = os.environ.get("C2_WALLET", "")


# ================================================================================
# テスト用アカウント（鍵は monacoind の wallet にある）
# ================================================================================

@dataclass(frozen=True)
class User:
    name: str
    addr: str

    @property
    def address(self) -> Address:
        return Address.from_string(self.addr)

    @property
    def script(self) -> bytes:
        return bytes(self.address)


YANG = User("yang", "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA")
BOSSHI = User("bosshi", "mphDbPw2emCR7GNoUtr49sjzLUCqrAWwj7")
MOCHA = User("mocha", "mt3U9CLPfbd6CdeJqMCrGCkAU5fxWTEp8o")
RADEO = User("radeo", "n4Voo2UWEgt4CRspg2J2pAhkC1YHY7hfiA")
USERS = (YANG, BOSSHI, MOCHA, RADEO)
USER_BY_NAME = {u.name: u for u in USERS}


# ================================================================================
# メッセージの組み立て（仕様どおりにテスト側で書く。protocol.py の関数は使わない）
# ================================================================================

def message(mtype: int, body: bytes, magic: int = MAGIC, ver: int = 1) -> bytes:
    return struct.pack(">HBBH", magic, mtype, ver, len(body)) + body


def kv_blob(pairs: Sequence[tuple[str, str]]) -> bytes:
    out = b""
    for k, v in pairs:
        entry = k.encode() + b"\n" + v.encode()
        out += encode_compact_size(len(entry)) + entry
    return out


def tid4(thread_id: int) -> bytes:
    return thread_id.to_bytes(4, "big")


def m_thread_create(title: str, desc: str, **kw: int) -> bytes:
    return message(0x01, b"\x00" + (title + "\n" + desc).encode(), **kw)


def m_thread_meta(thread_id: int, pairs: Sequence[tuple[str, str]], **kw: int) -> bytes:
    return message(0x02, tid4(thread_id) + b"\x00" + kv_blob(pairs), **kw)


def m_post(thread_id: int, text: str, **kw: int) -> bytes:
    return message(0x10, tid4(thread_id) + b"\x00" + text.encode(), **kw)


def m_tip(thread_id: int, stxid: bytes, comment: str = "", **kw: int) -> bytes:
    return message(0x11, tid4(thread_id) + stxid + b"\x00" + comment.encode(), **kw)


def m_profile(pairs: Sequence[tuple[str, str]], **kw: int) -> bytes:
    return message(0x20, b"\x00" + kv_blob(pairs), **kw)


# ================================================================================
# RPC
# ================================================================================

def wallet(method: str, params: Optional[list[object]] = None):
    """wallet RPC。C2_WALLET があれば /wallet/<名前> に送る"""
    url = jsonrpc.RPC_URL + (f"wallet/{WALLET}" if WALLET else "")
    payload = {"jsonrpc": "1.0", "id": "c2", "method": method, "params": params or []}
    with jsonrpc.lock:
        result = jsonrpc.session.post(url, json=payload, timeout=60).json()
    if result["error"] is not None:
        raise RuntimeError(result["error"])
    return result["result"]


def block_count() -> int:
    return int(jsonrpc.rpc("getblockcount"))


@dataclass(frozen=True)
class Pos:
    """Txがチェーンのどこに入ったか"""
    height: int
    txindex: int
    time: int       # ブロックの時刻（indexer の timestamp と同じ）

    @property
    def pos(self) -> int:
        return (self.height << 20) | self.txindex


def tx_pos(txid: str) -> Optional[Pos]:
    """承認済みなら位置、未承認なら None（要 txindex=1）"""
    tx = jsonrpc.rpc("getrawtransaction", [txid, True])
    blockhash = tx.get("blockhash")
    if not blockhash:
        return None
    block = jsonrpc.rpc("getblock", [blockhash, 1])
    if int(block.get("confirmations", 0)) < 1:     # 別の枝に入ったブロック
        return None
    txids = [str(t) for t in block["tx"]]
    return Pos(int(block["height"]), txids.index(txid), int(block["time"]))


# ================================================================================
# UTXO・送ったTx・状態
# ================================================================================

@dataclass(frozen=True)
class Utxo:
    txid: str       # 表示HEX
    vout: int
    amount: int     # wat

    @property
    def outpoint(self) -> str:
        return f"{self.txid}:{self.vout}"

    def as_input(self) -> tuple[Txid, int, ScriptSig, int]:
        # wallet で署名するので scriptSig は空にする
        # （build_unsigned_tx の手数料見積り 108bytes/入力 も、署名後の大きさに合う）
        return Txid.fromhex(self.txid), self.vout, ScriptSig(b""), self.amount


@dataclass
class Sent:
    """送ったTx。outputs は未署名Txをデコードしたもの（署名で出力は変わらない）"""
    name: str
    user: str                           # vin[0] の持ち主（= 期待する author）
    txid: str                           # 表示HEX
    inputs: list[Utxo]
    outputs: list[tuple[str, int]]      # (scriptPubKey HEX, wat)

    @property
    def txid_bytes(self) -> bytes:
        return bytes(Txid.fromhex(self.txid))

    @property
    def short(self) -> bytes:
        return Txid.fromhex(self.txid).short

    @property
    def fee(self) -> int:
        return sum(u.amount for u in self.inputs) - sum(a for _, a in self.outputs)

    @property
    def change(self) -> Utxo:
        _, amount = self.outputs[-1]
        return Utxo(self.txid, len(self.outputs) - 1, amount)

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "user": self.user, "txid": self.txid,
                "inputs": [[u.txid, u.vout, u.amount] for u in self.inputs],
                "outputs": [[s, a] for s, a in self.outputs]}

    @classmethod
    def from_json(cls, d: dict) -> Sent:
        return cls(str(d["name"]), str(d["user"]), str(d["txid"]),
                   [Utxo(str(t), int(v), int(a)) for t, v, a in d["inputs"]],
                   [(str(s), int(a)) for s, a in d["outputs"]])


@dataclass
class State:
    path: Path
    gen: int
    start_height: int = 0                               # 検証で indexer を始める高さ
    phase: int = 0                                      # 完了したフェーズ
    marks: dict[str, int] = field(default_factory=dict)  # T, T2
    sent: dict[str, Sent] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> State:
        if not path.exists():
            return cls(path, TESTNET_GEN)
        d = json.loads(path.read_text(encoding="utf-8"))
        if int(d["gen"]) != TESTNET_GEN:
            sys.exit(f"{path} は世代 {int(d['gen']):02x} のものです（BBS_TESTNET_GEN={TESTNET_GEN:02x}）")
        return cls(path, int(d["gen"]), int(d["start_height"]), int(d["phase"]),
                   {str(k): int(v) for k, v in d["marks"].items()},
                   {str(k): Sent.from_json(v) for k, v in d["sent"].items()})

    def save(self) -> None:
        data = {"gen": self.gen, "magic": f"{MAGIC:#06x}", "start_height": self.start_height,
                "phase": self.phase, "marks": self.marks,
                "sent": {k: v.to_json() for k, v in self.sent.items()}}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)


class Pool:
    """wallet の承認済みUTXOのうち、このテストでまだ使っていないものを渡す"""

    def __init__(self, state: State) -> None:
        self.used = {u.outpoint for s in state.sent.values() for u in s.inputs}

    def usable(self, user: User) -> list[Utxo]:
        rows = wallet("listunspent", [1, 9_999_999, [user.addr]])
        utxos = [Utxo(str(r["txid"]), int(r["vout"]), to_wat(r["amount"]))
                 for r in rows if r.get("spendable", True)]
        return sorted((u for u in utxos if u.outpoint not in self.used and u.amount >= MIN_UTXO),
                      key=lambda u: u.amount)

    def take(self, user: User) -> Utxo:
        """足りる中で一番小さいもの（大きいUTXOは最後まで残す）"""
        utxos = self.usable(user)
        if not utxos:
            raise RuntimeError(f"{user.name}: 使えるUTXOがありません（{MIN_UTXO} wat 以上・1承認以上）")
        self.used.add(utxos[0].outpoint)
        return utxos[0]


def serialize_unsigned(inputs: Sequence[Utxo], outputs: Sequence[tuple[bytes, int]]) -> bytes:
    """出力を手で並べた未署名Tx（build_unsigned_tx では作れない形を試すとき用）"""
    b = bytearray((1).to_bytes(4, "little"))
    b += encode_compact_size(len(inputs))
    for u in inputs:
        b += bytes(Txid.fromhex(u.txid)) + u.vout.to_bytes(4, "little") + b"\x00" + b"\xff" * 4
    b += encode_compact_size(len(outputs))
    for script, amount in outputs:
        b += amount.to_bytes(8, "little") + encode_compact_size(len(script)) + script
    b += bytes(4)   # locktime
    return bytes(b)


class Sender:
    def __init__(self, state: State) -> None:
        self.state = state
        self.pool = Pool(state)

    def send(self, name: str, user: User, data: bytes,
             pay: Sequence[tuple[User, int]] = (),
             utxos: Optional[list[Utxo]] = None, change: Optional[User] = None) -> Sent:
        """build_unsigned_tx で組み、wallet で署名して送る。送信済みなら記録を返すだけ"""
        if name in self.state.sent:
            return self.state.sent[name]
        utxos = utxos or [self.pool.take(user)]
        raw = build_unsigned_tx([u.as_input() for u in utxos], (change or user).address, data,
                                [(p.address, amount) for p, amount in pay]).binary
        return self._broadcast(name, user, utxos, raw)

    def send_outputs(self, name: str, user: User, outputs: Sequence[tuple[bytes, int]],
                     fee: int = 1_000_000) -> Sent:
        """出力を手で並べたTx（お釣りを最後に足す）"""
        if name in self.state.sent:
            return self.state.sent[name]
        u = self.pool.take(user)
        change = u.amount - sum(a for _, a in outputs) - fee
        raw = serialize_unsigned([u], list(outputs) + [(user.script, change)])
        return self._broadcast(name, user, [u], raw)

    def _broadcast(self, name: str, user: User, utxos: list[Utxo], raw: bytes) -> Sent:
        for u in utxos:
            self.pool.used.add(u.outpoint)
        _, outs = decode_binary_tx(raw)
        signed = wallet("signrawtransactionwithwallet", [raw.hex()])
        if not signed.get("complete"):
            raise RuntimeError(f"{name}: 署名できません: {signed.get('errors')}")
        signed_hex = str(signed["hex"])
        (accept,) = jsonrpc.rpc("testmempoolaccept", [[signed_hex]])
        if not accept.get("allowed"):
            raise RuntimeError(f"{name}: testmempoolaccept で拒否されました: {accept.get('reject-reason')}")
        txid = str(jsonrpc.rpc("sendrawtransaction", [signed_hex]))
        sent = Sent(name, user.name, txid, list(utxos), [(bytes(s).hex(), a) for s, a in outs])
        self.state.sent[name] = sent
        self.state.save()
        print(f"  送信 {name:<12} {txid}  ({user.name}, 手数料 {sent.fee} wat)", flush=True)
        return sent


# ================================================================================
# 待機・事前確認
# ================================================================================

def wait_height(height: int, why: str) -> None:
    last = -1
    while True:
        now = block_count()
        if now >= height:
            return
        if now != last:
            print(f"  待機: 高さ {now} → {height}（{why}）", flush=True)
            last = now
        time.sleep(POLL)


def wait_confirmed(state: State, names: Sequence[str]) -> dict[str, Pos]:
    """names のTxがすべて1承認されるまで待つ"""
    pending = list(names)
    result: dict[str, Pos] = {}
    last = ""
    while True:
        for n in list(pending):
            p = tx_pos(state.sent[n].txid)
            if p is not None:
                result[n] = p
                pending.remove(n)
        if not pending:
            return result
        msg = f"  待機: 未承認 {len(pending)} 件（高さ {block_count()}）"
        if msg != last:
            print(msg, flush=True)
            last = msg
        time.sleep(POLL)


def preflight() -> None:
    """接続先がテストネットで、4アカウントの鍵が wallet にあることを確かめる"""
    info = jsonrpc.rpc("getblockchaininfo")
    if info.get("chain") != "test":
        sys.exit(f"接続先がテストネットではありません: chain={info.get('chain')}")
    print(f"monacoind: chain=test  height={info.get('blocks')}  magic={MAGIC:#06x}")
    pool = Pool(State(HERE / "unused", TESTNET_GEN))
    for u in USERS:
        if not wallet("getaddressinfo", [u.addr]).get("ismine"):
            sys.exit(f"{u.name}（{u.addr}）の鍵が wallet にありません")
        utxos = pool.usable(u)
        print(f"  {u.name:<7} 使えるUTXO {len(utxos):>2} 個  計 {sum(x.amount for x in utxos) / COIN:.8f} MONA")
