"""indexer.py の止め方（Ctrl+C / SIGTERM）：すぐに反応して進み具合を表示し、いまの作業を終えてから止まる

本物のシグナルは送らず、ハンドラ（_Service.on_signal）を別のスレッドから呼ぶ。
RPC は偽物（getblock だけ、gate が開くまで待たせられる）、DB は本物の SQLite。
"""
import logging
import threading
import time

import pytest

import indexer
from database import Database

START = 100
TIP = 105
INFO = logging.INFO


class SlowNode:
    """getblock を gate が開くまで待たせられるノード（ブロックは空）"""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()        # getblock に入った

    def rpc(self, method, params=None):
        if method == "getblockcount":
            return TIP
        if method == "getblockchaininfo":
            return {"blocks": TIP, "initialblockdownload": False}
        if method == "getblockhash":
            return f"{params[0]:064x}"
        if method == "getblock":
            self.entered.set()
            assert self.gate.wait(10)
            h = int(params[0], 16)
            return {"tx": [], "time": 0, "previousblockhash": f"{h - 1:064x}"}
        raise AssertionError(method)


@pytest.fixture
def node(monkeypatch):
    n = SlowNode()
    monkeypatch.setattr(indexer, "rpc", n.rpc)
    monkeypatch.setattr(indexer._Service, "NOTICE_INTERVAL", 0.2)
    monkeypatch.setattr(indexer._Service, "JOIN_INTERVAL", 0.02)
    return n


def service(path, poll: float = 0.05) -> "indexer._Service":
    return indexer._Service(str(path), 0xDEDE, start_height=START, confirmations=0, poll_interval=poll)


def run_in_thread(svc):
    """serve() は本番ではメインスレッドで動く。テストでは別のスレッドで動かして戻り値を受け取る"""
    out: dict[str, int] = {}
    t = threading.Thread(target=lambda: out.setdefault("code", svc.serve()))
    t.start()
    return t, out


def messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "indexer"]


def latest(path) -> int:
    with Database(path, readonly=True) as db:
        return int(db.get_latest_block()["height"])


def test_stop_while_idle(node, tmp_path, caplog):
    caplog.set_level(INFO, logger="indexer")
    svc = service(tmp_path / "a.db", poll=60)       # 追いついたら60秒待つ。止める要求ですぐ起きる
    t, out = run_in_thread(svc)
    deadline = time.monotonic() + 5
    while (svc.indexer is None or svc.indexer.activity != "新しいブロックの待機") and time.monotonic() < deadline:
        time.sleep(0.01)
    t0 = time.monotonic()
    svc.on_signal(indexer.signal.SIGINT, None)
    t.join(5)
    assert not t.is_alive() and out["code"] == 0
    assert time.monotonic() - t0 < 2
    m = messages(caplog)
    assert "stop request has been received (Ctrl+C), current task (新しいブロックの待機) is processing." in m
    assert "To stop immediately, Ctrl+C again and you can resume block processing." in m
    assert f"indexer stopped（最後に書き込んだブロック {TIP}）" in m
    assert "DB closed" in m
    assert any(x.startswith("stop process completed") for x in m)
    assert latest(tmp_path / "a.db") == TIP


def test_stop_during_slow_rpc_reports_progress(node, tmp_path, caplog):
    """RPC の途中で止める：すぐに受け付けを表示し、待つ間は進み具合を表示し、そのブロックを書き込んでから止まる"""
    caplog.set_level(INFO, logger="indexer")
    node.gate.clear()
    svc = service(tmp_path / "b.db")
    t, out = run_in_thread(svc)
    assert node.entered.wait(5)                      # ブロック 100 の getblock で止まっている
    svc.on_signal(indexer.signal.SIGINT, None)
    m = messages(caplog)
    assert "stop request has been received (Ctrl+C), current task (ブロック 100 の取得) is processing." in m
    time.sleep(0.5)
    assert t.is_alive()
    assert any(x.startswith("停止を待っています: ブロック 100 の取得の途中") for x in messages(caplog))
    node.gate.set()
    t.join(5)
    assert not t.is_alive() and out["code"] == 0
    assert "indexer stopped（最後に書き込んだブロック 100）" in messages(caplog)
    assert latest(tmp_path / "b.db") == 100          # 取得し終えたブロックは書き込んでから止まる


def test_second_signal_forces_exit(node, tmp_path, caplog, monkeypatch):
    caplog.set_level(INFO, logger="indexer")
    exits: list[int] = []

    def fake_exit(code: int) -> None:
        exits.append(code)
        node.gate.set()                              # テストでは本当には終わらないので、スレッドを先へ進める

    monkeypatch.setattr(indexer.os, "_exit", fake_exit)
    monkeypatch.setattr(indexer.logging, "shutdown", lambda: None)
    node.gate.clear()
    svc = service(tmp_path / "c.db")
    t, _ = run_in_thread(svc)
    assert node.entered.wait(5)
    svc.on_signal(indexer.signal.SIGINT, None)
    svc.on_signal(indexer.signal.SIGINT, None)
    assert exits == [130]
    assert "termination FORCED, goodby." in messages(caplog)
    t.join(5)


def test_sigterm_name(node, tmp_path, caplog):
    caplog.set_level(INFO, logger="indexer")
    svc = service(tmp_path / "d.db", poll=60)
    t, out = run_in_thread(svc)
    deadline = time.monotonic() + 5
    while svc.indexer is None and time.monotonic() < deadline:
        time.sleep(0.01)
    svc.on_signal(indexer.signal.SIGTERM, None)
    t.join(5)
    assert out["code"] == 0
    assert any("(SIGTERM)" in x for x in messages(caplog))


def test_startup_failure_returns_1(node, tmp_path, caplog):
    caplog.set_level(INFO, logger="indexer")
    svc = service(tmp_path / "missing" / "x.db")     # 開けない
    assert svc.serve() == 1
    assert any(x.startswith("indexer を続けられません") for x in messages(caplog))
