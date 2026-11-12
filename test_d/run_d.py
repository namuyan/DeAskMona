"""層D（WebAPI を通した試験）の実行

  python test_d/run_d.py d1            読み取りAPI × 実データ（送信なし、数分）
  python test_d/run_d.py d2            書き込みの往復（約12件、20〜30分）→ 検証
  python test_d/run_d.py d3            ノードの拒否の文言（約5件、10〜20分）→ 検証
  python test_d/run_d.py d4            indexer の強制終了の直後の読み取り（送信なし、10〜15分）
  python test_d/run_d.py status        状態ファイルと DB の末尾

  d2 / d3 は send（送信だけ）・verify（検証だけ）も指定できる：  run_d.py d2 verify
  python test_d/run_d.py d3 recheck    送信済みの A・X・B をいまの WebAPI でもう一度送る（新しい Tx なし、1分）

  --yes        送信・実行の前の確認を省く
  --from N     DB を同期し始める高さ（既定は test_c2/state_gen01.json の開始高）
  --rebuild    d1：検証用の DB を作り直す
  --seed N     d4：強制終了のタイミングの乱数の種

詳しくは test_d/ABOUT_D_TEST.md。終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず実行できない・中断
"""
from __future__ import annotations

import argparse
import sys

# dlib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
import dlib


def status() -> int:
    print(f"ノードの末尾 {dlib.block_count()}  magic={dlib.MAGIC:#06x}")
    for path in (dlib.DB_PATH, dlib.HERE / f"d_{dlib.GEN}_live.db"):
        h = dlib.db_latest(path)
        print(f"  {path.name:<22} 末尾 {h if h is not None else '-'}")
    for label, name in (("D2", "d2"), ("D3", "d3")):
        path = dlib.HERE / f"state_{name}_{dlib.GEN}.json"
        if not path.exists():
            print(f"{label}: 未実行")
            continue
        st = dlib.DState(path)
        print(f"{label}: 完了フェーズ {st.phase}  marks {st.marks}")
        for n, s in st.sent.items():
            p = dlib.tx_pos(s.txid) if s.broadcast else None
            where = f"高さ {p.height} / txindex {p.txindex}" if p else ("未承認" if s.broadcast else "送っていない")
            print(f"  {n:<10} {s.txid}  {s.user:<7} {s.kind:<15} {where}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="層D：WebAPI を通した試験")
    ap.add_argument("test", choices=("d1", "d2", "d3", "d4", "status"))
    ap.add_argument("command", nargs="?", default="all", choices=("all", "send", "verify", "recheck"))
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--from", dest="start", type=int, default=None)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    if args.test == "status":
        return status()
    if args.test == "d1":
        import d1_read
        return d1_read.run(args.start, args.rebuild)
    if args.test == "d2":
        import d2_write
        return d2_write.run(args.command, args.start, args.yes)
    if args.command == "recheck" and args.test != "d3":
        ap.error("recheck は d3 だけです")
    if args.test == "d3":
        import d3_reject
        return d3_reject.run(args.command, args.start, args.yes)
    import d4_concurrent
    return d4_concurrent.run(args.start, args.seed, args.yes)


if __name__ == "__main__":
    sys.exit(main())
