"""スパムテストの入口

  BBS_NETWORK=test python run_spam.py plan   --address A1 --address A2 --probe-address P
  BBS_NETWORK=test python run_spam.py run    --address A1 --address A2 --probe-address P
  BBS_NETWORK=test python run_spam.py status
  BBS_NETWORK=test python run_spam.py verify
  BBS_NETWORK=test python run_spam.py switch-probe --probe-address P2   （境界の確認の前に probe 用アドレスを差し替える）
  python run_spam.py selftest            （ノード不要）

世代は既定で gen03（sample・E などと同じ）。別の世代で行うなら --gen 04 のように指定する
（環境変数 BBS_TESTNET_GEN でもよい。両方あれば --gen が優先）。状態ファイル・DB は世代ごとに分かれる。
アドレスは --address（繰り返し）か環境変数 SPAM_ADDRESSES（カンマ区切り）、probe 用は --probe-address か SPAM_PROBE_ADDRESS。
終了コード：0 = 完了・FAIL なし／1 = FAIL あり／2 = 使い方・環境の誤り
"""
from __future__ import annotations

import argparse
import os
import sys
import time


def _apply_gen_option(argv: list[str]) -> None:
    """--gen を slib の import より前に BBS_TESTNET_GEN へ移す（slib・network.py・別プロセスの WebAPI がこれを読むため）"""
    for i, a in enumerate(argv):
        if a == "--gen" and i + 1 < len(argv):
            os.environ["BBS_TESTNET_GEN"] = argv[i + 1]
        elif a.startswith("--gen="):
            os.environ["BBS_TESTNET_GEN"] = a.split("=", 1)[1]


_apply_gen_option(sys.argv[1:])

from slib import (DEFAULT_GEN, GEN, ApiServer, block_count, num, obj, parse_addresses, preflight, rpc,  # noqa: E402
                  text, unspent)
from spam import (API_LOG, BLOCK_SEC_GUESS, DB_FILE, L, N, REBUILD_DB_FILE, SCENARIOS, STATE_FILE,  # noqa: E402
                  Spammer, State, X, Y, choose_d0, estimate_cost, first_boundary_epoch, pair_need, pair_vsize,
                  plan_rates, report, single_vsize, verify)


def hours(blocks: int, sec: float = BLOCK_SEC_GUESS) -> str:
    """ブロック数を、1ブロック sec 秒として時間に直した目安"""
    return f"{blocks * sec / 3600:.1f} 時間"


def block_time(height: int) -> int:
    return num(obj(rpc("getblock", [text(rpc("getblockhash", [height])), 1]))["time"])


def measured_block_sec(tip: int, span: int = 720) -> float:
    """直近 span ブロックの平均間隔（秒）。測れなければ BLOCK_SEC_GUESS"""
    first = max(0, tip - span)
    if tip <= first:
        return float(BLOCK_SEC_GUESS)
    sec = (block_time(tip) - block_time(first)) / (tip - first)
    if sec <= 0:
        return float(BLOCK_SEC_GUESS)
    return sec


def addresses_from(args: argparse.Namespace) -> tuple[list[str], str]:
    raw = list(args.address or [])
    if not raw and os.environ.get("SPAM_ADDRESSES"):
        raw = os.environ["SPAM_ADDRESSES"].split(",")
    probe = args.probe_address or os.environ.get("SPAM_PROBE_ADDRESS", "")
    addrs = [a.addr for a in parse_addresses(raw)]
    if not addrs:
        sys.exit("スパム用のアドレスを --address（または SPAM_ADDRESSES）で指定してください")
    if not probe:
        sys.exit("probe 用のアドレスを --probe-address（または SPAM_PROBE_ADDRESS）で指定してください")
    parse_addresses([probe])
    if probe in addrs:
        sys.exit("probe 用のアドレスはスパム用と別にしてください（probe は MIN ちょうどの Tx で、"
                 "UTXO の取り合いを避けるため）")
    return addrs, probe


def cmd_plan(args: argparse.Namespace) -> int:
    plan = SCENARIOS[args.scenario]
    rates = plan_rates(plan)
    print(f"シナリオ {args.scenario}（{len(plan)} エポック ≒ {hours(len(plan) * N)}。平均 {BLOCK_SEC_GUESS} 秒／ブロックの目安）"
          f"  X={X:,}  Y={Y:,}  N={N}  L={L}  世代={GEN}")
    print(f"単発 {single_vsize()} vB、対（dust 500）{pair_vsize(500)} vB")
    total = 0
    for (label, target, rate, fee), after in zip(estimate_cost(plan), rates):
        print(f"  {label}: 目標 {target:,} vB、組み立て {rate:,} wat/kB、手数料 {fee / 1e8:.4f} MONA → 決定値 {after:,}")
        total += fee
    j = first_boundary_epoch(plan)
    print(f"最初に上がる決定: エポック {j}（D + L = D + {L} が境界）")
    pair = pair_need(500, max(rates)) / 1e8
    print(f"手数料の合計 ≒ {total / 1e8:.3f} MONA。対1組を始めるのに承認済みの UTXO が {pair:.3f} MONA 以上必要")
    print("資金の目安（スパム用アドレス1つにつき）：最大の対の必要額 ＋ 余裕。probe 用アドレスは 1.5 MONA ほど")
    print("アドレスを複数にする理由：(1) 扇出し → 扇入れの間（承認待ち）はそのアドレスの UTXO を使えないので、"
          "2個以上あれば次の対を止めずに始められる、(2) 手数料の資金を分けて、1つが足りなくなっても続けられる。"
          "probe 用は必ず別（MIN ちょうどの Tx の UTXO を、対・単発に使われないようにするため）")
    if f"gen{DEFAULT_GEN:02x}" == GEN:
        print(f"注意：{GEN} は sample・E などと共有。走行中は {GEN} で他のテスト・書き込みをしないでください"
              "（手数料率が上がっている間は MIN の Tx が無効になり、他の Tx は集計と DB の不一致の原因になる）")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    addrs, probe = addresses_from(args)
    plan = SCENARIOS[args.scenario]
    tip = preflight(parse_addresses(addrs + [probe]))
    st = State.load(STATE_FILE)
    if st is None:
        d0 = choose_d0(tip)
        st = State(gen=GEN, scenario=args.scenario, addresses=addrs, probe_address=probe,
                   start_height=tip, d0=d0, path=STATE_FILE)
        st.save()
        last = d0 + (len(plan) - 1) * N + L
        print(f"開始: 高さ {tip}、E0 の決定ブロック D_0 = {d0}、最後の適用 ≒ 高さ {last}"
              f"（約 {hours(last - tip)}。ブロック間隔しだいで前後）")
    else:
        if st.scenario != args.scenario or st.addresses != addrs or st.probe_address != probe:
            sys.exit(f"{STATE_FILE.name} は別の設定（シナリオ {st.scenario}）で始めたものです。やり直すなら状態ファイルと DB を消してください")
        print(f"再開: 高さ {tip}、D_0 = {st.d0}")
    for a in addrs + [probe]:
        print(f"  {a}: 承認済み {sum(u.value for u in unspent(a, 0, set(st.spent))) / 1e8:.3f} MONA")
    with ApiServer(DB_FILE, API_LOG) as api:
        sp = Spammer(st, api, DB_FILE)
        while True:
            try:
                done = sp.step()
            except KeyboardInterrupt:
                st.save()
                print("中断しました。同じコマンドで再開できます")
                return 0
            if done:
                break
            time.sleep(sp.poll_interval())
        v = verify(st, DB_FILE, REBUILD_DB_FILE, api)
    return report(v)


def cmd_status(args: argparse.Namespace) -> int:
    st = State.load(STATE_FILE)
    if st is None:
        print(f"状態ファイルがありません（{STATE_FILE.name}）")
        return 2
    tip = block_count()
    plan = st.plan()
    sec = measured_block_sec(tip)
    now = time.time()
    print(f"世代 {st.gen}、シナリオ {st.scenario}、高さ {tip}、D_0 = {st.d0}、直近の平均 {sec:.0f} 秒／ブロック")
    for j, p in enumerate(plan):
        d = st.decision_height(j)
        sent = sum(r.vsize for r in st.txs if r.epoch == j and r.counts and r.kind != "probe")
        if d <= tip:
            where = "決定済み"
        else:
            eta = time.strftime("%m/%d %H:%M", time.localtime(now + (d - tip) * sec))
            where = f"あと {d - tip} ブロック ≒ {hours(d - tip, sec)}、{eta} ごろ"
        print(f"  {p.label}: D = {d}（{where}）、送信 {sent:,} / {p.target:,} vB")
    end = st.decision_height(len(plan) - 1) + L + 2
    print(f"  終了（verify）: 高さ {end} ≒ {time.strftime('%m/%d %H:%M', time.localtime(now + max(0, end - tip) * sec))} ごろ")
    print(f"送った Tx {len(st.txs)} 件（未承認 {sum(1 for r in st.txs if r.height is None)} 件）")
    for c, ev in sorted(st.events.items()):
        print(f"  {c}: {ev[-1]}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    st = State.load(STATE_FILE)
    if st is None:
        print(f"状態ファイルがありません（{STATE_FILE.name}）")
        return 2
    preflight([])
    with ApiServer(DB_FILE, API_LOG) as api:
        return report(verify(st, DB_FILE, REBUILD_DB_FILE, api))


def cmd_switch_probe(args: argparse.Namespace) -> int:
    """probe 用アドレスの鍵を失ったときなどに、境界の確認の前であれば新しいアドレスに差し替える"""
    st = State.load(STATE_FILE)
    if st is None:
        print(f"状態ファイルがありません（{STATE_FILE.name}）")
        return 2
    new = args.probe_address
    parse_addresses([new])
    if new == st.probe_address:
        sys.exit("いまの probe 用アドレスと同じです")
    if new in st.addresses:
        sys.exit("probe 用のアドレスはスパム用と別にしてください")
    if st.probe_started():
        sys.exit("境界の確認（S3・S5・S6）がすでに始まっているので、差し替えられません")
    preflight(parse_addresses([new]))
    print(f"  {new}: 承認済み {sum(u.value for u in unspent(new, 0, set(st.spent))) / 1e8:.3f} MONA"
          f"（probe 用の UTXO を作るのに 1.2 MONA 余りが要ります）")
    old = st.probe_address
    st.switch_probe(new)
    st.save()
    print(f"probe 用アドレスを差し替えました: {old} → {new}")
    print("次は run の --probe-address を新しいアドレスにして再開してください。probe 用の UTXO は新しいアドレスで作り直します")
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    from spam_selftest import selftest
    return selftest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("plan", cmd_plan), ("run", cmd_run), ("status", cmd_status), ("verify", cmd_verify),
                     ("switch-probe", cmd_switch_probe), ("selftest", cmd_selftest)):
        s = sub.add_parser(name)
        s.set_defaults(fn=fn)
        # 値は import 前に _apply_gen_option が読む。ここでは使い方の表示と受け付けのためだけに定義する
        s.add_argument("--gen", help=f"テストネットの世代（16進。既定 {DEFAULT_GEN:02x}。例: --gen 04）")
        if name in ("plan", "run"):
            s.add_argument("--scenario", choices=sorted(SCENARIOS), default="ladder")
            s.add_argument("--address", action="append", help="スパム用アドレス（繰り返し可）")
            s.add_argument("--probe-address", help="probe（MIN ちょうどの Tx）用アドレス")
        if name == "switch-probe":
            s.add_argument("--probe-address", required=True, help="新しい probe 用アドレス（鍵が wallet にあること）")
    args = ap.parse_args()
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
