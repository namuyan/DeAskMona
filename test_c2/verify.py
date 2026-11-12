"""層C2の検証（受信側）

送信を始めた高さから現在の高さ H までを、空のDBから本物の indexer にかけ、
送ったTxの位置（getrawtransaction / getblock で引いた height・txindex）から期待値を作って比べる。

  * 期待値：スレッド・メタ・レス・投げ銭・プロフィール・last_pos・無効なTxが残らないこと
  * 整合性：block が連続しノードのハッシュと一致、last_pos = max(作成, 最新レス, 最新チップ)
  * 再現性：同期し直しても変わらない／1ブロックずつ（毎回DBを開き直す＝再起動）でも一括と同じ
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

# c2lib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
from c2lib import (BOSSHI, HERE, MAGIC, MOCHA, RADEO, USER_BY_NAME, YANG, Pos, State, User,
                   block_count, tx_pos)
import indexer
import jsonrpc
from database import Database
from indexer import Indexer
from protocol import Protocol
from scenario import (ALWAYS_INVALID, DESC_NEW, DESC_T, HOMEPAGE, K, LAYOUTS, TEXTS, TIP1, TIP2,
                      TITLE_DUP, TITLE_T, TITLE_T2, VALID_POSTS_T)

TABLES = ("block", "thread", "thread_meta", "post", "tip", "profile")
Dump = dict[str, list[tuple[object, ...]]]


class Checker:
    def __init__(self) -> None:
        self.failed = 0
        self.passed = 0

    def ok(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.passed += 1
            print(f"[PASS] {name}")
        else:
            self.failed += 1
            print(f"[FAIL] {name}" + (f"\n       {detail}" if detail else ""))
        return cond

    def eq(self, name: str, got: object, want: object) -> bool:
        return self.ok(name, got == want, f"got={got!r}\n       want={want!r}")

    def info(self, text: str) -> None:
        print(f"[INFO] {text}")


# ================================================================================
# indexer の実行
# ================================================================================

@contextmanager
def capped_tip(height: int) -> Iterator[None]:
    """indexer から見えるチェーンの末尾を height に固定する（検証中に新しいブロックが来ても結果を揃えるため）"""
    real = indexer.rpc

    def rpc(method: str, params: Optional[list[object]] = None):
        if method == "getblockcount":
            return min(int(real(method, params)), height)
        return real(method, params)

    indexer.rpc = rpc
    try:
        yield
    finally:
        indexer.rpc = real


def fresh(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def sync_db(path: Path, start: int, upto: int) -> int:
    with capped_tip(upto), Database(path) as db:
        return Indexer(db, Protocol(db, MAGIC), start_height=start).sync()


def query(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def tips_of(path: Path, thread_id: int) -> list[sqlite3.Row]:
    """スレッドの投げ銭（取り込み順）。Database.get_tips() は API で使わないので削除した"""
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    try:
        return con.execute("SELECT * FROM tip WHERE thread_id = ? ORDER BY height, txindex",
                           (thread_id,)).fetchall()
    finally:
        con.close()


def dump(path: Path) -> Dump:
    con = sqlite3.connect(str(path))
    try:
        return {t: sorted(con.execute(f"SELECT * FROM {t}").fetchall()) for t in TABLES}
    finally:
        con.close()


# ================================================================================
# 検証
# ================================================================================

def check_consistency(c: Checker, path: Path, start: int, upto: int) -> None:
    con = sqlite3.connect(str(path))
    try:
        rows = con.execute("SELECT height, blockhash FROM block ORDER BY height").fetchall()
        c.eq("block: start..H が連続", [int(h) for h, _ in rows], list(range(start, upto + 1)))
        wrong = [h for h, bh in rows if bytes(bh) != bytes.fromhex(str(jsonrpc.rpc("getblockhash", [h])))]
        c.eq("block: ハッシュがノードと一致", wrong, [])
        bad = []
        for tid, txindex, last_pos in con.execute("SELECT thread_id, txindex, last_pos FROM thread"):
            cands = [(tid << 20) | txindex]
            for table in ("post", "tip"):
                cands += [(h << 20) | i for h, i in con.execute(
                    f"SELECT height, txindex FROM {table} WHERE thread_id = ?", (tid,))]
            if last_pos != max(cands):
                bad.append(tid)
        c.eq("thread: last_pos = max(作成, 最新レス, 最新チップ)", bad, [])
    finally:
        con.close()


def verify(state: State) -> int:
    if state.phase < 4:
        print("送信が最後まで済んでいません（run_c2.py send で続きから再開できます）")
        return 2
    S = state.sent
    P: dict[str, Pos] = {}
    for name, s in S.items():
        p = tx_pos(s.txid)
        if p is None:
            print(f"未承認、または別の枝に入ったTxがあります: {name} {s.txid}")
            return 2
        P[name] = p

    start, H = state.start_height, block_count()
    T, T2 = state.marks["T"], state.marks["T2"]
    print(f"検証: 高さ {start}..{H}  T={T}  T2={T2}  magic={MAGIC:#06x}\n")
    c = Checker()

    def author(name: str) -> bytes:
        return USER_BY_NAME[S[name].user].script

    def pos_of(names: list[str]) -> list[str]:
        return sorted(names, key=lambda n: P[n].pos)

    # ---- 前提（本物のチェーンでは入り方を選べないので、結果から判定する） ----
    dup_same = P["create_dup"].height == T
    early_ok = P["post_early"].height < T + K
    c.info(f"create_dup: 高さ {P['create_dup'].height}（{'Tと同じブロック → 無効' if dup_same else '別のブロック → 独立したスレッド'}）")
    c.ok(f"前提: post_early が T+K 未満に入った（高さ {P['post_early'].height} < {T + K}）", early_ok)

    # ---- indexer 実行 ----
    path = HERE / f"c2_gen{state.gen:02x}.db"
    fresh(path)
    c.eq("indexer: start..H の全ブロックを処理", sync_db(path, start, H), H - start + 1)
    check_consistency(c, path, start, H)

    with Database(path, readonly=True) as db:
        # ---- スレッド ----
        t = db.get_thread(T)
        c.ok("thread T が存在", t is not None)
        if t is not None:
            c.eq("thread T: title / 現在の description", (t["title"], t["description"]), (TITLE_T, DESC_NEW))
            c.eq("thread T: author = yang", bytes(t["author"]), YANG.script)
            c.eq("thread T: txid / txindex", (bytes(t["txid"]), t["txindex"]),
                 (S["create"].txid_bytes, P["create"].txindex))
            c.eq("thread T: timestamp = ブロック時刻", t["timestamp"], P["create"].time)
        if dup_same:
            c.eq("thread: 同じブロックの2つ目は無効",
                 query(path, "SELECT title FROM thread WHERE txid = ?", (S["create_dup"].txid_bytes,)), [])
        else:
            d = db.get_thread(P["create_dup"].height)
            c.ok("thread: 別ブロックの create_dup は有効", d is not None and d["title"] == TITLE_DUP)
        t2 = db.get_thread(T2)
        c.ok("thread T2 が存在", t2 is not None)
        if t2 is not None:
            c.eq("thread T2: title / description / author",
                 (t2["title"], t2["description"], bytes(t2["author"])), (TITLE_T2, "", RADEO.script))

        # ---- スレッドのメタ ----
        c.eq("thread_meta T: 更新が反映、title入りと他人のメタは無効",
             {r["k"]: r["v"] for r in db.get_thread_meta(T)}, {"description": DESC_NEW, "homepage": HOMEPAGE})
        c.eq("thread_meta T: 作成時の description も履歴に残る",
             [r[0] for r in query(path, "SELECT v FROM thread_meta WHERE thread_id = ? AND k = 'description' "
                                        "ORDER BY height, txindex", (T,))], [DESC_T, DESC_NEW])
        c.eq("thread_meta T2", {r["k"]: r["v"] for r in db.get_thread_meta(T2)}, {"description": ""})

        # ---- レス ----
        valid = list(VALID_POSTS_T) + ([] if early_ok else ["post_early"])
        expected = pos_of(valid)
        posts = db.get_posts(T, limit=1000)
        c.eq("post T: 有効なレスだけが取り込み順に並ぶ",
             [bytes(p["txid"]).hex() for p in posts], [S[n].txid_bytes.hex() for n in expected])
        by_txid = {bytes(p["txid"]): p for p in posts}
        for n in expected:
            p = by_txid.get(S[n].txid_bytes)
            if p is None:
                continue
            c.eq(f"post {n}: author / body / fee / 位置 / timestamp",
                 (bytes(p["author"]), p["body"], p["fee"], p["height"], p["txindex"], p["timestamp"]),
                 (author(n), TEXTS[n], S[n].fee, P[n].height, P[n].txindex, P[n].time))
        for size, (first, n_data) in LAYOUTS.items():
            outs = S[f"layout_{size}"].outputs
            c.eq(f"layout_{size}: vout0 の種類 / データ出力の数",
                 (int(outs[0][0][:2], 16), len(outs) - 1), (first, n_data))
        c.eq("mixed: 入力2つ、投稿者は vin[0] の mocha",
             (len(S["mixed"].inputs), S["mixed"].user), (2, MOCHA.name))
        c.eq("post T2", [bytes(p["txid"]) for p in db.get_posts(T2)], [S["post_t2"].txid_bytes])

        # ---- 投げ銭 ----
        tips = tips_of(path, T)
        c.eq("tip T: 有効な2件だけ（自己宛・宛先違い・対象なしは無効）",
             [bytes(x["txid"]) for x in tips], [S[n].txid_bytes for n in pos_of(["tip1", "tip2"])])
        want_tip: dict[str, tuple[User, User, int, str, str]] = {
            "tip1": (MOCHA, BOSSHI, TIP1, "", "post1"),
            "tip2": (RADEO, MOCHA, TIP2, "いいね", "post2"),
        }
        for x in tips:
            name = "tip1" if bytes(x["txid"]) == S["tip1"].txid_bytes else "tip2"
            frm, to, amount, body, target = want_tip[name]
            c.eq(f"{name}: author / target / amount / body / fee",
                 (bytes(x["author"]), bytes(x["target"]), x["amount"], x["body"], x["fee"]),
                 (frm.script, to.script, amount, body, S[name].fee))
            c.eq(f"{name}: target_stxid = 対象レスのTXID表示の先頭8文字",
                 bytes(x["target_stxid"]).hex(), S[target].txid[:8])
        c.eq("tip履歴 bosshi: tip1 だけ", [bytes(x["txid"]) for x in db.get_tip_history(BOSSHI.script)],
             [S["tip1"].txid_bytes])

        # ---- プロフィール ----
        prof = {u.name: {r["k"]: r["v"] for r in db.get_latest_profile(u.script)}
                for u in (YANG, MOCHA, BOSSHI, RADEO)}
        c.eq("profile: bio の削除（空文字）が反映", prof,
             {"yang": {"name": "やん", "bio": ""}, "mocha": {"name": "もか"}, "bosshi": {}, "radeo": {}})

        # ---- スレッド一覧の順序 ----
        last_t = max(P[n].pos for n in valid + ["tip1", "tip2"])
        c.eq("last_pos T = 最新のレス/チップ", db.get_thread(T)["last_pos"], last_t)
        c.eq("last_pos T2 = post_t2", db.get_thread(T2)["last_pos"], P["post_t2"].pos)
        ours = {T, T2} | ({P["create_dup"].height} if not dup_same else set())
        order = [r["thread_id"] for r in db.get_newest_threads(None, 100) if r["thread_id"] in ours]
        c.eq("スレッド一覧: last_pos の降順", order,
             sorted(ours, key=lambda i: db.get_thread(i)["last_pos"], reverse=True))

    # ---- 無効なTxはどのテーブルにも残らない ----
    invalid = list(ALWAYS_INVALID) + (["create_dup"] if dup_same else []) + (["post_early"] if early_ok else [])
    bad = {S[n].txid_bytes: n for n in invalid}
    left = sorted({bad[bytes(r[0])] for t in TABLES[1:] for r in query(path, f"SELECT txid FROM {t}")
                   if bytes(r[0]) in bad})
    c.eq("無効なTxの行が残っていない", left, [])

    # ---- 再現性 ----
    before = dump(path)
    c.eq("再同期: 何も処理しない", sync_db(path, start, H), 0)
    c.ok("再同期: DBが変わらない", dump(path) == before)
    step = HERE / f"c2_gen{state.gen:02x}_step.db"
    fresh(step)
    counts = [sync_db(step, start, h) for h in range(start, H + 1)]     # 毎回開き直す = 再起動
    c.ok("1ブロックずつ（再起動を挟む）: 各回1ブロック", all(n == 1 for n in counts))
    c.ok("1ブロックずつ: 一括のDBと全テーブル一致", dump(step) == before)

    print(f"\n結果: PASS {c.passed} / FAIL {c.failed}   DB: {path.name}")
    return 1 if c.failed else 0
