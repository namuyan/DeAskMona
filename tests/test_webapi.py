"""webapi.py のテスト（FastAPI のルーティング・ステータスコード・エラーの形）

中身の検査は test_webapi_core.py で行う。ここは HTTP との対応づけだけを確かめる。
TestClient は with で使う（起動・終了の処理（lifespan）で、ノードの状態を確かめる裏のスレッドが動くため）。
FastAPI と、TestClient が使う HTTP クライアント（httpx2。無ければ旧来の httpx）が
無い環境では飛ばす。Starlette は httpx を非推奨にしているので、httpx2 を入れるのが推奨。
"""
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
try:
    import httpx2  # noqa: F401
except ImportError:
    pytest.importorskip("httpx")

from fastapi.testclient import TestClient     # noqa: E402

import webapi                                  # noqa: E402
import webapi_core as core                     # noqa: E402
from database import Database                  # noqa: E402
from test_webapi_core import (BOSSHI, CFG, COIN, H, MAGIC, MOCHA, RADEO, T, T0, T2, YANG,   # noqa: E402
                              FakeRpc, MempoolNode, StatusNode, UtxoNode, block_hash, board_data,
                              create_tx_hex, make_board_db, post_body, signed_tx, thread_body,
                              tx_n, utxos)
from protocol import MessageType               # noqa: E402

API = "/api/v1"


@pytest.fixture(autouse=True)
def utxo_checks(request, monkeypatch):
    """UTXO の確認（gettxout）は test_webapi_core.py で確かめる。ここでは呼ばれたことだけを記録する。
    utxo_check の印を付けたテストだけ、本物の確認を通す"""
    calls: list[tuple[object, str, int]] = []
    if request.node.get_closest_marker("utxo_check") is None:
        def record(rpc, sender, used):
            calls.append((rpc, sender.encode(), len(used)))
        monkeypatch.setattr(core, "_verify_utxos", record)
    return calls


@pytest.fixture
def db_path(tmp_path):
    return make_board_db(tmp_path / "bbs.db")


@pytest.fixture
def rpc():
    return FakeRpc()


def client_of(db_path, rpc, **kw) -> TestClient:
    return TestClient(webapi.create_app(db_path, CFG, rpc, **kw))


@pytest.fixture
def client(db_path, rpc):
    with client_of(db_path, rpc) as c:
        yield c


def test_openapi_paths(client):
    paths = set(client.get("/openapi.json").json()["paths"])
    assert paths == {
        f"{API}/info", f"{API}/threads", f"{API}/thread/{{thread_id}}",
        f"{API}/thread/{{thread_id}}/posts", f"{API}/thread/{{thread_id}}/post/{{stxid}}",
        f"{API}/user/{{address}}", f"{API}/user/{{address}}/tips",
        f"{API}/tx/build/thread_create", f"{API}/tx/build/thread_meta",
        f"{API}/tx/build/thread_post", f"{API}/tx/build/thread_tipping",
        f"{API}/tx/build/profile_meta", f"{API}/tx/broadcast", f"{API}/tx/{{txid}}/thread",
        f"{API}/pending", f"{API}/feerates",
    }


def test_info(client):
    assert client.get(f"{API}/info").json() == {
        "network": "main", "magic": "dede", "height": H + 9, "blockhash": block_hash(H + 9),
        "node": {"height": H + 9, "blockhash": block_hash(H + 9), "initial_block_download": False},
        "behind": 0, "sync": "synced", "pending_rev": 0,
        "k": 6, "max_posts": 1000, "dust": 78_000, "min_fee_by_kb": 1_000_000,
        # H + 9 = 3,500,009。ひとつ前の決定ブロックは 3,499,200（決定値は適用済み）、次は 3,500,160
        "fee": {"fee_by_kb": 1_000_000, "next_fee_by_kb": 1_000_000, "next_fee_fixed": False,
                "next_fee_from": 3_500_210, "next_fee_in": 200, "epoch_end": 3_500_160,
                "epoch_used_vsize": 0, "up_vbytes": 200_000, "down_vbytes": 100_000,
                "max_fee_by_kb": 100_000_000}}


def test_info_node_down_and_empty_db(tmp_path):
    """ノードに接続できなくても、DB が空でも /info は 200（状態を見せるため）"""
    with client_of(make_board_db(tmp_path / "a.db"), FakeRpc(tip=None)) as c:
        r = c.get(f"{API}/info")
    assert r.status_code == 200 and (r.json()["node"], r.json()["sync"]) == (None, "unknown")
    Database(tmp_path / "e.db").close()
    with client_of(tmp_path / "e.db", FakeRpc()) as c:
        r = c.get(f"{API}/info")
    assert r.status_code == 200 and (r.json()["height"], r.json()["sync"]) == (None, "syncing")


def test_read_endpoints(client):
    assert client.get(f"{API}/info").json()["height"] == H + 9
    threads = client.get(f"{API}/threads").json()["threads"]
    assert [t["thread_id"] for t in threads] == [T, T2]
    assert client.get(f"{API}/threads", params={"before_pos": threads[0]["last_pos"]}).json()["threads"][0]["thread_id"] == T2
    assert client.get(f"{API}/thread/{T}").json()["state"] == "open"
    posts = client.get(f"{API}/thread/{T}/posts").json()
    assert [p["no"] for p in posts["posts"]] == [1, 2]
    stxid = posts["posts"][0]["stxid"]
    assert client.get(f"{API}/thread/{T}/post/{stxid.upper()}").json()["post"]["no"] == 1
    assert client.get(f"{API}/user/{MOCHA.encode()}").json()["tip_sent_total"] == 100_000
    assert len(client.get(f"{API}/user/{MOCHA.encode()}/tips").json()["tips"]) == 1
    # H + 9 は窓の途中。DB に決定は無いので、窓の途中の予想だけ
    assert client.get(f"{API}/feerates").json() == {"epochs": [
        {"height": 3_500_160, "fixed": False, "used_vsize": 0, "prev_fee_by_kb": 1_000_000,
         "fee_by_kb": 1_000_000, "effective_from": 3_500_210, "effective_to": 3_501_169}]}


@pytest.mark.parametrize("path, params, status", [
    ("/thread/1", {}, 404),
    (f"/thread/{T}/posts", {"before_pos": 1, "after_pos": 1}, 422),
    (f"/thread/{T}/post/00000000", {}, 404),
    (f"/thread/{T}/post/zzzzzzzz", {}, 422),
    ("/thread/-1", {}, 422),
    ("/threads", {"limit": 0}, 422),
    ("/threads", {"limit": 101}, 422),
    (f"/thread/{T}/posts", {"limit": 1001}, 422),
    ("/user/not-an-address", {}, 422),
    ("/threads", {"before_pos": 2 ** 63}, 422),                 # pos の上限（B-2）
    (f"/thread/{T}/posts", {"after_pos": 2 ** 63}, 422),
    ("/tx/zz/thread", {}, 422),
    ("/feerates", {"limit": 0}, 422),
    ("/feerates", {"limit": 101}, 422),
    ("/feerates", {"before_height": -1}, 422),
    ("/feerates", {"before_height": 2 ** 63}, 422),
])
def test_read_errors(client, path, params, status):
    r = client.get(API + path, params=params)
    assert r.status_code == status
    assert "detail" in r.json()


def test_build_and_broadcast(client, rpc, utxo_checks):
    body = {"address": RADEO.encode(), "utxos": utxos(COIN), "thread_id": T, "body": "こんにちは"}
    r = client.post(f"{API}/tx/build/thread_post", json=body)
    assert r.status_code == 200 and r.json()["inputs_used"] == 1
    assert utxo_checks == [(rpc, RADEO.encode(), 1)]           # 使う UTXO をノードで確かめた
    tx = signed_tx(board_data())
    r = client.post(f"{API}/tx/broadcast", json={"signed_tx": tx})
    assert r.status_code == 200 and r.json() == {"txid": "ab" * 32}
    assert rpc.sent() == [("sendrawtransaction", [tx])]


@pytest.mark.parametrize("path, body, status", [
    ("thread_post", {"thread_id": T, "body": ""}, 400),
    ("thread_post", {"thread_id": 1, "body": "x"}, 404),
    ("thread_post", {"thread_id": T, "body": "x", "comment": "x"}, 422),
    ("thread_meta", {"thread_id": T, "meta": {"description": "x"}}, 409),       # radeo は作成者ではない
    ("thread_tipping", {"thread_id": T, "target_stxid": "00000000", "target_txid": "00" * 32,
                        "amount": 78_000}, 404),
    ("thread_tipping", {"thread_id": T, "target_stxid": "00000000", "amount": 78_000}, 422),   # target_txid がない
    ("thread_tipping", {"thread_id": T, "target_stxid": "00000000", "target_txid": "00" * 32,
                        "amount": 2 ** 64}, 422),                                             # 金額の上限（B-2）
    ("profile_meta", {"profile": {"url1": "javascript:alert(1)"}}, 400),
    ("thread_create", {"title": "t"}, 422),                                    # description がない
])
def test_build_errors(client, path, body, status):
    r = client.post(f"{API}/tx/build/{path}", json={"address": RADEO.encode(), "utxos": utxos(COIN), **body})
    assert r.status_code == status
    assert "detail" in r.json()


def test_broadcast_errors(client, rpc):
    assert client.post(f"{API}/tx/broadcast", json={"signed_tx": "zz"}).status_code == 422
    r = client.post(f"{API}/tx/broadcast", json={"signed_tx": signed_tx(b"hello")})
    assert r.status_code == 400 and rpc.sent() == []


BUILDS = [
    ("thread_create", YANG, {"title": "t", "description": ""}),
    ("thread_meta", YANG, {"thread_id": T, "meta": {"description": "x"}}),
    ("thread_post", RADEO, {"thread_id": T, "body": "x"}),
    ("thread_tipping", YANG, {"thread_id": T, "target_stxid": "00000000", "target_txid": "00" * 32,
                              "amount": 78_000}),
    ("profile_meta", YANG, {"profile": {"name": "x"}}),
]


@pytest.mark.parametrize("rpc_kw, needle", [
    ({"tip": H + 12}, "あと 3 ブロック"),
    ({"tip": None}, "ノードに接続できない"),
    ({"ibd": True}, "ノードが同期中"),
    ({"hashes": {H + 9: "ee" * 32}}, "reorg"),
])
@pytest.mark.parametrize("path, user, body", BUILDS)
def test_build_requires_sync(db_path, rpc_kw, needle, path, user, body):
    """同期していなければ、どの build も中身を見る前に 503"""
    with client_of(db_path, FakeRpc(**rpc_kw)) as c:
        r = c.post(f"{API}/tx/build/{path}", json={"address": user.encode(), "utxos": utxos(COIN), **body})
    assert r.status_code == 503 and needle in r.json()["detail"]


def test_build_allows_one_block_behind(db_path):
    with client_of(db_path, FakeRpc(tip=H + 10)) as c:
        r = c.post(f"{API}/tx/build/thread_post", json={"address": RADEO.encode(), "utxos": utxos(COIN),
                                                        "thread_id": T, "body": "x"})
    assert r.status_code == 200


def test_broadcast_does_not_require_sync(db_path):
    rpc = FakeRpc(tip=H + 100)
    with client_of(db_path, rpc) as c:
        r = c.post(f"{API}/tx/broadcast", json={"signed_tx": signed_tx(board_data())})
    assert r.status_code == 200 and len(rpc.sent()) == 1


def test_build_empty_db_is_503(tmp_path):
    Database(tmp_path / "e.db").close()
    with client_of(tmp_path / "e.db", FakeRpc()) as c:
        r = c.post(f"{API}/tx/build/profile_meta", json={"address": YANG.encode(), "utxos": utxos(COIN),
                                                         "profile": {"name": "x"}})
    assert r.status_code == 503


def test_db_missing(tmp_path):
    with client_of(tmp_path / "missing.db", FakeRpc()) as c:
        r = c.get(f"{API}/info")
    assert r.status_code == 503 and "detail" in r.json()


# ---- CORS（WEB_API.md 2.7） ----

UI = "https://ui.example"
ACAO = "access-control-allow-origin"


def preflight(c: TestClient, path: str, origin: str = UI, method: str = "POST",
              headers: str = "content-type"):
    return c.options(f"{API}{path}", headers={"Origin": origin, "Access-Control-Request-Method": method,
                                              "Access-Control-Request-Headers": headers})


def test_cors_off_by_default(client):
    """未設定なら CORS のヘッダーを出さない（同じオリジンのクライアントだけ）"""
    r = client.get(f"{API}/info", headers={"Origin": UI})
    assert r.status_code == 200 and ACAO not in r.headers
    assert ACAO not in preflight(client, "/tx/broadcast").headers


def test_cors_wildcard(db_path):
    with client_of(db_path, FakeRpc(), cors_origins=["*"]) as c:
        r = c.get(f"{API}/info", headers={"Origin": UI})
        assert r.status_code == 200 and r.headers[ACAO] == "*"
        assert "access-control-allow-credentials" not in r.headers       # 認証情報は使わない
        # エラーの応答にも付く（別オリジンの UI が detail を読めるように）
        for path in ("/thread/1", "/user/not-an-address"):
            r = c.get(API + path, headers={"Origin": UI})
            assert r.status_code in (404, 422) and r.headers[ACAO] == "*"
        # JSON の POST はブラウザが先に OPTIONS で確かめる
        r = preflight(c, "/tx/build/thread_post")
        assert r.status_code == 200 and r.headers[ACAO] == "*"
        assert set(r.headers["access-control-allow-methods"].replace(" ", "").split(",")) == {"GET", "POST"}
        assert "content-type" in r.headers["access-control-allow-headers"].lower()
        assert r.headers["access-control-max-age"] == str(webapi.CORS_MAX_AGE)
        r = c.post(f"{API}/tx/build/thread_post", headers={"Origin": UI},
                   json={"address": RADEO.encode(), "utxos": utxos(COIN), "thread_id": T, "body": "x"})
        assert r.status_code == 200 and r.headers[ACAO] == "*"


@pytest.mark.parametrize("method, headers", [("PUT", "content-type"), ("POST", "x-custom")])
def test_cors_preflight_rejects_other_methods_and_headers(db_path, method, headers):
    with client_of(db_path, FakeRpc(), cors_origins=["*"]) as c:
        assert preflight(c, "/tx/broadcast", method=method, headers=headers).status_code == 400


def test_cors_listed_origins(db_path):
    with client_of(db_path, FakeRpc(), cors_origins=["https://UI.example:443",
                                                     "https://localhost:5173"]) as c:
        assert c.get(f"{API}/info", headers={"Origin": UI}).headers[ACAO] == UI     # 正規化して比べる
        assert c.get(f"{API}/info", headers={"Origin": "https://localhost:5173"}).headers[ACAO] == "https://localhost:5173"
        r = c.get(f"{API}/info", headers={"Origin": "https://evil.example"})
        assert r.status_code == 200 and ACAO not in r.headers      # 応答は返るが、ブラウザが読ませない
        assert preflight(c, "/tx/broadcast", origin="https://evil.example").status_code == 400
        assert preflight(c, "/tx/broadcast").status_code == 200


@pytest.mark.parametrize("value, expected", [
    ("", []),
    (" , ", []),
    ("*", ["*"]),
    (" * ", ["*"]),
    ("HTTPS://UI.Example", ["https://ui.example"]),
    ("https://a.example:443,http://a.example:80", ["https://a.example", "http://a.example"]),
    ("https://localhost:5173, https://localhost:5173", ["https://localhost:5173"]),
    ("http://[::1]:8000", ["http://[::1]:8000"]),
])
def test_parse_cors_origins(value, expected):
    assert webapi.parse_cors_origins(value.split(",")) == expected


@pytest.mark.parametrize("value, needle", [
    ("https://a.example/", "末尾の /"),
    ("https://a.example/api", "パス"),
    ("https://a.example?", "末尾の /"),
    ("a.example", "http://"),
    ("ftp://a.example", "http://"),
    ("null", "http://"),
    ("*,https://a.example", "単独"),
    ("https://user@a.example", "ユーザー情報"),
    ("https://", "ホスト名"),
    ("https://a.example:99999", "ポート"),
    ("https://例え.jp", "xn--"),
    ("https://a b", "空白"),
])
def test_parse_cors_origins_rejects(value, needle):
    with pytest.raises(ValueError, match=needle):
        webapi.parse_cors_origins(value.split(","))


def test_parse_cors_origins_rejects_plain_string():
    with pytest.raises(TypeError):
        webapi.parse_cors_origins("*")


def test_create_app_rejects_bad_origin(db_path):
    with pytest.raises(ValueError):
        webapi.create_app(db_path, CFG, FakeRpc(), cors_origins=["https://a.example/"])


def test_cors_from_env(monkeypatch):
    monkeypatch.delenv("BBS_CORS_ORIGINS", raising=False)
    assert webapi.cors_from_env() == []
    monkeypatch.setenv("BBS_CORS_ORIGINS", "*")
    assert webapi.cors_from_env() == ["*"]
    monkeypatch.setenv("BBS_CORS_ORIGINS", "https://a.example/")
    with pytest.raises(EnvironmentError, match="BBS_CORS_ORIGINS"):
        webapi.cors_from_env()


# ---- ノードの状態を確かめる裏のスレッド ----

def test_node_monitor_runs_during_lifespan(db_path):
    rpc = FakeRpc()
    node = core.NodeStatus(rpc, interval=60.0)
    def tip_calls() -> int:
        return sum(1 for m, _ in rpc.calls if m in ("getblockchaininfo", "getblockhash"))

    with client_of(db_path, rpc, node=node) as c:
        assert node.running
        n = tip_calls()
        for _ in range(5):
            assert c.get(f"{API}/info").json()["sync"] == "synced"
        r = c.post(f"{API}/tx/build/thread_post", json={"address": RADEO.encode(), "utxos": utxos(COIN),
                                                        "thread_id": T, "body": "x"})
        assert r.status_code == 200
        # /info と build は、ノードの末尾（getblockchaininfo・getblockhash）を問い合わせない
        # （mempool の裏のスレッドが同じ rpc に getrawmempool を打つことはあるので、末尾の問い合わせだけ数える）
        assert tip_calls() == n
    assert not node.running                             # 終了時に止まる


def test_info_is_fast_while_node_is_slow(db_path):
    """ノードの応答が遅くても /info は待たない（前の結果か unknown を返す）"""
    import threading
    import time
    gate = threading.Event()
    base = FakeRpc()

    def rpc(method, params):
        if method == "getblockchaininfo":
            gate.wait(5)
        return base(method, params)

    node = core.NodeStatus(rpc, interval=0.01)
    try:
        with client_of(db_path, rpc, node=node) as c:
            t0 = time.monotonic()
            r = c.get(f"{API}/info")
            assert r.status_code == 200 and r.json()["sync"] == "unknown"
            assert time.monotonic() - t0 < 2
            gate.set()
    finally:
        gate.set()


# ---- 1リクエストを1つのスナップショットで読む ----

def test_get_db_reads_one_snapshot(db_path):
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_path=db_path)))
    gen = webapi.get_db(request)        # type: ignore[arg-type]
    db = next(gen)
    try:
        assert db.get_latest_block()["height"] == H + 9
        with Database(db_path) as w:                    # indexer が次のブロックを書いた
            with w.block_transaction():
                w.insert_block(H + 10, bytes(32), 0)
        assert db.get_latest_block()["height"] == H + 9  # 同じリクエストの中では変わらない
    finally:
        gen.close()
    with Database(db_path, readonly=True) as d:
        assert d.get_latest_block()["height"] == H + 10


# ---- broadcast：同じ Tx がノードにあれば成功 ----

def test_broadcast_already_known(db_path):
    tx = signed_tx(board_data())
    txid = core.txid_of_raw(bytes.fromhex(tx))
    rpc = FakeRpc(exc=RuntimeError({"code": -25, "message": "bad-txns-inputs-missingorspent"}), known={txid})
    with client_of(db_path, rpc) as c:
        r = c.post(f"{API}/tx/broadcast", json={"signed_tx": tx})
        assert r.status_code == 200 and r.json() == {"txid": txid}
        rpc.known.clear()
        r = c.post(f"{API}/tx/broadcast", json={"signed_tx": tx})
        assert r.status_code == 400 and r.json()["detail"] == "ノードが拒否しました: bad-txns-inputs-missingorspent"


# ---- UTXO の確認（A-3）：本物の確認を通す ----

@pytest.mark.utxo_check
def test_build_rejects_underreported_utxo(db_path):
    """申告より実際の金額が大きい UTXO は 409（差額が手数料になるのを防ぐ）"""
    body = {"address": RADEO.encode(), "utxos": utxos(COIN), "thread_id": T, "body": "x"}
    base = FakeRpc()
    node = UtxoNode({(body["utxos"][0]["txid"], 0): (100 * COIN, bytes(RADEO))})

    def rpc(method, params):
        if method == "gettxout":
            return node(method, params)
        return base(method, params)

    with client_of(db_path, rpc) as c:
        r = c.post(f"{API}/tx/build/thread_post", json=body)
        assert r.status_code == 409 and "金額がノードと一致しません" in r.json()["detail"]
        node.utxos[(body["utxos"][0]["txid"], 0)] = (COIN, bytes(RADEO))
        assert c.post(f"{API}/tx/build/thread_post", json=body).status_code == 200


# ---- スレッド作成の結果（A-4） ----

def test_thread_create_status(db_path):
    with client_of(db_path, StatusNode(None)) as c:
        r = c.get(f"{API}/tx/{tx_n(1).hex().upper()}/thread")
        assert r.status_code == 200
        assert r.json() == {"txid": tx_n(1).hex(), "status": "created", "thread_id": T, "height": H}
        assert c.get(f"{API}/tx/{'cd' * 32}/thread").json()["status"] == "unknown"
    with client_of(db_path, StatusNode(create_tx_hex(), block_hash(H + 5), H + 5)) as c:
        assert c.get(f"{API}/tx/{'cd' * 32}/thread").json()["status"] == "invalid"


def test_thread_create_status_is_cached(db_path):
    calls = 0
    base = StatusNode(None)

    def rpc(method, params):
        nonlocal calls
        if method == "getrawtransaction":
            calls += 1
        return base(method, params)

    with client_of(db_path, rpc) as c:
        for _ in range(3):
            assert c.get(f"{API}/tx/{'cd' * 32}/thread").json()["status"] == "unknown"
    assert calls == 1


# ---- 未承認の予告（WEB_API.md 4.9） ----

def test_pending_endpoint(db_path):
    mem = MempoolNode()
    th = mem.add(bytes(MOCHA), MessageType.THREAD_CREATE, thread_body("新スレ", "説明"), when=T0 + 5)
    po = mem.add(bytes(BOSSHI), MessageType.THREAD_POST, post_body(T, "未承認"), when=T0 + 3)
    pending = core.PendingStatus(mem, MAGIC, interval=60.0)
    pending.refresh()
    with client_of(db_path, FakeRpc(), pending=pending) as c:
        assert pending.running
        r = c.get(f"{API}/pending")
        assert c.get(f"{API}/info").json()["pending_rev"] == 1
    assert not pending.running                          # 終了時に止まる
    assert r.status_code == 200
    j = r.json()
    assert (j["available"], j["rev"]) == (True, 1)
    assert j["threads"] == [{"txid": th, "author": MOCHA.encode(), "title": "新スレ", "description": "説明",
                             "first_seen": T0 + 5}]
    assert j["posts"] == [{"txid": po, "thread_id": T, "author": BOSSHI.encode(), "body": "未承認",
                           "first_seen": T0 + 3}]
    assert set(j["authors"]) == {MOCHA.encode(), BOSSHI.encode()}


def test_pending_endpoint_node_down(db_path):
    mem = MempoolNode()
    mem.down = True
    with client_of(db_path, FakeRpc(), pending=core.PendingStatus(mem, MAGIC, interval=60.0)) as c:
        r = c.get(f"{API}/pending")
    assert r.status_code == 200
    assert (r.json()["available"], r.json()["threads"], r.json()["posts"]) == (False, [], [])
