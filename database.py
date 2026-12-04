import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Sequence, Union

# 必要な SQLite は 3.25 以上（ウィンドウ関数 ROW_NUMBER() OVER を使うため）。
# indexer（書き込み）は 3.32 以上を推奨する。3.32 未満は1文の変数（?）の上限が 999 で、1ブロックで
# 1000 以上のスレッドに書き込みがあると update_thread_pos() の IN 句が上限を超え、そのブロックで止まり続ける
# （FABLE_REPORT B-1）。3.32 未満なら起動時に警告を出す（動作は続ける）

log = logging.getLogger(__name__)

RECOMMENDED_SQLITE = (3, 32, 0)
_sqlite_warned = False


def warn_if_old_sqlite() -> bool:
    """SQLite が RECOMMENDED_SQLITE 未満なら警告を1回だけ出す。警告を出したら True"""
    global _sqlite_warned
    if _sqlite_warned or sqlite3.sqlite_version_info >= RECOMMENDED_SQLITE:
        return False
    _sqlite_warned = True
    log.warning("SQLite %s は %s 未満です。1ブロックで1000以上のスレッドに書き込みがあると、"
                "変数の上限（999）を超えて indexer がそのブロックで止まります。"
                "SQLite %s 以上を同梱した Python で動かしてください",
                sqlite3.sqlite_version, ".".join(map(str, RECOMMENDED_SQLITE)),
                ".".join(map(str, RECOMMENDED_SQLITE)))
    return True

SCHEMA_VERSION = 3     # v2: thread に height 列を追加（thread_id = height << 6 | 通番。仕様 v0.53）
                       # v3: block に vsize 列、fee_epoch テーブルを追加（手数料率の調整。仕様 v1.2）

# 1スレッドの最大件数
MAX_POSTS_PER_THREAD = 1000

# get_profile_values() で1回の IN (...) に渡す author の数（SQLite の変数上限 999 未満に抑える）
_IN_CHUNK = 500

_SCHEMA = """
-- vsize: そのブロックで有効になった掲示板 Tx の vsize の合計（手数料率の調整の使用量。仕様 1.1）
CREATE TABLE IF NOT EXISTS block (
    height     INTEGER NOT NULL,
    blockhash  BLOB    NOT NULL CHECK (length(blockhash) = 32),
    vsize      INTEGER NOT NULL,
    PRIMARY KEY (height)
) WITHOUT ROWID;

-- 手数料率の決定（仕様 1.1）。height は決定ブロック S（N の倍数）。fee_by_kb は S + L から有効。
-- used_vsize は窓（S − N, S] の使用量（確認・表示用）
CREATE TABLE IF NOT EXISTS fee_epoch (
    height      INTEGER NOT NULL,
    used_vsize  INTEGER NOT NULL,
    fee_by_kb   INTEGER NOT NULL,
    PRIMARY KEY (height)
) WITHOUT ROWID;

-- thread_id = height << 6 | ブロック内の THREAD_CREATE の通番（仕様 第4章）。height は作成TXが入ったブロック高
CREATE TABLE IF NOT EXISTS thread (
    thread_id   INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    txindex     INTEGER NOT NULL,
    author      BLOB    NOT NULL,
    txid        BLOB    NOT NULL CHECK (length(txid) = 32),
    title       TEXT    NOT NULL,
    last_pos    INTEGER NOT NULL,  -- = height << 20 | txindex
    timestamp   INTEGER NOT NULL,
    PRIMARY KEY (thread_id)
) WITHOUT ROWID;

-- スレッド更新順に並べ替え用
CREATE INDEX IF NOT EXISTS idx_thread_last_pos
ON thread (last_pos DESC);

-- titleのみ更新不可(descriptionは必須、他keyはオプション)
CREATE TABLE IF NOT EXISTS thread_meta (
    thread_id INTEGER NOT NULL,
    height    INTEGER NOT NULL,
    txindex   INTEGER NOT NULL,
    txid      BLOB    NOT NULL CHECK (length(txid) = 32),
    k         TEXT    NOT NULL,  -- key data
    v         TEXT    NOT NULL,  -- value data
    timestamp INTEGER NOT NULL,
    PRIMARY KEY (thread_id, height, txindex, k)
) WITHOUT ROWID;

-- height は TX が入ったブロック高
CREATE TABLE IF NOT EXISTS post (
    thread_id  INTEGER NOT NULL,
    height     INTEGER NOT NULL,
    txindex    INTEGER NOT NULL,
    txid       BLOB    NOT NULL CHECK (length(txid) = 32),
    author     BLOB    NOT NULL,
    body       TEXT    NOT NULL,
    fee        INTEGER NOT NULL,
    timestamp  INTEGER NOT NULL,
    PRIMARY KEY (thread_id, height, txindex)
) WITHOUT ROWID;

-- target: 投げ銭の受け取り主（アドレス）／ target_stxid: 対象投稿の short txid（4bytes）
CREATE TABLE IF NOT EXISTS tip (
    thread_id     INTEGER NOT NULL,
    height        INTEGER NOT NULL,
    txindex       INTEGER NOT NULL,
    txid          BLOB    NOT NULL CHECK (length(txid) = 32),
    author        BLOB    NOT NULL,
    amount        INTEGER NOT NULL,
    target        BLOB    NOT NULL,
    target_stxid  BLOB    NOT NULL CHECK (length(target_stxid) = 4),
    body          TEXT    NOT NULL,
    fee           INTEGER NOT NULL,
    timestamp     INTEGER NOT NULL,
    PRIMARY KEY (thread_id, height, txindex)
) WITHOUT ROWID;

-- get_tip_history()で使用するINDEX
CREATE INDEX IF NOT EXISTS tip_author_history
ON tip (author, height DESC, txindex DESC);
CREATE INDEX IF NOT EXISTS tip_target_history
ON tip (target, height DESC, txindex DESC);

-- authorについてkey-valueデータを集計、空文字は削除代わり
CREATE TABLE IF NOT EXISTS profile (
    author    BLOB    NOT NULL,
    height    INTEGER NOT NULL,
    txindex   INTEGER NOT NULL,
    txid      BLOB    NOT NULL CHECK (length(txid) = 32),
    k         TEXT    NOT NULL,  -- key data
    v         TEXT    NOT NULL,  -- value data
    timestamp INTEGER NOT NULL,
    PRIMARY KEY (author, height, txindex, k)
) WITHOUT ROWID;
"""

# スレッド1件分の列（スレッド一覧と単体取得で共通）。t は thread の別名
# * description: 最新の description（空文字なら削除済み）
# * post_count / tip_total: レス数・投げ銭の合計
# * fee_total: post と tip の fee の合計（スレ立て・メタ更新の fee は含めない）
_THREAD_SELECT = """
    SELECT t.*,
        (SELECT m.v FROM thread_meta AS m
            WHERE m.thread_id = t.thread_id AND m.k = 'description'
            ORDER BY m.height DESC, m.txindex DESC LIMIT 1) AS description,
        (SELECT COUNT(*) FROM post AS p WHERE p.thread_id = t.thread_id) AS post_count,
        (SELECT COALESCE(SUM(x.amount), 0) FROM tip AS x
            WHERE x.thread_id = t.thread_id) AS tip_total,
        (SELECT COALESCE(SUM(p.fee), 0) FROM post AS p WHERE p.thread_id = t.thread_id)
        + (SELECT COALESCE(SUM(x.fee), 0) FROM tip AS x
            WHERE x.thread_id = t.thread_id) AS fee_total
"""

# スレッド内のレス（:tid）に、レス番号・pos・stxid・投げ銭の合計を付けた v を作る
# * no: 取り込み順の通番（1〜1000）。カーソルで途中から読んでも正しい番号になるよう、
#       絞り込みの前にスレッド全体で数える
# * stxid_hex: 表示順の txid の先頭4bytes の16進（大文字）。txid は内部順で保存しているので、
#              末尾4bytes を1バイトずつ逆に並べる
# * tip_total: target_stxid で集計し、同じ stxid のレスが複数あれば最古のレスにだけ載せる
#              （プロトコルの投げ銭対象の決め方と同じ）
_POSTS_CTE = """
    WITH p AS (
        SELECT post.*,
            ROW_NUMBER() OVER (ORDER BY height, txindex) AS no,
            (height << 20) | txindex AS pos,
            substr(hex(txid), 63, 2) || substr(hex(txid), 61, 2)
                || substr(hex(txid), 59, 2) || substr(hex(txid), 57, 2) AS stxid_hex
        FROM post WHERE thread_id = :tid
    ),
    oldest AS (
        SELECT stxid_hex, MIN(no) AS oldest_no FROM p GROUP BY stxid_hex
    ),
    tipsum AS (
        SELECT hex(target_stxid) AS stxid_hex, SUM(amount) AS total
        FROM tip WHERE thread_id = :tid GROUP BY target_stxid
    ),
    v AS (
        SELECT p.*,
            CASE WHEN p.no = oldest.oldest_no THEN COALESCE(tipsum.total, 0) ELSE 0 END
                AS tip_total
        FROM p
        JOIN oldest ON oldest.stxid_hex = p.stxid_hex
        LEFT JOIN tipsum ON tipsum.stxid_hex = p.stxid_hex
    )
"""


class SchemaVersionError(RuntimeError):
    """DB のスキーマバージョンがコードと合わない。DB を作り直して再indexする。"""


@dataclass(frozen=True)
class TipTotals:
    """あるアドレスの投げ銭の合計（wat）"""
    sent: int
    received: int


class Database:
    def __init__(self, path: Union[str, Path], *, readonly: bool = False,
                 check_same_thread: bool = True) -> None:
        """
        readonly=False: indexer 用（書き込み・スキーマ作成）。
        readonly=True : サーバー側の読み取り専用接続。WAL なので書き込み中も読める。
        check_same_thread: False にすると、作成したスレッド以外からも使える。
                        WebAPI のように、1つの接続を1リクエストの中で順に（同時ではなく）
                        別のスレッドから使う場合だけ False にする。
        """
        self.path = Path(path)
        self.readonly = readonly
        if not readonly:
            warn_if_old_sqlite()        # 変数の上限に当たるのは書き込み（indexer）の IN 句だけ
        if readonly:
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, isolation_level=None,
                                         check_same_thread=check_same_thread)
        else:
            self._conn = sqlite3.connect(self.path, isolation_level=None,
                                         check_same_thread=check_same_thread)
        self._conn.row_factory = sqlite3.Row
        try:
            if readonly:
                self._check_version()
            else:
                # WAL: 読み取りと書き込みが互いをブロックしない。
                # synchronous=NORMAL: 電源断で直近のコミットを失うことはあるが破損はしない。
                # block テーブルが整合した末尾を示すので、再起動後はそこから再開できる。
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._init_schema()
        except BaseException:
            # 開けなかったときは接続を閉じてから例外を上げる。閉じないと、例外が参照している間
            # （循環参照の GC が走るまで）ファイルを開いたままになり、Windows では DB を消せない。
            # WebAPI では、indexer がスキーマを作る前の空の DB を読むと SchemaVersionError になる
            self._conn.close()
            raise

    def _user_version(self) -> int:
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def _init_schema(self) -> None:
        ver = self._user_version()
        if ver == 0:
            self._conn.executescript(
                f"BEGIN; {_SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;"
            )
        elif ver != SCHEMA_VERSION:
            raise SchemaVersionError(f"DB schema v{ver}, code expects v{SCHEMA_VERSION}")

    def _check_version(self) -> None:
        ver = self._user_version()
        if ver != SCHEMA_VERSION:
            raise SchemaVersionError(f"DB schema v{ver}, code expects v{SCHEMA_VERSION}")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- トランザクション ----------------------------------------------------

    @contextmanager
    def block_transaction(self) -> Iterator["Database"]:
        """1ブロック分（または reorg の巻き戻し）を1トランザクションで処理する。
        例外が出れば ROLLBACK するので、中途半端なブロックは残らない。"""
        if self.readonly:
            raise RuntimeError("readonly connection")
        if self._conn.in_transaction:
            raise RuntimeError("transaction already active")

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def begin_read(self) -> None:
        """読み取り専用の接続で、以降の読み取りを1つのスナップショットにする（WebAPI が1リクエストごとに呼ぶ）。
        BEGIN（DEFERRED）はロックを取らない。最初の SELECT の時点の内容が、close() まで（または
        end_read() まで）同じに見える。WAL なので indexer の書き込みを妨げず、indexer にも妨げられない。
        これが無いと、1リクエストの中の複数の SELECT の間に indexer がブロックを書き足したとき、
        別の時点の内容が混ざる（スレッドの集計とレスの一覧が食い違うなど）"""
        if not self.readonly:
            raise RuntimeError("begin_read() is for readonly connections")
        if self._conn.in_transaction:
            raise RuntimeError("transaction already active")
        self._conn.execute("BEGIN")

    def end_read(self) -> None:
        """begin_read() のスナップショットを終える（次の読み取りは、その時点の最新を見る）"""
        if self._conn.in_transaction:
            self._conn.execute("COMMIT")

    def _require_tx(self) -> None:
        if not self._conn.in_transaction:
            raise RuntimeError("write outside block_transaction()")

    # ---- 書き込み（block_transaction 内でのみ） -------------------------------
    # block 以外の insert_* は INSERT OR IGNORE で統一する。
    # 主キー重複・CHECK 制約違反は例外にならず False を返す（その行は無視される）。
    # 同一メッセージ内の重複 key などメッセージ単位の検証は、DB に書く前に呼び出し側で行う。

    def insert_block(self, height: int, blockhash: bytes, vsize: int) -> None:
        """処理したブロック。vsize はそのブロックで有効になった掲示板 Tx の vsize の合計"""
        self._require_tx()
        self._conn.execute(
            "INSERT INTO block (height, blockhash, vsize) VALUES (?, ?, ?)",
            (height, bytes(blockhash), vsize),
        )

    def insert_fee_epoch(self, height: int, used_vsize: int, fee_by_kb: int) -> None:
        """手数料率の決定（決定ブロック height）。同じ高さが既にあれば例外（決定はブロックごとに1回）"""
        self._require_tx()
        self._conn.execute(
            "INSERT INTO fee_epoch (height, used_vsize, fee_by_kb) VALUES (?, ?, ?)",
            (height, used_vsize, fee_by_kb),
        )

    def insert_thread(self, thread_id: int, height: int, txindex: int, author: bytes, txid: bytes,
                      title: str, description: str, timestamp: int) -> bool:
        """スレッド作成。thread_id の決め方（ブロック内の通番）は呼び出し側（protocol）が決める。
        同じ thread_id がすでにあれば無視され False。"""
        self._require_tx()
        # memo: スレッド作成時のlast_posはスレッド作成TXとする
        last_pos = (height << 20) | txindex
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO thread "
            "(thread_id, height, txindex, author, txid, title, last_pos, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (thread_id, height, txindex, bytes(author), bytes(txid), title, last_pos, timestamp),
        )
        if not cur.rowcount == 1:
            return False
        return self.insert_thread_meta(thread_id, height, txindex,
                                       txid, 'description', description, timestamp)

    def insert_thread_meta(self, thread_id: int, height: int, txindex: int,
                           txid: bytes, k: str, v: str, timestamp: int) -> bool:
        """スレッドの key-value。同一TX内の同じ key（2件目以降）は無視され False。"""
        self._require_tx()
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO thread_meta "
            "(thread_id, height, txindex, txid, k, v, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (thread_id, height, txindex, bytes(txid), k, v, timestamp),
        )
        return cur.rowcount == 1

    def update_thread_pos(self, affected_ids: list[int]) -> bool:
        """指定スレッドのlast_posをpostおよびtipから再計算する。
        post/tipがない場合はスレッド作成位置とする。"""
        self._require_tx()
        if not affected_ids:
            return True
        placeholders = ",".join("?" for _ in affected_ids)
        # 複合主キー (thread_id, height, txindex) の逆順検索で最新行を取得
        cur = self._conn.execute(
            "UPDATE thread SET last_pos = MAX( "
            "COALESCE((SELECT (height << 20) | txindex "
            "FROM post WHERE post.thread_id = thread.thread_id "
            "ORDER BY height DESC, txindex DESC LIMIT 1), "
            "(thread.height << 20) | thread.txindex), "
            "COALESCE((SELECT (height << 20) | txindex "
            "FROM tip WHERE tip.thread_id = thread.thread_id "
            "ORDER BY height DESC, txindex DESC LIMIT 1), "
            "(thread.height << 20) | thread.txindex) "
            f") WHERE thread_id IN ({placeholders})",
            affected_ids,
        )
        # * 存在しないIDが混入した場合はfalse
        # * 値が変更されなくても1カウントされるのでTrue
        return cur.rowcount == len(set(affected_ids))

    def insert_post(self, thread_id: int, height: int, txindex: int, txid: bytes,
                    author: bytes, body: str, fee: int, timestamp: int) -> bool:
        """投稿。スレッドが存在し、かつ上限未満のときだけ挿入して True"""
        self._require_tx()
        assert txindex <= 0xfffff
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO post "
            "(thread_id, height, txindex, txid, author, body, fee, timestamp) "
            "SELECT ?, ?, ?, ?, ?, ?, ?, ? "
            "WHERE EXISTS (SELECT 1 FROM thread WHERE thread_id = ?) "
            "AND (SELECT COUNT(*) FROM post WHERE thread_id = ?) < ?",
            (thread_id, height, txindex, bytes(txid), bytes(author), body, fee, timestamp,
             thread_id, thread_id, MAX_POSTS_PER_THREAD),
        )
        # update_thread_pos()するのを忘れずに
        return cur.rowcount == 1

    def insert_tip(self, thread_id: int, height: int, txindex: int, txid: bytes,
                   author: bytes, amount: int, target: bytes,
                   target_stxid: bytes, body: str, fee: int, timestamp: int) -> bool:
        """投げ銭。スレッドが存在するときだけ挿入して True。
        宛先と対象投稿の検証は呼び出し側（indexer）で済ませてから呼ぶ。"""
        self._require_tx()
        assert txindex <= 0xfffff
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO tip "
            "(thread_id, height, txindex, txid, author, amount, target, "
            "target_stxid, body, fee, timestamp) "
            "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? "
            "WHERE EXISTS (SELECT 1 FROM thread WHERE thread_id = ?)",
            (thread_id, height, txindex, bytes(txid), bytes(author), amount,
             bytes(target), bytes(target_stxid), body, fee, timestamp, thread_id),
        )
        # update_thread_pos()するのを忘れずに
        return cur.rowcount == 1

    def insert_profile(self, author: bytes, height: int, txindex: int, txid: bytes,
                       k: str, v: str, timestamp: int) -> bool:
        """プロフィールの key-value。同一TX内の同じ key（2件目以降）は無視され False。"""
        self._require_tx()
        assert txindex <= 0xfffff
        # k-vは少ないのでfor文で回せばよい
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO profile (author, height, txindex, txid, k, v, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (bytes(author), height, txindex, bytes(txid), k, v, timestamp),
        )
        return cur.rowcount == 1

    def rollback_to(self, height: int) -> None:
        """reorg 用。height より上のブロックのデータを全テーブルから削除する
        （残る末尾ブロックは height）。block_transaction 内で呼ぶ。
        post / tip / profile は height が主キー先頭でないため全件走査になるが、reorg は稀。"""
        self._require_tx()

        affected_ids = [
            row[0] for row in self._conn.execute(
                "SELECT thread_id FROM post WHERE height > ? "
                "AND thread_id IN (SELECT thread_id FROM thread WHERE height <= ?) "
                "UNION "
                "SELECT thread_id FROM tip WHERE height > ? "
                "AND thread_id IN (SELECT thread_id FROM thread WHERE height <= ?)",
                (height, height, height, height),
            )
        ]

        self._conn.execute("DELETE FROM block   WHERE height > ?", (height,))
        self._conn.execute("DELETE FROM fee_epoch WHERE height > ?", (height,))
        self._conn.execute("DELETE FROM thread       WHERE height > ?", (height,))
        self._conn.execute("DELETE FROM thread_meta  WHERE height > ?", (height,))
        self._conn.execute("DELETE FROM post    WHERE height > ?", (height,))
        self._conn.execute("DELETE FROM tip     WHERE height > ?", (height,))
        self._conn.execute("DELETE FROM profile WHERE height > ?", (height,))

        # 残存スレッドのlast_posを再計算
        if not self.update_thread_pos(affected_ids):
            raise RuntimeError(f"thread position update failed for {height} {affected_ids}")

    # ---- 読み取り ---------------------------------------------------------
    # pos = height << 20 | txindex。ページングのカーソルはすべて排他条件（その pos 自体は含まない）。

    def get_latest_block(self) -> Optional[sqlite3.Row]:
        """処理済みの最後のブロック（height, blockhash）。無ければ None。"""
        return self._conn.execute(
            "SELECT height, blockhash FROM block ORDER BY height DESC LIMIT 1"
        ).fetchone()

    def get_block_hash(self, height: int) -> Optional[bytes]:
        row = self._conn.execute(
            "SELECT blockhash FROM block WHERE height = ?", (height,)
        ).fetchone()
        return row["blockhash"] if row else None

    def sum_block_vsize(self, first: int, last: int) -> int:
        """高さ first 以上 last 以下のブロックの vsize の合計。DB に無いブロック（読み始める高さより前）は 0"""
        return self._conn.execute(
            "SELECT COALESCE(SUM(vsize), 0) FROM block WHERE height BETWEEN ? AND ?", (first, last)
        ).fetchone()[0]

    def get_fee_epoch(self, at_or_before: int) -> Optional[sqlite3.Row]:
        """高さ at_or_before 以下で最新の手数料率の決定（height, used_vsize, fee_by_kb）。無ければ None"""
        return self._conn.execute(
            "SELECT height, used_vsize, fee_by_kb FROM fee_epoch WHERE height <= ? "
            "ORDER BY height DESC LIMIT 1", (at_or_before,)
        ).fetchone()

    def get_fee_epochs(self, before_height: Optional[int], limit: int) -> list[sqlite3.Row]:
        """手数料率の決定（height, used_vsize, fee_by_kb）を height の降順に最大 limit 件。
        before_height を指定すると、それより小さい height だけ（ページング）"""
        if before_height is None:
            return self._conn.execute(
                "SELECT height, used_vsize, fee_by_kb FROM fee_epoch ORDER BY height DESC LIMIT ?", (limit,)
            ).fetchall()
        return self._conn.execute(
            "SELECT height, used_vsize, fee_by_kb FROM fee_epoch WHERE height < ? "
            "ORDER BY height DESC LIMIT ?", (before_height, limit)
        ).fetchall()

    def thread_exists(self, thread_id: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM thread WHERE thread_id = ?", (thread_id,)
        ).fetchone() is not None

    def count_threads_between(self, first_id: int, last_id: int) -> int:
        """thread_id が first_id 以上 last_id 以下のスレッドの数（1ブロック内の通番を決めるのに使う）"""
        return self._conn.execute(
            "SELECT COUNT(*) FROM thread WHERE thread_id BETWEEN ? AND ?", (first_id, last_id)
        ).fetchone()[0]

    def get_thread_by_txid(self, txid: bytes) -> Optional[sqlite3.Row]:
        """作成Tx の txid（内部順）からスレッド1件。列は get_thread() と同じ"""
        return self._conn.execute(
            _THREAD_SELECT + "FROM thread AS t WHERE t.txid = ?",
            (bytes(txid),),
        ).fetchone()

    def get_thread(self, thread_id: int) -> Optional[sqlite3.Row]:
        """スレッド1件。列は get_newest_threads() と同じ
        （thread の全列 + description, post_count, tip_total, fee_total）。
        timestamp は作成ブロックの時刻（表示用）。"""
        return self._conn.execute(
            _THREAD_SELECT + "FROM thread AS t WHERE t.thread_id = ?",
            (thread_id,),
        ).fetchone()

    def get_newest_threads(self, before_pos: Optional[int] = None,
                           limit: int = 20) -> list[sqlite3.Row]:
        """last_pos の降順で、last_pos < before_pos のスレッドを limit 件。
        before_pos が None なら最新から。last_pos は1TXが1スレッドにしか影響しないので一意。"""
        where = "" if before_pos is None else "WHERE last_pos < :before"
        return self._conn.execute(
            _THREAD_SELECT
            + f"FROM (SELECT * FROM thread {where} ORDER BY last_pos DESC LIMIT :limit) AS t "
              "ORDER BY t.last_pos DESC",
            {"before": before_pos, "limit": limit},
        ).fetchall()

    def get_thread_meta(self, thread_id: int) -> list[sqlite3.Row]:
        """最新のthreadのmeta情報
        * 必ずkey(description)が含まれる
        * 削除扱いのvalueも空文字として取得"""
        return self._conn.execute("""
            SELECT k, v FROM (
                SELECT k, v, ROW_NUMBER() OVER (
                    PARTITION BY k ORDER BY height DESC, txindex DESC
                    ) AS rn
                FROM thread_meta WHERE thread_id = ?
            ) WHERE rn = 1;
        """, (thread_id,)).fetchall()

    def get_posts(self, thread_id: int, before_pos: Optional[int] = None,
                  after_pos: Optional[int] = None, limit: int = 50) -> list[sqlite3.Row]:
        """スレッドのレスを取り込み順（昇順）で limit 件。
        * after_pos を指定：pos > after_pos のうち古い方から
        * before_pos を指定：pos < before_pos のうち新しい方から（結果は昇順に並べ直す）
        * どちらも None：最新の limit 件
        列は post の全列 + no（レス番号）, pos, stxid_hex, tip_total。"""
        if before_pos is not None and after_pos is not None:
            raise ValueError("before_pos and after_pos are exclusive")
        params = {"tid": thread_id, "limit": limit, "before": before_pos, "after": after_pos}
        if after_pos is not None:
            sql = "SELECT * FROM v WHERE pos > :after ORDER BY pos LIMIT :limit"
        else:
            where = "" if before_pos is None else "WHERE pos < :before"
            sql = (f"SELECT * FROM (SELECT * FROM v {where} ORDER BY pos DESC LIMIT :limit) "
                   "ORDER BY pos")
        return self._conn.execute(_POSTS_CTE + sql, params).fetchall()

    def get_post_view(self, thread_id: int, stxid: bytes) -> Optional[sqlite3.Row]:
        """stxid（表示順の先頭4bytes）に一致する最古のレス。列は get_posts() と同じ。
        引用先の表示用（indexer は軽い get_post_by_stxid() を使う）。"""
        return self._conn.execute(
            _POSTS_CTE + "SELECT * FROM v WHERE stxid_hex = :stxid ORDER BY pos LIMIT 1",
            {"tid": thread_id, "stxid": bytes(stxid).hex().upper()},
        ).fetchone()

    def get_post_by_stxid(self, thread_id: int, stxid: bytes) -> Optional[sqlite3.Row]:
        """stxid（表示順の先頭4bytes）に一致する最古のポスト（indexer の投げ銭検証用）"""
        # txid は内部順で保存しているので、末尾4bytes(29〜32バイト目)を反転して比較する
        return self._conn.execute(
            "SELECT * FROM post WHERE thread_id = ? AND substr(txid, 29, 4) = ? "
            "ORDER BY height, txindex LIMIT 1",
            (thread_id, bytes(stxid)[::-1]),
        ).fetchone()

    def get_post_by_txid(self, thread_id: int, txid: bytes) -> Optional[sqlite3.Row]:
        """txid（内部順）のポスト（投げ銭の対象の確認用）"""
        return self._conn.execute(
            "SELECT * FROM post WHERE thread_id = ? AND txid = ?",
            (thread_id, bytes(txid)),
        ).fetchone()

    def count_posts(self, thread_id: int) -> int:
        """post の件数 0~1000"""
        return self._conn.execute(
            "SELECT COUNT(*) FROM post WHERE thread_id = ?", (thread_id,)
        ).fetchone()[0]

    def get_tip_history(self, addr: bytes, before_pos: Optional[int] = None,
                        limit: int = 25) -> list[sqlite3.Row]:
        """addr が送った投げ銭と受け取った投げ銭を、同じ時系列（pos の降順）で limit 件。
        before_pos を指定すると pos < before_pos のものだけ。
        自己投げ銭は無効なので、送った側と受け取った側は重ならない。
        列は tip の全列 + pos, thread_title。"""
        cond = "" if before_pos is None else "AND (height, txindex) < (:h, :i)"
        params = {"a": bytes(addr), "n": limit,
                  "h": None if before_pos is None else before_pos >> 20,
                  "i": None if before_pos is None else before_pos & 0xFFFFF}
        return self._conn.execute(f"""
            SELECT x.*, (x.height << 20) | x.txindex AS pos, t.title AS thread_title
            FROM (
                SELECT * FROM (SELECT * FROM tip WHERE author = :a {cond}
                               ORDER BY height DESC, txindex DESC LIMIT :n)
                UNION ALL
                SELECT * FROM (SELECT * FROM tip WHERE target = :a {cond}
                               ORDER BY height DESC, txindex DESC LIMIT :n)
            ) AS x
            JOIN thread AS t ON t.thread_id = x.thread_id
            ORDER BY x.height DESC, x.txindex DESC
            LIMIT :n
        """, params).fetchall()

    def get_tip_totals(self, addr: bytes) -> TipTotals:
        """addr が送った投げ銭と、受け取った投げ銭の合計"""
        addr = bytes(addr)
        sent, received = self._conn.execute(
            "SELECT (SELECT COALESCE(SUM(amount), 0) FROM tip WHERE author = ?), "
            "(SELECT COALESCE(SUM(amount), 0) FROM tip WHERE target = ?)",
            (addr, addr),
        ).fetchone()
        return TipTotals(sent=sent, received=received)

    def get_latest_profile(self, author: bytes) -> list[sqlite3.Row]:
        """ユーザー(address)のプロファイル情報
        * 削除扱いならば空文字として取得"""
        return self._conn.execute("""
            SELECT k, v FROM (
                SELECT k, v, ROW_NUMBER() OVER (
                    PARTITION BY k ORDER BY height DESC, txindex DESC
                ) AS rn FROM profile WHERE author = ?
            ) WHERE rn = 1;
        """, (bytes(author),),
        ).fetchall()

    def get_profile_values(self, authors: Sequence[bytes],
                           keys: Optional[Sequence[str]] = None) -> dict[bytes, dict[str, str]]:
        """複数ユーザーのプロフィールの最新値をまとめて取得する（ポスト一覧の name など）。
        * keys が None なら全 key
        * 削除扱い（空文字）もそのまま返す。除外するかは呼び出し側（API層）で決める
        * プロフィールが1件も無い author は結果に含まれない"""
        result: dict[bytes, dict[str, str]] = {}
        uniq = list(dict.fromkeys(bytes(a) for a in authors))
        key_list = list(dict.fromkeys(keys)) if keys is not None else None
        if key_list is not None and not key_list:
            return result
        key_cond = "" if key_list is None else f"AND k IN ({','.join('?' * len(key_list))})"
        for i in range(0, len(uniq), _IN_CHUNK):
            chunk = uniq[i:i + _IN_CHUNK]
            rows = self._conn.execute(f"""
                SELECT author, k, v FROM (
                    SELECT author, k, v, ROW_NUMBER() OVER (
                        PARTITION BY author, k ORDER BY height DESC, txindex DESC
                    ) AS rn
                    FROM profile
                    WHERE author IN ({','.join('?' * len(chunk))}) {key_cond}
                ) WHERE rn = 1
            """, [*chunk, *(key_list or [])]).fetchall()
            for r in rows:
                result.setdefault(bytes(r["author"]), {})[r["k"]] = r["v"]
        return result


__all__ = [
    'SCHEMA_VERSION',
    'RECOMMENDED_SQLITE',
    'warn_if_old_sqlite',
    'MAX_POSTS_PER_THREAD',
    'SchemaVersionError',
    'TipTotals',
    'Database',
]
