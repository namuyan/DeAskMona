"""jsonrpc.py のテスト（HTTP は差し替え。monacoind には接続しない）"""
import json
from decimal import Decimal

import pytest

import jsonrpc


class FakeResponse:
    def __init__(self, body, status_code=200):
        # 本物と同じく本文の文字列を持つ（jsonrpc.py は parse_float=Decimal で読む）
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.status_code = status_code


class CallLog(list):
    """session.post を差し替え、呼び出しを記録する"""
    def __init__(self, monkeypatch):
        super().__init__()
        self._mp = monkeypatch

    def install(self, body, status_code=200):
        def post(url, json=None, timeout=None):
            self.append({"url": url, "json": json, "timeout": timeout})
            return FakeResponse(body, status_code)
        self._mp.setattr(jsonrpc.session, "post", post)


@pytest.fixture
def calls(monkeypatch):
    return CallLog(monkeypatch)


def test_rpc_returns_result(calls):
    calls.install({"result": 123, "error": None, "id": "mona"})
    assert jsonrpc.rpc("getblockcount") == 123
    req = calls[0]
    assert req["url"] == jsonrpc.RPC_URL
    assert req["json"] == {"jsonrpc": "1.0", "id": "mona", "method": "getblockcount", "params": []}
    assert req["timeout"] == 30


def test_rpc_passes_params(calls):
    calls.install({"result": {"ok": True}, "error": None})
    assert jsonrpc.rpc("getblock", ["00" * 32, 2]) == {"ok": True}
    assert calls[0]["json"]["params"] == ["00" * 32, 2]


def test_rpc_result_null_is_not_error(calls):
    calls.install({"result": None, "error": None})
    assert jsonrpc.rpc("ping") is None


def test_rpc_error_raises(calls):
    calls.install({"result": None, "error": {"code": -5, "message": "No such transaction"}})
    with pytest.raises(RuntimeError) as e:
        jsonrpc.rpc("getrawtransaction", ["00" * 32, True])
    assert "No such transaction" in str(e.value)


def test_rpc_releases_lock_on_exception(monkeypatch):
    def post(*_a, **_k):
        raise ConnectionError("down")
    monkeypatch.setattr(jsonrpc.session, "post", post)
    with pytest.raises(ConnectionError):
        jsonrpc.rpc("getblockcount")
    assert not jsonrpc.lock.locked()


def test_session_auth_and_header():
    assert jsonrpc.session.auth == (jsonrpc.RPC_USER, jsonrpc.RPC_PASSWORD)
    assert jsonrpc.session.headers["Content-Type"] == "application/json"


def test_amounts_are_decimal(calls):
    """金額は float にせず Decimal で受け取る（B-5）"""
    calls.install('{"result": {"value": 12345678.12345678}, "error": null, "id": "mona"}')
    v = jsonrpc.rpc("gettxout", ["00" * 32, 0, True])["value"]
    assert isinstance(v, Decimal) and v == Decimal("12345678.12345678")


@pytest.mark.parametrize("body", [
    "<html>401 Unauthorized</html>",          # JSON でない
    "[1, 2]",                                 # object でない
    '{"result": 1}',                          # error が無い
    '{"error": null}',                        # result が無い
])
def test_malformed_response_is_runtime_error(calls, body):
    calls.install(body, status_code=401)
    with pytest.raises(RuntimeError):
        jsonrpc.rpc("getblockcount")
    assert not jsonrpc.lock.locked()


def test_default_url_for_network():
    # 環境変数を指定しなければ、メインネットは 9402
    if jsonrpc.net.name == "main" and "RPC_PORT" not in __import__("os").environ:
        assert jsonrpc.RPC_PORT == 9402
    assert jsonrpc.RPC_URL == f"{jsonrpc.RPC_PROTO}://{jsonrpc.RPC_ADDR}:{jsonrpc.RPC_PORT}/"
