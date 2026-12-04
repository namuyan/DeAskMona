"""Database を開くのに失敗したとき、SQLite の接続を閉じてから例外を上げること

閉じないと、例外が参照している間（循環参照の GC が走るまで）ファイルを開いたままになり、
Windows では DB を消せない（層D の D4 で、indexer がスキーマを作る前の空の DB を WebAPI が読んだときに起きた）。
"""
import sqlite3

import pytest

import database
from database import SCHEMA_VERSION, Database, SchemaVersionError


@pytest.fixture
def made(monkeypatch):
    """Database が作った接続を記録する"""
    conns: list[sqlite3.Connection] = []
    real = sqlite3.connect

    def connect(*args, **kwargs):
        c = real(*args, **kwargs)
        conns.append(c)
        return c

    monkeypatch.setattr(database.sqlite3, "connect", connect)
    return conns


def assert_closed(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_readonly_empty_db_closes_connection(tmp_path, made):
    p = tmp_path / "empty.db"
    p.write_bytes(b"")                      # indexer が作った直後で、スキーマがまだ無い
    with pytest.raises(SchemaVersionError):
        Database(p, readonly=True, check_same_thread=False)
    assert len(made) == 1
    assert_closed(made[0])


def test_version_mismatch_closes_connection(tmp_path, made):
    p = tmp_path / "t.db"
    Database(p).close()
    c = sqlite3.connect(p)
    c.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    c.commit()
    c.close()
    made.clear()
    with pytest.raises(SchemaVersionError):
        Database(p)
    with pytest.raises(SchemaVersionError):
        Database(p, readonly=True)
    assert len(made) == 2
    for conn in made:
        assert_closed(conn)


def test_successful_open_keeps_connection(tmp_path, made):
    p = tmp_path / "ok.db"
    with Database(p) as w:
        with w.block_transaction():
            w.insert_block(1, bytes(32), 0)
    with Database(p, readonly=True) as r:
        assert r.get_latest_block()["height"] == 1
