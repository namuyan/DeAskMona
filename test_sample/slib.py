"""サンプルスレッドの共通部品（ノード・wallet・indexer・WebAPI）

* 環境変数を確かめてから、ソース一式（このフォルダの1つ上）を import する。
  network.py は import 時に BBS_NETWORK を読むので、run_sample.py は send などのコマンドで最初に slib を import する。
* テストはフォルダごとに独立させる方針なので、test_d/dlib.py から必要な部品だけを写した（test_d は import しない）。
* 署名は Mpurse の代わりに monacoind の wallet（signrawtransactionwithwallet）で行う。
* UTXO は Mpurse と同じ Monaparty のサーバー（SAMPLE_UTXO_API、既定はテストネットの _t_api）から取る。
  SAMPLE_UTXO_API=wallet なら、wallet の listunspent を使う。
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


def _require_env() -> int:
    if os.environ.get("BBS_NETWORK") != "test":
        sys.exit("BBS_NETWORK=test を設定してください（サンプルはテストネット専用です）")
    gen = os.environ.get("BBS_TESTNET_GEN")
    if not gen:
        sys.exit("BBS_TESTNET_GEN を設定してください（サンプルは 02）")
    return int(gen, 16)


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
FEE_BY_KB = MINIMUM_FEE_BY_KB
K = 6
POLL = float(os.environ.get("SAMPLE_POLL", "15"))
WALLET = os.environ.get("SAMPLE_WALLET", os.environ.get("D_WALLET", os.environ.get("C2_WALLET", "")))
UTXO_API = os.environ.get("SAMPLE_UTXO_API", "https://testnet-monapa.electrum-mona.org/_t_api")
COINBASE_MATURITY = 100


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
# テスト用アカウント（鍵は monacoind の wallet にある。層C2・層D と同じ4つ）
# ================================================================================

@dataclass(frozen=True)
class User:
    name: str
    addr: str

    @property
    def script(self) -> bytes:
        return bytes(Address.from_string(self.addr))


USERS = (
    User("yang", "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA"),
    User("bosshi", "mphDbPw2emCR7GNoUtr49sjzLUCqrAWwj7"),
    User("mocha", "mt3U9CLPfbd6CdeJqMCrGCkAU5fxWTEp8o"),
    User("radeo", "n4Voo2UWEgt4CRspg2J2pAhkC1YHY7hfiA"),
)
USER_BY_NAME = {u.name: u for u in USERS}


# ================================================================================
# RPC・wallet
# ================================================================================

def rpc(method: str, params: Optional[Sequence[object]] = None) -> object:
    result: object = jsonrpc.rpc(method, list(params) if params is not None else None)
    return result


def wallet(method: str, params: Optional[Sequence[object]] = None) -> object:
    """wallet の RPC。SAMPLE_WALLET（無ければ D_WALLET・C2_WALLET）があれば /wallet/<名前> に送る。金額は Decimal"""
    url = jsonrpc.RPC_URL + (f"wallet/{WALLET}" if WALLET else "")
    payload = {"jsonrpc": "1.0", "id": "sample", "method": method, "params": list(params or [])}
    with jsonrpc.lock:
        r = jsonrpc.session.post(url, json=payload, timeout=60)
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


def tx_known(txid: str) -> bool:
    try:
        rpc("getrawtransaction", [txid, True])
        return True
    except RuntimeError:
        return False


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


def wait_confirmed(txids: Mapping[str, str]) -> dict[str, Pos]:
    """名前 → txid のすべてが1承認されるまで待つ"""
    pending = dict(txids)
    result: dict[str, Pos] = {}
    last = ""
    while True:
        for n, t in list(pending.items()):
            p = tx_pos(t)
            if p is not None:
                result[n] = p
                del pending[n]
        if not pending:
            return result
        names = list(pending)
        shown = ", ".join(names[:6]) + (" …" if len(names) > 6 else "")
        msg = f"  承認待ち: {len(pending)} 件（{shown}）高さ {block_count()}"
        if msg != last:
            print(msg, flush=True)
            last = msg
        time.sleep(POLL)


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


def outpoints(raw: bytes) -> list[str]:
    return [f"{t}:{v}" for t, v, _ in decode_tx(raw)[0]]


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


_utxo_http = requests.Session()


def _api_txouts(addr: str, unconfirmed: bool) -> list[JsonDict]:
    """Monaparty のサーバーの get_unspent_txouts（Mpurse の counterParty() と同じく proxy_to_counterpartyd で呼ぶ）。
    各項目は {txid, vout, value(wat), amount(MONA), confirmations, height, coinbase(0/1)}"""
    payload = {"jsonrpc": "2.0", "id": 0, "method": "proxy_to_counterpartyd",
               "params": {"method": "get_unspent_txouts",
                          "params": {"address": addr, "unconfirmed": unconfirmed}}}
    try:
        r = _utxo_http.post(UTXO_API, json=payload, timeout=60)
    except (requests.ConnectionError, requests.Timeout) as e:
        raise RuntimeError(f"UTXO の API（{UTXO_API}）に接続できません: {e}") from None
    if r.status_code != 200:
        raise RuntimeError(f"UTXO の API（{UTXO_API}）が {r.status_code} を返しました: {r.text[:200]}")
    d = obj(json.loads(r.text, parse_float=Decimal))
    if d.get("error") is not None:
        raise RuntimeError(f"UTXO の API（{UTXO_API}）のエラー: {d['error']}")
    return [obj(x) for x in arr(d.get("result"))]


def _api_unspent(user: User, minconf: int) -> list[Utxo]:
    out: list[Utxo] = []
    for d in _api_txouts(user.addr, unconfirmed=minconf < 1):
        conf = num(d.get("confirmations", 0))
        if conf < minconf:
            continue
        if d.get("coinbase") in (1, True) and conf < COINBASE_MATURITY:
            continue
        value = num(d["value"])
        if "amount" in d and to_wat(d["amount"]) != value:
            raise RuntimeError(f"UTXO の API の value と amount が一致しません: {d}")
        out.append(Utxo(text(d["txid"]).lower(), num(d["vout"]), value))
    return out


def _wallet_unspent(user: User, minconf: int) -> list[Utxo]:
    rows = arr(wallet("listunspent", [minconf, 9_999_999, [user.addr]]))
    out: list[Utxo] = []
    for r in rows:
        d = obj(r)
        if d.get("spendable", True) is False:
            continue
        out.append(Utxo(text(d["txid"]), num(d["vout"]), to_wat(d["amount"])))
    return out


def unspent(user: User, min_value: int, exclude: set[str], minconf: int = 1) -> list[Utxo]:
    """UTXO（小さい順）。exclude の outpoint は除く。取得元は SAMPLE_UTXO_API（wallet なら listunspent）"""
    if UTXO_API == "wallet":
        rows = _wallet_unspent(user, minconf)
    else:
        rows = _api_unspent(user, minconf)
    out = [u for u in rows if u.value >= min_value and u.outpoint not in exclude]
    return sorted(out, key=lambda u: (u.value, u.outpoint))


def unconfirmed_outputs(user: User) -> int:
    """未承認の出力の数（送った Tx のお釣りが承認待ちかどうかの目安。UTXO の API は未承認を返さないので wallet で見る）"""
    return len(arr(wallet("listunspent", [0, 0, [user.addr]])))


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


def preflight() -> int:
    """接続先がテストネットで、4アカウントの鍵が wallet にあることを確かめる。ノードの末尾を返す"""
    info = obj(rpc("getblockchaininfo"))
    if info.get("chain") != "test":
        sys.exit(f"接続先がテストネットではありません: chain={info.get('chain')}")
    print(f"monacoind: chain=test  height={info.get('blocks')}  magic={MAGIC:#06x}")
    for u in USERS:
        if not obj(wallet("getaddressinfo", [u.addr])).get("ismine"):
            sys.exit(f"{u.name}（{u.addr}）の鍵が wallet にありません")
    print(f"UTXO の取得元: {UTXO_API}")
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
            return d if isinstance(d, str) else json.dumps(d, ensure_ascii=False)
        return str(self.body)

    def json(self) -> JsonDict:
        return obj(self.body)

    def show(self) -> str:
        return f"{self.status} {self.detail if self.status >= 400 else ''}".strip()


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
