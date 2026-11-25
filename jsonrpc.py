"""monacoind の JSON-RPC

* 金額は Decimal で受け取る（float の丸めを避ける。indexer.to_wat は Decimal をそのまま扱える）
* 応答の形が想定と違えば RuntimeError（ノードがエラーを返したときと同じ扱い）
* RPC_USER / RPC_PASSWORD は任意（未設定なら user / pass。RPC の認証を使わない構成が普通のため）
"""
from decimal import Decimal
import json
import os
import threading
from typing import Mapping, Optional, Sequence, Union, cast

import requests

from network import get_network

net = get_network()
lock = threading.Lock()

# Monacoind RPC port
# Mainnet   9402
# Testnet  19402
RPC_PORT = int(os.environ.get('RPC_PORT', 9402 if net.name == 'main' else 19402))
RPC_ADDR = os.environ.get('RPC_ADDR', '127.0.0.1')
RPC_PROTO = os.environ.get('RPC_PROTO', 'http')
RPC_URL = f"{RPC_PROTO}://{RPC_ADDR}:{RPC_PORT}/"

# RPC の認証情報は任意（未設定なら user / pass。RPC の認証を使わない構成が普通のため）
RPC_USER = os.environ.get('RPC_USER', 'user')
RPC_PASSWORD = os.environ.get('RPC_PASSWORD', 'pass')

# RPC session（test_c2 / test_d も直接使う）
session = requests.Session()
session.auth = (RPC_USER, RPC_PASSWORD)
session.headers.update({"Content-Type": "application/json"})


def _parse(response: requests.Response) -> dict:
    """応答の本文を JSON の object として読む。金額（小数）は Decimal にする。
    値の型は method ごとに違うので、dict の中身の型は決めない（呼び出し側で形を確かめる）"""
    try:
        body = json.loads(response.text, parse_float=Decimal)
    except ValueError:
        status: Optional[int] = getattr(response, "status_code", None)
        raise RuntimeError(f"RPC の応答が JSON ではありません（HTTP {status}）") from None
    if not isinstance(body, dict) or "error" not in body or "result" not in body:
        raise RuntimeError(f"RPC の応答の形が不正です: {str(body)[:200]}")
    return body


# JSON にできる値（requests の json= 引数の型に合わせる）
JsonValue = Union[None, bool, int, float, str, Sequence["JsonValue"], Mapping[str, "JsonValue"]]


def rpc(method: str, params: Optional[list[object]] = None):
    """戻り値の型は method ごとに違うので注釈しない（呼び出し側で形を確かめる）"""
    payload = {
        "jsonrpc": "1.0",
        "id": "mona",
        "method": method,
        "params": params or []
    }

    with lock:
        response = session.post(
            RPC_URL,
            # params は呼び出し側ごとに形が違うので object で受け、JSON にできない値は requests が TypeError にする
            json=cast(JsonValue, payload),
            timeout=30
        )
        result = _parse(response)

    if result["error"] is not None:
        raise RuntimeError(result["error"])

    return result["result"]


__all__ = [
    'rpc',
]
