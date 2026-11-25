"""実チェーン走査テスト：メインネットの全ブロックを本物の indexer に読ませる耐久試験

メインネットにはまだ掲示板のTxが無いので、magic 0xDEDE で全範囲を読んだときの期待値は
「掲示板のテーブルに1行も入らない」。次を確かめる。

  * 例外で止まらずに from..to を処理しきる（知らない形のTxでパーサーが落ちない）
  * thread / thread_meta / post / tip / profile が空のまま（誤検出がない）
  * 統計：候補Tx（vout 0 が OP_RETURN / 1-of-N multisig の形）の数、magic が一致した数など
  * 処理速度（ブロック/秒）。本番の初回同期の所要時間の見積もりに使う

DB（scan_main.db）と統計（scan_main.json）はブロックごとに揃えて残すので、
Ctrl+C や回線断で止めても、もう一度実行すれば続きから再開する。

  python test_scan/scan.py                    ジェネシスから（ノードの末尾 - 10）まで
  python test_scan/scan.py --to 1000000       1000000 まで（あとで --to を伸ばして続きを読める）
  python test_scan/scan.py --from 1500000     1500000 から（新しいDBのときだけ。確認用）
  python test_scan/scan.py report             統計の表示だけ（ノードに接続しない）
  python test_scan/scan.py --reset            DBと統計を消して最初から

環境変数
  BBS_NETWORK=main（必須。いまはメインネットだけに対応）
  RPC_USER / RPC_PASSWORD / RPC_PORT など   jsonrpc.py と同じ

終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず実行できない・中断
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import struct
import sys
import time
import traceback
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

if os.environ.get("BBS_NETWORK") != "main":
    sys.exit("BBS_NETWORK=main を設定してください（このテストはいまメインネット専用です）")
sys.path.insert(0, str(ROOT))

import requests                                                 # noqa: E402

import indexer                                                  # noqa: E402
import jsonrpc                                                  # noqa: E402
from address import Container                                   # noqa: E402
from database import Database                                   # noqa: E402
from indexer import Indexer                                     # noqa: E402
from network import get_network                                # noqa: E402
from protocol import (HEADER_SIZE, PROTO_VER, MessageType, PrevoutResolver,  # noqa: E402
                      Protocol, TxContext, make_magic, read_data_stream)

MAGIC = make_magic(get_network())
SAFE_DEPTH = 10             # 既定の --to はノードの末尾からこれだけ手前（末尾付近の reorg を避ける）
SAVE_INTERVAL = 30.0        # 統計の保存と進捗表示の間隔（秒）
MAX_HITS = 1000             # 記録する magic 一致Txの上限（件数は別に数える）
MAX_RETRY = 5               # 接続エラーの連続リトライ回数
RETRY_WAIT = 30             # 接続エラー後の待ち（秒）
BBS_TABLES = ("thread", "thread_meta", "post", "tip", "profile")

Hit = dict[str, object]


# ================================================================================
# 統計（DB と同じ高さまでを数えたもの）
# ================================================================================

@dataclass
class Report:
    path: Path
    start: int                                  # 読み始めた高さ（--from）
    height: int                                 # 統計に入っている最後の高さ（start - 1 なら未処理）
    counts: Counter[str] = field(default_factory=Counter)
    hits: list[Hit] = field(default_factory=list)
    elapsed: float = 0.0                        # 処理にかかった時間の累計（秒）
    error: Optional[dict[str, object]] = None   # 最後に止まった原因

    @classmethod
    def load(cls, path: Path) -> Optional[Report]:
        if not path.exists():
            return None
        d = json.loads(path.read_text(encoding="utf-8"))
        hits: list[Hit] = list(d.get("hits", []))
        return cls(path, int(d["start"]), int(d["height"]),
                   Counter({str(k): int(v) for k, v in d["counts"].items()}),
                   hits, float(d.get("elapsed", 0.0)), d.get("error"))

    def save(self) -> None:
        data = {"magic": f"{MAGIC:#06x}", "start": self.start, "height": self.height,
                "counts": dict(sorted(self.counts.items())), "hits": self.hits,
                "elapsed": round(self.elapsed, 1), "error": self.error}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)


# ================================================================================
# 数えるための Protocol / Indexer（判定そのものは本物に任せる）
# ================================================================================

def head_bytes(outputs: list[tuple[bytes, int]]) -> bytes:
    """vout 0 から続くデータ出力の先頭（Header の6バイト分まで）。magic の偶然一致を数えるため"""
    buf = b""
    for i, (script, _) in enumerate(outputs):
        try:
            c = Container(script)
            data = c.decode_inner_data()
        except ValueError:
            break
        if c.kind == "opreturn" and i > 0:
            break
        buf += data
        if len(buf) >= HEADER_SIZE:
            break
    return buf


class ScanProtocol(Protocol):
    """process_tx の前後で数える。1ブロック分を貯めて、コミットされたら Report に足す"""

    def __init__(self, db: Database, magic: int) -> None:
        super().__init__(db, magic)
        self.block_counts: Counter[str] = Counter()
        self.block_hits: list[Hit] = []

    def begin_block(self) -> None:
        self.block_counts = Counter()
        self.block_hits = []

    def process_tx(self, ctx: TxContext) -> Optional[MessageType]:
        n = self.block_counts
        first = ctx.outputs[0][0]
        n["candidates"] += 1
        n["candidates_opreturn" if first[0] == 0x6A else "candidates_op1"] += 1

        head = head_bytes(ctx.outputs)
        hit = False
        if len(head) >= 2:
            n["data_output"] += 1
            magic = int.from_bytes(head[:2], "big")
            if magic >> 8 == MAGIC >> 8:
                n["magic_prefix"] += 1          # 先頭1バイトだけ一致（0xDE??）
            hit = magic == self.magic
            if hit:
                n["magic_hit"] += 1

        result = super().process_tx(ctx)

        if hit:
            self.block_hits.append(self._describe(ctx, head, result))
        if result is not None:
            n["applied"] += 1
            n[f"applied_{result.name}"] += 1
        return result

    def _describe(self, ctx: TxContext, head: bytes, result: Optional[MessageType]) -> Hit:
        """magic が一致したTxが、どこで弾かれたか（または反映されたか）"""
        stream = read_data_stream([s for s, _ in ctx.outputs], self.magic)
        if len(head) >= HEADER_SIZE:
            _, mtype, ver, size = struct.unpack(">HBBH", head[:HEADER_SIZE])
            header = f"type={mtype:#04x} ver={ver} size={size}"
        else:
            header = f"head={head.hex()}"
        if result is not None:
            why = f"反映された（{result.name}）"
        elif stream is None:
            why = "データストリームとして無効（出力の形 / body_size / 余り）"
        elif stream[0].proto_ver != PROTO_VER:
            why = f"proto_ver={stream[0].proto_ver}"
        else:
            try:
                why = f"本文の検証で無効（{MessageType(stream[0].message_type).name}）"
            except ValueError:
                why = f"未知の message_type {stream[0].message_type:#04x}"
        return {"height": ctx.height, "txindex": ctx.txindex, "txid": ctx.txid.hex(),
                "header": header, "result": why}


class ScanIndexer(Indexer):
    """1ブロック処理するごとに統計を足し、ときどき保存と進捗表示をする"""

    building: Optional[tuple[int, int, str]] = None     # 解釈中のTx（例外の報告用）

    def __init__(self, db: Database, protocol: ScanProtocol, report: Report, to: int) -> None:
        super().__init__(db, protocol, start_height=report.start)
        self.scan = protocol
        self.report = report
        self.to = to
        self.t_last = time.monotonic()          # 前回の保存
        self.h_last = report.height
        ScanIndexer.building = None

    @staticmethod
    def _build_context(height: int, txindex: int, tx: dict, timestamp: int,
                       resolver: PrevoutResolver) -> Optional[TxContext]:
        ScanIndexer.building = (height, txindex, str(tx.get("txid")))
        return Indexer._build_context(height, txindex, tx, timestamp, resolver)

    def _process_block(self, height: int, blockhash: str, block: dict) -> None:
        self.scan.begin_block()
        super()._process_block(height, blockhash, block)
        # ここまで来たらブロックはコミット済み。統計を同じ高さまで進める
        r = self.report
        r.height = height
        r.counts["blocks"] += 1
        r.counts["txs"] += len(block["tx"])
        r.counts.update(self.scan.block_counts)
        room = MAX_HITS - len(r.hits)
        if room > 0:
            r.hits.extend(self.scan.block_hits[:room])
        now = time.monotonic()
        if now - self.t_last >= SAVE_INTERVAL or height >= self.to:
            self.checkpoint(now)

    def checkpoint(self, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        r = self.report
        r.elapsed += now - self.t_last
        r.save()
        done = r.height - self.h_last
        if done <= 0:
            self.t_last = now
            return
        rate = done / (now - self.t_last) if now > self.t_last else 0.0
        left = self.to - r.height
        eta = f"{left / rate / 3600:.1f} 時間" if rate > 0 else "-"
        span = max(1, self.to - r.start + 1)
        print(f"  高さ {r.height:>9} / {self.to}  ({(r.height - r.start + 1) / span:6.2%})  "
              f"{rate:7.1f} blk/s  候補 {r.counts['candidates']}  magic一致 {r.counts['magic_hit']}  "
              f"反映 {r.counts['applied']}  残り {eta}", flush=True)
        self.t_last, self.h_last = now, r.height


# ================================================================================
# 実行
# ================================================================================

@contextmanager
def capped_tip(height: int) -> Iterator[None]:
    """indexer から見えるチェーンの末尾を height に固定する（--to で止めるため）"""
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


def preflight() -> Optional[int]:
    """メインネットの同期済みノードで txindex=1 か。ノードの高さを返す（だめなら None）"""
    info = jsonrpc.rpc("getblockchaininfo")
    if info.get("chain") != "main":
        print(f"接続先がメインネットではありません: chain={info.get('chain')}")
        return None
    if info.get("initialblockdownload"):
        print("ノードが同期中です（initialblockdownload=true）。同期が済んでから実行してください")
        return None
    try:
        block1 = jsonrpc.rpc("getblock", [jsonrpc.rpc("getblockhash", [1]), 1])
        jsonrpc.rpc("getrawtransaction", [block1["tx"][0], True])
    except RuntimeError as e:
        print(f"getrawtransaction が使えません。monacoind を txindex=1 で起動してください: {e}")
        return None
    return int(info["blocks"])


def db_tip(path: Path) -> Optional[int]:
    if not path.exists():
        return None
    con = sqlite3.connect(str(path))
    try:
        row = con.execute("SELECT MAX(height) FROM block").fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()
    return None if row is None or row[0] is None else int(row[0])


def remove_db(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def align(db_path: Path, report: Report) -> bool:
    """DB と統計の高さを揃える。DB が先に進んでいたら（保存の前に止まった）統計の高さまで巻き戻す"""
    tip = db_tip(db_path)
    have = report.start - 1 if tip is None else tip
    if have == report.height:
        return True
    if have < report.height:
        print(f"DB（高さ {have}）が統計（高さ {report.height}）より手前です。--reset でやり直してください")
        return False
    print(f"DB を統計の高さに揃えます: {have} -> {report.height}")
    with Database(db_path) as db, db.block_transaction():
        db.rollback_to(report.height)
    return True


def run_scan(db_path: Path, report: Report, to: int) -> bool:
    """from..to を処理する。止まらずに終われば True"""
    retry, err_height = 0, report.height
    with capped_tip(to), Database(db_path) as db:
        proto = ScanProtocol(db, MAGIC)
        ix = ScanIndexer(db, proto, report, to)
        while True:
            try:
                ix.sync()
                ix.checkpoint()
                return True
            except requests.RequestException as e:
                ix.checkpoint()
                if report.height != err_height:     # 前回のエラーから進んでいればリトライ回数を戻す
                    retry, err_height = 0, report.height
                retry += 1
                if retry > MAX_RETRY:
                    raise
                print(f"  接続エラー（{type(e).__name__}）。{RETRY_WAIT} 秒後に再開します（{retry}/{MAX_RETRY}）")
                time.sleep(RETRY_WAIT)
            except KeyboardInterrupt:
                ix.checkpoint()
                print(f"\n中断しました（高さ {report.height} まで処理済み）。もう一度実行すると続きから再開します")
                raise
            except Exception as e:
                ix.checkpoint()
                b = ix.building
                report.error = {
                    "height": report.height + 1,
                    "tx": None if b is None or b[0] != report.height + 1 else
                    {"height": b[0], "txindex": b[1], "txid": b[2]},
                    "exception": f"{type(e).__name__}: {e}",
                    "traceback": traceback.format_exc(limit=8),
                }
                report.save()
                return False


# ================================================================================
# 結果
# ================================================================================

class Checker:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def ok(self, name: str, cond: bool, detail: str = "") -> None:
        if cond:
            self.passed += 1
            print(f"[PASS] {name}")
        else:
            self.failed += 1
            print(f"[FAIL] {name}" + (f"\n       {detail}" if detail else ""))


def bbs_rows(path: Path) -> dict[str, list[tuple[int, int, str]]]:
    """掲示板のテーブルに入った行（高さ, txindex, txid表示）。各テーブル先頭10件"""
    con = sqlite3.connect(str(path))
    try:
        out: dict[str, list[tuple[int, int, str]]] = {}
        for t in BBS_TABLES:
            h = "thread_id" if t == "thread" else "height"
            rows = con.execute(f"SELECT {h}, txindex, txid FROM {t} ORDER BY {h}, txindex LIMIT 10")
            out[t] = [(int(a), int(b), bytes(c)[::-1].hex()) for a, b, c in rows]
        return out
    finally:
        con.close()


def table_counts(path: Path) -> dict[str, int]:
    con = sqlite3.connect(str(path))
    try:
        return {t: int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in BBS_TABLES}
    finally:
        con.close()


def print_stats(report: Report) -> None:
    n = report.counts
    rate = n["blocks"] / report.elapsed if report.elapsed > 0 else 0.0
    print(f"統計: 高さ {report.start}..{report.height}  magic={MAGIC:#06x}")
    print(f"  ブロック          {n['blocks']:>12,}")
    print(f"  Tx                {n['txs']:>12,}")
    print(f"  候補Tx            {n['candidates']:>12,}   "
          f"（vout0 が OP_RETURN {n['candidates_opreturn']:,} / OP_1 {n['candidates_op1']:,}）")
    print(f"  データ出力として読めた {n['data_output']:>9,}")
    print(f"  magic 先頭1バイト一致 {n['magic_prefix']:>9,}   （{MAGIC >> 8:#04x}??）")
    print(f"  magic 一致        {n['magic_hit']:>12,}")
    print(f"  反映              {n['applied']:>12,}   "
          + " ".join(f"{k[8:]}={v}" for k, v in sorted(n.items()) if k.startswith("applied_")))
    print(f"  処理時間          {report.elapsed / 3600:>11.2f} 時間（{rate:.1f} blk/s）")
    if report.hits:
        print(f"\nmagic が一致したTx（{len(report.hits)} 件{'、先頭のみ' if n['magic_hit'] > len(report.hits) else ''}）:")
        for h in report.hits[:50]:
            print(f"  {h['height']}/{h['txindex']}  {h['txid']}  {h['header']}  → {h['result']}")


def verify(db_path: Path, report: Report, to: int) -> int:
    c = Checker()
    print()
    err = report.error
    c.ok(f"例外で止まらずに {report.start}..{to} を処理", err is None and report.height == to,
         "" if err is None else f"高さ {err['height']} で停止: {err['exception']}\n"
                                f"       処理中のTx: {err['tx']}\n{err['traceback']}")
    con = sqlite3.connect(str(db_path))
    try:
        lo, hi, cnt = con.execute("SELECT MIN(height), MAX(height), COUNT(*) FROM block").fetchone()
        ends = [] if hi is None else con.execute(
            "SELECT height, blockhash FROM block WHERE height IN (?, ?)", (lo, hi)).fetchall()
    finally:
        con.close()
    c.ok("block: 抜けなく連続", (lo, hi, cnt) == (report.start, report.height, report.height - report.start + 1)
         or report.height < report.start, f"min={lo} max={hi} count={cnt}")
    wrong = [int(h) for h, bh in ends if bytes(bh) != bytes.fromhex(str(jsonrpc.rpc("getblockhash", [int(h)])))]
    c.ok("block: 先頭と末尾のハッシュがノードと一致", wrong == [], f"不一致: {wrong}")
    counts = table_counts(db_path)
    rows = bbs_rows(db_path)
    c.ok("掲示板のテーブルが空（誤検出なし）", sum(counts.values()) == 0,
         f"{counts}\n       " + "\n       ".join(f"{t}: {r}" for t, r in rows.items() if r))
    print()
    print_stats(report)
    print(f"\n結果: PASS {c.passed} / FAIL {c.failed}   DB: {db_path.name}")
    return 1 if c.failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="メインネットの全ブロックを indexer に読ませる耐久試験")
    ap.add_argument("command", nargs="?", default="run", choices=("run", "report"))
    ap.add_argument("--from", dest="start", type=int, default=None, help="読み始める高さ（新しいDBのときだけ。既定 0）")
    ap.add_argument("--to", type=int, default=None, help=f"読む最後の高さ（既定 ノードの末尾 - {SAFE_DEPTH}）")
    ap.add_argument("--db", type=Path, default=HERE / "scan_main.db")
    ap.add_argument("--reset", action="store_true", help="DBと統計を消して最初から")
    args = ap.parse_args()

    db_path: Path = args.db
    report_path = db_path.with_suffix(".json")
    if args.reset:
        remove_db(db_path)
        report_path.unlink(missing_ok=True)
        print("DBと統計を消しました")

    report = Report.load(report_path)
    if args.command == "report":
        if report is None:
            print("統計がありません")
            return 2
        print_stats(report)
        return 0

    tip = preflight()
    if tip is None:
        return 2
    if report is None:
        if db_tip(db_path) is not None:
            print(f"統計ファイルの無いDBがあります: {db_path}（--reset で消してから実行してください）")
            return 2
        start = 0 if args.start is None else args.start
        report = Report(report_path, start, start - 1)
    elif args.start is not None and args.start != report.start:
        print(f"このDBは高さ {report.start} から読んでいます（--from {args.start} とは別）。"
              "変えるなら --reset してください")
        return 2
    to = tip - SAFE_DEPTH if args.to is None else args.to
    if not report.start <= to <= tip:
        print(f"--to は {report.start}..{tip} の範囲で指定してください（{to}）")
        return 2
    if to > tip - SAFE_DEPTH:
        print(f"注意: --to がノードの末尾に近く（{tip - to} ブロック手前）、reorg の影響を受けることがあります")
    if report.error is not None:
        print(f"前回は高さ {report.error['height']} で止まりました: {report.error['exception']}。続きから再試行します")
        report.error = None
    if not align(db_path, report):
        return 2

    print(f"monacoind: chain=main  height={tip}  magic={MAGIC:#06x}")
    if report.height >= to:
        print(f"高さ {to} まで処理済みです")
    else:
        print(f"走査: {report.height + 1}..{to}（{to - report.height:,} ブロック）  DB: {db_path.name}")
        try:
            run_scan(db_path, report, to)
        except KeyboardInterrupt:
            return 2
    return verify(db_path, report, to)


if __name__ == "__main__":
    sys.exit(main())