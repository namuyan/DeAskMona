"""層D：D4 indexer の書き込み中・強制終了の直後に、WebAPI の読み取り専用の接続が読めるか（送信なし）

indexer（python indexer.py）と WebAPI（uvicorn）を別々のプロセスで、本番と同じく同じ DB に向けて動かす。
読み取りのスレッドが WebAPI を呼び続けている間に、indexer を強制終了しては再起動する。

  1. 追いつき中：空の DB から末尾まで追いつく時間を測り、以後は残りの処理にかかりそうな時間の 10〜90% の時点で
     強制終了を 10 回。末尾の近くまで来たら DB を消して追いつき直す（ブロックの処理中に止めるため）
  2. 常駐中：新しいブロックが来た 0.2〜3 秒後に強制終了を 3 回
  3. 末尾に追いついたところで止め、同じ高さまで一括で同期した DB に向けた WebAPI と、応答を比べる

  強制終了のたびに、indexer を再起動する前（-wal が書きかけのまま残っている状態）で、WebAPI を 20 回呼ぶ。

確かめること
  * 強制終了の直後も、書き込み中も、WebAPI が 500 や接続断にならない（503 は DB が無い・空のときだけ）
  * /info の height が、DB を消すまでの間に下がらない（コミット前の書きかけを読まない）。
    DB が空のあいだ /info の height は null なので、それは数えない
  * DB を消すとき、WebAPI が DB のファイルを開いたままになっていない（Windows では開いているファイルを消せない）。
    消せなければ FAIL として記録し、WebAPI を起動し直してから消して続ける
  * 最後の DB の応答が、一括同期した DB の応答と一致する。/info のノードに関わる値（node・behind・sync）は、
    2つの WebAPI がノードに問い合わせた時刻で変わり得るので除いて比べる
"""
from __future__ import annotations

import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import requests

from dlib import (BOSSHI, GEN, HERE, ROOT, ApiServer, Checker, Resp, arr, block_count, c2_start_height,
                  db_latest, fresh, kill_tree, new_session, num, obj, preflight, remove_db, start_height,
                  sync_db, tail, text)

LIVE_DB = HERE / f"d_{GEN}_live.db"
REF_DB = HERE / f"d_{GEN}_live_ref.db"
LOG_IDX = HERE / f"d4_{GEN}.indexer.log"
LOG_API = HERE / f"d4_{GEN}.api.log"
LOG_REF = HERE / f"d4_{GEN}.api_ref.log"
CATCHUP_KILLS = 10
FOLLOW_KILLS = 3
PROBES = 20
NODE_KEYS = ("node", "behind", "sync")      # /info のうち、ノードに問い合わせた時刻で変わり得る値


class Daemon:
    """python indexer.py を別プロセスで起動・強制終了する"""

    def __init__(self, db: Path, start: int) -> None:
        self.db = db
        self.start = start
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self.crashes = 0

    def launch(self) -> None:
        env = dict(os.environ, BBS_DB=str(self.db), BBS_START_HEIGHT=str(self.start),
                   BBS_POLL_INTERVAL="2", BBS_CONFIRMATIONS="0", LOG_LEVEL="INFO")
        with LOG_IDX.open("ab") as f:
            f.write(f"---- launch {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode())
            f.flush()
            self.proc = subprocess.Popen([sys.executable, str(ROOT / "indexer.py")], cwd=str(ROOT),
                                         env=env, stdout=f, stderr=subprocess.STDOUT)

    def kill(self) -> None:
        if self.proc is not None:
            kill_tree(self.proc)
        self.proc = None

    def ensure_alive(self) -> None:
        if self.proc is not None and self.proc.poll() is not None:
            self.crashes += 1
            print(f"  [FAIL] indexer が予期せず終了しました（終了コード {self.proc.returncode}）:\n{tail(LOG_IDX)}")
            self.proc = None
            self.launch()


def endpoints(T: Optional[int]) -> list[tuple[str, dict[str, object]]]:
    eps: list[tuple[str, dict[str, object]]] = [
        ("/info", {}), ("/threads", {"limit": 100}),
        (f"/user/{BOSSHI.addr}", {}), (f"/user/{BOSSHI.addr}/tips", {"limit": 100})]
    if T is not None:
        eps += [(f"/thread/{T}", {}), (f"/thread/{T}/posts", {"limit": 1000})]
    return eps


class Reader(threading.Thread):
    """WebAPI を呼び続ける。DB を消すあいだは pause で止める"""

    def __init__(self, api: ApiServer, eps: list[tuple[str, dict[str, object]]]) -> None:
        super().__init__(daemon=True)
        self.api = api
        self.eps = eps
        self.http = new_session()
        self.stop_ev = threading.Event()
        self.running = threading.Event()
        self.running.set()
        self.idle = threading.Event()
        self.round = 0                              # DB を消すたびに増やす
        self.lock = threading.Lock()
        self.counts: dict[int, int] = {}            # status → 回数（-1 は接続断）
        self.bad: list[str] = []                    # 500 系・接続断
        self.unavailable: list[str] = []            # 503
        self.heights: list[tuple[int, int]] = []    # (round, /info の height)
        self.held: list[str] = []                   # DB を消せなかった（WebAPI がファイルを開いたまま）

    def pause(self) -> None:
        self.running.clear()
        self.idle.wait(timeout=60)

    def resume(self, new_round: bool) -> None:
        if new_round:
            self.round += 1
        self.running.set()

    def run(self) -> None:
        while not self.stop_ev.is_set():
            if not self.running.is_set():
                self.idle.set()
                self.running.wait(timeout=0.5)
                continue
            self.idle.clear()
            for path, params in self.eps:
                if not self.running.is_set():
                    break
                record(self, path, params, self.http, "読み取り中")


def call(api: ApiServer, path: str, params: dict[str, object],
         http: requests.Session) -> tuple[int, str, Optional[Resp]]:
    try:
        r = api.get(path, params, session=http, timeout=15)
        return r.status, r.detail if r.status >= 400 else "", r
    except (requests.RequestException, ValueError) as e:     # 接続断・タイムアウト・壊れた応答
        return -1, f"{type(e).__name__}: {e}", None


def record(reader: Reader, path: str, params: dict[str, object], http: requests.Session, when: str) -> None:
    status, detail, r = call(reader.api, path, params, http)
    with reader.lock:
        reader.counts[status] = reader.counts.get(status, 0) + 1
        line = f"{when} round {reader.round} {path}: {status} {detail}"
        if status == -1 or (status >= 500 and status != 503):
            reader.bad.append(line)
        elif status == 503:
            reader.unavailable.append(line)
        # height の単調性は、順に1件ずつ呼ぶ読み取りのスレッドの応答だけで見る（DB が空なら height は null）
        if path == "/info" and r is not None and status == 200 and http is reader.http:
            h = r.json().get("height")
            if h is not None:
                reader.heights.append((reader.round, num(h)))


def probe(reader: Reader, label: str) -> None:
    """indexer を止めた直後（再起動する前）に WebAPI を呼ぶ"""
    http = new_session()
    for i in range(PROBES):
        path, params = reader.eps[i % len(reader.eps)]
        record(reader, path, params, http, f"強制終了の直後（{label}）")


def wait_caught_up(d: Daemon, timeout: float = 1800) -> int:
    deadline = time.monotonic() + timeout
    while True:
        d.ensure_alive()
        latest, tip = db_latest(d.db), block_count()
        if latest is not None and latest >= tip:
            return latest
        if time.monotonic() > deadline:
            raise RuntimeError(f"indexer が追いつきません（DB {latest} / ノード {tip}）")
        time.sleep(1)


def reset_db(reader: Reader, d: Daemon) -> None:
    """DB を消して追いつき直す。indexer は止めてあり、読み取りも止めるので、消せなければ WebAPI がファイルを
    開いたままになっている（FAIL として記録する）。そのときは WebAPI を起動し直してから消し、試験は続ける"""
    reader.pause()
    try:
        remove_db(d.db, timeout=10)
    except RuntimeError:
        reader.held.append(f"round {reader.round}")
        print("  [FAIL] DB を消せません（WebAPI がファイルを開いたまま）。WebAPI を起動し直してから消します", flush=True)
        reader.api.stop()
        remove_db(d.db)
        reader.api.start()
    reader.resume(new_round=True)


def catchup(d: Daemon, reader: Reader, rng: random.Random) -> None:
    print(f"[1/3] 追いつき中に強制終了 {CATCHUP_KILLS} 回（開始高 {d.start}）")
    reset_db(reader, d)
    t0 = time.monotonic()
    d.launch()
    wait_caught_up(d)
    full = time.monotonic() - t0
    d.kill()
    print(f"  空の DB から末尾まで {full:.1f} 秒（起動を含む）", flush=True)
    reset_db(reader, d)
    kills = 0
    while kills < CATCHUP_KILLS:
        latest, tip = db_latest(d.db), block_count()
        total = max(tip - d.start + 1, 1)
        done = 0 if latest is None else latest - d.start + 1
        d.launch()
        time.sleep(max(0.2, rng.uniform(0.1, 0.9) * full * max(total - done, 1) / total))
        d.kill()
        kills += 1
        after = db_latest(d.db)
        print(f"  kill 追いつき #{kills}  ノード {tip}  DB の末尾 {after if after is not None else '-'}", flush=True)
        probe(reader, f"追いつき #{kills}")
        remaining = tip - (d.start - 1 if after is None else after)
        if remaining <= max(1, total // 10) and kills < CATCHUP_KILLS:
            reset_db(reader, d)
            print("  末尾の近くまで来たので DB を消して追いつき直します", flush=True)


def follow(d: Daemon, reader: Reader, rng: random.Random) -> int:
    print(f"[2/3] 常駐中に、新しいブロックの直後に強制終了 {FOLLOW_KILLS} 回（1ブロック約1.5分）")
    d.launch()
    wait_caught_up(d)
    kills = 0
    tip = block_count()
    while kills < FOLLOW_KILLS:
        d.ensure_alive()
        now = block_count()
        if now > tip:
            tip = now
            time.sleep(rng.uniform(0.2, 3.0))
            d.kill()
            kills += 1
            after = db_latest(d.db)
            print(f"  kill 常駐 #{kills}  ノード {tip}  DB の末尾 {after if after is not None else '-'}", flush=True)
            probe(reader, f"常駐 #{kills}")
            d.launch()
        time.sleep(2)
    print("[3/3] 追いつきを待って止める")
    latest = wait_caught_up(d)
    d.kill()
    probe(reader, "最後")
    return db_latest(d.db) or latest


def comparable(path: str, body: object) -> object:
    """/info はノードに関わる値を除く（2つの WebAPI がノードに問い合わせた時刻で変わり得るため）"""
    if path == "/info" and isinstance(body, dict):
        return {k: v for k, v in body.items() if k not in NODE_KEYS}
    return body


def compare(c: Checker, live: ApiServer, ref: ApiServer) -> None:
    paths: list[tuple[str, dict[str, object]]] = [("/info", {}), ("/threads", {"limit": 100})]
    threads = [obj(t) for t in arr(ref.get("/threads", {"limit": 100}).json()["threads"])]
    authors: set[str] = set()
    for t in threads:
        tid = num(t["thread_id"])
        paths += [(f"/thread/{tid}", {}), (f"/thread/{tid}/posts", {"limit": 1000})]
        for p in arr(ref.get(f"/thread/{tid}/posts", {"limit": 1000}).json()["posts"]):
            authors.add(text(obj(p)["author"]))
    for a in sorted(authors):
        paths += [(f"/user/{a}", {}), (f"/user/{a}/tips", {"limit": 100})]
    diff = []
    for path, params in paths:
        got, want = live.get(path, params), ref.get(path, params)
        if (got.status, comparable(path, got.body)) != (want.status, comparable(path, want.body)):
            diff.append(f"{path} {params}: 常駐 {got.status} / 一括 {want.status}")
    c.eq(f"常駐（強制終了あり）の DB と一括同期の DB で、WebAPI の応答が一致（{len(paths)} 件。"
         f"/info の {'・'.join(NODE_KEYS)} は除く）", diff, [])


def run(from_height: Optional[int], seed: Optional[int], yes: bool) -> int:
    start = start_height(from_height)
    T: Optional[int] = None
    s = c2_start_height()
    if s is not None:
        from dlib import C2_DIR, load_json
        c2 = load_json(C2_DIR / f"state_{GEN}.json")
        T = num(obj(c2["marks"])["T"]) if c2 is not None and "T" in obj(c2["marks"]) else None
    seed = seed if seed is not None else int(time.time())
    rng = random.Random(seed)
    preflight()
    if not yes:
        print(f"\n開始高 {start} から indexer を常駐させ、強制終了を {CATCHUP_KILLS}+{FOLLOW_KILLS} 回挟みながら "
              "WebAPI を読み続けます。Tx は送りません。10〜15分ほどかかります。")
        if input("続けますか [y/N]: ").strip().lower() != "y":
            print("中止しました")
            return 2
    print(f"乱数の種 {seed}  DB {LIVE_DB.name}  ログ {LOG_IDX.name} / {LOG_API.name}\n")
    c = Checker()
    d = Daemon(LIVE_DB, start)
    remove_db(LIVE_DB)
    with ApiServer(LIVE_DB, LOG_API) as api:
        reader = Reader(api, endpoints(T))
        reader.start()
        try:
            catchup(d, reader, rng)
            H = follow(d, reader, rng)
        except KeyboardInterrupt:
            print("\n中断しました（indexer は止めました）")
            return 2
        finally:
            d.kill()
            reader.stop_ev.set()
            reader.running.set()
            reader.join(timeout=30)

        c.section("WebAPI の応答（読み取りのスレッドと、強制終了の直後）")
        c.info("応答の内訳: " + ", ".join(f"{k if k != -1 else '接続断'}: {v} 回" for k, v in sorted(reader.counts.items())))
        c.eq("500 系・接続断が無い", reader.bad[:20], [])
        unavailable = [u for u in reader.unavailable if "DB を開けません" not in u and "1ブロックも" not in u]
        c.eq("503 は DB が無い・空のとき（DB を開けません / 1ブロックも処理していません）だけ", unavailable[:20], [])
        c.info(f"503 の回数: {len(reader.unavailable)}（DB を消して追いつき直す間に出る）")
        drops = [(r1, h1, h2) for (r1, h1), (r2, h2) in zip(reader.heights, reader.heights[1:]) if r1 == r2 and h2 < h1]
        c.eq("/info の height が、DB を消すまでの間に下がらない", drops[:10], [])
        c.eq("DB を消すとき、WebAPI が DB のファイルを開いたままになっていない", reader.held, [])
        c.eq("indexer が予期せず終了しなかった（回数）", d.crashes, 0)

        c.section("一括同期した DB との比較")
        fresh(REF_DB)
        n = sync_db(REF_DB, start, H)
        c.eq(f"一括同期: {start}..{H} の全ブロックを処理", n, H - start + 1)
        with ApiServer(REF_DB, LOG_REF) as ref:
            compare(c, api, ref)
    return c.summary("D4")
