"""層D（WebAPI を通した試験）の共通部品

* 環境変数を確かめてから、ソース一式（このフォルダの1つ上）を import する。
  network.py は import 時に BBS_NETWORK を読むので、各スクリプトは最初に dlib を import すること。
* test_c2 のコードは import しない（テストはフォルダごとに独立させる）。テスト用アカウント・RPC の呼び方・
  承認待ちなど、層C2 と同じ部品が要るものは、ここに必要な分だけ持つ。
  層C2 が残した状態ファイル（test_c2/state_*.json）は、D1 の期待値の手がかりとして読むだけで、書き換えない。
* WebAPI は本番と同じく uvicorn で別プロセスとして起動し、HTTP で呼ぶ（ApiServer）。
* 検証用の DB は、このプロセスの中で Indexer.sync() を呼んで作る（sync_db）。D4 だけは indexer を別プロセスで動かす。
* Tx の読み書きはプロジェクトのコード（transaction.decode_binary_tx、protocol.read_data_stream、lib）を使う。
  扱う Tx は P2PKH の入力だけ（witness なし）なので、decode_binary_tx で読め、txid は Tx 全体の sha256d で求まる。
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping, Optional, Sequence, cast

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
C2_DIR = ROOT / "test_c2"


def _require_env() -> int:
    if os.environ.get("BBS_NETWORK") != "test":
        sys.exit("BBS_NETWORK=test を設定してください（層D はテストネット専用です）")
    gen = os.environ.get("BBS_TESTNET_GEN")
    if not gen:
        sys.exit("BBS_TESTNET_GEN を設定してください（例: 01）")
    return int(gen, 16)


TESTNET_GEN = _require_env()
sys.path.insert(0, str(ROOT))

import requests                                         # noqa: E402

import indexer                                          # noqa: E402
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
DUST = MINIMUM_AMOUNT                   # 78,000 wat
FEE_BY_KB = MINIMUM_FEE_BY_KB           # 1,000,000 wat/kB。見積もりサイズ = fee * 1000 // FEE_BY_KB
MIN_UTXO = 5_000_000                    # 0.05 MONA 未満の UTXO は既定の候補にしない
POLL = float(os.environ.get("D_POLL", "15"))
WALLET = os.environ.get("D_WALLET", os.environ.get("C2_WALLET", ""))

# 検証用の DB（D1〜D3 で共用。D4 は別の DB を使う）
DB_PATH = HERE / f"d_{GEN}.db"


# ================================================================================
# JSON の値（requests の json() は型が付かないので、ここで確かめてから使う）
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
# 判定
# ================================================================================

class Checker:
    def __init__(self) -> None:
        self.failed = 0
        self.passed = 0
        self.failures: list[str] = []

    def ok(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.passed += 1
            print(f"[PASS] {name}")
        else:
            self.failed += 1
            self.failures.append(name)
            print(f"[FAIL] {name}" + (f"\n       {detail}" if detail else ""))
        return cond

    def eq(self, name: str, got: object, want: object) -> bool:
        return self.ok(name, got == want, f"got ={got!r}\n       want={want!r}")

    def info(self, msg: str) -> None:
        print(f"[INFO] {msg}")

    def section(self, title: str) -> None:
        print(f"\n-- {title} --")

    def summary(self, label: str) -> int:
        print(f"\n{label} 結果: PASS {self.passed} / FAIL {self.failed}")
        for f in self.failures:
            print(f"  FAIL: {f}")
        return 1 if self.failed else 0


# ================================================================================
# テスト用アカウント（鍵は monacoind の wallet にある。層C2 と同じ4つ）
# ================================================================================

@dataclass(frozen=True)
class User:
    name: str
    addr: str

    @property
    def script(self) -> bytes:
        return bytes(Address.from_string(self.addr))


YANG = User("yang", "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA")
BOSSHI = User("bosshi", "mphDbPw2emCR7GNoUtr49sjzLUCqrAWwj7")
MOCHA = User("mocha", "mt3U9CLPfbd6CdeJqMCrGCkAU5fxWTEp8o")
RADEO = User("radeo", "n4Voo2UWEgt4CRspg2J2pAhkC1YHY7hfiA")
USERS = (YANG, BOSSHI, MOCHA, RADEO)
USER_BY_NAME = {u.name: u for u in USERS}


# ================================================================================
# RPC
# ================================================================================

def rpc(method: str, params: Optional[Sequence[object]] = None) -> object:
    result: object = jsonrpc.rpc(method, list(params) if params is not None else None)
    return result


def wallet(method: str, params: Optional[Sequence[object]] = None) -> object:
    """wallet RPC。D_WALLET（または C2_WALLET）があれば /wallet/<名前> に送る"""
    url = jsonrpc.RPC_URL + (f"wallet/{WALLET}" if WALLET else "")
    payload = {"jsonrpc": "1.0", "id": "d", "method": method, "params": list(params or [])}
    with jsonrpc.lock:
        result = obj(jsonrpc.session.post(url, json=payload, timeout=60).json())
    if result.get("error") is not None:
        raise RuntimeError(result["error"])
    return result.get("result")


def block_count() -> int:
    return num(rpc("getblockcount"))


def blockhash(height: int) -> str:
    return text(rpc("getblockhash", [height]))


@dataclass(frozen=True)
class Pos:
    """Tx がチェーンのどこに入ったか"""
    height: int
    txindex: int
    time: int

    @property
    def pos(self) -> int:
        return (self.height << 20) | self.txindex


def tx_pos(txid: str) -> Optional[Pos]:
    """承認済みなら位置、未承認なら None（要 txindex=1）"""
    tx = obj(rpc("getrawtransaction", [txid, True]))
    bh = tx.get("blockhash")
    if not isinstance(bh, str):
        return None
    block = obj(rpc("getblock", [bh, 1]))
    if num(block.get("confirmations", 0)) < 1:     # 別の枝に入ったブロック
        return None
    txids = [text(t) for t in arr(block["tx"])]
    return Pos(num(block["height"]), txids.index(txid), num(block["time"]))


def tx_known(txid: str) -> bool:
    """ノードがこの Tx を知っているか（mempool かチェーン）"""
    try:
        rpc("getrawtransaction", [txid, True])
        return True
    except RuntimeError:
        return False


def prevout(txid: str, vout: int) -> tuple[bytes, int]:
    """前Tx の出力 (scriptPubKey, wat)"""
    out = obj(arr(obj(rpc("getrawtransaction", [txid, True]))["vout"])[vout])
    script = bytes.fromhex(text(obj(out["scriptPubKey"])["hex"]))
    return script, to_wat(out["value"])


def tx_vsize(txid: str) -> tuple[int, int]:
    tx = obj(rpc("getrawtransaction", [txid, True]))
    size = num(tx["size"])
    return size, num(tx.get("vsize", size))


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
        msg = f"  待機: 未承認 {len(pending)} 件（{', '.join(pending)}）高さ {block_count()}"
        if msg != last:
            print(msg, flush=True)
            last = msg
        time.sleep(POLL)


def preflight() -> None:
    """接続先がテストネットで、4アカウントの鍵が wallet にあることを確かめる"""
    info = obj(rpc("getblockchaininfo"))
    if info.get("chain") != "test":
        sys.exit(f"接続先がテストネットではありません: chain={info.get('chain')}")
    print(f"monacoind: chain=test  height={info.get('blocks')}  magic={MAGIC:#06x}")
    for u in USERS:
        if not obj(wallet("getaddressinfo", [u.addr])).get("ismine"):
            sys.exit(f"{u.name}（{u.addr}）の鍵が wallet にありません")
        total = sum(x.value for x in unspent(u, 0, set()))
        print(f"  {u.name:<7} 承認済みの残高 {total / COIN:.8f} MONA")


# ================================================================================
# Tx の読み書き（P2PKH の入力だけの Tx）
# ================================================================================

TxInputs = list[tuple[str, int, bytes]]        # (前Tx の txid（表示順）, vout, scriptSig)
TxOutputs = list[tuple[bytes, int]]            # (scriptPubKey, wat)


def decode_tx(raw: bytes) -> tuple[TxInputs, TxOutputs]:
    """transaction.decode_binary_tx で読み、txid を表示順の hex、script を bytes にそろえる"""
    ins, outs = decode_binary_tx(raw)
    return ([(Txid(bytes(t)).hex(), v, bytes(sig)) for t, v, sig, _ in ins],
            [(bytes(sc), a) for sc, a in outs])


def serialize_tx(inputs: Sequence[tuple[str, int, bytes]], outputs: Sequence[tuple[bytes, int]]) -> bytes:
    """build_unsigned_tx と同じ形（version 1、sequence 0xffffffff、locktime 0、witness なし）で直列化する"""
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
    """witness を含まない Tx の txid（表示順の hex）"""
    return Txid(sha256d(raw)).hex()


def outpoints(raw: bytes) -> list[str]:
    return [f"{t}:{v}" for t, v, _ in decode_tx(raw)[0]]


# ================================================================================
# UTXO と署名
# ================================================================================

@dataclass(frozen=True)
class Utxo:
    txid: str       # 表示順の hex
    vout: int
    value: int      # wat

    @property
    def outpoint(self) -> str:
        return f"{self.txid}:{self.vout}"

    def api(self) -> JsonDict:
        """/tx/build/* の utxos の1件"""
        return {"txid": self.txid, "vout": self.vout, "value": self.value}

    def to_json(self) -> list[object]:
        return [self.txid, self.vout, self.value]

    @classmethod
    def from_json(cls, x: object) -> Utxo:
        t, v, a = arr(x)
        return cls(text(t), num(v), num(a))


def unspent(user: User, min_value: int, exclude: set[str]) -> list[Utxo]:
    """wallet の承認済み UTXO（小さい順）。exclude の outpoint は除く"""
    rows = arr(wallet("listunspent", [1, 9_999_999, [user.addr]]))
    out: list[Utxo] = []
    for r in rows:
        d = obj(r)
        if d.get("spendable", True) is False:
            continue
        u = Utxo(text(d["txid"]), num(d["vout"]), to_wat(d["amount"]))
        if u.value >= min_value and u.outpoint not in exclude:
            out.append(u)
    return sorted(out, key=lambda u: (u.value, u.outpoint))


def sign(unsigned_hex: str) -> tuple[str, str]:
    """wallet で署名する。返り値は (署名済み hex, 方法)。
    方法 "placeholder"：build が入れた仮の scriptSig（送信元の scriptPubKey）のまま署名できた
    方法 "stripped"   ：仮の scriptSig を空にしてから署名した（wallet が仮の値を受け付けなかった）"""
    r = obj(wallet("signrawtransactionwithwallet", [unsigned_hex]))
    if r.get("complete") is True:
        return text(r["hex"]), "placeholder"
    ins, outs = decode_tx(bytes.fromhex(unsigned_hex))
    stripped = serialize_tx([(t, v, b"") for t, v, _ in ins], outs).hex()
    r2 = obj(wallet("signrawtransactionwithwallet", [stripped]))
    if r2.get("complete") is True:
        return text(r2["hex"]), "stripped"
    raise RuntimeError(f"wallet で署名できません: {r.get('errors')} / {r2.get('errors')}")


# ================================================================================
# indexer（同じプロセスで同期する）
# ================================================================================

@contextmanager
def capped_tip(height: int) -> Iterator[None]:
    """indexer から見えるチェーンの末尾を height に固定する（検証中に新しいブロックが来ても結果を揃えるため）"""
    real = indexer.rpc

    def capped(method: str, params: Optional[list[object]] = None) -> object:
        if method == "getblockcount":
            return min(num(real(method, params)), height)
        result: object = real(method, params)
        return result

    indexer.rpc = capped
    try:
        yield
    finally:
        indexer.rpc = real


def fresh(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def sync_db(path: Path, start: int, upto: int) -> int:
    """path の DB を upto まで同期する（空なら start から）。処理したブロック数を返す"""
    with capped_tip(upto), Database(path) as db:
        return Indexer(db, Protocol(db, MAGIC), start_height=start).sync()


def db_latest(path: Path) -> Optional[int]:
    if not path.exists():
        return None
    con = sqlite3.connect(str(path), timeout=30)
    try:
        row = con.execute("SELECT MAX(height) FROM block").fetchone()
    except sqlite3.OperationalError:        # スキーマを作る前
        return None
    finally:
        con.close()
    return None if row is None or row[0] is None else int(row[0])


def c2_start_height() -> Optional[int]:
    """層C2 の開始高（test_c2/state_gen<XX>.json）。層D の DB もここから同期して、C2 の全データを含める"""
    d = load_json(C2_DIR / f"state_{GEN}.json")
    if d is None:
        return None
    v = num(d.get("start_height", 0))
    return v or None


def start_height(arg: Optional[int]) -> int:
    if arg is not None:
        return arg
    s = c2_start_height()
    if s is None:
        sys.exit("同期を始める高さが分かりません（test_c2/state_gen01.json が無いので --from で指定してください）")
    return s


def ensure_db(start: int, upto: Optional[int] = None) -> int:
    """検証用の DB（DB_PATH）を upto（既定はノードの末尾）まで同期し、その高さを返す"""
    h = block_count() if upto is None else upto
    n = sync_db(DB_PATH, start, h)
    if n:
        print(f"  DB を同期: {n} ブロック → 末尾 {h}（{DB_PATH.name}）", flush=True)
    return h


# ================================================================================
# プロセス
# ================================================================================

def kill_tree(proc: "subprocess.Popen[bytes]") -> None:
    """プロセスとその子孫を強制終了する（kill -9 と同じく後始末をさせない）。
    Windows では taskkill /F /T（venv や Microsoft Store 版の python.exe は本体を子プロセスとして起動する中継役のため）"""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif proc.poll() is None:
        proc.kill()
    proc.wait()


def remove_db(path: Path, timeout: float = 15) -> None:
    """DB と -wal / -shm を消す。強制終了の直後は Windows がファイルを離すまで少しかかるので再試行する"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            fresh(path)
            return
        except PermissionError as e:
            if time.monotonic() > deadline:
                raise RuntimeError(f"{path.name} を消せません（別のプロセスが開いています）") from e
            time.sleep(0.5)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def tail(path: Path, n: int = 20) -> str:
    if not path.exists():
        return "    （ログなし）"
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    return "\n".join("    " + s for s in lines)


# ================================================================================
# WebAPI（uvicorn を別プロセスで起動して HTTP で呼ぶ）
# ================================================================================

@dataclass(frozen=True)
class Resp:
    status: int
    body: object        # JSON（JSON でなければ本文の文字列）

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


def new_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False         # HTTP_PROXY などの環境変数を 127.0.0.1 に使わない
    return s


class ApiServer:
    """uvicorn webapi:app を別プロセスで起動する。BBS_DB だけを差し替え、他の環境変数は引き継ぐ"""

    def __init__(self, db: Path, log: Path, extra_env: Optional[Mapping[str, str]] = None) -> None:
        self.db = db
        self.log = log
        self.extra_env = dict(extra_env or {})
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self.base = ""
        self.http = new_session()

    def __enter__(self) -> ApiServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def start(self) -> None:
        if importlib.util.find_spec("uvicorn") is None or importlib.util.find_spec("fastapi") is None:
            sys.exit("uvicorn と fastapi が要ります（pip install fastapi uvicorn）")
        port = free_port()
        env = dict(os.environ, BBS_DB=str(self.db), **self.extra_env)
        env.pop("BBS_CORS_ORIGINS", None)
        cmd = [sys.executable, "-m", "uvicorn", "webapi:app", "--host", "127.0.0.1",
               "--port", str(port), "--log-level", "warning"]
        with self.log.open("ab") as f:
            f.write(f"---- start {time.strftime('%Y-%m-%d %H:%M:%S')} {self.db.name} {self.extra_env}\n".encode())
            f.flush()
            self.proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=f, stderr=subprocess.STDOUT)
        origin = f"http://127.0.0.1:{port}"
        self.base = origin + API
        # 起動の確認には、DB もノードも使わない /openapi.json を使う。
        # /info はノードに問い合わせるので、ノードに接続できない設定（D3 の r7）では応答が遅れ、起動の確認が時間切れになる
        deadline = time.monotonic() + 30
        while True:
            if self.proc.poll() is not None:
                raise RuntimeError(f"WebAPI が起動しませんでした（終了コード {self.proc.returncode}）:\n{tail(self.log)}")
            try:
                if self.http.get(origin + "/openapi.json", timeout=5).status_code == 200:
                    return
            except (requests.ConnectionError, requests.Timeout):
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"WebAPI が 30 秒で応答しません:\n{tail(self.log)}")
            time.sleep(0.3)

    def stop(self) -> None:
        if self.proc is not None:
            kill_tree(self.proc)
            self.proc = None

    def get(self, path: str, params: Optional[Mapping[str, object]] = None,
            session: Optional[requests.Session] = None, timeout: float = 30) -> Resp:
        r = (session or self.http).get(self.base + path, params=dict(params or {}), timeout=timeout)
        return _resp(r)

    def post(self, path: str, body: Mapping[str, object], timeout: float = 60) -> Resp:
        r = self.http.post(self.base + path, json=dict(body), timeout=timeout)
        return _resp(r)


def _resp(r: requests.Response) -> Resp:
    try:
        body: object = r.json()
    except ValueError:
        body = r.text
    return Resp(r.status_code, body)


# ================================================================================
# WebUI の node-errors.ts と同じ分類（claude/webui/src/lib/node-errors.ts を写したもの。変えたら両方直す）
# ================================================================================

NODE_REJECT_PREFIX = "ノードが拒否しました"
_STALE = ("missingorspent", "missing inputs", "missing-inputs", "txn-mempool-conflict")
_ALREADY = ("already in block chain", "txn-already-in-mempool", "txn-already-known", "already have transaction")


def classify_rejection(detail: str) -> str:
    """"stale_inputs"（UTXO を取り直して組み直し、再署名）/ "already_sent"（成功として扱う）/ "other\""""
    s = detail.lower()
    if any(k in s for k in _ALREADY):
        return "already_sent"
    if any(k in s for k in _STALE):
        return "stale_inputs"
    return "other"


# ================================================================================
# WebAPI で組み立て・署名・送信した Tx の記録（D2・D3）
# ================================================================================

@dataclass
class SentTx:
    """/tx/build/* で組み、wallet で署名した Tx。broadcast は送ったときだけ True"""
    name: str
    user: str               # 送信者（= 投稿者）の名前
    kind: str               # build の種類（thread_post など）
    request: JsonDict       # build のリクエスト（address・utxos を含む）
    build: JsonDict         # build の応答
    signed: str             # 署名済み Tx の hex
    txid: str               # 署名済み Tx から計算した txid
    sign_mode: str          # sign() の方法
    broadcast: bool

    def to_json(self) -> JsonDict:
        return {"name": self.name, "user": self.user, "kind": self.kind, "request": self.request,
                "build": self.build, "signed": self.signed, "txid": self.txid,
                "sign_mode": self.sign_mode, "broadcast": self.broadcast}

    @classmethod
    def from_json(cls, x: object) -> SentTx:
        d = obj(x)
        return cls(text(d["name"]), text(d["user"]), text(d["kind"]), obj(d["request"]), obj(d["build"]),
                   text(d["signed"]), text(d["txid"]), text(d["sign_mode"]), d["broadcast"] is True)

    @property
    def candidates(self) -> list[Utxo]:
        return [Utxo(text(obj(u)["txid"]), num(obj(u)["vout"]), num(obj(u)["value"]))
                for u in arr(self.request["utxos"])]

    def change(self) -> Utxo:
        """お釣り（最後の出力）"""
        outs = decode_tx(bytes.fromhex(self.signed))[1]
        return Utxo(self.txid, len(outs) - 1, outs[-1][1])


class DState:
    """層D の状態ファイル。途中で止めても、もう一度実行すれば続きから再開する"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.phase = 0
        self.marks: dict[str, int] = {}
        self.sent: dict[str, SentTx] = {}
        self.used: set[str] = set()             # このテストで使った（使う予定の）outpoint
        self.results: dict[str, JsonDict] = {}  # 記録（D3 の拒否の文言など）
        d = load_json(path)
        if d is None:
            return
        if num(d["gen"]) != TESTNET_GEN:
            sys.exit(f"{path} は世代 {num(d['gen']):02x} のものです（BBS_TESTNET_GEN={TESTNET_GEN:02x}）")
        self.phase = num(d["phase"])
        self.marks = {k: num(v) for k, v in obj(d["marks"]).items()}
        self.sent = {k: SentTx.from_json(v) for k, v in obj(d["sent"]).items()}
        self.used = {text(x) for x in arr(d["used"])}
        self.results = {k: obj(v) for k, v in obj(d.get("results", {})).items()}

    def save(self) -> None:
        save_json(self.path, {
            "gen": TESTNET_GEN, "magic": f"{MAGIC:#06x}", "phase": self.phase, "marks": self.marks,
            "sent": {k: v.to_json() for k, v in self.sent.items()}, "used": sorted(self.used),
            "results": self.results})

    def txids(self, names: Sequence[str]) -> dict[str, str]:
        return {n: self.sent[n].txid for n in names}


class ApiSender:
    """WebAPI で Tx を組み（/tx/build/*）、wallet で署名し（Mpurse の代わり）、WebAPI で送る（/tx/broadcast）"""

    def __init__(self, api: ApiServer, state: DState) -> None:
        self.api = api
        self.state = state

    def candidates(self, user: User, n: int = 3) -> list[Utxo]:
        """既定の候補：このテストでまだ使っていない、0.05 MONA 以上の承認済み UTXO を小さい順に n 個"""
        us = unspent(user, MIN_UTXO, self.state.used)[:n]
        if not us:
            raise RuntimeError(f"{user.name}: 使える UTXO がありません（{MIN_UTXO} wat 以上・1承認以上）")
        return us

    def request(self, user: User, cands: Sequence[Utxo], params: Mapping[str, object]) -> JsonDict:
        return {"address": user.addr, "utxos": [u.api() for u in cands], **params}

    def build(self, kind: str, user: User, params: Mapping[str, object],
              cands: Optional[Sequence[Utxo]] = None) -> Resp:
        """build だけ（Tx は作らない検査用）"""
        return self.api.post(f"/tx/build/{kind}", self.request(user, cands or self.candidates(user), params))

    def prepare(self, name: str, user: User, kind: str, params: Mapping[str, object],
                cands: Optional[Sequence[Utxo]] = None) -> SentTx:
        """build と署名だけ（送らない）。記録済みなら記録を返す"""
        if name in self.state.sent:
            return self.state.sent[name]
        req = self.request(user, cands or self.candidates(user), params)
        r = self.api.post(f"/tx/build/{kind}", req)
        if r.status != 200:
            raise RuntimeError(f"{name}: build が失敗しました: {r.show()}")
        build = r.json()
        signed, mode = sign(text(build["unsigned_tx"]))
        raw = bytes.fromhex(signed)
        self.state.used.update(outpoints(raw))
        sent = SentTx(name, user.name, kind, req, build, signed, txid_of(raw), mode, False)
        self.state.sent[name] = sent
        self.state.save()
        return sent

    def broadcast(self, sent: SentTx) -> Resp:
        """/tx/broadcast。200 なら送信済みとして記録する（何度でも呼べる。D3 の再送に使う）"""
        r = self.api.post("/tx/broadcast", {"signed_tx": sent.signed})
        if r.status == 200 and not sent.broadcast:
            sent.broadcast = True
            self.state.save()
            print(f"  送信 {sent.name:<12} {sent.txid}  ({sent.user}, {sent.kind}, 手数料 "
                  f"{num(sent.build['fee'])} wat, 入力 {num(sent.build['inputs_used'])})", flush=True)
        return r

    def send(self, name: str, user: User, kind: str, params: Mapping[str, object],
             cands: Optional[Sequence[Utxo]] = None) -> SentTx:
        """build → 署名 → broadcast。送信済みなら記録を返すだけ"""
        sent = self.prepare(name, user, kind, params, cands)
        if not sent.broadcast:
            r = self.broadcast(sent)
            if r.status != 200:
                raise RuntimeError(f"{name}: broadcast が失敗しました: {r.show()}")
            if text(r.json()["txid"]) != sent.txid:
                raise RuntimeError(f"{name}: broadcast の txid {r.json()['txid']} が署名済み Tx の txid {sent.txid} と違います")
        return sent


def send_split(state: DState, name: str, user: User, values: Sequence[int]) -> SentTx:
    """user の UTXO 1つから、user 宛てに values の額の UTXO を作る（WebAPI を通さない準備用の Tx）"""
    if name in state.sent:
        return state.sent[name]
    total = sum(values)
    n_out = len(values) + 1
    # 署名後の大きさ（入力1つの P2PKH、出力は P2PKH）。build_unsigned_tx と同じく入力あたり 149 バイトで見積もる
    size = 4 + 1 + (32 + 4 + 1 + 108 + 4) + 1 + n_out * (8 + 1 + 25) + 4
    fee = FEE_BY_KB * size // 1000 + 1
    src = next((u for u in unspent(user, total + fee + DUST, state.used)), None)
    if src is None:
        raise RuntimeError(f"{user.name}: {(total + fee + DUST) / COIN:.8f} MONA 以上の UTXO がありません")
    outs = [(user.script, v) for v in values] + [(user.script, src.value - total - fee)]
    raw = serialize_tx([(src.txid, src.vout, b"")], outs)
    signed, mode = sign(raw.hex())
    txid = text(rpc("sendrawtransaction", [signed]))
    if txid != txid_of(bytes.fromhex(signed)):
        raise RuntimeError(f"{name}: sendrawtransaction の txid が違います")
    state.used.add(src.outpoint)
    sent = SentTx(name, user.name, "split", {"address": user.addr, "utxos": [src.api()]},
                  {"fee": fee, "outputs": len(outs)}, signed, txid, mode, True)
    state.sent[name] = sent
    state.save()
    print(f"  送信 {name:<12} {txid}  ({user.name}, 準備：{len(values)} 個の UTXO を作る)", flush=True)
    return sent
