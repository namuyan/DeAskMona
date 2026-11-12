"""層E（Mpurse の実機確認）の実行

  python test_e/run_e.py e1            E1：検証用 DB を同期し、HTTPS で確認用ページを開く（送信なし・費用ゼロ）
                                       → ブラウザで https://localhost:8443/e1/ を開いて操作する。終わったら Ctrl+C
  python test_e/run_e.py e1 report     E1 の記録（test_e/e1_results_<network>.json）を PASS / FAIL で表示する
  python test_e/run_e.py e2            E2：検証用 DB を同期し、WebAPI を HTTP（127.0.0.1:8000）で動かす（送信を記録する）
                                       → WebUI のフォルダで npm run dev、表示された https://localhost:…/ から書き込む
  python test_e/run_e.py e2 report     E2 の記録（test_e/e2_results_<network>.json）の Tx が反映されたかを表示する

  --port N       E1 は HTTPS のポート（既定 8443）、E2 は WebAPI の HTTP のポート（既定 8000）
  --cert PATH    E1 の証明書（既定 test_e/dev-cert.pem）
  --key PATH     E1 の秘密鍵（既定 test_e/dev-key.pem）

環境変数：BBS_NETWORK=main、または BBS_NETWORK=test と BBS_TESTNET_GEN（例 01）。E2 はテストネットだけ。
RPC_* は jsonrpc.py と同じ。
詳しくは test_e/ABOUT_E_TEST.md。終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず実行できない
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

# elib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
from elib import HERE, NET_LABEL


def main() -> int:
    ap = argparse.ArgumentParser(description=f"層E：Mpurse の実機確認（{NET_LABEL}）")
    ap.add_argument("test", choices=("e1", "e2"))
    ap.add_argument("command", nargs="?", default="run", choices=("run", "report"))
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--cert", type=Path, default=HERE / "dev-cert.pem")
    ap.add_argument("--key", type=Path, default=HERE / "dev-key.pem")
    args = ap.parse_args()
    port: Optional[int] = args.port

    if args.test == "e2":
        import e2_webui
        if args.command == "report":
            return e2_webui.report()
        return e2_webui.serve(port or 8000)

    import e1_mpurse
    if args.command == "report":
        return e1_mpurse.report()
    return e1_mpurse.serve("127.0.0.1", port or 8443, args.cert, args.key)


if __name__ == "__main__":
    sys.exit(main())
