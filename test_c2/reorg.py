"""層C2 追加テスト：手元のノードで reorg を起こし、indexer の巻き戻しを確かめる

run_c2.py が送ったTxの入ったブロックを、ローカルの monacoind で invalidateblock して
ノードの末尾を下げ、その状態で indexer を回す。invalidateblock はこのノードだけの判断なので、
テストネット全体には影響しない。

切る高さ X ごとに：
  1. reorg 前のDB（start..H0 を同期したもの）をコピーして使う
  2. invalidateblock(X) → ノードの末尾が X-1 に下がる（X 以降のTxが mempool に戻るかはノードしだい。判定には使わない）
  3. indexer.sync() → 巻き戻し。新しいDBで同じ高さまで同期したものと全テーブル一致すること
  4. reconsiderblock(X) → 元のチェーンに戻る
  5. indexer.sync() → X..H0 を処理し直し、reorg 前のDBと全テーブル一致すること

H0 は開始時のノードの高さ。途中で新しいブロックが来ても結果が揃うよう、indexer には H0 までしか見せない。

  python test_c2/reorg.py               C2のTxが入ったブロックと開始高のすべてで実行
  python test_c2/reorg.py --at 2973375  指定した高さだけ（複数可）
  python test_c2/reorg.py restore       中断して invalidate したままのブロックを戻す

  --yes        実行前の確認を省く
  --state PATH 状態ファイル（既定 test_c2/state_gen<XX>.json）

終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず実行できない
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Callable, Optional

# c2lib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
from c2lib import HERE, MAGIC, TESTNET_GEN, Pos, Sent, State, block_count, tx_pos
import jsonrpc
from verify import TABLES, Checker, Dump, check_consistency, dump, fresh, query, sync_db

WAIT_TIMEOUT = 1800     # invalidate / reconsider の反映を待つ上限（秒）


# ================================================================================
# ノードの操作
# ================================================================================

def node(method: str, params: Optional[list[object]] = None, timeout: float = WAIT_TIMEOUT):
    """ノードの RPC（wallet ではない）。深い invalidateblock は時間がかかるのでタイムアウトを長くとる"""
    payload = {"jsonrpc": "1.0", "id": "c2-reorg", "method": method, "params": params or []}
    with jsonrpc.lock:
        result = jsonrpc.session.post(jsonrpc.RPC_URL, json=payload, timeout=timeout).json()
    if result["error"] is not None:
        raise RuntimeError(f"{method}: {result['error']}")
    return result["result"]


def active_hash(height: int) -> Optional[str]:
    """いまのチェーンで高さ height にあるブロックのハッシュ（末尾より上なら None）"""
    if block_count() < height:
        return None
    return str(node("getblockhash", [height]))


def wait_until(cond: Callable[[], bool], what: str) -> None:
    end = time.monotonic() + WAIT_TIMEOUT
    while not cond():
        if time.monotonic() > end:
            raise RuntimeError(f"{what}: {WAIT_TIMEOUT} 秒待っても終わりません")
        time.sleep(1)


def invalidate(pending: Path, height: int, blockhash: str, tip: int) -> None:
    # 先に記録する（途中で落ちても restore で戻せるように）
    pending.write_text(json.dumps({"height": height, "blockhash": blockhash, "tip": tip}),
                       encoding="utf-8")
    print(f"  invalidateblock {blockhash}", flush=True)
    node("invalidateblock", [blockhash])
    wait_until(lambda: active_hash(height) != blockhash, "invalidateblock の反映")


def reconsider(pending: Path, height: int, blockhash: str, tip: int) -> None:
    print(f"  reconsiderblock {blockhash}", flush=True)
    node("reconsiderblock", [blockhash])
    wait_until(lambda: block_count() >= tip and active_hash(height) == blockhash,
               "reconsiderblock の反映")
    pending.unlink(missing_ok=True)


def restore_pending(pending: Path) -> bool:
    """前回の中断で invalidate したままのブロックがあれば戻す"""
    if not pending.exists():
        return False
    d = json.loads(pending.read_text(encoding="utf-8"))
    print(f"前回 invalidate したままのブロックを戻します: 高さ {d['height']}  {d['blockhash']}")
    reconsider(pending, int(d["height"]), str(d["blockhash"]), int(d["tip"]))
    print("  戻しました")
    return True


# ================================================================================
# DB
# ================================================================================

def copy_db(src: Path, dst: Path) -> None:
    fresh(dst)
    s, d = sqlite3.connect(str(src)), sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def diff_tables(a: Dump, b: Dump) -> list[str]:
    return [t for t in TABLES if a.get(t) != b.get(t)]


def names_in(path: Path, sent: dict[str, Sent]) -> set[str]:
    """DB のどこかのテーブルに行が残っている C2 のTx（名前）"""
    con = sqlite3.connect(str(path))
    try:
        txids = {bytes(r[0]) for t in TABLES[1:] for r in con.execute(f"SELECT txid FROM {t}")}
    finally:
        con.close()
    return {n for n, s in sent.items() if s.txid_bytes in txids}


def positions(state: State) -> Optional[dict[str, Pos]]:
    P: dict[str, Pos] = {}
    for name, s in state.sent.items():
        p = tx_pos(s.txid)
        if p is None:
            print(f"未承認、または別の枝に入ったTxがあります: {name} {s.txid}")
            return None
        P[name] = p
    return P


# ================================================================================
# 検証
# ================================================================================

class Run:
    def __init__(self, state: State, P: dict[str, Pos], H0: int, pending: Path) -> None:
        self.state = state
        self.P = P
        self.H0 = H0
        self.pending = pending
        self.start = state.start_height
        self.c = Checker()
        gen = f"{state.gen:02x}"
        self.full = HERE / f"c2_gen{gen}_reorg_full.db"   # reorg 前（start..H0）
        self.work = HERE / f"c2_gen{gen}_reorg.db"        # reorg を起こす側
        self.ref = HERE / f"c2_gen{gen}_reorg_ref.db"     # 巻き戻し後の比較相手
        self.full_dump: Dump = {}
        self.in_full: set[str] = set()

    def prepare(self) -> None:
        c, start, H0 = self.c, self.start, self.H0
        print(f"準備: 高さ {start}..{H0} を新しいDBに同期")
        fresh(self.full)
        c.eq("準備: start..H0 の全ブロックを処理", sync_db(self.full, start, H0), H0 - start + 1)
        check_consistency(c, self.full, start, H0)
        self.full_dump = dump(self.full)
        self.in_full = names_in(self.full, self.state.sent)

    def cycle(self, x: int) -> None:
        c, start, H0, P, S = self.c, self.start, self.H0, self.P, self.state.sent
        at_x = sorted((n for n, p in P.items() if p.height == x), key=lambda n: P[n].pos)
        gone = {n for n, p in P.items() if p.height >= x}
        print(f"\n=== 高さ {x} を invalidateblock（深さ {H0 - x + 1}） ===")
        print(f"  このブロックのC2のTx: {', '.join(at_x) or 'なし'}／X 以降のC2のTx {len(gone)} 件")

        copy_db(self.full, self.work)
        blockhash = str(node("getblockhash", [x]))
        try:
            # 失敗しても finally で必ず reconsiderblock する（invalidate していないブロックでも害はない）
            invalidate(self.pending, x, blockhash, H0)
            now = block_count()
            c.eq(f"[{x}] ノードの末尾が X-1 に下がった", now, x - 1)
            eff = min(now, H0)      # indexer から見える末尾

            n = sync_db(self.work, start, H0)
            c.eq(f"[{x}] 巻き戻し後の同期: 新しいブロックは処理しない", n, max(0, eff - (x - 1)))
            tip_row = query(self.work, "SELECT MAX(height) FROM block")[0][0]
            c.eq(f"[{x}] DBの末尾", tip_row, eff if eff >= start else None)
            check_consistency(c, self.work, start, eff)

            fresh(self.ref)
            sync_db(self.ref, start, H0)
            c.eq(f"[{x}] 新しいDBで同じ高さまで同期したものと全テーブル一致",
                 diff_tables(dump(self.work), dump(self.ref)), [])
            c.eq(f"[{x}] 高さ X 以降のC2のTxは消え、それより前は残る",
                 sorted(names_in(self.work, S)), sorted(self.in_full - gone))

            mempool = {str(t) for t in node("getrawmempool")}
            back = sum(1 for g in gone if S[g].txid in mempool)
            c.info(f"[{x}] mempool に戻ったC2のTx {back}/{len(gone)} 件（判定には使わない。indexer は mempool を読まない）")
        finally:
            reconsider(self.pending, x, blockhash, H0)

        n = sync_db(self.work, start, H0)
        c.eq(f"[{x}] 元に戻した後の同期: X..H0 を処理", n, H0 - x + 1)
        c.eq(f"[{x}] reorg 前のDBと全テーブル一致", diff_tables(dump(self.work), self.full_dump), [])


def main() -> int:
    ap = argparse.ArgumentParser(description="層C2 追加：ローカルノードの reorg で indexer の巻き戻しを確かめる")
    ap.add_argument("command", nargs="?", default="run", choices=("run", "restore"))
    ap.add_argument("--at", type=int, nargs="+", metavar="HEIGHT", help="invalidate する高さ")
    ap.add_argument("--yes", action="store_true", help="実行前の確認を省く")
    ap.add_argument("--state", type=Path, default=HERE / f"state_gen{TESTNET_GEN:02x}.json")
    args = ap.parse_args()

    info = node("getblockchaininfo")
    if info.get("chain") != "test":
        print(f"接続先がテストネットではありません: chain={info.get('chain')}")
        return 2
    pending = HERE / f"reorg_pending_gen{TESTNET_GEN:02x}.json"
    restored = restore_pending(pending)
    if args.command == "restore":
        if not restored:
            print("戻すブロックはありません")
        return 0

    state = State.load(args.state)
    if state.phase < 4:
        print("C2の送信が最後まで済んでいません（先に run_c2.py を完了させてください）")
        return 2
    P = positions(state)
    if P is None:
        return 2

    start, H0 = state.start_height, block_count()
    cuts = sorted(set(args.at) if args.at else {p.height for p in P.values()} | {start},
                  reverse=True)         # 浅い方から
    out = [x for x in cuts if not start <= x <= H0]
    if out:
        print(f"高さは {start}..{H0} の範囲で指定してください: {out}")
        return 2

    print(f"monacoind: chain=test  height={H0}  magic={MAGIC:#06x}  C2の開始高 {start}")
    print(f"invalidate する高さ: {', '.join(map(str, cuts))}（最大の深さ {H0 - cuts[-1] + 1} ブロック）")
    if not args.yes:
        print("\n手元の monacoind で invalidateblock / reconsiderblock を繰り返します。"
              "\n実行中はノードの末尾が一時的に下がります（テストネット全体には影響しません）。"
              "\nrun_c2.py や wallet の操作など、同じノードを使う作業は止めておいてください。")
        if input("続けますか [y/N]: ").strip().lower() != "y":
            print("中止しました")
            return 2

    r = Run(state, P, H0, pending)
    try:
        r.prepare()
        for x in cuts:
            r.cycle(x)
    except KeyboardInterrupt:
        if pending.exists():
            print("\n中断しました。ノードが invalidate したままです。`python test_c2/reorg.py restore` で戻してください")
        else:
            print("\n中断しました（ノードは元のチェーンに戻っています）")
        return 2

    print(f"\n結果: PASS {r.c.passed} / FAIL {r.c.failed}")
    return 1 if r.c.failed else 0


if __name__ == "__main__":
    sys.exit(main())