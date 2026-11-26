"""サンプルスレッドを台本どおりにテストネットへ書き込む

  python test_sample/run_sample.py check            台本の検査と概要（送信なし・環境変数なしで動く）
  python test_sample/run_sample.py send --from N    送信（初回は同期を始める高さが要る）。途中で止めても続きから再開
  python test_sample/run_sample.py verify           WebAPI で読み、台本どおりか確かめる
  python test_sample/run_sample.py status           状態ファイルの要約

同じタイトルのスレッドがすでにあって状態ファイルに記録が無いときは、send は停止する。
--resume を付けると、そのスレッドを引き継ぎ、台本と一致するレス・投げ銭・プロフィールをチェーンから探して飛ばす。
詳しくは ABOUT_SAMPLE_TEST.md。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from script import Script, ScriptError, check, parse, summary

HERE = Path(__file__).resolve().parent
DEFAULT_SCRIPT = HERE / "thread_monacoin.txt"
USERS = {"yang", "bosshi", "mocha", "radeo"}


def load_script(path: Path) -> Script:
    try:
        sc = parse(path)
    except ScriptError as e:
        sys.exit(f"台本を読めません: {e}")
    errors = check(sc, USERS)
    if errors:
        print(f"台本 {path.name} に誤りがあります:")
        for msg in errors:
            print(f"  {msg}")
        sys.exit(2)
    return sc


def cmd_check(sc: Script) -> int:
    print("\n".join(summary(sc)))
    print("台本の検査: OK")
    return 0


def cmd_send(sc: Script, args: argparse.Namespace) -> int:
    from sample import DB_PATH, LOG_PATH, Runner, State, state_path, verify
    from slib import ApiServer, preflight

    state = State(state_path(sc), sc)
    tip = preflight()
    if not state.start_height:
        start = args.from_height
        if start is None and os.environ.get("BBS_START_HEIGHT"):
            start = int(os.environ["BBS_START_HEIGHT"])
        if start is None:
            print(f"\n同期を始める高さを --from で指定してください（環境変数 BBS_START_HEIGHT でも可）。\n"
                  f"この世代（gen03）の掲示板を始めた高さ以下にします。同じタイトルのスレッドはその高さ以降から探します。\n"
                  f"まだ何も書いていない世代なら、いまの高さ {tip} でかまいません。")
            return 2
        state.start_height = start
    elif args.from_height is not None and args.from_height != state.start_height:
        print(f"[注意] 状態ファイルの開始高 {state.start_height} を使います（--from {args.from_height} は無視します）")
    print("\n".join(summary(sc)))
    print(f"状態ファイル {state.path.name}、DB {DB_PATH.name}（開始高 {state.start_height}）")

    with ApiServer(DB_PATH, LOG_PATH) as api:
        runner = Runner(api, state, sc)
        try:
            runner.ensure_db()
            if not runner.check_duplicate(args.resume, args.thread):
                return 2
            last = sc.rounds[-1].index
            if state.round_done >= last:
                print("送信はすべて済んでいます")
            else:
                print("\n残高の確認（未承認を含む）")
                if not runner.check_balance():
                    print("残高が足りません。テスト用アカウントに入金してから実行してください")
                    return 2
                if not args.yes:
                    rest = sum(1 for r in sc.rounds if r.index > state.round_done)
                    print(f"\nテストネットに送信します（残り {rest} ラウンド。1ラウンドごとに承認を待つので、"
                          f"1ラウンドあたりブロック1〜2個分かかります）。")
                    if input("続けますか [y/N]: ").strip().lower() != "y":
                        print("中止しました")
                        return 2
                if not state.exists:
                    state.save()
                runner.prepare_utxos()
                runner.run_rounds()
                print("\n送信はすべて完了し、承認されました")
        except KeyboardInterrupt:
            print("\n中断しました。もう一度 send を実行すると続きから再開します")
            return 2
        print("\n[検証]")
        return verify(runner)


def cmd_verify(sc: Script) -> int:
    from sample import DB_PATH, LOG_PATH, Runner, State, state_path, verify
    from slib import ApiServer

    state = State(state_path(sc), sc)
    if not state.exists:
        print(f"状態ファイル {state.path.name} がありません")
        return 2
    with ApiServer(DB_PATH, LOG_PATH) as api:
        return verify(Runner(api, state, sc))


def cmd_status(sc: Script) -> int:
    from sample import State, state_path, status

    state = State(state_path(sc), sc)
    if not state.exists:
        print(f"状態ファイル {state.path.name} がありません（まだ送信していません）")
        return 0
    status(state, sc)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="サンプルスレッドを台本どおりにテストネットへ書き込む")
    ap.add_argument("command", choices=("check", "send", "verify", "status"))
    ap.add_argument("--script", type=Path, default=DEFAULT_SCRIPT, help="台本（既定 thread_monacoin.txt）")
    ap.add_argument("--from", dest="from_height", type=int, help="DB の同期を始める高さ（初回の send で必要）")
    ap.add_argument("--resume", action="store_true", help="同じタイトルのスレッドがあれば、それを引き継いで続きから送る")
    ap.add_argument("--thread", type=int, help="--resume で引き継ぐ thread_id（同じタイトルが複数あるとき）")
    ap.add_argument("--yes", action="store_true", help="確認のプロンプトを省く")
    args = ap.parse_args()
    sc = load_script(args.script)
    if args.command == "check":
        return cmd_check(sc)
    if args.command == "send":
        return cmd_send(sc, args)
    if args.command == "verify":
        return cmd_verify(sc)
    return cmd_status(sc)


if __name__ == "__main__":
    sys.exit(main())
