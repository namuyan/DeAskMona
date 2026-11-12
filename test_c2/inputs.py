"""層C2 追加テスト：P2PKH 以外の入力（bech32 / p2sh-segwit）での書き込みと投げ銭

  python test_c2/inputs.py            準備・送信（途中からでも続きから）→ 検証
  python test_c2/inputs.py send       準備・送信だけ
  python test_c2/inputs.py verify     検証だけ（送信が全部承認されてから）
  python test_c2/inputs.py status     アカウント・送ったTx・承認状況

  --yes        送信前の確認を省く
  --state PATH 状態ファイル（既定 test_c2/state_inputs_gen<XX>.json）

アカウント（初回に wallet で作り、<状態ファイル名>.accounts.json に記録する）
  seg   bech32（tmona1q…、P2WPKH）
  nest  p2sh-segwit（P2SH）
  twin  seg と同じ鍵の P2PKH。scriptPubKey が違うので、プロトコル上は seg と別の投稿者
        （wallet が legacy で、この鍵の P2PKH を自分のものと認めるときだけ使う。認めなければ省く）
  yang  c2lib の P2PKH アカウント（比較用）

流れ
  1. 資金：c2lib の4アカウントの UTXO から、seg / nest / twin / yang に小さい UTXO を配る
  2. seg がスレッド T3 を作成、各アカウントのプロフィール
  3. T3 + K 以降：作成者 seg のメタ（twin のメタは無効）、各アカウントのレス、入力の混在
  4. 投げ銭（有効4件、自己宛と宛先違い（同じ鍵の別アドレス）は無効）
  検証：開始高から空のDBで indexer を実行し、author / target / fee が scriptPubKey どおりか確かめる。
        あわせて手数料の見積もり（build_unsigned_tx）と実サイズを比べる（INFO と、見積もり ≥ vsize の確認）

終了コード: 0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず検証できない
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, cast

# c2lib を最初に import する（環境変数の確認と、ソースのあるディレクトリを import パスに入れる）
from c2lib import (HERE, MAGIC, TESTNET_GEN, USERS, YANG, Pos, Sender, Sent, State, User, Utxo,
                   block_count, m_post, m_profile, m_thread_create, m_thread_meta, m_tip,
                   preflight, serialize_unsigned, tx_pos, wait_confirmed, wait_height, wallet)
import jsonrpc
from address import Address
from database import Database
from protocol import POST_DELAY_K
from transaction import MINIMUM_AMOUNT, MINIMUM_FEE_BY_KB, SIGNED_P2PKH_SCRIPTSIG_MAX
from verify import Checker, check_consistency, dump, fresh, query, sync_db, tips_of

K = POST_DELAY_K
FUND_EACH = 6_000_000       # 配る UTXO 1つの額（c2lib の MIN_UTXO 0.05 MONA 以上）
FUND_COUNT = {"seg": 8, "nest": 5, "twin": 5, "yang": 6}
TIP = 100_000

TITLE, DESC = "入力の種類スレ", "bech32 と p2sh-segwit の入力を確かめる"
DESC_NEW = "説明を更新（作成者 seg）"
NAMES = {"seg": "せぐ", "nest": "ねすと", "twin": "ついん"}
TEXTS: dict[str, str] = {
    "s_post": "bech32（P2WPKH）から",
    "n_post": "p2sh-segwit から",
    "y_post": "P2PKH から",
    "t_post": "seg と同じ鍵の P2PKH から",
    "mix_sy": "vin[0] が seg、vin[1] が yang",
    "mix_yn": "vin[0] が yang、vin[1] が nest",
}
# 投げ銭：名前 → (投げ主, 受取人, 対象レス)
TIPS_VALID: dict[str, tuple[str, str, str]] = {
    "tip_y2s": ("yang", "seg", "s_post"),
    "tip_n2y": ("nest", "yang", "y_post"),
    "tip_s2n": ("seg", "nest", "n_post"),
    "tip_t2s": ("twin", "seg", "s_post"),       # 同じ鍵でも別の投稿者なので自己投げ銭ではない
}
WANT_KIND = {"seg": "p2wpkh", "nest": "p2sh", "twin": "p2pkh", "yang": "p2pkh"}


# ================================================================================
# アカウント
# ================================================================================

@dataclass(frozen=True)
class Accounts:
    seg: User
    nest: User
    twin: Optional[User]

    @property
    def by_name(self) -> dict[str, User]:
        d = {"seg": self.seg, "nest": self.nest, "yang": YANG}
        if self.twin is not None:
            d["twin"] = self.twin
        return d


def accounts_path(state: State) -> Path:
    return state.path.with_suffix(".accounts.json")


def load_accounts(state: State) -> Optional[Accounts]:
    path = accounts_path(state)
    if not path.exists():
        return None
    d = json.loads(path.read_text(encoding="utf-8"))
    twin = d.get("twin")
    return Accounts(User("seg", str(d["seg"])), User("nest", str(d["nest"])),
                    User("twin", str(twin)) if twin else None)


def create_accounts(state: State) -> Accounts:
    """wallet で bech32 / p2sh-segwit のアドレスを作り、seg と同じ鍵の P2PKH を求める"""
    seg = str(wallet("getnewaddress", ["c2_seg", "bech32"]))
    nest = str(wallet("getnewaddress", ["c2_nest", "p2sh-segwit"]))
    for name, addr in (("seg", seg), ("nest", nest)):
        kind = Address.from_string(addr).kind
        if kind != WANT_KIND[name]:
            sys.exit(f"{name}: {addr} は {kind} です（{WANT_KIND[name]} のはず）")
    pubkey = bytes.fromhex(str(wallet("getaddressinfo", [seg])["pubkey"]))
    twin: Optional[str] = Address.from_pubkey(pubkey).encode()
    if not wallet("getaddressinfo", [twin]).get("ismine"):
        print(f"  注意: wallet が {twin}（seg と同じ鍵の P2PKH）を自分のものと認めないので、twin は省きます")
        twin = None
    accounts_path(state).write_text(
        json.dumps({"seg": seg, "nest": nest, "twin": twin}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    acc = load_accounts(state)
    assert acc is not None
    return acc


# ================================================================================
# 送信
# ================================================================================

def phase_names(acc: Accounts) -> list[list[str]]:
    tw = acc.twin is not None
    return [
        ["fund"],
        ["s_create", "s_prof", "n_prof"] + (["t_prof"] if tw else []),
        ["s_meta", "s_post", "n_post", "y_post", "mix_sy", "mix_yn"] + (["t_meta", "t_post"] if tw else []),
        ["tip_y2s", "tip_n2y", "tip_s2n", "tip_s2s"] + (["tip_t2s", "tip_y2t"] if tw else []),
    ]


def _legacy_size(n_in: int, scripts: list[bytes]) -> int:
    """署名後の大きさ（入力は圧縮鍵の P2PKH として。build_unsigned_tx と同じ見積もり）"""
    return (4 + 1 + n_in * (32 + 4 + 1 + SIGNED_P2PKH_SCRIPTSIG_MAX + 4) + 1
            + sum(8 + 1 + len(s) for s in scripts) + 4)


def fund(s: Sender, acc: Accounts) -> Sent:
    """c2lib の4アカウントの UTXO（大きい順）から、各アカウントに FUND_EACH の UTXO を配る"""
    outs: list[tuple[bytes, int]] = []
    for name, user in acc.by_name.items():
        outs += [(user.script, FUND_EACH)] * FUND_COUNT[name]
    total = sum(a for _, a in outs)
    cands = sorted(((u, x) for u in USERS for x in s.pool.usable(u)), key=lambda p: -p[1].amount)
    picked: list[tuple[User, Utxo]] = []
    fee = 0
    for pair in cands:
        picked.append(pair)
        owner = picked[0][0]
        fee = MINIMUM_FEE_BY_KB * _legacy_size(len(picked), [sc for sc, _ in outs] + [owner.script]) // 1000
        if sum(x.amount for _, x in picked) >= total + fee + MINIMUM_AMOUNT:
            break
    else:
        raise RuntimeError(f"資金が足りません（{total / 1e8:.8f} MONA + 手数料が必要）")
    owner = picked[0][0]
    utxos = [x for _, x in picked]
    change = sum(x.amount for x in utxos) - total - fee
    raw = serialize_unsigned(utxos, outs + [(owner.script, change)])
    # Sender._broadcast は c2lib 内部用だが、署名・testmempoolaccept・状態の記録をそのまま使う
    return s._broadcast("fund", owner, utxos, raw)


def actions(acc: Accounts, state: State) -> dict[str, Callable[[Sender], Sent]]:
    seg, nest, yang, twin = acc.seg, acc.nest, YANG, acc.twin

    def t3() -> int:
        return state.marks["T3"]

    def short(name: str) -> bytes:
        return state.sent[name].short

    a: dict[str, Callable[[Sender], Sent]] = {
        "fund": lambda s: fund(s, acc),
        "s_create": lambda s: s.send("s_create", seg, m_thread_create(TITLE, DESC)),
        "s_prof": lambda s: s.send("s_prof", seg, m_profile([("name", NAMES["seg"])])),
        "n_prof": lambda s: s.send("n_prof", nest, m_profile([("name", NAMES["nest"])])),
        "s_meta": lambda s: s.send("s_meta", seg, m_thread_meta(t3(), [("description", DESC_NEW)])),
        "s_post": lambda s: s.send("s_post", seg, m_post(t3(), TEXTS["s_post"])),
        "n_post": lambda s: s.send("n_post", nest, m_post(t3(), TEXTS["n_post"])),
        "y_post": lambda s: s.send("y_post", yang, m_post(t3(), TEXTS["y_post"])),
        # 入力の混在：投稿者は vin[0]。お釣りは vin[0] の持ち主に返す
        "mix_sy": lambda s: s.send("mix_sy", seg, m_post(t3(), TEXTS["mix_sy"]),
                                   utxos=[s.pool.take(seg), s.pool.take(yang)]),
        "mix_yn": lambda s: s.send("mix_yn", yang, m_post(t3(), TEXTS["mix_yn"]),
                                   utxos=[s.pool.take(yang), s.pool.take(nest)]),
        "tip_y2s": lambda s: s.send("tip_y2s", yang, m_tip(t3(), short("s_post")), pay=[(seg, TIP)]),
        "tip_n2y": lambda s: s.send("tip_n2y", nest, m_tip(t3(), short("y_post")), pay=[(yang, TIP)]),
        "tip_s2n": lambda s: s.send("tip_s2n", seg, m_tip(t3(), short("n_post")), pay=[(nest, TIP)]),
        "tip_s2s": lambda s: s.send("tip_s2s", seg, m_tip(t3(), short("s_post")), pay=[(seg, TIP)]),
    }
    if twin is not None:
        tw: User = twin
        a.update({
            "t_prof": lambda s: s.send("t_prof", tw, m_profile([("name", NAMES["twin"])])),
            # 作成者は seg。同じ鍵でも scriptPubKey が違うので無効
            "t_meta": lambda s: s.send("t_meta", tw, m_thread_meta(t3(), [("description", "なりすまし")])),
            "t_post": lambda s: s.send("t_post", tw, m_post(t3(), TEXTS["t_post"])),
            "tip_t2s": lambda s: s.send("tip_t2s", tw, m_tip(t3(), short("s_post")), pay=[(seg, TIP)]),
            # s_post の投稿者は seg。同じ鍵の twin に払っても宛先違いで無効
            "tip_y2t": lambda s: s.send("tip_y2t", yang, m_tip(t3(), short("s_post")), pay=[(tw, TIP)]),
        })
    return a


def run(state: State, acc: Accounts) -> None:
    s = Sender(state)
    acts = actions(acc, state)
    phases = phase_names(acc)
    titles = ("資金を配る", "スレッドT3作成・プロフィール", "メタ・レス・入力の混在", "投げ銭")
    for i, names in enumerate(phases, start=1):
        if state.phase >= i:
            continue
        if i == 2 and state.start_height == 0:
            state.start_height = block_count() + 1
            state.save()
            print(f"検証の開始高: {state.start_height}")
        if i == 3:
            T3 = state.marks["T3"]
            wait_height(T3 + K - 1, f"次のブロックから T3={T3} へのレスが有効")
        print(f"[{i}/{len(phases)}] {titles[i - 1]}")
        for n in names:
            if n not in state.sent:
                acts[n](s)
        p = wait_confirmed(state, names)
        if i == 2:
            state.marks["T3"] = p["s_create"].height
            print(f"  T3 = {state.marks['T3']}")
        state.phase = i
        state.save()
    print("送信はすべて完了し、承認されました")


# ================================================================================
# 検証
# ================================================================================

def verify(state: State, acc: Accounts) -> int:
    phases = phase_names(acc)
    if state.phase < len(phases):
        print("送信が最後まで済んでいません（inputs.py send で続きから再開できます）")
        return 2
    S = state.sent
    names = [n for ph in phases[1:] for n in ph]
    P: dict[str, Pos] = {}
    for n in names:
        p = tx_pos(S[n].txid)
        if p is None:
            print(f"未承認、または別の枝に入ったTxがあります: {n} {S[n].txid}")
            return 2
        P[n] = p
    users = acc.by_name
    tw = acc.twin is not None

    def script(user_name: str) -> bytes:
        return users[user_name].script

    start, H, T3 = state.start_height, block_count(), state.marks["T3"]
    print(f"検証: 高さ {start}..{H}  T3={T3}  magic={MAGIC:#06x}  twin={'あり' if tw else 'なし'}\n")
    c = Checker()

    # ---- 前提 ----
    posts = [n for n in phases[2] if n not in ("s_meta", "t_meta")]
    early = [n for n in posts if P[n].height < T3 + K]
    c.eq("前提: レスはすべて T3+K 以降に入った", early, [])

    # ---- アドレス文字列の解釈がノードと一致 ----
    for name, user in users.items():
        info = wallet("getaddressinfo", [user.addr])
        spk = bytes.fromhex(str(info["scriptPubKey"]))
        c.eq(f"{name}: scriptPubKey がノードと一致・形式 {WANT_KIND[name]}",
             (user.script, Address(user.script).kind), (spk, WANT_KIND[name]))
        enc = Address(user.script).encode()
        if enc == user.addr:
            c.ok(f"{name}: scriptPubKey から元のアドレス文字列に戻る（{enc}）", True)
        else:
            # p2sh はバージョンバイトが2種類あるので、表示の形が wallet と違うことがある
            c.info(f"{name}: 表示用の文字列 {enc}（wallet の表記 {user.addr}）")

    # ---- indexer 実行 ----
    path = HERE / f"c2_gen{state.gen:02x}_inputs.db"
    fresh(path)
    c.eq("indexer: start..H の全ブロックを処理", sync_db(path, start, H), H - start + 1)
    check_consistency(c, path, start, H)

    with Database(path, readonly=True) as db:
        # ---- スレッド ----
        t = db.get_thread(T3)
        c.ok("thread T3 が存在", t is not None)
        if t is not None:
            c.eq("thread T3: author = seg（P2WPKH、22バイト）",
                 (bytes(t["author"]), len(bytes(t["author"]))), (script("seg"), 22))
            c.eq("thread T3: title / txid", (t["title"], bytes(t["txid"])), (TITLE, S["s_create"].txid_bytes))
        c.eq("thread_meta T3: 作成者 seg のメタだけ反映" + ("（twin は無効）" if tw else ""),
             {r["k"]: r["v"] for r in db.get_thread_meta(T3)}, {"description": DESC_NEW})

        # ---- レス ----
        want = sorted(posts, key=lambda n: P[n].pos)
        got = db.get_posts(T3, limit=1000)
        c.eq("post T3: 有効なレスが取り込み順に並ぶ",
             [bytes(p["txid"]).hex() for p in got], [S[n].txid_bytes.hex() for n in want])
        by_txid = {bytes(p["txid"]): p for p in got}
        for n in want:
            row = by_txid.get(S[n].txid_bytes)
            if row is None:
                continue
            c.eq(f"post {n}: author（{S[n].user}）/ body / fee / 位置",
                 (bytes(row["author"]), row["body"], row["fee"], row["height"], row["txindex"]),
                 (script(S[n].user), TEXTS[n], S[n].fee, P[n].height, P[n].txindex))
        c.eq("mix_sy / mix_yn: 入力2つ", [len(S[n].inputs) for n in ("mix_sy", "mix_yn")], [2, 2])

        # ---- 投げ銭 ----
        valid_tips = [n for n in TIPS_VALID if n in S]
        tips = tips_of(path, T3)
        c.eq("tip T3: 有効な投げ銭だけ（自己宛" + ("・同じ鍵の別アドレス宛" if tw else "") + "は無効）",
             [bytes(x["txid"]) for x in tips], [S[n].txid_bytes for n in sorted(valid_tips, key=lambda n: P[n].pos)])
        by_tip = {bytes(x["txid"]): x for x in tips}
        for n in valid_tips:
            x = by_tip.get(S[n].txid_bytes)
            if x is None:
                continue
            frm, to, target = TIPS_VALID[n]
            c.eq(f"{n}: author（{frm}）/ target（{to}）/ amount / fee / target_stxid",
                 (bytes(x["author"]), bytes(x["target"]), x["amount"], x["fee"], bytes(x["target_stxid"]).hex()),
                 (script(frm), script(to), TIP, S[n].fee, S[target].txid[:8]))
        received = TIP * sum(1 for n in valid_tips if TIPS_VALID[n][1] == "seg")
        sent_ = TIP * sum(1 for n in valid_tips if TIPS_VALID[n][0] == "seg")
        totals = db.get_tip_totals(script("seg"))
        c.eq("seg の投げ銭の合計（送った / 受け取った）", (totals.sent, totals.received), (sent_, received))

        # ---- プロフィール ----
        got_prof = {n: {r["k"]: r["v"] for r in db.get_latest_profile(script(n))} for n in NAMES if n in users}
        c.eq("profile: アカウントごとに別のプロフィール", got_prof,
             {n: {"name": NAMES[n]} for n in NAMES if n in users})

    # ---- 無効なTxはどのテーブルにも残らない ----
    invalid = ["tip_s2s"] + (["t_meta", "tip_y2t"] if tw else [])
    bad = {S[n].txid_bytes: n for n in invalid}
    found = [cast(bytes, r[0]) for tb in ("thread", "thread_meta", "post", "tip", "profile")
             for r in query(path, f"SELECT txid FROM {tb}")]
    left = sorted({bad[t] for t in found if t in bad})
    c.eq("無効なTxの行が残っていない", left, [])

    # ---- 再同期 ----
    before = dump(path)
    c.eq("再同期: 何も処理しない", sync_db(path, start, H), 0)
    c.ok("再同期: DBが変わらない", dump(path) == before)

    # ---- 手数料の見積もりと実サイズ ----
    # build_unsigned_tx は fee = 1,000,000 wat/kB × 見積もりサイズ なので、見積もり = fee / 1000
    print("\n手数料の見積もりと実サイズ（見積もりは入力を圧縮鍵の P2PKH として計算）")
    print(f"  {'Tx':<9}{'入力':>4}{'見積もり':>8}{'size':>6}{'vsize':>6}{'差':>5}{'実 fee/kB':>11}")
    under = []
    for n in names:
        tx = jsonrpc.rpc("getrawtransaction", [S[n].txid, True])
        size = int(tx["size"])
        vsize = int(tx.get("vsize", size))
        est = S[n].fee * 1000 // MINIMUM_FEE_BY_KB
        rate = S[n].fee * 1000 // vsize
        print(f"  {n:<9}{len(S[n].inputs):>4}{est:>8}{size:>6}{vsize:>6}{est - vsize:>5}{rate:>11,}")
        if est < vsize:
            under.append(n)
    c.eq("見積もり ≥ 実際の vsize（手数料が fee_by_kb を下回らない）", under, [])

    print(f"\n結果: PASS {c.passed} / FAIL {c.failed}   DB: {path.name}")
    return 1 if c.failed else 0


# ================================================================================

def status(state: State, acc: Optional[Accounts]) -> None:
    print(f"状態: {state.path}  magic={MAGIC:#06x}  完了フェーズ {state.phase}/4  "
          f"開始高 {state.start_height or '-'}  現在高 {block_count()}")
    if acc is None:
        print("  アカウントは未作成です")
        return
    for name, user in acc.by_name.items():
        print(f"  {name:<5} {user.addr}")
    for k, v in state.marks.items():
        print(f"  {k} = {v}")
    for i, names in enumerate(phase_names(acc), start=1):
        print(f"[{i}]")
        for n in names:
            sent = state.sent.get(n)
            if sent is None:
                print(f"  {n:<9} 未送信")
                continue
            p = tx_pos(sent.txid)
            where = f"高さ {p.height} / txindex {p.txindex}" if p else "未承認"
            print(f"  {n:<9} {sent.txid}  {sent.user:<5} {where}")


def main() -> int:
    ap = argparse.ArgumentParser(description="層C2 追加：P2PKH 以外の入力")
    ap.add_argument("command", nargs="?", default="all", choices=("all", "send", "verify", "status"))
    ap.add_argument("--yes", action="store_true", help="送信前の確認を省く")
    ap.add_argument("--state", type=Path, default=HERE / f"state_inputs_gen{TESTNET_GEN:02x}.json")
    args = ap.parse_args()

    state = State.load(args.state)
    acc = load_accounts(state)
    if args.command == "status":
        status(state, acc)
        return 0

    if args.command in ("all", "send") and (acc is None or state.phase < len(phase_names(acc))):
        preflight()
        if not args.yes:
            print("\nテストネットに約25件のTxを送ります（初回は wallet に bech32 / p2sh-segwit のアドレスを作ります）。"
                  "承認待ちを含めて20〜30分ほどかかります。")
            if input("続けますか [y/N]: ").strip().lower() != "y":
                print("中止しました")
                return 2
        if acc is None:
            acc = create_accounts(state)
        for name, user in acc.by_name.items():
            print(f"  {name:<5} {user.addr}")
        try:
            run(state, acc)
        except KeyboardInterrupt:
            print("\n中断しました。もう一度実行すると続きから再開します")
            return 2

    if args.command in ("all", "verify"):
        if acc is None:
            print("アカウントがありません（先に inputs.py send を実行してください）")
            return 2
        print()
        return verify(state, acc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
