"""Database.begin_read()：1リクエストの読み取りを1つのスナップショットにする（WebAPI の get_db が呼ぶ）

indexer が途中でブロックを書き足しても、begin_read() の後の読み取りは最初の SELECT の時点の内容を見続ける。
BEGIN（DEFERRED）はロックを取らないので、その間も indexer は書き込める。
"""
import pytest

from database import Database


def add_block(w: Database, height: int, thread: bool = False) -> None:
    with w.block_transaction():
        w.insert_block(height, bytes([height % 256]) * 32, 0)
        if thread:
            assert w.insert_thread(height, height, 1, b"\x01" * 25, bytes([height % 256]) * 32, f"t{height}", "", 0)


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "bbs.db"
    with Database(p) as w:
        add_block(w, 100, thread=True)
    return p


def test_snapshot_ignores_later_commits(path):
    with Database(path) as w, Database(path, readonly=True) as r:
        r.begin_read()
        assert r.get_latest_block()["height"] == 100            # ここでスナップショットが決まる
        add_block(w, 101, thread=True)                          # indexer は読み取りの途中でも書ける
        add_block(w, 102)
        assert r.get_latest_block()["height"] == 100
        assert [t["thread_id"] for t in r.get_newest_threads()] == [100]
        assert not r.thread_exists(101)
        r.end_read()
        assert r.get_latest_block()["height"] == 102            # 終えると最新を読む
        assert r.thread_exists(101)


def test_without_begin_read_each_select_sees_latest(path):
    """比較用：begin_read() しなければ、SELECT ごとに最新を読む（1リクエストの中で食い違う）"""
    with Database(path) as w, Database(path, readonly=True) as r:
        assert r.get_latest_block()["height"] == 100
        add_block(w, 101)
        assert r.get_latest_block()["height"] == 101


def test_close_ends_snapshot(path):
    with Database(path) as w:
        r = Database(path, readonly=True)
        r.begin_read()
        r.get_latest_block()
        r.close()                                               # 終えずに閉じてもよい（get_db は close だけ）
        add_block(w, 101)
    with Database(path, readonly=True) as r2:
        assert r2.get_latest_block()["height"] == 101


def test_begin_read_rules(path):
    with Database(path) as w:
        with pytest.raises(RuntimeError):
            w.begin_read()                                      # 書き込み用の接続では使わない
    with Database(path, readonly=True) as r:
        r.begin_read()
        with pytest.raises(RuntimeError):
            r.begin_read()                                      # 二重には始めない
        r.end_read()
        r.end_read()                                            # 始めていなければ何もしない
        r.begin_read()
