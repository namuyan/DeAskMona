"""層C2 実行スクリプト（テストネットに実際にTxを流し、indexer の結果を確かめる）

  python test_c2/run_c2.py            送信（途中からでも続きから）→ 検証
  python test_c2/run_c2.py send       送信だけ
  python test_c2/run_c2.py verify     検証だけ（送信が全部承認されてから）
  python test_c2/run_c2.py status     送ったTxと承認状況

  --yes        送信前の確認を省く
  --state PATH 状態ファイル（既定 test_c2/state_gen<XX>.json）

終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず検証できない
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# c2lib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
from c2lib import HERE, MAGIC, TESTNET_GEN, State, block_count, preflight, tx_pos
from scenario import PHASES, run_phases
from verify import verify


def status(state: State) -> None:
    print(f"状態: {state.path}  magic={MAGIC:#06x}  完了フェーズ {state.phase}/4  "
          f"開始高 {state.start_height or '-'}  現在高 {block_count()}")
    for k, v in state.marks.items():
        print(f"  {k} = {v}")
    for i, names in enumerate(PHASES, start=1):
        print(f"[{i}]")
        for n in names:
            s = state.sent.get(n)
            if s is None:
                print(f"  {n:<12} 未送信")
                continue
            p = tx_pos(s.txid)
            where = f"高さ {p.height} / txindex {p.txindex}" if p else "未承認"
            print(f"  {n:<12} {s.txid}  {s.user:<7} {where}")


def main() -> int:
    ap = argparse.ArgumentParser(description="層C2：テストネットでの indexer 結合テスト")
    ap.add_argument("command", nargs="?", default="all", choices=("all", "send", "verify", "status"))
    ap.add_argument("--yes", action="store_true", help="送信前の確認を省く")
    ap.add_argument("--state", type=Path, default=HERE / f"state_gen{TESTNET_GEN:02x}.json")
    args = ap.parse_args()

    state = State.load(args.state)
    if args.command == "status":
        status(state)
        return 0

    if args.command in ("all", "send") and state.phase < len(PHASES):
        preflight()
        if not args.yes:
            left = sum(1 for names in PHASES for n in names if n not in state.sent)
            print(f"\nテストネットに {left} 件のTxを送ります（完了フェーズ {state.phase}/4）。"
                  "承認待ちを含めて20〜30分ほどかかります。")
            if input("続けますか [y/N]: ").strip().lower() != "y":
                print("中止しました")
                return 2
        try:
            run_phases(state)
        except KeyboardInterrupt:
            print("\n中断しました。もう一度実行すると続きから再開します")
            return 2

    if args.command in ("all", "verify"):
        print()
        return verify(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
