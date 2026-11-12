"""層C2 追加テスト：境界条件（6番 K の境界、7番 手数料の見積もりと実サイズ）

  python test_c2/edges.py            準備・送信（途中からでも続きから）→ 検証
  python test_c2/edges.py send       準備・送信だけ
  python test_c2/edges.py verify     検証だけ（送信が全部承認されてから）
  python test_c2/edges.py status     送ったTxと承認状況

  --yes        送信前の確認を省く
  --state PATH 状態ファイル（既定 test_c2/state_edges_gen<XX>.json）

6番と7番は待ち時間を共有するため1回の実行で進めるが、確かめることは別々に定める。
アカウントは yang だけを使う（C2 の他のアカウント・inputs.py のアカウントとは UTXO が重ならない）。

--------------------------------------------------------------------------------
6番：K の境界（仕様 第6章 有効条件3：ブロック高 ≥ thread_id + K）
--------------------------------------------------------------------------------
  目的   レスが有効になる最初の高さが、ちょうど thread_id + K であることを本物のチェーンで確かめる。
  手順   1. yang がスレッド T5 を作成し、承認を待つ（T5 = その高さ）
         2. ノードの末尾が T5+K-2 になった直後に e_early を送る → T5+K-1 に入れば無効のはず
         3. ノードの末尾が T5+K-1 になった直後に e_ontime を送る → T5+K に入れば有効のはず
  判定   期待値は Tx が実際に入った高さから決める（高さ < T5+K なら無効、以上なら有効）。
         入ったブロックは選べないので、e_early が T5+K-1 に、e_ontime が T5+K に入ったか
         （境界の両側を試せたか）は INFO とする。外れたら状態ファイルを変えて再実行する。
  確認   - スレッド T5 の作成者・title
         - T5 のレスが、期待どおりのものだけ（無効なレスの行が残らない）
         - 有効なレスの author・fee・位置、last_pos
         - 再同期で変わらない、1ブロックずつ（再起動を挟む）でも一括と一致

--------------------------------------------------------------------------------
7番：手数料の見積もりと実サイズ（build_unsigned_tx、仕様 第12章）
--------------------------------------------------------------------------------
  目的   1〜2入力は inputs.py で確認済み。残りの端（P2PKH の入力が多い Tx、データ出力が最大の Tx）でも
         見積もりが実サイズ以上で、ずれが小さいことを確かめる。
  手順   T5 の承認直後（K 待ちの間）に、yang のプロフィール（key "memo"）を書く Tx を3件送る
         - f_in3   入力 P2PKH 3個、短いデータ
         - f_in5   入力 P2PKH 5個、短いデータ
         - f_max   入力1個、データ 368 バイト（OP_RETURN 80 + マルチシグ3出力）
  判定   見積もり = fee / 1000（fee_by_kb = 1,000,000 wat/kB なので）。署名後の size・vsize と比べる。
  確認   - すべての Tx（e_create・e_early・e_ontime を含む）で 見積もり ≥ vsize
         - P2PKH の入力だけなので、差（見積もり − vsize）は 0 以上 2×入力数 以下
           （署名の長さは 71〜73 バイトで、見積もりは最大の 73 を使うため）
         - f_in3 / f_in5 の入力数、f_max のデータ出力の形（vout 0 が OP_RETURN、続けてマルチシグ3出力）
         - プロフィール memo の最新値が、3件のうちチェーン順で最後のもの
         - （INFO）各Txの見積もり・size・vsize・差・実際の fee/kB

終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず検証できない・中断
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import cast

# c2lib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
from c2lib import (HERE, MAGIC, TESTNET_GEN, YANG, Pos, Sender, Sent, State, Utxo, block_count,
                   m_post, m_profile, m_thread_create, preflight, serialize_unsigned, tx_pos,
                   wait_confirmed)
import jsonrpc
from database import Database
from protocol import POST_DELAY_K
from transaction import MINIMUM_AMOUNT, MINIMUM_FEE_BY_KB, SIGNED_P2PKH_SCRIPTSIG_MAX
from verify import Checker, check_consistency, dump, fresh, query, sync_db

K = POST_DELAY_K
SPLIT_EACH = 6_000_000      # 作る UTXO 1つの額（c2lib の MIN_UTXO 0.05 MONA 以上）
SPLIT_COUNT = 14            # 作成1 + f_in3 3 + f_in5 5 + f_max 1 + レス2 + 予備2

TITLE5, DESC5 = "K の境界スレ", "T5+K-1 のレスは無効、T5+K から有効"
TEXTS = {"e_early": "T5+K-1 に入れば無効のレス", "e_ontime": "T5+K に入れば有効のレス"}
MEMO_KEY = "memo"
MEMOS = {
    "f_in3": "入力3個のTx",
    "f_in5": "入力5個のTx",
    "f_max": "データ368バイトのTx " + "x" * 326,     # body 362 バイト（下で確かめる）
}
N_INPUTS = {"f_in3": 3, "f_in5": 5, "f_max": 1}
BUILT = ("e_create", "f_in3", "f_in5", "f_max", "e_early", "e_ontime")    # build_unsigned_tx で組んだTx
LAST_PHASE = 5


def m_memo(name: str) -> bytes:
    return m_profile([(MEMO_KEY, MEMOS[name])])


# ================================================================================
# 送信
# ================================================================================

def _legacy_size(n_in: int, scripts: list[bytes]) -> int:
    """署名後の大きさ（入力は圧縮鍵の P2PKH として。build_unsigned_tx と同じ見積もり）"""
    return (4 + 1 + n_in * (32 + 4 + 1 + SIGNED_P2PKH_SCRIPTSIG_MAX + 4) + 1
            + sum(8 + 1 + len(s) for s in scripts) + 4)


def split(s: Sender) -> Sent:
    """yang の大きい UTXO から、yang 宛てに SPLIT_EACH の UTXO を SPLIT_COUNT 個作る"""
    outs = [(YANG.script, SPLIT_EACH)] * SPLIT_COUNT
    total = SPLIT_EACH * SPLIT_COUNT
    cands = sorted(s.pool.usable(YANG), key=lambda u: -u.amount)
    picked: list[Utxo] = []
    fee = 0
    for u in cands:
        picked.append(u)
        fee = MINIMUM_FEE_BY_KB * _legacy_size(len(picked), [sc for sc, _ in outs] + [YANG.script]) // 1000
        if sum(x.amount for x in picked) >= total + fee + MINIMUM_AMOUNT:
            break
    else:
        raise RuntimeError(f"yang の資金が足りません（{total / 1e8:.8f} MONA + 手数料が必要）")
    change = sum(x.amount for x in picked) - total - fee
    raw = serialize_unsigned(picked, outs + [(YANG.script, change)])
    # Sender._broadcast は c2lib 内部用だが、署名・testmempoolaccept・状態の記録をそのまま使う
    return s._broadcast("split", YANG, picked, raw)


def wait_tip(target: int, why: str) -> int:
    """ノードの末尾が target になるまで1秒ごとに確かめる（なった直後に送るため）。過ぎていたら注意を出す"""
    now = block_count()
    if now > target:
        print(f"  注意: すでに高さ {now} で、{target} を過ぎています（{why}）。そのまま送り、入った高さで判定します")
        return now
    last = -1
    while now < target:
        if now != last:
            print(f"  待機: 高さ {now} → {target}（{why}）", flush=True)
            last = now
        time.sleep(1)
        now = block_count()
    return now


def run(state: State) -> None:
    s = Sender(state)

    if state.phase < 1:
        print(f"[1/{LAST_PHASE}] yang の UTXO を分ける")
        if "split" not in state.sent:
            split(s)
        wait_confirmed(state, ["split"])
        state.phase = 1
        state.save()

    if state.phase < 2:
        print(f"[2/{LAST_PHASE}] スレッド T5 作成（6番）")
        if state.start_height == 0:
            state.start_height = block_count() + 1
            state.save()
            print(f"  検証の開始高: {state.start_height}")
        s.send("e_create", YANG, m_thread_create(TITLE5, DESC5))
        p = wait_confirmed(state, ["e_create"])
        state.marks["T5"] = p["e_create"].height
        state.phase = 2
        state.save()
        print(f"  T5 = {state.marks['T5']}")
    T5 = state.marks["T5"]

    if state.phase < 3:
        print(f"[3/{LAST_PHASE}] 入力の多いTx・データ最大のTx（7番、K 待ちの間に送る）")
        for name in ("f_in3", "f_in5", "f_max"):
            if name not in state.sent:
                s.send(name, YANG, m_memo(name), utxos=[s.pool.take(YANG) for _ in range(N_INPUTS[name])])
        state.phase = 3
        state.save()

    if state.phase < 4:
        tip = wait_tip(T5 + K - 2, "この直後に送るレスは T5+K-1 に入れば無効")
        print(f"[4/{LAST_PHASE}] e_early を送る（末尾 {tip}）")
        state.marks["early_sent_at"] = tip
        s.send("e_early", YANG, m_post(T5, TEXTS["e_early"]))
        state.phase = 4
        state.save()

    if state.phase < 5:
        tip = wait_tip(T5 + K - 1, "この直後に送るレスは T5+K に入れば有効")
        print(f"[5/{LAST_PHASE}] e_ontime を送る（末尾 {tip}）")
        state.marks["ontime_sent_at"] = tip
        s.send("e_ontime", YANG, m_post(T5, TEXTS["e_ontime"]))
        wait_confirmed(state, ["f_in3", "f_in5", "f_max", "e_early", "e_ontime"])
        state.phase = 5
        state.save()
    print("送信はすべて完了し、承認されました")


# ================================================================================
# 検証
# ================================================================================

def verify(state: State) -> int:
    if state.phase < LAST_PHASE:
        print("送信が最後まで済んでいません（edges.py send で続きから再開できます）")
        return 2
    S = state.sent
    P: dict[str, Pos] = {}
    for n in BUILT:
        p = tx_pos(S[n].txid)
        if p is None:
            print(f"未承認、または別の枝に入ったTxがあります: {n} {S[n].txid}")
            return 2
        P[n] = p
    start, H, T5 = state.start_height, block_count(), state.marks["T5"]
    print(f"検証: 高さ {start}..{H}  T5={T5}  T5+K={T5 + K}  magic={MAGIC:#06x}\n")
    c = Checker()

    path = HERE / f"c2_gen{state.gen:02x}_edges.db"
    fresh(path)
    c.eq("indexer: start..H の全ブロックを処理", sync_db(path, start, H), H - start + 1)
    check_consistency(c, path, start, H)

    # ================= 6番：K の境界 =================
    print("\n-- 6番：K の境界 --")
    for n, want in (("e_early", T5 + K - 1), ("e_ontime", T5 + K)):
        got = P[n].height
        sent_at = state.marks.get(f"{n.split('_')[1]}_sent_at", 0)
        side = "無効の側" if got < T5 + K else "有効の側"
        c.info(f"{n}: 末尾 {sent_at} で送信 → 高さ {got} に入った（{side}）"
               + ("" if got == want else f"。狙いは {want}"))
    tested = P["e_early"].height == T5 + K - 1 and P["e_ontime"].height == T5 + K
    c.info("境界の両側を試せた（T5+K-1 と T5+K）" if tested
           else "境界の両側は試せなかった。判定は入った高さで行う。両側を試すには状態ファイルを変えて再実行する")
    valid = [n for n in ("e_early", "e_ontime") if P[n].height >= T5 + K]
    invalid = [n for n in ("e_early", "e_ontime") if n not in valid]

    with Database(path, readonly=True) as db:
        t = db.get_thread(T5)
        c.ok("thread T5 が存在", t is not None)
        if t is not None:
            c.eq("thread T5: title / author = yang", (t["title"], bytes(t["author"])), (TITLE5, YANG.script))
        posts = db.get_posts(T5, limit=1000)
        c.eq("post T5: 高さ ≥ T5+K のレスだけが有効",
             [bytes(p["txid"]) for p in posts], [S[n].txid_bytes for n in sorted(valid, key=lambda n: P[n].pos)])
        by = {bytes(p["txid"]): p for p in posts}
        for n in valid:
            row = by.get(S[n].txid_bytes)
            if row is not None:
                c.eq(f"{n}: author / body / fee / 位置",
                     (bytes(row["author"]), row["body"], row["fee"], row["height"], row["txindex"]),
                     (YANG.script, TEXTS[n], S[n].fee, P[n].height, P[n].txindex))
        found = {cast(bytes, r[0]) for tb in ("post", "tip", "thread_meta", "profile")
                 for r in query(path, f"SELECT txid FROM {tb}")}
        left = [n for n in invalid if S[n].txid_bytes in found]
        c.eq("無効なレス（T5+K 未満）の行が残っていない", left, [])
        if t is not None:
            want_last = max([(T5 << 20) | t["txindex"]] + [P[n].pos for n in valid])
            c.eq("thread T5: last_pos", t["last_pos"], want_last)

        # ================= 7番：手数料の見積もりと実サイズ =================
        print("\n-- 7番：手数料の見積もりと実サイズ --")
        c.eq("f_in3 / f_in5 / f_max の入力数", [len(S[n].inputs) for n in N_INPUTS], list(N_INPUTS.values()))
        data = m_memo("f_max")
        outs = S["f_max"].outputs
        kinds = [int(sc[:2], 16) for sc, _ in outs]
        c.eq("f_max: データ 368 バイト、vout 0 が OP_RETURN、続けてマルチシグ3出力・お釣り",
             (len(data), kinds[0], kinds[1:4], len(outs)), (368, 0x6A, [0x51] * 3, 5))
        last_memo = max(N_INPUTS, key=lambda n: P[n].pos)
        c.eq(f"profile yang: memo の最新値がチェーン順で最後のもの（{last_memo}）",
             {r["k"]: r["v"] for r in db.get_latest_profile(YANG.script)}.get(MEMO_KEY), MEMOS[last_memo])

    print("\n手数料の見積もりと実サイズ（見積もりは入力を圧縮鍵の P2PKH として計算）")
    print(f"  {'Tx':<9}{'入力':>4}{'見積もり':>8}{'size':>6}{'vsize':>6}{'差':>5}{'実 fee/kB':>11}")
    under: list[str] = []
    too_far: list[str] = []
    for n in BUILT:
        tx = jsonrpc.rpc("getrawtransaction", [S[n].txid, True])
        size = int(tx["size"])
        vsize = int(tx.get("vsize", size))
        est = S[n].fee * 1000 // MINIMUM_FEE_BY_KB
        n_in = len(S[n].inputs)
        rate = S[n].fee * 1000 // vsize
        print(f"  {n:<9}{n_in:>4}{est:>8}{size:>6}{vsize:>6}{est - vsize:>5}{rate:>11,}")
        if est < vsize:
            under.append(n)
        if not 0 <= est - vsize <= 2 * n_in:
            too_far.append(n)
    c.eq("見積もり ≥ 実際の vsize（手数料が fee_by_kb を下回らない）", under, [])
    c.eq("差（見積もり − vsize）が 0 以上 2×入力数 以下", too_far, [])

    # ---- 再現性 ----
    print()
    before = dump(path)
    c.eq("再同期: 何も処理しない", sync_db(path, start, H), 0)
    c.ok("再同期: DBが変わらない", dump(path) == before)
    step = HERE / f"c2_gen{state.gen:02x}_edges_step.db"
    fresh(step)
    counts = [sync_db(step, start, h) for h in range(start, H + 1)]     # 毎回開き直す = 再起動
    c.ok("1ブロックずつ（再起動を挟む）: 各回1ブロック", all(n == 1 for n in counts))
    c.ok("1ブロックずつ: 一括のDBと全テーブル一致", dump(step) == before)

    print(f"\n結果: PASS {c.passed} / FAIL {c.failed}   DB: {path.name}")
    return 1 if c.failed else 0


# ================================================================================

def status(state: State) -> None:
    print(f"状態: {state.path}  magic={MAGIC:#06x}  完了フェーズ {state.phase}/{LAST_PHASE}  "
          f"開始高 {state.start_height or '-'}  現在高 {block_count()}")
    for k, v in state.marks.items():
        print(f"  {k} = {v}")
    for n in ("split", *BUILT):
        sent = state.sent.get(n)
        if sent is None:
            print(f"  {n:<9} 未送信")
            continue
        p = tx_pos(sent.txid)
        where = f"高さ {p.height} / txindex {p.txindex}" if p else "未承認"
        print(f"  {n:<9} {sent.txid}  入力 {len(sent.inputs)}  {where}")


def main() -> int:
    ap = argparse.ArgumentParser(description="層C2 追加：K の境界（6番）と手数料の見積もり（7番）")
    ap.add_argument("command", nargs="?", default="all", choices=("all", "send", "verify", "status"))
    ap.add_argument("--yes", action="store_true", help="送信前の確認を省く")
    ap.add_argument("--state", type=Path, default=HERE / f"state_edges_gen{TESTNET_GEN:02x}.json")
    args = ap.parse_args()

    assert len(m_memo("f_max")) == 368, len(m_memo("f_max"))
    state = State.load(args.state)
    if args.command == "status":
        status(state)
        return 0

    if args.command in ("all", "send") and state.phase < LAST_PHASE:
        preflight()
        if not args.yes:
            print("\nテストネットに8件のTx（UTXO の分割、スレッド作成、プロフィール3件、レス2件）を yang から送ります。"
                  "K ブロックの待ちを含めて15〜20分ほどかかります。")
            if input("続けますか [y/N]: ").strip().lower() != "y":
                print("中止しました")
                return 2
        try:
            run(state)
        except KeyboardInterrupt:
            print("\n中断しました。もう一度実行すると続きから再開します")
            return 2

    if args.command in ("all", "verify"):
        print()
        return verify(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
