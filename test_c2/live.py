"""層C2 追加テスト：常駐 indexer（強制終了と再起動を繰り返しても DB が壊れず、一括同期と一致するか）

  python test_c2/live.py            強制終了つきの追いつき → 常駐中に送信 → 検証（途中からでも続きから）
  python test_c2/live.py run        検証の手前まで
  python test_c2/live.py verify     検証だけ（run が終わってから）
  python test_c2/live.py check      いまの live DB を検査して一括同期と比べる（手で正常終了を確かめた後に使う）
  python test_c2/live.py status     送ったTx・強制終了の記録

  --yes        送信前の確認を省く
  --from N     追いつきを始める高さ（既定は state_gen01.json の開始高。DB が空のときだけ使う）
  --seed N     強制終了のタイミングの乱数の種（既定は時刻。画面と状態ファイルに出す）
  --state PATH 状態ファイル（既定 test_c2/state_live_gen<XX>.json）

indexer は本番と同じく別プロセス（python indexer.py）で起動する。強制終了は、Windows では
taskkill /F /T（子孫のプロセスまで TerminateProcess）、それ以外では SIGKILL。どちらも kill -9 と同じで後始末をしない。
Windows で子孫まで止めるのは、venv や Microsoft Store 版の python.exe が、本体の Python を子プロセスとして
起動する中継役のことがあるため（Popen.kill() は中継役だけを止め、indexer の本体は DB を開いたまま動き続ける）。

流れ
  1. 追いつき：空の DB から末尾まで追いつく時間を測り、以後は indexer を起動して、残りの処理にかかりそうな
     時間の 10〜90% の時点で強制終了 → 検査 → 再起動 を20回。
     末尾の近くまで来たら DB を消して最初から追いつき直す（ブロックを処理している最中に止めるため）
  2. 常駐：indexer を動かしたまま、スレッド T4 の作成とプロフィール → T4+K 以降のメタ・レス → 投げ銭 を送る。
     新しいブロックが来た直後（0.2〜3秒後）に強制終了 → 検査 → 再起動 を合計5回挟む
  3. 末尾に追いついたところで止め、開始高..末尾を空の DB に一括同期したものと全テーブルを比べる

強制終了のたびに検査すること
  integrity_check / block が開始高から連続 / 末尾のハッシュがノードと一致 / 末尾より上の行が無い /
  last_pos = max(作成, 最新レス, 最新チップ)

終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず検証できない・中断
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional, Sequence, cast

# c2lib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
from c2lib import (BOSSHI, HERE, MAGIC, MOCHA, RADEO, ROOT, TESTNET_GEN, YANG, Pos, Sender, State,
                   User, block_count, m_post, m_profile, m_thread_create, m_thread_meta, m_tip,
                   preflight, tx_pos)
import jsonrpc
from database import Database
from protocol import POST_DELAY_K
from verify import Checker, check_consistency, dump, fresh, query, sync_db, tips_of

K = POST_DELAY_K
CATCHUP_KILLS = 20
FOLLOW_KILLS = 5
POLL = 3.0                  # 新しいブロックの確認間隔（秒）
INDEXER_POLL = "2"          # indexer の BBS_POLL_INTERVAL（秒）
LAST_PHASE = 5

TITLE4, DESC4 = "常駐テストスレ", "kill と再起動を挟んで書く"
DESC4_NEW = "説明を更新（常駐中）"
LONG_TEXT = "い" * 110          # 本文 330 bytes → OP_RETURN + マルチシグ3出力
TEXTS: dict[str, str] = {
    "l_post1": "常駐中の書き込み1",
    "l_post2": LONG_TEXT,
    "l_post3": "常駐中の書き込み3",
    "l_post4": "最後の書き込み",
}
POSTS = ("l_post1", "l_post2", "l_post3", "l_post4")
TIPS: dict[str, tuple[User, User, int, str, str]] = {     # 名前 → (投げ主, 受取人, 額, コメント, 対象)
    "l_tip1": (MOCHA, BOSSHI, 100_000, "", "l_post1"),
    "l_tip2": (RADEO, MOCHA, 50_000, "いいね", "l_post2"),
}
PHASES: tuple[tuple[str, ...], ...] = (
    ("l_create", "l_prof_b", "l_prof_r"),
    ("l_meta", "l_meta_bad", "l_post1", "l_post2", "l_post3"),
    ("l_tip1", "l_tip2", "l_prof_del", "l_post4"),
)
INVALID = ("l_meta_bad",)


# ================================================================================
# indexer プロセス
# ================================================================================

class Daemon:
    """python indexer.py を別プロセスで起動・強制終了する"""

    def __init__(self, db: Path, start: int, log: Path) -> None:
        self.db = db
        self.start = start
        self.log = log
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self.crashes = 0

    def launch(self) -> None:
        env = dict(os.environ, BBS_DB=str(self.db), BBS_START_HEIGHT=str(self.start),
                   BBS_POLL_INTERVAL=INDEXER_POLL, BBS_CONFIRMATIONS="0", LOG_LEVEL="INFO")
        with self.log.open("ab") as f:
            f.write(f"---- launch {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode())
            f.flush()
            self.proc = subprocess.Popen([sys.executable, str(ROOT / "indexer.py")], cwd=str(ROOT),
                                         env=env, stdout=f, stderr=subprocess.STDOUT)

    def kill(self) -> None:
        if self.proc is not None:
            kill_tree(self.proc)
            self.proc.wait()
        self.proc = None

    def ensure_alive(self) -> None:
        """予期せず終了していたら記録して起動し直す"""
        if self.proc is not None and self.proc.poll() is not None:
            self.crashes += 1
            print(f"  [FAIL] indexer が予期せず終了しました（終了コード {self.proc.returncode}）。ログの末尾:")
            print(tail(self.log))
            self.proc = None
            self.launch()


def kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """プロセスとその子孫を強制終了する（kill -9 と同じく後始末をさせない）。
    Windows では taskkill /F /T。中継役の python.exe が先に終了していても、残った子孫を止めるために必ず呼ぶ"""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif proc.poll() is None:
        proc.kill()


def remove_db(path: Path, timeout: float = 15) -> None:
    """DB とその -wal / -shm を消す。強制終了の直後は Windows がファイルを離すまで少しかかることがあるので、
    しばらく再試行する。それでも消せなければ、DB を開いたままのプロセスが残っている"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            fresh(path)
            return
        except PermissionError as e:
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"{path.name} を消せません（別のプロセスが開いています）。indexer.py を動かしている python が"
                    "残っていないか確かめ、止めてから再実行してください") from e
            time.sleep(0.5)


def tail(path: Path, n: int = 20) -> str:
    if not path.exists():
        return "    （ログなし）"
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    return "\n".join("    " + s for s in lines)


# ================================================================================
# DB の検査（indexer を止めた直後に行う）
# ================================================================================

def db_latest(path: Path) -> Optional[int]:
    if not path.exists():
        return None
    con = sqlite3.connect(str(path), timeout=30)
    try:
        row = con.execute("SELECT MAX(height) FROM block").fetchone()
    except sqlite3.OperationalError:        # スキーマを作る前
        return None
    finally:
        con.close()
    return None if row is None or row[0] is None else int(row[0])


def inspect(path: Path, start: int) -> tuple[Optional[int], list[str]]:
    """強制終了の後に成り立つべき性質。(DBの末尾, 問題の一覧) を返す"""
    if not path.exists():
        return None, []
    con = sqlite3.connect(str(path), timeout=30)
    problems: list[str] = []
    try:
        ic = str(con.execute("PRAGMA integrity_check").fetchone()[0])
        if ic != "ok":
            problems.append(f"integrity_check: {ic}")
        if int(con.execute("PRAGMA user_version").fetchone()[0]) == 0:
            return None, problems           # スキーマを作る前に止まった（次の起動で作る）
        n, lo, hi = con.execute("SELECT COUNT(*), MIN(height), MAX(height) FROM block").fetchone()
        latest: Optional[int] = None if n == 0 else int(hi)
        if latest is not None:
            if int(lo) != start or latest - int(lo) + 1 != int(n):
                problems.append(f"block が連続していない（{lo}..{hi} に {n} 件）")
            mine = con.execute("SELECT blockhash FROM block WHERE height = ?", (latest,)).fetchone()[0]
            if bytes(mine) != bytes.fromhex(str(jsonrpc.rpc("getblockhash", [latest]))):
                problems.append(f"末尾 {latest} のハッシュがノードと違う")
        top = start - 1 if latest is None else latest
        for table, col in (("thread", "thread_id"), ("thread_meta", "height"), ("post", "height"),
                           ("tip", "height"), ("profile", "height")):
            m = con.execute(f"SELECT MAX({col}) FROM {table}").fetchone()[0]
            if m is not None and int(m) > top:
                problems.append(f"{table} に末尾 {top} より上の行（{m}）")
        for tid, txindex, last_pos in con.execute("SELECT thread_id, txindex, last_pos FROM thread").fetchall():
            cands = [(int(tid) << 20) | int(txindex)]
            for table in ("post", "tip"):
                cands += [(int(h) << 20) | int(i) for h, i in con.execute(
                    f"SELECT height, txindex FROM {table} WHERE thread_id = ?", (tid,))]
            if int(last_pos) != max(cands):
                problems.append(f"thread {tid} の last_pos")
        return latest, problems
    finally:
        con.close()


class Killer:
    """強制終了 → 検査 → 記録。回数と結果は状態ファイルの marks に残す"""

    def __init__(self, d: Daemon, state: State, log: Path) -> None:
        self.d = d
        self.state = state
        self.log = log

    def count(self, kind: str) -> int:
        return self.state.marks.get(f"kills_{kind}", 0)

    def bump(self, key: str, n: int = 1) -> None:
        self.state.marks[key] = self.state.marks.get(key, 0) + n

    def kill_and_check(self, kind: str) -> tuple[Optional[int], int]:
        tip = block_count()
        self.d.kill()
        latest, problems = inspect(self.d.db, self.d.start)
        self.bump(f"kills_{kind}")
        if latest is None or latest < tip:
            self.bump(f"behind_{kind}")         # ノードの末尾より手前（処理の途中で止めた可能性がある）
        self.bump("kill_problems", len(problems))
        line = (f"{kind} #{self.count(kind)}  ノード {tip}  DBの末尾 {latest if latest is not None else '-'}  "
                f"{'問題なし' if not problems else '問題: ' + ' / '.join(problems)}")
        print(("  [FAIL] kill " if problems else "  kill ") + line, flush=True)
        with self.log.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
        self.state.save()
        return latest, tip


# ================================================================================
# 1. 追いつき中の強制終了
# ================================================================================

def wait_caught_up(d: Daemon, timeout: float = 1800) -> int:
    """indexer の DB がノードの末尾に追いつくまで待つ"""
    deadline = time.monotonic() + timeout
    last = ""
    while True:
        d.ensure_alive()
        latest, tip = db_latest(d.db), block_count()
        if latest is not None and latest >= tip:
            return latest
        if time.monotonic() > deadline:
            raise RuntimeError(f"indexer が追いつきません（DB {latest} / ノード {tip}）。ログ: {d.log}")
        msg = f"  待機: indexer の追いつき（DB {latest if latest is not None else '-'} / ノード {tip}）"
        if msg != last:
            print(msg, flush=True)
            last = msg
        time.sleep(1)


def measure_catchup(k: Killer) -> float:
    """空の DB から末尾に追いつくまでの時間（起動を含む、秒）。強制終了のタイミングの目安にする"""
    remove_db(k.d.db)
    t0 = time.monotonic()
    k.d.launch()
    wait_caught_up(k.d)
    elapsed = time.monotonic() - t0
    k.d.kill()
    remove_db(k.d.db)
    print(f"  空の DB から末尾まで {elapsed:.1f} 秒（起動を含む）", flush=True)
    return elapsed


def catchup(k: Killer, rng: random.Random) -> None:
    print(f"[1/{LAST_PHASE}] 追いつき中に強制終了 {CATCHUP_KILLS} 回（開始高 {k.d.start}）")
    if "catchup_ms" not in k.state.marks:
        k.state.marks["catchup_ms"] = int(measure_catchup(k) * 1000)
        k.state.save()
    full = k.state.marks["catchup_ms"] / 1000
    while k.count("catchup") < CATCHUP_KILLS:
        latest, tip = db_latest(k.d.db), block_count()
        done = 0 if latest is None else latest - k.d.start + 1
        left = max(tip - k.d.start + 1 - done, 1) / max(tip - k.d.start + 1, 1)
        # 残りの処理にかかりそうな時間の 10〜90% の時点で止める（ブロックの処理中に当たりやすくする）
        k.d.launch()
        time.sleep(max(0.2, rng.uniform(0.1, 0.9) * full * left))
        latest, tip = k.kill_and_check("catchup")
        remaining = tip - (k.d.start - 1 if latest is None else latest)
        if remaining <= max(1, (tip - k.d.start + 1) // 10) and k.count("catchup") < CATCHUP_KILLS:
            # 末尾の近くまで来た。ブロックの処理中に止めるため、DB を消して追いつき直す
            remove_db(k.d.db)
            k.bump("rounds")
            k.state.save()
            print("  末尾の近くまで来たので DB を消して追いつき直します", flush=True)


# ================================================================================
# 2. 常駐中の送信と強制終了
# ================================================================================

class Follower:
    """indexer を動かしたまま待つ。新しいブロックの何番目で強制終了するかを指定できる"""

    def __init__(self, k: Killer, rng: random.Random) -> None:
        self.k = k
        self.rng = rng
        self.tip = block_count()

    def left(self) -> int:
        return FOLLOW_KILLS - self.k.count("follow")

    def wait(self, done: Callable[[], bool], kill_at: Sequence[int], why: str) -> None:
        n_new = 0
        last = ""
        while True:
            self.k.d.ensure_alive()
            tip = block_count()
            if tip > self.tip:
                self.tip = tip
                n_new += 1
                if n_new in kill_at and self.left() > 0:
                    time.sleep(self.rng.uniform(0.2, 3.0))     # 処理の前・最中・後のどこかで止める
                    self.k.kill_and_check("follow")
                    self.k.d.launch()
            if done():
                return
            msg = f"  待機: {why}（高さ {tip}）"
            if msg != last:
                print(msg, flush=True)
                last = msg
            time.sleep(POLL)

    def confirmed(self, state: State, names: Sequence[str], kill_at: Sequence[int]) -> dict[str, Pos]:
        got: dict[str, Pos] = {}

        def done() -> bool:
            for n in names:
                if n not in got:
                    p = tx_pos(state.sent[n].txid)
                    if p is not None:
                        got[n] = p
            return len(got) == len(names)
        self.wait(done, kill_at, f"未承認 {len(names)} 件の承認")
        return got


def follow(k: Killer, state: State, rng: random.Random) -> None:
    s = Sender(state)
    k.d.launch()
    wait_caught_up(k.d)
    f = Follower(k, rng)

    if state.phase < 2:
        print(f"[2/{LAST_PHASE}] スレッドT4作成・プロフィール（常駐中）")
        s.send("l_create", YANG, m_thread_create(TITLE4, DESC4))
        s.send("l_prof_b", BOSSHI, m_profile([("name", "ぼっし")]))
        s.send("l_prof_r", RADEO, m_profile([("name", "らでお"), ("bio", "よろしく")]))
        p = f.confirmed(state, PHASES[0], kill_at=(1,))
        state.marks["T4"] = p["l_create"].height
        state.phase = 2
        state.save()
        print(f"  T4 = {state.marks['T4']}")
    T4 = state.marks["T4"]

    if state.phase < 3:
        f.wait(lambda: block_count() >= T4 + K - 1, kill_at=(2, 4),
               why=f"次のブロックから T4={T4} へのレスが有効")
        print(f"[3/{LAST_PHASE}] メタ・レス（常駐中）")
        s.send("l_meta", YANG, m_thread_meta(T4, [("description", DESC4_NEW)]))
        s.send("l_meta_bad", MOCHA, m_thread_meta(T4, [("description", "作成者ではない")]))
        for n, user in zip(POSTS[:3], (BOSSHI, MOCHA, RADEO)):
            s.send(n, user, m_post(T4, TEXTS[n]))
        f.confirmed(state, PHASES[1], kill_at=(1,))
        state.phase = 3
        state.save()

    if state.phase < 4:
        print(f"[4/{LAST_PHASE}] 投げ銭・プロフィールの削除・最後のレス（常駐中）")
        for n, (frm, to, amount, comment, target) in TIPS.items():
            s.send(n, frm, m_tip(T4, state.sent[target].short, comment), pay=[(to, amount)])
        s.send("l_prof_del", RADEO, m_profile([("bio", "")]))
        s.send("l_post4", BOSSHI, m_post(T4, TEXTS["l_post4"]))
        f.confirmed(state, PHASES[2], kill_at=(1,))
        state.phase = 4
        state.save()

    if state.phase < 5:
        if f.left() > 0:
            print(f"  残りの強制終了 {f.left()} 回を、次の新しいブロックで行います")
            f.wait(lambda: f.left() == 0, kill_at=range(1, FOLLOW_KILLS + 1), why="残りの強制終了")
        print(f"[5/{LAST_PHASE}] indexer の追いつきを待って止める")
        latest = wait_caught_up(k.d)
        k.d.kill()                              # 最後も強制終了（回数には数えない）
        latest_after, problems = inspect(k.d.db, k.d.start)
        k.bump("kill_problems", len(problems))
        state.marks["H"] = latest_after if latest_after is not None else latest
        state.marks["crashes"] = state.marks.get("crashes", 0) + k.d.crashes
        state.phase = 5
        state.save()
        print(f"  停止。DB の末尾 {state.marks['H']}")


def run(state: State, d: Daemon, kills_log: Path, rng: random.Random) -> None:
    k = Killer(d, state, kills_log)
    try:
        if state.phase < 1:
            catchup(k, rng)
            state.phase = 1
            state.save()
        follow(k, state, rng)
    finally:
        d.kill()
        if d.crashes and state.phase < LAST_PHASE:
            state.marks["crashes"] = state.marks.get("crashes", 0) + d.crashes
            state.save()


# ================================================================================
# 3. 検証
# ================================================================================

def compare(c: Checker, live: Path, ref: Path, start: int, H: int) -> None:
    fresh(ref)
    c.eq("一括同期: start..H の全ブロックを処理", sync_db(ref, start, H), H - start + 1)
    a, b = dump(live), dump(ref)
    same = c.ok("常駐（強制終了あり）の DB と一括同期の DB が全テーブル一致", a == b)
    if not same:
        for t in a:
            only_a = len(set(a[t]) - set(b[t]))
            only_b = len(set(b[t]) - set(a[t]))
            if only_a or only_b:
                print(f"       {t}: 常駐側だけ {only_a} 行 / 一括側だけ {only_b} 行")


def integrity(c: Checker, path: Path) -> None:
    con = sqlite3.connect(str(path))
    try:
        c.eq("integrity_check", str(con.execute("PRAGMA integrity_check").fetchone()[0]), "ok")
    finally:
        con.close()


def verify(state: State, live: Path) -> int:
    if state.phase < LAST_PHASE:
        print("run が最後まで済んでいません（live.py run で続きから再開できます）")
        return 2
    S = state.sent
    P: dict[str, Pos] = {}
    for n in (x for ph in PHASES for x in ph):
        p = tx_pos(S[n].txid)
        if p is None:
            print(f"未承認、または別の枝に入ったTxがあります: {n} {S[n].txid}")
            return 2
        P[n] = p
    start, H, T4 = state.start_height, state.marks["H"], state.marks["T4"]
    M = state.marks
    print(f"検証: 高さ {start}..{H}  T4={T4}  magic={MAGIC:#06x}  乱数の種 {M.get('seed', '-')}\n")
    c = Checker()

    # ---- 強制終了の記録 ----
    c.eq("強制終了の回数（追いつき中 / 常駐中）", (M.get("kills_catchup", 0), M.get("kills_follow", 0)),
         (CATCHUP_KILLS, FOLLOW_KILLS))
    c.info(f"追いつき中：ノードの末尾より手前で止めた {M.get('behind_catchup', 0)}/{CATCHUP_KILLS} 回、"
           f"DB を消して追いつき直した {M.get('rounds', 0)} 回"
           f"（空の DB から末尾まで {M.get('catchup_ms', 0) / 1000:.1f} 秒）")
    c.info(f"常駐中：ノードの末尾より手前で止めた {M.get('behind_follow', 0)}/{FOLLOW_KILLS} 回"
           "（新しいブロックを処理する前か最中）")
    c.eq("強制終了の直後の検査で問題なし（件数）", M.get("kill_problems", 0), 0)
    c.eq("indexer が予期せず終了しなかった（回数）", M.get("crashes", 0), 0)
    c.ok(f"DB の末尾 H={H} が送ったTxをすべて含む", H >= max(p.height for p in P.values()))

    # ---- 最終の DB ----
    integrity(c, live)
    check_consistency(c, live, start, H)
    compare(c, live, HERE / f"c2_gen{state.gen:02x}_live_ref.db", start, H)

    with Database(live, readonly=True) as db:
        t = db.get_thread(T4)
        c.ok("thread T4 が存在", t is not None)
        if t is not None:
            c.eq("thread T4: title / description（更新後）/ author = yang",
                 (t["title"], t["description"], bytes(t["author"])), (TITLE4, DESC4_NEW, YANG.script))
            last = max(P[n].pos for n in (*POSTS, *TIPS))
            c.eq("thread T4: last_pos = 最新のレス/チップ", t["last_pos"], last)
        c.eq("thread_meta T4: 作成者のメタだけ反映", {r["k"]: r["v"] for r in db.get_thread_meta(T4)},
             {"description": DESC4_NEW})
        want = sorted(POSTS, key=lambda n: P[n].pos)
        posts = db.get_posts(T4, limit=1000)
        c.eq("post T4: 取り込み順・レス番号・本文・author・fee",
             [(p["no"], bytes(p["txid"]), p["body"], bytes(p["author"]), p["fee"]) for p in posts],
             [(i, S[n].txid_bytes, TEXTS[n], USERS_BY_NAME[S[n].user].script, S[n].fee)
              for i, n in enumerate(want, start=1)])
        tips = tips_of(live, T4)
        c.eq("tip T4: author / target / amount / body / fee / target_stxid",
             [(bytes(x["txid"]), bytes(x["author"]), bytes(x["target"]), x["amount"], x["body"], x["fee"],
               bytes(x["target_stxid"]).hex()) for x in tips],
             [(S[n].txid_bytes, TIPS[n][0].script, TIPS[n][1].script, TIPS[n][2], TIPS[n][3], S[n].fee,
               S[TIPS[n][4]].txid[:8]) for n in sorted(TIPS, key=lambda n: P[n].pos)])
        c.eq("profile: 最新の値（radeo の bio は削除）",
             {u.name: {r["k"]: r["v"] for r in db.get_latest_profile(u.script)} for u in (BOSSHI, RADEO)},
             {"bosshi": {"name": "ぼっし"}, "radeo": {"name": "らでお", "bio": ""}})

    bad = {S[n].txid_bytes: n for n in INVALID}
    found = [cast(bytes, r[0]) for tb in ("thread", "thread_meta", "post", "tip", "profile")
             for r in query(live, f"SELECT txid FROM {tb}")]
    c.eq("無効なTxの行が残っていない", sorted({bad[x] for x in found if x in bad}), [])

    print(f"\n結果: PASS {c.passed} / FAIL {c.failed}   DB: {live.name}")
    return 1 if c.failed else 0


def check_now(state: State, live: Path) -> int:
    """手で動かした indexer を止めた後の検査（正常終了の確認用）"""
    H = db_latest(live)
    if H is None or not state.start_height:
        print(f"{live} に検査するブロックがありません")
        return 2
    print(f"検査: 高さ {state.start_height}..{H}（indexer を止めてから実行すること）\n")
    c = Checker()
    _, problems = inspect(live, state.start_height)
    c.eq("強制終了後と同じ検査で問題なし", problems, [])
    integrity(c, live)
    check_consistency(c, live, state.start_height, H)
    compare(c, live, HERE / f"c2_gen{state.gen:02x}_live_ref.db", state.start_height, H)
    print(f"\n結果: PASS {c.passed} / FAIL {c.failed}   DB: {live.name}")
    return 1 if c.failed else 0


USERS_BY_NAME = {u.name: u for u in (YANG, BOSSHI, MOCHA, RADEO)}


# ================================================================================

def default_start() -> Optional[int]:
    path = HERE / f"state_gen{TESTNET_GEN:02x}.json"
    if not path.exists():
        return None
    return int(json.loads(path.read_text(encoding="utf-8"))["start_height"]) or None


def status(state: State, kills_log: Path) -> None:
    M = state.marks
    print(f"状態: {state.path}  magic={MAGIC:#06x}  完了フェーズ {state.phase}/{LAST_PHASE}  "
          f"開始高 {state.start_height or '-'}  現在高 {block_count()}")
    print(f"  強制終了: 追いつき中 {M.get('kills_catchup', 0)}/{CATCHUP_KILLS}  常駐中 {M.get('kills_follow', 0)}/{FOLLOW_KILLS}  "
          f"問題 {M.get('kill_problems', 0)} 件  予期しない終了 {M.get('crashes', 0)} 回")
    for key in ("T4", "H", "seed"):
        if key in M:
            print(f"  {key} = {M[key]}")
    for i, names in enumerate(PHASES, start=2):
        print(f"[{i}]")
        for n in names:
            sent = state.sent.get(n)
            if sent is None:
                print(f"  {n:<11} 未送信")
                continue
            p = tx_pos(sent.txid)
            where = f"高さ {p.height} / txindex {p.txindex}" if p else "未承認"
            print(f"  {n:<11} {sent.txid}  {sent.user:<7} {where}")
    print(f"強制終了の記録: {kills_log}")


def main() -> int:
    ap = argparse.ArgumentParser(description="層C2 追加：常駐 indexer の強制終了と再起動")
    ap.add_argument("command", nargs="?", default="all", choices=("all", "run", "verify", "check", "status"))
    ap.add_argument("--yes", action="store_true", help="送信前の確認を省く")
    ap.add_argument("--from", dest="start", type=int, default=None, help="追いつきを始める高さ")
    ap.add_argument("--seed", type=int, default=None, help="強制終了のタイミングの乱数の種")
    ap.add_argument("--state", type=Path, default=HERE / f"state_live_gen{TESTNET_GEN:02x}.json")
    args = ap.parse_args()

    state = State.load(args.state)
    live = HERE / f"c2_gen{state.gen:02x}_live.db"
    kills_log = args.state.with_suffix(".kills.log")
    if args.command == "status":
        status(state, kills_log)
        return 0
    if args.command == "check":
        return check_now(state, live)

    if args.command in ("all", "run") and state.phase < LAST_PHASE:
        if not state.start_height:
            start = args.start or default_start()
            if start is None:
                print("追いつきを始める高さが分かりません（--from で指定してください）")
                return 2
            state.start_height = start
        if "seed" not in state.marks:
            state.marks["seed"] = args.seed if args.seed is not None else int(time.time())
        state.save()
        preflight()
        if not args.yes:
            print(f"\n開始高 {state.start_height} から indexer を常駐させ、強制終了を {CATCHUP_KILLS}+{FOLLOW_KILLS} 回挟みます。"
                  "送信するTxは12件、承認待ちを含めて20〜30分ほどかかります。")
            if input("続けますか [y/N]: ").strip().lower() != "y":
                print("中止しました")
                return 2
        print(f"乱数の種 {state.marks['seed']}  DB {live.name}  indexer のログ {state.path.with_suffix('.indexer.log').name}")
        rng = random.Random(state.marks["seed"] + state.marks.get("kills_catchup", 0) + state.marks.get("kills_follow", 0))
        d = Daemon(live, state.start_height, state.path.with_suffix(".indexer.log"))
        try:
            run(state, d, kills_log, rng)
        except KeyboardInterrupt:
            print("\n中断しました（indexer は止めました）。もう一度実行すると続きから再開します")
            return 2

    if args.command in ("all", "verify"):
        print()
        return verify(state, live)
    return 0


if __name__ == "__main__":
    sys.exit(main())
