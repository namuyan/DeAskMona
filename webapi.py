"""WebAPI（FastAPI）。仕様は WEB_API.md

indexer とは別のプロセスで動かし、indexer が書く SQLite を読み取り専用で開く。
エンドポイントは同期（def）で書く（sqlite3 と jsonrpc.py が同期のため。FastAPI はスレッドプールで動かす）。
中身は webapi_core.py にあり、ここは HTTP との対応づけだけを書く。

起動
  uvicorn webapi:app --host 127.0.0.1 --port 8000
  （本番は前段の nginx / Caddy で HTTPS と HTTP/2 を担う。API ドキュメントは /docs）

環境変数
  BBS_NETWORK        main / test（network.py）
  BBS_TESTNET_GEN    テストネットの世代バイト XX（16進。例 01）。test のとき必須
  BBS_DB             indexer が書く SQLite ファイル（既定 bbs_<network>.db）
  BBS_CONFIRMATIONS  indexer と同じ値（既定 0）。同期の判定（/info の sync・behind）に使う
  BBS_CORS_ORIGINS   別オリジンのクライアントに API を使わせるとき。* ならどこからでも、
                     またはオリジンをカンマ区切りで（例 https://a.example,https://localhost:5173）。
                     未設定なら CORS のヘッダーを出さない（同じオリジンのクライアントだけ）。
                     CORS のヘッダーはここだけで付け、前段のリバースプロキシでは付けない（WEB_API.md 2.7）
  RPC_*              jsonrpc.py と同じ（ノードの末尾の確認、UTXO の確認、スレッド作成の結果、broadcast、
                     未承認の予告に使う。末尾は裏のスレッドが3秒ごとに、mempool は5秒ごとに確かめる。
                     broadcast が成功したときも、その場で mempool を読み直す）
"""
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, AsyncIterator, Iterator, Optional, Sequence, Union
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Path as PathParam, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

import webapi_core as core
from database import Database, SchemaVersionError
from network import get_network
from protocol import make_magic

API = "/api/v1"

log = logging.getLogger(__name__)

ThreadIdPath = Annotated[int, PathParam(ge=0, le=0xFFFFFFFF)]
StxidPath = Annotated[str, PathParam(pattern=r"^[0-9a-fA-F]{8}$")]
TxidPath = Annotated[str, PathParam(pattern=r"^[0-9a-fA-F]{64}$")]
BeforePos = Annotated[Optional[int], Query(ge=0, le=core.MAX_POS, description="この pos より古いものを返す")]
AfterPos = Annotated[Optional[int], Query(ge=0, le=core.MAX_POS, description="この pos より新しいものを返す")]

# ---- CORS（WEB_API.md 2.7） ----

CORS_METHODS = ["GET", "POST"]
CORS_HEADERS = ["Content-Type"]         # POST の application/json。Accept は事前確認なしで送れる
CORS_MAX_AGE = 86400                    # 事前確認（OPTIONS）の結果をキャッシュさせる秒数（Chrome は2時間で打ち切る）
_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_cors_origin(s: str) -> str:
    """ブラウザが送る Origin ヘッダーと同じ形（scheme://host[:port]）にそろえる。
    scheme とホストは小文字に、既定のポート（:443 など）は省く。
    パス・末尾の /・クエリなど、Origin と一致し得ない形は ValueError（設定の誤りを起動時に知らせる）"""
    if not s.isascii() or any(c.isspace() for c in s):
        raise ValueError(f"空白や ASCII 以外の文字を含むオリジンです（国際化ドメインは xn-- の形で）: {s!r}")
    u = urlsplit(s)
    if u.scheme not in _DEFAULT_PORTS or not s.lower().startswith(u.scheme + "://"):
        raise ValueError(f"http:// か https:// で始まるオリジンを指定してください: {s!r}")
    if u.path or u.query or u.fragment or s.endswith(("?", "#")):
        raise ValueError(f"オリジンにはパスや末尾の / を付けません（例 https://example.com）: {s!r}")
    if u.username is not None or u.password is not None or not u.hostname:
        raise ValueError(f"ホスト名が無いか、ユーザー情報を含むオリジンです: {s!r}")
    try:
        port = u.port
    except ValueError:
        raise ValueError(f"ポート番号が不正なオリジンです: {s!r}") from None
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname     # IPv6 は角括弧を戻す
    if port is None or port == _DEFAULT_PORTS[u.scheme]:
        return f"{u.scheme}://{host}"
    return f"{u.scheme}://{host}:{port}"


def parse_cors_origins(origins: Sequence[str]) -> list[str]:
    """CORS で許可するオリジンの一覧を検査してそろえる。
    空なら []（CORS のヘッダーを出さない）、"*" なら ["*"]（どこからでも）。"*" と他のオリジンは混ぜられない"""
    if isinstance(origins, str):
        raise TypeError("origins は文字列の列で渡してください")
    items = [o.strip() for o in origins if o.strip()]
    if "*" in items:
        if len(items) != 1:
            raise ValueError("* は単独で指定してください（他のオリジンと混ぜられません）")
        return ["*"]
    result: list[str] = []
    for o in items:
        n = normalize_cors_origin(o)
        if n not in result:
            result.append(n)
    return result


def get_db(request: Request) -> Iterator[Database]:
    """リクエストごとに読み取り専用で開いて閉じる。
    依存とエンドポイント本体が別スレッドで動くことがあるので check_same_thread=False
    （1つの接続を同時に使うことはない）。
    begin_read() で1リクエストの読み取りを1つのスナップショットにする（同期の確認と build、
    スレッドの集計とレスの一覧などが、indexer の書き込みをはさんで別の時点を読まないように）"""
    try:
        db = Database(request.app.state.db_path, readonly=True, check_same_thread=False)
    except (sqlite3.OperationalError, SchemaVersionError) as e:
        raise core.ApiError(503, f"DB を開けません: {e}") from None
    try:
        db.begin_read()
        yield db
    finally:
        db.close()


Db = Annotated[Database, Depends(get_db)]


def _default_rpc(method: str, params: list[object]) -> object:
    import jsonrpc     # 使うときに読み込む（テストでは差し替える）
    result: object = jsonrpc.rpc(method, params)
    return result


def config_from_env() -> core.ApiConfig:
    net = get_network()
    gen: Optional[int] = None
    if net.name == "test":
        v = os.environ.get("BBS_TESTNET_GEN")
        if v is None:
            raise EnvironmentError("BBS_TESTNET_GEN environment variable not set.")
        gen = int(v, 16)
    confirmations = int(os.environ.get("BBS_CONFIRMATIONS", "0"))
    if confirmations < 0:
        raise EnvironmentError(f"BBS_CONFIRMATIONS must be >= 0: {confirmations}")
    return core.ApiConfig(network=net, magic=make_magic(net, gen), confirmations=confirmations)


def create_app(db_path: Union[str, Path], config: core.ApiConfig,
               rpc: core.RpcFunc = _default_rpc,
               cors_origins: Optional[Sequence[str]] = None,
               node: Optional[core.NodeStatus] = None,
               pending: Optional[core.PendingStatus] = None) -> FastAPI:
    """cors_origins：None・空なら CORS のヘッダーを出さない。["*"] ならどこからでも（parse_cors_origins）"""
    origins = parse_cors_origins(cors_origins or [])
    node_status = node if node is not None else core.NodeStatus(
        rpc, depth=config.confirmations + core.SYNC_TOLERANCE)
    pending_status = pending if pending is not None else core.PendingStatus(rpc, config.magic)
    create_status_cache = core.ThreadCreateStatusCache()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """起動時にノードの状態と mempool を確かめる裏のスレッドを始め、終了時に止める。
        node_status.start() は最初の確認を数秒まで待つので、イベントループを止めないようスレッドで呼ぶ。
        mempool の最初の確認は待たない（ノードの確認を待つ間に済むことが多い。済むまでの /pending は available=false）"""
        await run_in_threadpool(pending_status.start, 0.0)
        await run_in_threadpool(node_status.start)
        try:
            yield
        finally:
            await run_in_threadpool(node_status.stop)
            await run_in_threadpool(pending_status.stop)

    app = FastAPI(title="分散型Askmona WebAPI", version="1", lifespan=lifespan,
                  description="Monacoin ブロックチェーンに記録された掲示板を読み書きする API。仕様は WEB_API.md")
    if origins:
        # 認証情報（Cookie など）は使わないので allow_credentials は False のまま（"*" と組み合わせられる）。
        # ApiError の応答（4xx・503）にも付く（例外ハンドラーはこのミドルウェアの内側で動く）
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False,
                           allow_methods=CORS_METHODS, allow_headers=CORS_HEADERS, max_age=CORS_MAX_AGE)

    app.state.db_path = Path(db_path)
    app.state.node_status = node_status
    app.state.pending_status = pending_status

    @app.exception_handler(core.ApiError)
    async def _api_error(_request: Request, exc: core.ApiError) -> JSONResponse:
        # 例外をレスポンスに変えるだけなので async（I/O はしない）
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail})

    def require_synced(db: Db) -> None:
        """TX組み立ての前に、indexer とノードが同期しているかを確かめる（していなければ 503）。
        Db は同じリクエストの中でエンドポイント本体と共有される"""
        core.require_synced(core.sync_status(db, config, node_status))

    Synced = [Depends(require_synced)]

    # ---- 読み取り ----

    @app.get(f"{API}/info", response_model=core.InfoResponse)
    def info(db: Db) -> core.InfoResponse:
        return core.get_info(db, config, node_status, pending_status)

    @app.get(f"{API}/feerates", response_model=core.FeeRatesResponse)
    def feerates(db: Db,
                 before_height: Annotated[Optional[int], Query(
                     ge=0, le=core.MAX_POS, description="この高さより前の決定ブロックを返す")] = None,
                 limit: Annotated[int, Query(ge=1, le=100)] = 30) -> core.FeeRatesResponse:
        """手数料率の決定の履歴（WEB_API.md 4.10）"""
        return core.list_fee_rates(db, before_height, limit)

    @app.get(f"{API}/threads", response_model=core.ThreadsResponse)
    def threads(db: Db, before_pos: BeforePos = None,
                limit: Annotated[int, Query(ge=1, le=100)] = 20) -> core.ThreadsResponse:
        return core.list_threads(db, before_pos, limit)

    @app.get(f"{API}/thread/{{thread_id}}", response_model=core.ThreadDetail)
    def thread(db: Db, thread_id: ThreadIdPath) -> core.ThreadDetail:
        return core.get_thread_detail(db, thread_id)

    @app.get(f"{API}/thread/{{thread_id}}/posts", response_model=core.PostsResponse)
    def posts(db: Db, thread_id: ThreadIdPath, before_pos: BeforePos = None,
              after_pos: AfterPos = None,
              limit: Annotated[int, Query(ge=1, le=1000)] = 50) -> core.PostsResponse:
        return core.list_posts(db, thread_id, before_pos, after_pos, limit)

    @app.get(f"{API}/thread/{{thread_id}}/post/{{stxid}}", response_model=core.PostResponse)
    def post(db: Db, thread_id: ThreadIdPath, stxid: StxidPath) -> core.PostResponse:
        return core.get_post(db, thread_id, stxid.lower())

    @app.get(f"{API}/user/{{address}}", response_model=core.UserResponse)
    def user(db: Db, address: str) -> core.UserResponse:
        return core.get_user(db, address)

    @app.get(f"{API}/user/{{address}}/tips", response_model=core.TipsResponse)
    def user_tips(db: Db, address: str, before_pos: BeforePos = None,
                  limit: Annotated[int, Query(ge=1, le=100)] = 25) -> core.TipsResponse:
        return core.list_user_tips(db, address, before_pos, limit)

    @app.get(f"{API}/pending", response_model=core.PendingResponse)
    def pending_txs(db: Db) -> core.PendingResponse:
        """未承認の THREAD_CREATE・THREAD_POST の予告（WEB_API.md 4.9）"""
        return core.pending_response(db, pending_status)

    # ---- TX組み立て（状態を変えない。未署名Txを返す。同期していなければ 503） ----

    @app.post(f"{API}/tx/build/thread_create", response_model=core.BuildResponse, dependencies=Synced)
    def build_thread_create(db: Db, req: core.ThreadCreateRequest) -> core.BuildResponse:
        return core.build_thread_create(db, config, req, rpc)

    @app.post(f"{API}/tx/build/thread_meta", response_model=core.BuildResponse, dependencies=Synced)
    def build_thread_meta(db: Db, req: core.ThreadMetaRequest) -> core.BuildResponse:
        return core.build_thread_meta(db, config, req, rpc)

    @app.post(f"{API}/tx/build/thread_post", response_model=core.BuildResponse, dependencies=Synced)
    def build_thread_post(db: Db, req: core.ThreadPostRequest) -> core.BuildResponse:
        return core.build_thread_post(db, config, req, rpc)

    @app.post(f"{API}/tx/build/thread_tipping", response_model=core.BuildResponse, dependencies=Synced)
    def build_thread_tipping(db: Db, req: core.ThreadTippingRequest) -> core.BuildResponse:
        return core.build_thread_tipping(db, config, req, rpc)

    @app.post(f"{API}/tx/build/profile_meta", response_model=core.BuildResponse, dependencies=Synced)
    def build_profile_meta(db: Db, req: core.ProfileMetaRequest) -> core.BuildResponse:
        return core.build_profile_meta(db, config, req, rpc)

    # ---- スレッド作成の結果（自分の送った THREAD_CREATE が有効になったか） ----

    @app.get(f"{API}/tx/{{txid}}/thread", response_model=core.ThreadCreateStatus)
    def thread_create_status(db: Db, txid: TxidPath) -> core.ThreadCreateStatus:
        return core.get_thread_create_status(db, config, txid.lower(), rpc, create_status_cache)

    # ---- 送信（同期の状態は問わない） ----

    @app.post(f"{API}/tx/broadcast", response_model=core.BroadcastResponse)
    def broadcast(db: Db, req: core.BroadcastRequest) -> core.BroadcastResponse:
        r = core.broadcast(db, config, req, rpc)
        # 送った Tx を未承認の予告（/pending）にすぐ載せる。裏のスレッドの確認（5秒ごと）を待つと、
        # /sign から戻ったページの最初の /pending に間に合わず、/info の pending_rev の変化（クライアントは
        # 60秒ごとに確認）まで出なかった（層E の E2、2026-11-11）。読み直しの失敗は送信の結果に関係させない
        try:
            pending_status.refresh()
        except Exception:                       # noqa: BLE001  予告は無くても困らない
            log.warning("broadcast の後の mempool の読み直しに失敗しました", exc_info=True)
        return r

    return app


def cors_from_env() -> list[str]:
    try:
        return parse_cors_origins(os.environ.get("BBS_CORS_ORIGINS", "").split(","))
    except ValueError as e:
        raise EnvironmentError(f"BBS_CORS_ORIGINS: {e}") from None


app = create_app(os.environ.get("BBS_DB", f"bbs_{get_network().name}.db"), config_from_env(),
                 cors_origins=cors_from_env())
