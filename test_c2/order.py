"""層C2 追加テスト：同じブロック内の順序（子Txの連鎖で並びを固定する）

  python test_c2/order.py            送信 → 検証（途中からでも続きから）
  python test_c2/order.py send       送信だけ
  python test_c2/order.py verify     検証だけ（送信が承認されてから）
  python test_c2/order.py status     送ったTxと承認状況

  --yes                送信前の確認を省く
  --state PATH         状態ファイル（既定 test_c2/state_order_gen<XX>.json）
  --inputs-state PATH  inputs.py の状態ファイル（既定 test_c2/state_inputs_gen<XX>.json）

前提
  inputs.py が完了していること。そのスレッド T3（作成者 seg）と、アカウント seg / nest / twin を使う。
  T3 は作成から K ブロック以上たっているので、レスはすぐ有効になる。新しいスレッドは作らない。

考え方
  本物のチェーンでは同じブロック内の並びを選べない。そこで、前のTxのお釣りを次のTxの入力にする
  「子Tx」の連鎖を一度に送る。子は必ず親より後ろに並ぶ（同じブロックなら txindex が大きい）。
  新しいブロックが来た直後にまとめて送り、7件が同じブロックに入るようにする。

連鎖（→ は「お釣りを次の入力にする」）
  1. o_prof1  seg   プロフィール name=A, bio=X
  2. o_prof2  seg   プロフィール name=B              … 同じブロックでも後の name=B が有効、bio=X は残る
  3. o_meta1  seg   T3 のメタ description=X
  4. o_meta2  seg   T3 のメタ description=Y          … 後の Y が有効
  5. o_post   seg   T3 へのレス P
  6. o_tip1   nest  P への投げ銭（vin[0]=nest、vin[1]=5のお釣り）
                                                    … 同じブロックの前にあるレスへの投げ銭が有効。投稿者は vin[0] の nest。
                                                      fee は同じブロックの親Txから引く
  7. o_tip2   twin  P への投げ銭（vin[0]=twin、vin[1]=6のお釣り）。twin が無ければ yang
                                                    … last_pos はこの位置

  投げ銭がレスより前に並ぶ形は、投げ銭にレスの txid が要るので連鎖では作れない（C1 で確認済み）。

検証
  inputs.py の開始高から空の DB で indexer を実行し、
  後勝ち（プロフィール・メタ）、投げ銭、fee、last_pos、レスごとの投げ銭の合計を確かめる。
  期待値は連鎖の順で決まるので、7件が別々のブロックに分かれて入っても同じ。
  ただし「同じブロック」の前提が崩れたときは FAIL にする（状態ファイルを変えて再実行する）。

終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず検証できない・中断
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Optional

# c2lib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
from c2lib import (HERE, MAGIC, TESTNET_GEN, YANG, Pos, Sender, Sent, State, User, block_count,
                   m_post, m_profile, m_thread_meta, m_tip, preflight, tx_pos, wait_confirmed)
from database import Database
from inputs import Accounts, load_accounts
from verify import Checker, check_consistency, dump, fresh, query, sync_db, tips_of

TIP1, TIP2 = 100_000, 70_000
NAME_A, NAME_B = "せぐA", "せぐB"
BIO_X = "同じブロックの1つ目で書いた bio"
DESC_X, DESC_Y = "同じブロックの1つ目の説明", "同じブロックの2つ目の説明"
TEXT_P = "同じブロックで投げ銭されるレス"
CHAIN = ("o_prof1", "o_prof2", "o_meta1", "o_meta2", "o_post", "o_tip1", "o_tip2")


def tipper2(acc: Accounts) -> User:
    return acc.twin if acc.twin is not None else YANG


# ================================================================================
# 送信
# ================================================================================

def wait_new_block() -> int:
    """新しいブロックが来るまで待つ（来た直後に送れば、連鎖が1つのブロックに収まりやすい）"""
    first = block_count()
    print(f"  待機: 新しいブロック（いま {first}）。来た直後にまとめて送ります", flush=True)
    while True:
        now = block_count()
        if now > first:
            return now
        time.sleep(1)


def send_chain(state: State, acc: Accounts, T3: int) -> None:
    s = Sender(state)
    seg, nest, t2 = acc.seg, acc.nest, tipper2(acc)
    if not any(n in state.sent for n in CHAIN):
        wait_new_block()
    p1 = s.send("o_prof1", seg, m_profile([("name", NAME_A), ("bio", BIO_X)]))
    p2 = s.send("o_prof2", seg, m_profile([("name", NAME_B)]), utxos=[p1.change])
    m1 = s.send("o_meta1", seg, m_thread_meta(T3, [("description", DESC_X)]), utxos=[p2.change])
    m2 = s.send("o_meta2", seg, m_thread_meta(T3, [("description", DESC_Y)]), utxos=[m1.change])
    post = s.send("o_post", seg, m_post(T3, TEXT_P), utxos=[m2.change])
    t1: Sent
    if "o_tip1" in state.sent:
        t1 = state.sent["o_tip1"]
    else:
        t1 = s.send("o_tip1", nest, m_tip(T3, post.short), pay=[(seg, TIP1)],
                    utxos=[s.pool.take(nest), post.change], change=nest)
    if "o_tip2" not in state.sent:
        s.send("o_tip2", t2, m_tip(T3, post.short), pay=[(seg, TIP2)],
               utxos=[s.pool.take(t2), t1.change], change=t2)


# ================================================================================
# 検証
# ================================================================================

def verify(state: State, inputs_state: State, acc: Accounts) -> int:
    if state.phase < 1:
        print("送信が最後まで済んでいません（order.py send で続きから再開できます）")
        return 2
    S = state.sent
    P: dict[str, Pos] = {}
    for n in CHAIN:
        p = tx_pos(S[n].txid)
        if p is None:
            print(f"未承認、または別の枝に入ったTxがあります: {n} {S[n].txid}")
            return 2
        P[n] = p
    start, H, T3 = inputs_state.start_height, block_count(), inputs_state.marks["T3"]
    seg, nest, t2 = acc.seg, acc.nest, tipper2(acc)
    heights = sorted({P[n].height for n in CHAIN})
    print(f"検証: 高さ {start}..{H}  T3={T3}  連鎖の高さ {heights}  magic={MAGIC:#06x}\n")
    c = Checker()

    # ---- 前提 ----
    c.eq("前提: 7件が同じブロックに入った", len(heights), 1)
    c.ok("前提: 連鎖の順に並んだ（親が子より前）",
         all(P[a].pos < P[b].pos for a, b in zip(CHAIN, CHAIN[1:])))
    c.info("txindex: " + "  ".join(f"{n}={P[n].txindex}" for n in CHAIN))

    # ---- indexer 実行 ----
    path = HERE / f"c2_gen{state.gen:02x}_order.db"
    fresh(path)
    c.eq("indexer: start..H の全ブロックを処理", sync_db(path, start, H), H - start + 1)
    check_consistency(c, path, start, H)

    with Database(path, readonly=True) as db:
        # ---- プロフィールの後勝ち ----
        c.eq("profile seg: 後の name=B が有効、1つ目の bio は残る",
             {r["k"]: r["v"] for r in db.get_latest_profile(seg.script)}, {"name": NAME_B, "bio": BIO_X})
        rows = query(path, "SELECT txindex, k, v FROM profile WHERE author = ? AND height IN "
                           f"({','.join('?' * len(heights))}) ORDER BY height, txindex, k",
                     (seg.script, *heights))
        c.eq("profile seg: 連鎖の2件が両方とも履歴に残る",
             [(k, v) for _, k, v in rows], [("bio", BIO_X), ("name", NAME_A), ("name", NAME_B)])

        # ---- メタの後勝ち ----
        c.eq("thread_meta T3: 後の description=Y が有効",
             {r["k"]: r["v"] for r in db.get_thread_meta(T3)}.get("description"), DESC_Y)
        t = db.get_thread(T3)
        c.ok("thread T3: description（一覧と詳細で使う値）も Y", t is not None and t["description"] == DESC_Y)

        # ---- レスと投げ銭 ----
        posts = {bytes(p["txid"]): p for p in db.get_posts(T3, limit=1000)}
        row = posts.get(S["o_post"].txid_bytes)
        c.ok("post P が有効", row is not None)
        if row is not None:
            c.eq("post P: author = seg / fee / 位置",
                 (bytes(row["author"]), row["fee"], row["height"], row["txindex"]),
                 (seg.script, S["o_post"].fee, P["o_post"].height, P["o_post"].txindex))
            c.eq("post P: レスごとの投げ銭の合計", row["tip_total"], TIP1 + TIP2)
        tips = {bytes(x["txid"]): x for x in tips_of(path, T3)}
        for n, frm, amount in (("o_tip1", nest, TIP1), ("o_tip2", t2, TIP2)):
            x = tips.get(S[n].txid_bytes)
            c.ok(f"{n} が有効（同じブロックの前にあるレスへの投げ銭）", x is not None)
            if x is not None:
                c.eq(f"{n}: author（{frm.name}、vin[0]）/ target（seg）/ amount / fee / target_stxid",
                     (bytes(x["author"]), bytes(x["target"]), x["amount"], x["fee"], bytes(x["target_stxid"]).hex()),
                     (frm.script, seg.script, amount, S[n].fee, S["o_post"].txid[:8]))
        if t is not None:
            c.eq("thread T3: last_pos = 連鎖の最後（o_tip2）", t["last_pos"], P["o_tip2"].pos)

    # ---- 再現性 ----
    before = dump(path)
    c.eq("再同期: 何も処理しない", sync_db(path, start, H), 0)
    c.ok("再同期: DBが変わらない", dump(path) == before)
    step = HERE / f"c2_gen{state.gen:02x}_order_step.db"
    fresh(step)
    counts = [sync_db(step, start, h) for h in range(start, H + 1)]     # 毎回開き直す = 再起動
    c.ok("1ブロックずつ（再起動を挟む）: 各回1ブロック", all(n == 1 for n in counts))
    c.ok("1ブロックずつ: 一括のDBと全テーブル一致", dump(step) == before)

    print(f"\n結果: PASS {c.passed} / FAIL {c.failed}   DB: {path.name}")
    return 1 if c.failed else 0


# ================================================================================

def load_prereq(path: Path) -> tuple[Optional[State], Optional[Accounts], str]:
    if not path.exists():
        return None, None, f"{path.name} がありません（先に inputs.py を完了させてください）"
    st = State.load(path)
    acc = load_accounts(st)
    if acc is None or st.phase < 4 or "T3" not in st.marks:
        return None, None, f"inputs.py が完了していません（{path.name} の完了フェーズ {st.phase}/4）"
    return st, acc, ""


def status(state: State) -> None:
    print(f"状態: {state.path}  magic={MAGIC:#06x}  完了 {'済' if state.phase >= 1 else '未'}  現在高 {block_count()}")
    for n in CHAIN:
        sent = state.sent.get(n)
        if sent is None:
            print(f"  {n:<8} 未送信")
            continue
        p = tx_pos(sent.txid)
        where = f"高さ {p.height} / txindex {p.txindex}" if p else "未承認"
        print(f"  {n:<8} {sent.txid}  {sent.user:<5} {where}")


def main() -> int:
    ap = argparse.ArgumentParser(description="層C2 追加：同じブロック内の順序")
    ap.add_argument("command", nargs="?", default="all", choices=("all", "send", "verify", "status"))
    ap.add_argument("--yes", action="store_true", help="送信前の確認を省く")
    ap.add_argument("--state", type=Path, default=HERE / f"state_order_gen{TESTNET_GEN:02x}.json")
    ap.add_argument("--inputs-state", type=Path, default=HERE / f"state_inputs_gen{TESTNET_GEN:02x}.json")
    args = ap.parse_args()

    state = State.load(args.state)
    if args.command == "status":
        status(state)
        return 0
    inputs_state, acc, why = load_prereq(args.inputs_state)
    if inputs_state is None or acc is None:
        print(why)
        return 2
    T3 = inputs_state.marks["T3"]

    if args.command in ("all", "send") and state.phase < 1:
        preflight()
        print(f"  T3 = {T3}（作成者 seg）  投げ銭の2件目: {tipper2(acc).name}")
        if not args.yes:
            print("\nテストネットに子Txの連鎖 7件を送ります。新しいブロックが来た直後に送るので、"
                  "待ち時間を含めて5〜10分ほどかかります。")
            if input("続けますか [y/N]: ").strip().lower() != "y":
                print("中止しました")
                return 2
        try:
            send_chain(state, acc, T3)
            p = wait_confirmed(state, CHAIN)
            state.start_height = inputs_state.start_height
            state.marks["T3"] = T3
            state.phase = 1
            state.save()
            heights = sorted({x.height for x in p.values()})
            print("送信はすべて承認されました（高さ " + ", ".join(map(str, heights)) + "）")
        except KeyboardInterrupt:
            print("\n中断しました。もう一度実行すると続きから再開します")
            return 2

    if args.command in ("all", "verify"):
        print()
        return verify(state, inputs_state, acc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
