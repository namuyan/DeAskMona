"""層C2のシナリオ（送信側）

C1 の build_board と同じ考え方で、有効・無効のTxを混ぜてテストネットに流す。
本物のチェーンではブロックへの入り方を指定できないので、フェーズごとに承認を待ち、
次のフェーズに必要な高さ（thread_id、thread_id + K）が決まってから送る。

  1. スレッドT作成、同じブロックの2つ目（Tの子Tx）、プロフィール
  2. Tへのメタ（有効・title入り・他人）、K未満のレス、スレッドT2作成
  3. T + K 以降：レス（各レイアウト、入力を混ぜたTx、データ出力の間に送金、magic/ver違い、存在しないスレッド）
  4. T2 + K 以降：投げ銭（有効・自己宛・宛先違い・対象なし）、プロフィールの削除、T2へのレス

どこで止めても、もう一度実行すれば送信済みのTxは飛ばして続きから再開する。
"""
from __future__ import annotations

from c2lib import (BOSSHI, MOCHA, RADEO, YANG, TESTNET_GEN, Sender, State,
                   block_count, m_post, m_profile, m_thread_create, m_thread_meta, m_tip,
                   wait_confirmed, wait_height)
from protocol import POST_DELAY_K
from txobj import make_multisig_script, make_opreturn_script

K = POST_DELAY_K

TITLE_T, DESC_T = "C2雑談スレ", "テストネットの実Txで確認"
TITLE_DUP = "同じブロックの2つ目"
TITLE_T2 = "2つ目のスレ"
DESC_NEW, HOMEPAGE = "説明を更新", "http://example.com"
LONG_TEXT = "あ" * 110          # 本文 330 bytes → Tx全体 341 bytes（OP_RETURN + マルチシグ3出力）
NO_THREAD = 1                   # 存在しないスレッド
NO_POST_STXID = bytes(4)        # どのレスとも一致しない short txid
TIP1, TIP2 = 100_000, 50_000

# レイアウト確認用のレス：Tx全体のバイト数 → (vout 0 の先頭バイト, データ出力の数)
LAYOUTS = {12: (0x6A, 1), 80: (0x6A, 1), 81: (0x6A, 2), 96: (0x51, 1), 200: (0x6A, 3), 368: (0x6A, 4)}
LAYOUT_NAMES = tuple(f"layout_{n}" for n in LAYOUTS)

TEXTS: dict[str, str] = {
    "post1": "こんにちは",
    "post2": LONG_TEXT,
    "mixed": "混ぜた入力",
    "between_ok": "y" * 100,
    "post_t2": "2つ目への書き込み",
    "post_early": "早すぎ",
    **{f"layout_{n}": "x" * (n - 11) for n in LAYOUTS},
}

PHASES: tuple[tuple[str, ...], ...] = (
    ("create", "create_dup", "prof_yang", "prof_mocha"),
    ("post_early", "meta", "meta_title", "meta_hijack", "create2"),
    ("post1", "post2", *LAYOUT_NAMES, "mixed", "between_bad", "between_ok",
     "magic_main", "magic_other", "ver2", "no_thread"),
    ("tip1", "tip_self", "tip_wrong", "tip2", "tip_nopost", "prof_del", "post_t2"),
)

# T のレスとして有効になるもの（post_early は前提どおり K 未満に入った場合は無効）
VALID_POSTS_T = ("post1", "post2", *LAYOUT_NAMES, "mixed", "between_ok")
# どのテーブルにも行が残らないもの（create_dup / post_early は入ったブロック次第なので別扱い）
ALWAYS_INVALID = ("meta_title", "meta_hijack", "between_bad", "magic_main", "magic_other",
                  "ver2", "no_thread", "tip_self", "tip_wrong", "tip_nopost")


def other_magic() -> int:
    """このテストの世代とは別の世代の magic"""
    g = (TESTNET_GEN + 1) & 0xFF
    if g == 0xDE:
        g = (g + 1) & 0xFF
    return 0xDE00 | g


# ================================================================================

def _phase1(s: Sender) -> None:
    print("[1/4] スレッドT作成・同じブロックの2つ目・プロフィール")
    create = s.send("create", YANG, m_thread_create(TITLE_T, DESC_T))
    # create のお釣りを使う子Tx。create より前には並ばないので、同じブロックに入れば必ず「2つ目」
    s.send("create_dup", YANG, m_thread_create(TITLE_DUP, ""), utxos=[create.change])
    s.send("prof_yang", YANG, m_profile([("name", "やん"), ("bio", "よろしく")]))
    s.send("prof_mocha", MOCHA, m_profile([("name", "もか")]))
    p = wait_confirmed(s.state, PHASES[0])
    s.state.marks["T"] = p["create"].height
    print(f"  T = {p['create'].height}")
    if p["create_dup"].height != p["create"].height:
        print("  注意: create_dup が別のブロックに入りました（独立したスレッドとして検証します）")


def _phase2(s: Sender) -> None:
    T = s.state.marks["T"]
    print(f"[2/4] Tへのメタ・K未満のレス・スレッドT2作成")
    if "post_early" not in s.state.sent and block_count() >= T + K - 1:
        print("  注意: すでに T+K-1 に達しています。post_early は有効なレスとして検証します")
    s.send("post_early", BOSSHI, m_post(T, TEXTS["post_early"]))
    s.send("meta", YANG, m_thread_meta(T, [("description", DESC_NEW), ("homepage", HOMEPAGE)]))
    s.send("meta_title", YANG, m_thread_meta(T, [("title", "タイトル変更")]))
    s.send("meta_hijack", RADEO, m_thread_meta(T, [("homepage", "http://evil.example")]))
    s.send("create2", RADEO, m_thread_create(TITLE_T2, ""))
    p = wait_confirmed(s.state, PHASES[1])
    s.state.marks["T2"] = p["create2"].height
    print(f"  T2 = {p['create2'].height}")


def _phase3(s: Sender) -> None:
    T = s.state.marks["T"]
    wait_height(T + K - 1, f"次のブロックから T={T} へのレスが有効")
    print(f"[3/4] Tへのレス（各レイアウト・入力の混在・無効な形）")
    s.send("post1", BOSSHI, m_post(T, TEXTS["post1"]))
    s.send("post2", MOCHA, m_post(T, TEXTS["post2"]))
    for name in LAYOUT_NAMES:
        s.send(name, RADEO, m_post(T, TEXTS[name]))
    # 投稿者は vin[0]（mocha）。yang のUTXOを混ぜ、お釣りも yang に返す
    if "mixed" not in s.state.sent:
        s.send("mixed", MOCHA, m_post(T, TEXTS["mixed"]),
               utxos=[s.pool.take(MOCHA), s.pool.take(YANG)], change=YANG)
    # データ出力の間に通常の送金を挟むと連結できず無効。同じ内容の正しい形は有効
    data = m_post(T, TEXTS["between_ok"])
    assert len(data) == 111     # OP_RETURN 47 + 鍵2つ（64）
    keys = [data[47 + i * 32: 47 + (i + 1) * 32] for i in range(2)]
    s.send_outputs("between_bad", BOSSHI, [(make_opreturn_script(data[:47]), 0),
                                           (MOCHA.script, 100_000),
                                           (make_multisig_script(keys), 78_000)])
    s.send("between_ok", BOSSHI, data)
    s.send("magic_main", YANG, m_post(T, "メインネットのmagic", magic=0xDEDE))
    s.send("magic_other", YANG, m_post(T, "別の世代のmagic", magic=other_magic()))
    s.send("ver2", YANG, m_post(T, "未来のバージョン", ver=2))
    s.send("no_thread", MOCHA, m_post(NO_THREAD, "存在しないスレッド"))
    wait_confirmed(s.state, PHASES[2])


def _phase4(s: Sender) -> None:
    T, T2 = s.state.marks["T"], s.state.marks["T2"]
    wait_height(T2 + K - 1, f"次のブロックから T2={T2} へのレスが有効")
    print(f"[4/4] 投げ銭・プロフィールの削除・T2へのレス")
    post1, post2 = s.state.sent["post1"], s.state.sent["post2"]
    s.send("tip1", MOCHA, m_tip(T, post1.short), pay=[(BOSSHI, TIP1)])
    s.send("tip_self", BOSSHI, m_tip(T, post1.short), pay=[(BOSSHI, TIP1)])
    s.send("tip_wrong", RADEO, m_tip(T, post2.short), pay=[(BOSSHI, TIP2)])
    s.send("tip2", RADEO, m_tip(T, post2.short, "いいね"), pay=[(MOCHA, TIP2)])
    s.send("tip_nopost", MOCHA, m_tip(T, NO_POST_STXID), pay=[(BOSSHI, TIP2)])
    s.send("prof_del", YANG, m_profile([("bio", "")]))
    s.send("post_t2", RADEO, m_post(T2, TEXTS["post_t2"]))
    wait_confirmed(s.state, PHASES[3])


def run_phases(state: State) -> None:
    s = Sender(state)
    if state.start_height == 0:
        state.start_height = block_count() + 1
        state.save()
    print(f"検証の開始高: {state.start_height}")
    for i, phase in enumerate((_phase1, _phase2, _phase3, _phase4), start=1):
        if state.phase < i:
            phase(s)
            state.phase = i
            state.save()
    print("送信はすべて完了し、承認されました")
