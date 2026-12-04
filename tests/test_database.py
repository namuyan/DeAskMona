"""database.py のテスト（一時ディレクトリの SQLite を使う）"""
import sqlite3
import threading

import pytest

from database import Database, SchemaVersionError, SCHEMA_VERSION, MAX_POSTS_PER_THREAD, TipTotals

A = b"\x76\xa9\x14" + b"\xaa" * 20 + b"\x88\xac"     # 投稿者 A
B = b"\x76\xa9\x14" + b"\xbb" * 20 + b"\x88\xac"     # 投稿者 B
C = b"\x76\xa9\x14" + b"\xcc" * 20 + b"\x88\xac"     # 投稿者 C
T0 = 1_700_000_000


def txid(display_hex: str) -> bytes:
    """RPC表記（表示順）の16進から、内部バイト順の txid を作る"""
    display_hex = display_hex.ljust(64, "0")
    return bytes.fromhex(display_hex)[::-1]


def tx_n(n: int) -> bytes:
    return txid(f"{n:08x}")


def pos(height: int, txindex: int) -> int:
    return (height << 20) | txindex


@pytest.fixture
def db(tmp_path):
    with Database(tmp_path / "t.db") as d:
        yield d


def write(db, fn, *args):
    with db.block_transaction():
        return fn(*args)


def make_thread(db, tid=100, txindex=1, author=A, title="title", desc="desc"):
    assert write(db, db.insert_thread, tid, tid, txindex, author, tx_n(tid * 1000 + txindex),
                 title, desc, T0)


def add_post(db, tid, height, txindex, author=A, body="body", t=None, fee=1000):
    with db.block_transaction():
        ok = db.insert_post(tid, height, txindex, t or tx_n(height * 1000 + txindex),
                            author, body, fee, T0)
        db.update_thread_pos([tid])
    return ok


def add_tip(db, tid, height, txindex, author=B, target=A, amount=1000,
            stxid=b"\x00\x00\x00\x01", fee=100):
    with db.block_transaction():
        ok = db.insert_tip(tid, height, txindex, tx_n(height * 1000 + txindex), author,
                           amount, target, stxid, "", fee, T0)
        db.update_thread_pos([tid])
    return ok


def tips_of(db, tid):
    """スレッドの投げ銭（取り込み順）。get_tips() は API で使わないので削除した"""
    return db._conn.execute(
        "SELECT * FROM tip WHERE thread_id = ? ORDER BY height, txindex", (tid,)).fetchall()


def positions(rows):
    return [(r["height"], r["txindex"]) for r in rows]


# ---- 初期化・スキーマ ---------------------------------------------------------------

def test_schema_created(db):
    assert db._user_version() == SCHEMA_VERSION
    tables = {r[0] for r in db._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"block", "thread", "thread_meta", "post", "tip", "profile"} <= tables
    assert db._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_reopen_keeps_data(tmp_path):
    p = tmp_path / "t.db"
    with Database(p) as d:
        write(d, d.insert_block, 1, bytes(32), 0)
    with Database(p) as d:
        assert d.get_latest_block()["height"] == 1


def test_schema_version_mismatch(tmp_path):
    p = tmp_path / "t.db"
    Database(p).close()
    c = sqlite3.connect(p)
    c.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    c.commit()
    c.close()
    with pytest.raises(SchemaVersionError):
        Database(p)
    with pytest.raises(SchemaVersionError):
        Database(p, readonly=True)


def test_readonly_reads_but_cannot_write(tmp_path):
    p = tmp_path / "t.db"
    with Database(p) as d:
        write(d, d.insert_block, 5, b"\x01" * 32, 0)
    with Database(p, readonly=True) as ro:
        assert ro.get_block_hash(5) == b"\x01" * 32
        with pytest.raises(RuntimeError):
            with ro.block_transaction():
                pass
        with pytest.raises(sqlite3.OperationalError):
            ro._conn.execute("INSERT INTO block VALUES (6, ?)", (bytes(32),))


def test_readonly_requires_existing_db(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        Database(tmp_path / "missing.db", readonly=True)


def test_readonly_other_thread(tmp_path):
    """check_same_thread=False なら、作成したスレッド以外から使える（WebAPI の依存と本体）"""
    p = tmp_path / "t.db"
    with Database(p) as d:
        write(d, d.insert_block, 7, b"\x07" * 32, 0)
    results = []

    def use(ro):
        try:
            results.append(ro.get_block_hash(7))
        except sqlite3.ProgrammingError as e:
            results.append(e)

    with Database(p, readonly=True) as ro:
        th = threading.Thread(target=use, args=(ro,))
        th.start()
        th.join()
    assert isinstance(results[0], sqlite3.ProgrammingError)     # 既定は作成スレッドのみ

    ro = Database(p, readonly=True, check_same_thread=False)
    th = threading.Thread(target=use, args=(ro,))
    th.start()
    th.join()
    ro.close()
    assert results[1] == b"\x07" * 32


# ---- トランザクション -----------------------------------------------------------------

def test_write_outside_transaction(db):
    with pytest.raises(RuntimeError):
        db.insert_block(1, bytes(32), 0)


class Boom(Exception):
    """ブロック処理の途中で起きる失敗の代わり"""


def test_transaction_rollback_on_error(db):
    """トランザクション内で例外が出たら、それまでの書き込みは残らない"""
    with pytest.raises(Boom):
        with db.block_transaction():
            db.insert_block(1, bytes(32), 0)
            raise Boom
    assert db.get_latest_block() is None
    assert not db._conn.in_transaction


def test_nested_transaction_rejected(db):
    with db.block_transaction():
        with pytest.raises(RuntimeError):
            with db.block_transaction():
                pass


# ---- block ---------------------------------------------------------------------

def test_blocks(db):
    assert db.get_latest_block() is None
    with db.block_transaction():
        db.insert_block(10, b"\x0a" * 32, 0)
        db.insert_block(11, b"\x0b" * 32, 0)
    latest = db.get_latest_block()
    assert (latest["height"], latest["blockhash"]) == (11, b"\x0b" * 32)
    assert db.get_block_hash(10) == b"\x0a" * 32
    assert db.get_block_hash(12) is None


def test_block_duplicate_and_bad_hash(db):
    write(db, db.insert_block, 1, bytes(32), 0)
    with pytest.raises(sqlite3.IntegrityError):
        write(db, db.insert_block, 1, bytes(32), 0)
    with pytest.raises(sqlite3.IntegrityError):
        write(db, db.insert_block, 2, bytes(31), 0)


# ---- thread / thread_meta ------------------------------------------------------------

def test_insert_thread(db):
    make_thread(db, 100, 3, title="t", desc="d")
    assert db.thread_exists(100)
    assert not db.thread_exists(101)
    t = db.get_thread(100)
    assert (t["title"], t["description"], t["author"], t["txindex"]) == ("t", "d", A, 3)
    assert t["last_pos"] == pos(100, 3)
    assert (t["post_count"], t["tip_total"], t["fee_total"]) == (0, 0, 0)


def test_insert_thread_id_differs_from_height(db):
    # thread_id = height << 6 | 通番（仕様 v0.53）。DB は height 列で位置と巻き戻しを決める
    tid = (500 << 6) | 2
    assert write(db, db.insert_thread, tid, 500, 7, A, tx_n(1), "t", "d", T0)
    t = db.get_thread(tid)
    assert (t["thread_id"], t["height"], t["txindex"]) == (tid, 500, 7)
    assert t["last_pos"] == pos(500, 7)
    assert [tuple(r) for r in db.get_thread_meta(tid)] == [("description", "d")]
    # レスが無くなったときの last_pos も height から
    add_post(db, tid, 506, 1)
    assert db.get_thread(tid)["last_pos"] == pos(506, 1)
    with db.block_transaction():
        db.rollback_to(505)
    assert db.get_thread(tid)["last_pos"] == pos(500, 7)
    with db.block_transaction():
        db.rollback_to(499)
    assert not db.thread_exists(tid)


def test_count_threads_between(db):
    base = 500 << 6
    assert db.count_threads_between(base, base + 63) == 0
    for i in range(3):
        assert write(db, db.insert_thread, base | i, 500, 10 + i, A, tx_n(10 + i), f"t{i}", "", T0)
    write(db, db.insert_thread, (501 << 6), 501, 1, A, tx_n(20), "next", "", T0)
    assert db.count_threads_between(base, base + 63) == 3
    assert db.count_threads_between(501 << 6, (501 << 6) + 63) == 1


def test_get_thread_by_txid(db):
    make_thread(db, 100, 3, title="t")
    t = db.get_thread_by_txid(tx_n(100 * 1000 + 3))
    assert t is not None and t["thread_id"] == 100 and t["title"] == "t"
    assert t["post_count"] == 0
    assert db.get_thread_by_txid(tx_n(1)) is None


def test_get_post_by_txid(db):
    make_thread(db, 100)
    add_post(db, 100, 110, 1, t=tx_n(5))
    assert db.get_post_by_txid(100, tx_n(5))["height"] == 110
    assert db.get_post_by_txid(100, tx_n(6)) is None
    assert db.get_post_by_txid(101, tx_n(5)) is None


def test_insert_thread_same_block_first_wins(db):
    make_thread(db, 100, 1, title="first")
    assert not write(db, db.insert_thread, 100, 100, 2, B, tx_n(2), "second", "", T0)
    assert db.get_thread(100)["title"] == "first"
    # 負けた側の description も入らない
    assert [tuple(r) for r in db.get_thread_meta(100)] == [("description", "desc")]


def test_get_thread_missing(db):
    assert db.get_thread(1) is None


def test_thread_meta_latest_wins(db):
    make_thread(db, 100, 1, desc="v0")
    with db.block_transaction():
        db.insert_thread_meta(100, 105, 2, tx_n(1), "description", "v1", T0)
        db.insert_thread_meta(100, 105, 7, tx_n(2), "homepage", "http://a", T0)
        db.insert_thread_meta(100, 106, 1, tx_n(3), "homepage", "", T0)   # 削除
    assert db.get_thread(100)["description"] == "v1"
    meta = {r["k"]: r["v"] for r in db.get_thread_meta(100)}
    assert meta == {"description": "v1", "homepage": ""}


def test_thread_meta_same_tx_same_key_ignored(db):
    """同一TX内の同じ key は2件目以降が無視され False（例外にはならない）"""
    make_thread(db, 100)
    with db.block_transaction():
        assert db.insert_thread_meta(100, 110, 1, tx_n(1), "k", "a", T0)
        assert not db.insert_thread_meta(100, 110, 1, tx_n(1), "k", "b", T0)
    assert {r["k"]: r["v"] for r in db.get_thread_meta(100)}["k"] == "a"


def test_get_newest_threads(db):
    make_thread(db, 100, 1, desc="d100")
    make_thread(db, 200, 1, desc="d200")
    make_thread(db, 300, 1, desc="d300")
    add_post(db, 100, 400, 5)                       # 100 が最新になる
    with db.block_transaction():
        db.insert_thread_meta(200, 401, 1, tx_n(9), "description", "d200b", T0)
    rows = db.get_newest_threads(None, 10)
    assert [r["thread_id"] for r in rows] == [100, 300, 200]
    assert [r["description"] for r in rows] == ["d100", "d300", "d200b"]
    assert db.get_newest_threads() == db.get_newest_threads(None, 20)


def test_get_newest_threads_paging_is_exclusive(db):
    for tid in (100, 200, 300):
        make_thread(db, tid, 1)
    page1 = db.get_newest_threads(limit=2)
    assert [r["thread_id"] for r in page1] == [300, 200]
    page2 = db.get_newest_threads(page1[-1]["last_pos"], 2)     # 端の last_pos を渡す
    assert [r["thread_id"] for r in page2] == [100]
    assert db.get_newest_threads(pos(100, 1)) == []
    assert [r["thread_id"] for r in db.get_newest_threads(pos(100, 2))] == [100]


def test_thread_aggregates(db):
    """post_count・tip_total・fee_total（post と tip の fee のみ）"""
    make_thread(db, 100)
    make_thread(db, 200)
    add_post(db, 100, 110, 1, fee=1000)
    add_post(db, 100, 110, 2, fee=2500)
    add_tip(db, 100, 111, 1, amount=78_000, fee=300)
    add_tip(db, 100, 111, 2, amount=100_000, fee=400)
    add_post(db, 200, 210, 1, fee=7)
    t = db.get_thread(100)
    assert (t["post_count"], t["tip_total"], t["fee_total"]) == (2, 178_000, 4200)
    rows = {r["thread_id"]: r for r in db.get_newest_threads()}
    assert (rows[100]["post_count"], rows[100]["tip_total"], rows[100]["fee_total"]) == (2, 178_000, 4200)
    assert (rows[200]["post_count"], rows[200]["tip_total"], rows[200]["fee_total"]) == (1, 0, 7)


# ---- post ----------------------------------------------------------------------

def test_insert_post_requires_thread(db):
    assert not add_post(db, 999, 1000, 1)
    assert db.count_posts(999) == 0


def test_insert_post_duplicate_ignored(db):
    make_thread(db, 100)
    assert add_post(db, 100, 110, 1)
    assert not add_post(db, 100, 110, 1)
    assert db.count_posts(100) == 1


def test_insert_post_limit(db):
    make_thread(db, 100)
    with db.block_transaction():
        for i in range(MAX_POSTS_PER_THREAD):
            assert db.insert_post(100, 110, i, tx_n(i), A, "x", 0, T0)
        assert not db.insert_post(100, 110, MAX_POSTS_PER_THREAD, tx_n(99999), A, "x", 0, T0)
    assert db.count_posts(100) == MAX_POSTS_PER_THREAD


def test_insert_post_txindex_limit(db):
    make_thread(db, 100)
    with db.block_transaction():
        assert db.insert_post(100, 110, 0xFFFFF, tx_n(1), A, "x", 0, T0)
        with pytest.raises(AssertionError):
            db.insert_post(100, 110, 0x100000, tx_n(2), A, "x", 0, T0)


@pytest.fixture
def five_posts(db):
    """取り込み順は (110,1) (110,2) (111,0) (112,3) (113,1)"""
    make_thread(db, 100)
    for h, i in [(110, 2), (110, 1), (111, 0), (113, 1), (112, 3)]:
        add_post(db, 100, h, i)
    return [(110, 1), (110, 2), (111, 0), (112, 3), (113, 1)]


def test_get_posts_latest(db, five_posts):
    assert positions(db.get_posts(100)) == five_posts
    latest = db.get_posts(100, limit=2)                 # 最新の2件を昇順で
    assert positions(latest) == five_posts[3:]
    assert [r["no"] for r in latest] == [4, 5]          # 番号はスレッド全体で数える


def test_get_posts_before_and_after(db, five_posts):
    before = db.get_posts(100, before_pos=pos(112, 3), limit=2)
    assert positions(before) == [(110, 2), (111, 0)]
    assert [r["no"] for r in before] == [2, 3]
    after = db.get_posts(100, after_pos=pos(110, 2), limit=2)
    assert positions(after) == [(111, 0), (112, 3)]
    assert [r["pos"] for r in after] == [pos(111, 0), pos(112, 3)]
    assert db.get_posts(100, after_pos=pos(113, 1)) == []
    assert db.get_posts(100, before_pos=pos(110, 1)) == []
    with pytest.raises(ValueError):
        db.get_posts(100, before_pos=1, after_pos=0)


def test_get_posts_paging_back_to_front(db, five_posts):
    """最新から before_pos で遡ると、全件を重複も欠けもなく読める"""
    got, cursor = [], None
    while True:
        page = db.get_posts(100, before_pos=cursor, limit=2)
        if not page:
            break
        got = positions(page) + got
        cursor = page[0]["pos"]
    assert got == five_posts


def test_get_posts_stxid_and_tip_total(db):
    """tip_total は target_stxid で集計し、同じ stxid のレスが複数あれば最古にだけ載せる"""
    make_thread(db, 100)
    older = txid("49fcf731" + "11" * 4)
    newer = txid("49fcf731" + "22" * 4)
    other = txid("0a0b0c0d")
    add_post(db, 100, 110, 9, t=older)
    add_post(db, 100, 111, 1, t=other)
    add_post(db, 100, 120, 1, t=newer)
    add_tip(db, 100, 121, 1, amount=1000, stxid=bytes.fromhex("49fcf731"))
    add_tip(db, 100, 121, 2, amount=2000, stxid=bytes.fromhex("49fcf731"))
    add_tip(db, 100, 122, 1, amount=50, stxid=bytes.fromhex("0a0b0c0d"))
    rows = db.get_posts(100)
    assert [r["stxid_hex"] for r in rows] == ["49FCF731", "0A0B0C0D", "49FCF731"]
    assert [r["tip_total"] for r in rows] == [3000, 50, 0]


def test_get_post_by_stxid_oldest(db):
    make_thread(db, 100)
    add_post(db, 100, 120, 1, t=txid("49fcf731" + "22" * 4))
    add_post(db, 100, 110, 9, t=txid("49fcf731" + "11" * 4))     # こちらが古い
    add_post(db, 100, 111, 1, t=txid("49fcf732"))
    row = db.get_post_by_stxid(100, bytes.fromhex("49fcf731"))
    assert (row["height"], row["txindex"]) == (110, 9)
    assert db.get_post_by_stxid(100, bytes.fromhex("31f7fc49")) is None   # 反転していない値
    assert db.get_post_by_stxid(101, bytes.fromhex("49fcf731")) is None   # 別スレッド


def test_get_post_view(db):
    make_thread(db, 100)
    add_post(db, 100, 105, 1, t=txid("00000001"))
    add_post(db, 100, 120, 1, t=txid("49fcf731" + "22" * 4))
    add_post(db, 100, 110, 9, t=txid("49fcf731" + "11" * 4))     # こちらが古い（2番）
    add_tip(db, 100, 121, 1, amount=500, stxid=bytes.fromhex("49fcf731"))
    row = db.get_post_view(100, bytes.fromhex("49fcf731"))
    assert (row["height"], row["txindex"], row["no"], row["tip_total"]) == (110, 9, 2, 500)
    assert row["pos"] == pos(110, 9)
    assert db.get_post_view(100, bytes.fromhex("31f7fc49")) is None
    assert db.get_post_view(101, bytes.fromhex("49fcf731")) is None


# ---- tip ---------------------------------------------------------------------

def test_tips_and_history(db):
    make_thread(db, 100, title="スレA")
    add_post(db, 100, 110, 1)
    assert add_tip(db, 100, 111, 1)
    assert add_tip(db, 100, 112, 1, author=A, target=B)
    assert not add_tip(db, 100, 112, 1)                     # 同じ位置は無視
    assert [r["height"] for r in tips_of(db, 100)] == [111, 112]
    hist = db.get_tip_history(A)
    assert [r["height"] for r in hist] == [112, 111]
    assert [r["thread_title"] for r in hist] == ["スレA", "スレA"]
    assert [r["pos"] for r in hist] == [pos(112, 1), pos(111, 1)]
    assert [r["height"] for r in db.get_tip_history(A, pos(112, 1))] == [111]
    assert [r["height"] for r in db.get_tip_history(B, limit=1)] == [112]
    assert db.get_thread(100)["last_pos"] == pos(112, 1)


def test_tip_history_same_block_paging(db):
    """同じブロックに limit を超える投げ銭があっても、(height, txindex) のカーソルで取りこぼさない"""
    make_thread(db, 100)
    with db.block_transaction():
        for i in range(1, 8):
            author, target = (A, B) if i % 2 else (B, A)    # 送った・受け取ったが混ざる
            assert db.insert_tip(100, 150, i, tx_n(i), author, 1000, target,
                                 b"\x00\x00\x00\x01", "", 0, T0)
    got, cursor = [], None
    while True:
        page = db.get_tip_history(A, cursor, 3)
        if not page:
            break
        assert len(page) <= 3
        got += [r["txindex"] for r in page]
        cursor = page[-1]["pos"]
    assert got == [7, 6, 5, 4, 3, 2, 1]


def test_tip_history_unrelated_address(db):
    make_thread(db, 100)
    add_tip(db, 100, 111, 1, author=B, target=A)
    assert db.get_tip_history(C) == []


def test_tip_totals(db):
    make_thread(db, 100)
    add_tip(db, 100, 111, 1, author=B, target=A, amount=100)
    add_tip(db, 100, 111, 2, author=B, target=A, amount=200)
    add_tip(db, 100, 112, 1, author=A, target=C, amount=5)
    assert db.get_tip_totals(A) == TipTotals(sent=5, received=300)
    assert db.get_tip_totals(B) == TipTotals(sent=300, received=0)
    assert db.get_tip_totals(b"\x00") == TipTotals(sent=0, received=0)


def test_tip_requires_thread(db):
    """存在しないスレッドへの投げ銭は無効"""
    assert not add_tip(db, 999, 1000, 1)
    assert tips_of(db, 999) == []


def test_tip_bad_stxid_length_is_ignored(db):
    """INSERT OR IGNORE は CHECK 制約違反も黙って無視する（例外にならず False）"""
    make_thread(db, 1)      # スレッド不在ではなく、長さ違反で弾かれることを確認する
    assert not write(db, db.insert_tip, 1, 1, 1, tx_n(1), A, 1, B, b"\x00" * 3, "", 0, T0)
    assert tips_of(db, 1) == []


def test_post_bad_txid_length_is_ignored(db):
    make_thread(db, 100)
    assert not write(db, db.insert_post, 100, 110, 1, bytes(31), A, "x", 0, T0)
    assert db.count_posts(100) == 0


def test_meta_and_profile_bad_txid_length_is_ignored(db):
    make_thread(db, 100)
    assert not write(db, db.insert_thread_meta, 100, 110, 1, bytes(31), "k", "v", T0)
    assert not write(db, db.insert_profile, A, 10, 1, bytes(31), "name", "v", T0)
    assert "k" not in {r["k"] for r in db.get_thread_meta(100)}
    assert db.get_latest_profile(A) == []


# ---- last_pos ------------------------------------------------------------------

def test_update_thread_pos(db):
    make_thread(db, 100, 4)
    with db.block_transaction():
        assert db.update_thread_pos([])
        assert db.update_thread_pos([100, 100])         # 重複は1件扱い
        assert not db.update_thread_pos([100, 999])     # 存在しないIDが混入


def test_update_thread_pos_post_vs_tip(db):
    make_thread(db, 100)
    add_post(db, 100, 120, 5)
    add_tip(db, 100, 115, 1)            # 古いチップは last_pos を下げない
    assert db.get_thread(100)["last_pos"] == pos(120, 5)
    add_tip(db, 100, 121, 0)
    assert db.get_thread(100)["last_pos"] == pos(121, 0)


def test_update_thread_pos_without_posts_keeps_creation_pos(db):
    make_thread(db, 100, 4)
    write(db, db.update_thread_pos, [100])
    assert db.get_thread(100)["last_pos"] == pos(100, 4)


def test_rollback_all_posts_restores_creation_pos(db):
    """reorg でレスが全部消えたら、作成Txの位置に戻る"""
    make_thread(db, 100, 4)
    add_post(db, 100, 110, 1)
    write(db, db.rollback_to, 105)
    assert db.get_thread(100)["last_pos"] == pos(100, 4)


def test_thread_order_same_block_as_post(db):
    """同じブロック内では、作成Tx（txindex 5）が他スレッドのレス（txindex 3）より新しい"""
    make_thread(db, 100, 1)
    add_post(db, 100, 200, 3)
    make_thread(db, 200, 5)
    add_post(db, 200, 210, 1)
    write(db, db.rollback_to, 205)       # スレッド200のレスが消える
    rows = db.get_newest_threads()
    assert [r["thread_id"] for r in rows] == [200, 100]


# ---- profile ------------------------------------------------------------------

def test_profile_latest(db):
    with db.block_transaction():
        db.insert_profile(A, 10, 1, tx_n(1), "name", "a1", T0)
        db.insert_profile(A, 10, 1, tx_n(1), "bio", "hello", T0)
        db.insert_profile(A, 11, 0, tx_n(2), "name", "a2", T0)
        db.insert_profile(A, 12, 0, tx_n(3), "bio", "", T0)
        db.insert_profile(B, 13, 0, tx_n(4), "name", "b", T0)
    assert {r["k"]: r["v"] for r in db.get_latest_profile(A)} == {"name": "a2", "bio": ""}
    assert {r["k"]: r["v"] for r in db.get_latest_profile(B)} == {"name": "b"}
    assert db.get_latest_profile(b"\x00") == []


def test_profile_same_tx_same_key_ignored(db):
    """同一TX内の同じ key は2件目以降が無視され False（例外にはならない）"""
    with db.block_transaction():
        assert db.insert_profile(A, 10, 1, tx_n(1), "name", "a", T0)
        assert not db.insert_profile(A, 10, 1, tx_n(1), "name", "b", T0)
    assert {r["k"]: r["v"] for r in db.get_latest_profile(A)} == {"name": "a"}


def test_get_profile_values(db):
    with db.block_transaction():
        db.insert_profile(A, 10, 1, tx_n(1), "name", "a1", T0)
        db.insert_profile(A, 10, 1, tx_n(1), "bio", "hello", T0)
        db.insert_profile(A, 11, 0, tx_n(2), "name", "a2", T0)
        db.insert_profile(B, 12, 0, tx_n(3), "name", "b", T0)
        db.insert_profile(B, 13, 0, tx_n(4), "name", "", T0)      # 削除（空文字のまま返す）
    assert db.get_profile_values([A, B, C], ["name"]) == {A: {"name": "a2"}, B: {"name": ""}}
    assert db.get_profile_values([A]) == {A: {"name": "a2", "bio": "hello"}}
    assert db.get_profile_values([A, A, A], ["bio"]) == {A: {"bio": "hello"}}
    assert db.get_profile_values([], ["name"]) == {}
    assert db.get_profile_values([A], []) == {}


def test_get_profile_values_many_authors(db):
    """SQLite の変数上限を超える数の author でも引ける（分割して問い合わせる）"""
    authors = [b"\x76\xa9\x14" + i.to_bytes(20, "big") + b"\x88\xac" for i in range(1200)]
    with db.block_transaction():
        for i, a in enumerate(authors):
            db.insert_profile(a, 10, i, tx_n(i), "name", f"n{i}", T0)
    got = db.get_profile_values(authors, ["name"])
    assert len(got) == 1200
    assert got[authors[1199]] == {"name": "n1199"}


# ---- reorg（rollback_to） -------------------------------------------------------------

def test_rollback_to(db):
    with db.block_transaction():
        for h in range(100, 131):
            db.insert_block(h, bytes([h % 256]) * 32, 0)
    make_thread(db, 100, 1)
    make_thread(db, 125, 1)
    add_post(db, 100, 110, 1)
    add_post(db, 100, 128, 1)
    add_tip(db, 100, 129, 1)
    add_post(db, 125, 131, 1)
    with db.block_transaction():
        db.insert_thread_meta(100, 127, 1, tx_n(1), "description", "new", T0)
        db.insert_profile(A, 110, 1, tx_n(2), "name", "old", T0)
        db.insert_profile(A, 126, 1, tx_n(3), "name", "new", T0)

    write(db, db.rollback_to, 120)

    assert db.get_latest_block()["height"] == 120
    assert not db.thread_exists(125)
    assert [r["height"] for r in db.get_posts(100)] == [110]
    assert db.get_posts(125) == []
    assert tips_of(db, 100) == []
    assert db.get_thread(100)["description"] == "desc"
    assert db.get_thread(100)["last_pos"] == pos(110, 1)
    assert {r["k"]: r["v"] for r in db.get_latest_profile(A)} == {"name": "old"}


def test_rollback_to_before_everything(db):
    write(db, db.insert_block, 100, bytes(32), 0)
    make_thread(db, 100, 1)
    add_post(db, 100, 106, 1)
    write(db, db.rollback_to, 99)
    assert db.get_latest_block() is None
    assert not db.thread_exists(100)
    assert db.count_posts(100) == 0


def test_rollback_requires_transaction(db):
    with pytest.raises(RuntimeError):
        db.rollback_to(0)


# ---- SQLite のバージョン（FABLE_REPORT B-1） --------------------------------------------

def test_old_sqlite_warns_once(tmp_path, monkeypatch, caplog):
    import database
    monkeypatch.setattr(database.sqlite3, "sqlite_version_info", (3, 31, 1))
    monkeypatch.setattr(database.sqlite3, "sqlite_version", "3.31.1")
    monkeypatch.setattr(database, "_sqlite_warned", False)
    with caplog.at_level("WARNING", logger="database"):
        Database(tmp_path / "a.db").close()
        Database(tmp_path / "b.db").close()
    msgs = [r.getMessage() for r in caplog.records if r.name == "database"]
    assert len(msgs) == 1 and "3.31.1" in msgs[0] and "3.32.0" in msgs[0]


def test_recent_sqlite_and_readonly_do_not_warn(tmp_path, monkeypatch, caplog):
    import database
    monkeypatch.setattr(database, "_sqlite_warned", False)
    monkeypatch.setattr(database.sqlite3, "sqlite_version_info", (3, 32, 0))
    with caplog.at_level("WARNING", logger="database"):
        Database(tmp_path / "a.db").close()
    monkeypatch.setattr(database.sqlite3, "sqlite_version_info", (3, 31, 1))
    with caplog.at_level("WARNING", logger="database"):
        with Database(tmp_path / "a.db", readonly=True):      # 読み取り（WebAPI）は警告しない
            pass
    assert not [r for r in caplog.records if r.name == "database"]
