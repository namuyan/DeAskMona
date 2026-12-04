"""スパムテストの共通部品（ノード・wallet・indexer・WebAPI）

* 環境変数を確かめてから、ソース一式（このフォルダの1つ上）を import する。
  network.py は import 時に BBS_NETWORK を読むので、run_spam.py は最初に slib を import する。
* テストはフォルダごとに独立させる方針なので、test_sample/slib.py から必要な部品だけを写した（test_sample は import しない）。
* 署名は monacoind の wallet（signrawtransactionwithwallet）で行う。スパムに使うアドレスの鍵は wallet に入れておく。
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Optional, Sequence, cast

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

# 既定の世代。sample・E などのテストと同じ gen03 で行う。
# 別の世代にするなら run_spam.py の --gen（または環境変数 BBS_TESTNET_GEN）で指定する
DEFAULT_GEN = 0x03


def _require_env() -> int:
    if os.environ.get("BBS_NETWORK") != "test":
        sys.exit("BBS_NETWORK=test を設定してください（スパムテストはテストネット専用です）")
    gen = os.environ.get("BBS_TESTNET_GEN", "").strip()
    if not gen:
        gen = f"{DEFAULT_GEN:02x}"
        # 別プロセスの WebAPI にも同じ世代を渡す
        os.environ["BBS_TESTNET_GEN"] = gen
    try:
        value = int(gen, 16)
    except ValueError:
        sys.exit(f"BBS_TESTNET_GEN（--gen）は 16 進数で指定してください: {gen!r}")
    if not 0 <= value <= 0xFF:
        sys.exit(f"BBS_TESTNET_GEN（--gen）は 00〜ff で指定してください: {gen!r}")
    return value


TESTNET_GEN = _require_env()
sys.path.insert(0, str(ROOT))

import requests                                         # noqa: E402

import jsonrpc                                          # noqa: E402
from address import Address                             # noqa: E402
from database import Database                           # noqa: E402
from indexer import Indexer, to_wat                     # noqa: E402
from lib import encode_compact_size, sha256d             # noqa: E402
from network import get_network                         # noqa: E402
from protocol import Protocol, make_magic               # noqa: E402
from transaction import MINIMUM_AMOUNT, MINIMUM_FEE_BY_KB, decode_binary_tx  # noqa: E402
from txobj import Txid                                  # noqa: E402

MAGIC = make_magic(get_network(), TESTNET_GEN)
GEN = f"gen{TESTNET_GEN:02x}"
API = "/api/v1"
COIN = 100_000_000
DUST = MINIMUM_AMOUNT
MIN_FEE_BY_KB = MINIMUM_FEE_BY_KB
POLL = float(os.environ.get("SPAM_POLL", "15"))
# 境界（D + L − 2、D + L − 1）の手前で使う短いポーリング間隔。テストネットは 2 秒で次のブロックが来ることがある
POLL_FAST = float(os.environ.get("SPAM_POLL_FAST", "1"))
WALLET = os.environ.get("SPAM_WALLET", "")


# ================================================================================
# JSON の値（型を確かめてから使う）
# ================================================================================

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


# ================================================================================
# スパムに使うアドレス（鍵は monacoind の wallet にある。P2PKH のテストネットのアドレス）
# ================================================================================

@dataclass(frozen=True)
class SpamAddress:
    addr: str

    @property
    def script(self) -> bytes:
        return bytes(Address.from_string(self.addr))


def parse_addresses(values: Sequence[str]) -> list[SpamAddress]:
    """アドレスの文字列を検査して返す（重複・P2PKH 以外・テストネット以外は SystemExit）"""
    out: list[SpamAddress] = []
    for v in values:
        v = v.strip()
        if not v:
            continue
        try:
            a = Address.from_string(v)
        except ValueError as e:
            sys.exit(f"アドレスが不正です: {v}（{e}）")
        if a.kind != "p2pkh":
            sys.exit(f"P2PKH のアドレスだけ使えます: {v}（{a.kind}）")
        if any(x.addr == v for x in out):
            sys.exit(f"アドレスが重複しています: {v}")
        out.append(SpamAddress(v))
    return out


# ================================================================================
# RPC・wallet
# ================================================================================

def rpc(method: str, params: Optional[Sequence[object]] = None) -> object:
    result: object = jsonrpc.rpc(method, list(params) if params is not None else None)
    return result


def wallet(method: str, params: Optional[Sequence[object]] = None) -> object:
    """wallet の RPC。SPAM_WALLET があれば /wallet/<名前> に送る。金額は Decimal"""
    url = jsonrpc.RPC_URL + (f"wallet/{WALLET}" if WALLET else "")
    payload = {"jsonrpc": "1.0", "id": "spam", "method": method, "params": list(params or [])}
    with jsonrpc.lock:
        r = jsonrpc.session.post(url, json=payload, timeout=120)  # type: ignore[arg-type]
    result = obj(json.loads(r.text, parse_float=Decimal))
    if result.get("error") is not None:
        raise RuntimeError(result["error"])
    return result.get("result")


def block_count() -> int:
    return num(rpc("getblockcount"))


@dataclass(frozen=True)
class Pos:
    height: int
    txindex: int


def tx_pos(txid: str) -> Optional[Pos]:
    """承認済みならブロックの中の位置、未承認なら None（ノードは txindex=1）"""
    tx = obj(rpc("getrawtransaction", [txid, True]))
    bh = tx.get("blockhash")
    if not isinstance(bh, str):
        return None
    block = obj(rpc("getblock", [bh, 1]))
    if num(block.get("confirmations", 0)) < 1:
        return None
    txids = [text(t) for t in arr(block["tx"])]
    return Pos(num(block["height"]), txids.index(txid))


def send_raw(raw_hex: str) -> str:
    """ノードに直接送る（WebAPI の broadcast は 10KB までなので、大きい Tx はこちら）。
    送信手数料の上限の検査は外す（maxfeerate = 0。古いノードでは allowhighfees = true）"""
    try:
        return text(rpc("sendrawtransaction", [raw_hex, 0]))
    except RuntimeError as e:
        if "boolean" not in str(e).lower():
            raise
    return text(rpc("sendrawtransaction", [raw_hex, True]))


# ================================================================================
# Tx（P2PKH の入力だけ）
# ================================================================================

def decode_tx(raw: bytes) -> tuple[list[tuple[str, int, bytes]], list[tuple[bytes, int]]]:
    ins, outs = decode_binary_tx(raw)
    return ([(Txid(bytes(t)).hex(), v, bytes(sig)) for t, v, sig, _ in ins],
            [(bytes(sc), a) for sc, a in outs])


def serialize_tx(inputs: Sequence[tuple[str, int, bytes]], outputs: Sequence[tuple[bytes, int]]) -> bytes:
    """version 1、sequence 0xffffffff、locktime 0、witness なし"""
    b = bytearray((1).to_bytes(4, "little"))
    b += encode_compact_size(len(inputs))
    for txid, vout, sig in inputs:
        b += bytes(Txid.fromhex(txid)) + vout.to_bytes(4, "little")
        b += encode_compact_size(len(sig)) + sig + b"\xff\xff\xff\xff"
    b += encode_compact_size(len(outputs))
    for script, amount in outputs:
        b += amount.to_bytes(8, "little") + encode_compact_size(len(script)) + script
    b += bytes(4)
    return bytes(b)


def txid_of(raw: bytes) -> str:
    return Txid(sha256d(raw)).hex()


@dataclass(frozen=True)
class Utxo:
    txid: str
    vout: int
    value: int      # wat

    @property
    def outpoint(self) -> str:
        return f"{self.txid}:{self.vout}"

    def api(self) -> JsonDict:
        return {"txid": self.txid, "vout": self.vout, "value": self.value}


def unspent(addr: str, min_value: int, exclude: set[str], minconf: int = 1) -> list[Utxo]:
    """wallet の UTXO（小さい順）。exclude の outpoint は除く"""
    rows = arr(wallet("listunspent", [minconf, 9_999_999, [addr]]))
    out: list[Utxo] = []
    for r in rows:
        d = obj(r)
        if d.get("spendable", True) is False:
            continue
        u = Utxo(text(d["txid"]), num(d["vout"]), to_wat(d["amount"]))
        if u.value >= min_value and u.outpoint not in exclude:
            out.append(u)
    return sorted(out, key=lambda u: (u.value, u.outpoint))


def balance(addr: str) -> int:
    """承認済みの UTXO の合計（wat）"""
    return sum(u.value for u in unspent(addr, 0, set()))


def sign(unsigned_hex: str) -> str:
    """wallet で署名する。build が入れた仮の scriptSig のままで駄目なら、空にして署名し直す"""
    r = obj(wallet("signrawtransactionwithwallet", [unsigned_hex]))
    if r.get("complete") is True:
        return text(r["hex"])
    ins, outs = decode_tx(bytes.fromhex(unsigned_hex))
    stripped = serialize_tx([(t, v, b"") for t, v, _ in ins], outs).hex()
    r2 = obj(wallet("signrawtransactionwithwallet", [stripped]))
    if r2.get("complete") is True:
        return text(r2["hex"])
    raise RuntimeError(f"wallet で署名できません: {r.get('errors')} / {r2.get('errors')}")


def preflight(addresses: Sequence[SpamAddress]) -> int:
    """接続先がテストネットで、スパムのアドレスの鍵が wallet にあることを確かめる。ノードの末尾を返す"""
    info = obj(rpc("getblockchaininfo"))
    if info.get("chain") != "test":
        sys.exit(f"接続先がテストネットではありません: chain={info.get('chain')}")
    print(f"monacoind: chain=test  height={info.get('blocks')}  世代={GEN}  magic={MAGIC:#06x}")
    for a in addresses:
        if not obj(wallet("getaddressinfo", [a.addr])).get("ismine"):
            sys.exit(f"{a.addr} の鍵が wallet にありません（SPAM_WALLET の wallet に importprivkey するか、"
                     f"その wallet で getnewaddress したアドレスを指定してください）")
    return num(info["blocks"])


# ================================================================================
# indexer（このプロセスで同期する）
# ================================================================================

def sync_db(path: Path, start: int) -> int:
    """path の DB をノードの末尾まで同期する（空なら start から）。処理したブロック数を返す"""
    with Database(path) as db:
        return Indexer(db, Protocol(db, MAGIC), start_height=start).sync()


# ================================================================================
# WebAPI（uvicorn を別プロセスで起動して HTTP で呼ぶ）
# ================================================================================

@dataclass(frozen=True)
class Resp:
    status: int
    body: object

    @property
    def detail(self) -> str:
        if isinstance(self.body, dict):
            d = cast(JsonDict, self.body).get("detail")
            if isinstance(d, str):
                return d
            return json.dumps(d, ensure_ascii=False)
        return str(self.body)

    def json(self) -> JsonDict:
        return obj(self.body)

    def show(self) -> str:
        if self.status >= 400:
            return f"{self.status} {self.detail}".strip()
        return str(self.status)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tail(path: Path, n: int = 20) -> str:
    if not path.exists():
        return "    （ログなし）"
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    return "\n".join("    " + s for s in lines)


def _kill_tree(proc: "subprocess.Popen[bytes]") -> None:
    """Windows では taskkill /F /T（venv の python.exe は本体を子プロセスとして起動するため）"""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif proc.poll() is None:
        proc.kill()
    proc.wait()


class ApiServer:
    """uvicorn webapi:app を別プロセスで起動する。BBS_DB だけを差し替え、他の環境変数は引き継ぐ"""

    def __init__(self, db: Path, log: Path) -> None:
        self.db = db
        self.log = log
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self.base = ""
        self.http = requests.Session()
        self.http.trust_env = False

    def __enter__(self) -> ApiServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def start(self) -> None:
        if importlib.util.find_spec("uvicorn") is None or importlib.util.find_spec("fastapi") is None:
            sys.exit("uvicorn と fastapi が要ります（pip install fastapi uvicorn）")
        port = _free_port()
        env = dict(os.environ, BBS_DB=str(self.db))
        env.pop("BBS_CORS_ORIGINS", None)
        cmd = [sys.executable, "-m", "uvicorn", "webapi:app", "--host", "127.0.0.1",
               "--port", str(port), "--log-level", "warning"]
        with self.log.open("ab") as f:
            f.write(f"---- start {time.strftime('%Y-%m-%d %H:%M:%S')} {self.db.name}\n".encode())
            f.flush()
            self.proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=f, stderr=subprocess.STDOUT)
        origin = f"http://127.0.0.1:{port}"
        self.base = origin + API
        deadline = time.monotonic() + 30
        while True:
            if self.proc.poll() is not None:
                raise RuntimeError(f"WebAPI が起動しませんでした（終了コード {self.proc.returncode}）:\n{_tail(self.log)}")
            try:
                if self.http.get(origin + "/openapi.json", timeout=5).status_code == 200:
                    return
            except (requests.ConnectionError, requests.Timeout):
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"WebAPI が 30 秒で応答しません:\n{_tail(self.log)}")
            time.sleep(0.3)

    def stop(self) -> None:
        if self.proc is not None:
            _kill_tree(self.proc)
            self.proc = None

    def get(self, path: str, params: Optional[Mapping[str, object]] = None) -> Resp:
        query = {k: str(v) for k, v in (params or {}).items()}
        return _resp(self.http.get(self.base + path, params=query, timeout=30))

    def post(self, path: str, body: Mapping[str, object]) -> Resp:
        data = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
        return _resp(self.http.post(self.base + path, data=data, timeout=60,
                                    headers={"Content-Type": "application/json"}))

    def ok(self, path: str, params: Optional[Mapping[str, object]] = None) -> JsonDict:
        """GET して 200 でなければ例外"""
        r = self.get(path, params)
        if r.status != 200:
            raise RuntimeError(f"GET {path}: {r.show()}")
        return r.json()


def _resp(r: requests.Response) -> Resp:
    try:
        body: object = r.json()
    except ValueError:
        body = r.text
    return Resp(r.status_code, body)
