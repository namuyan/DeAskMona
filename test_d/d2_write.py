"""層D：D2 書き込みの往復（約12件の Tx を送る）

WebAPI の /tx/build/* で組んだ Tx を wallet で署名し（Mpurse の代わり）、WebAPI の /tx/broadcast で送り、
indexer に取り込まれて読み取りAPI に出るまでを確かめる。あわせて、build の費用の内訳と実際の Tx、
UTXO の候補からの選び方、手数料の見積もりと vsize、送らずに確かめられる拒否（409 / 400 / 422）を見る。

  フェーズ1  準備（mocha の小さい UTXO 4個）・スレッド T6 の作成（yang）・radeo のプロフィール（全 key）・
             層C2 のスレッド T へのレス2件（bosshi の短い本文、mocha の 340 バイトの本文）→ 承認待ち
  事前の検査  T6 が waiting の間に：T6 へのレスの build が 409、作成者以外のメタが 409、自分のレスへの投げ銭が 400、
             残高不足・dust 未満が 400、P2PKH 以外の送信者・未定義のフィールドが 422、
             未署名の Tx と別の magic の Tx の broadcast が 400（ノードには届かない）
  フェーズ2  T6+K-1 まで待ってから：T6 のメタ（description と tags）、T6 へのレス、
             小さい UTXO 4個だけを候補にした投げ銭（入力が複数になる）、segwit の投稿者（seg）のレスへの投げ銭、
             radeo のプロフィールの一部削除 → 承認待ち
  検証       DB を末尾まで同期し、送った Tx ごとに build の応答と実際の Tx を比べ、読み取りAPI の応答を確かめる
"""
from __future__ import annotations

import struct
import sys
from typing import Optional

from dlib import (BOSSHI, C2_DIR, DB_PATH, DUST, FEE_BY_KB, GEN, HERE, MAGIC, MOCHA, RADEO, YANG, ApiSender,
                  ApiServer, Checker, DState, JsonDict, Resp, SentTx, User, Utxo, arr, db_latest, decode_tx,
                  ensure_db, load_json, num, obj, preflight, prevout, send_split, sign, start_height, text,
                  tx_known, tx_pos, tx_vsize, txid_of, wait_confirmed, wait_height)
from address import Address, Container, ScriptSig
from protocol import HEADER_SIZE, read_data_stream
from transaction import build_unsigned_tx
from txobj import Txid

K = 6
STATE = HERE / f"state_d2_{GEN}.json"
LOG = HERE / f"d2_{GEN}.api.log"

SMALL = (200_000, 250_000, 300_000, 350_000)        # 入力が複数になる投げ銭の候補（mocha）
TITLE6, DESC6 = "層Dスレ", "WebAPI から作成\n2行目"
DESC6_NEW = "説明を更新（層D）"
TAGS_IN, TAGS_OUT = " 層D , テスト ", "層D,テスト"      # API が前後の空白を除いて保存する
POST_T = "層Dからの書き込み"
POST_MAX = "あ" * 113 + "x"                          # 340 バイト（UI の上限）→ OP_RETURN + マルチシグ
POST_T6 = "T6 への最初の書き込み"
PROF_SET = {"name": "らでおD", "bio": "層Dで設定\n2行目", "icon": "🐈",
            "url1": "https://example.com/d", "url2": "http://example.org/"}
PROF_DEL = {"bio": "", "url2": ""}
PROF_FINAL = {"name": "らでおD", "icon": "🐈", "url1": "https://example.com/d"}
TIP_MULTI, TIP_SEG = 100_000, 78_000
MTYPE = {"thread_create": 0x01, "thread_meta": 0x02, "thread_post": 0x10, "thread_tipping": 0x11,
         "profile_meta": 0x20}
PHASE1 = ("split", "create", "prof_set", "post_t", "post_max")


class Context:
    """層C2 の状態ファイルから読む、書き込み先と segwit のアカウント"""

    def __init__(self) -> None:
        c2 = load_json(C2_DIR / f"state_{GEN}.json")
        if c2 is None or "T" not in obj(c2["marks"]):
            sys.exit("層C2 のスレッド T が分かりません（test_c2/state_gen01.json が要ります）")
        self.T = num(obj(c2["marks"])["T"])
        inp = load_json(C2_DIR / f"state_inputs_{GEN}.json")
        acc = load_json(C2_DIR / f"state_inputs_{GEN}.accounts.json")
        self.T3: Optional[int] = None
        self.seg: Optional[str] = None
        self.s_post: Optional[str] = None
        if inp is not None and acc is not None and "T3" in obj(inp["marks"]):
            self.T3 = num(obj(inp["marks"])["T3"])
            self.seg = text(acc["seg"])
            s = obj(inp["sent"]).get("s_post")
            self.s_post = text(obj(s)["txid"]) if s is not None else None

    @property
    def has_seg(self) -> bool:
        return self.T3 is not None and self.seg is not None and self.s_post is not None

    def phase2(self) -> tuple[str, ...]:
        return ("meta", "post_t6", "tip_multi") + (("tip_seg",) if self.has_seg else ()) + ("prof_del",)


def small_utxos(state: DState) -> list[Utxo]:
    split = state.sent["split"]
    outs = decode_tx(bytes.fromhex(split.signed))[1]
    return [Utxo(split.txid, i, outs[i][1]) for i in range(len(SMALL))]


# ================================================================================
# 送信
# ================================================================================

def phase1(s: ApiSender, ctx: Context) -> None:
    print("[1/2] 準備・スレッド T6 の作成・プロフィール・T へのレス")
    state = s.state
    send_split(state, "split", MOCHA, SMALL)
    s.send("create", YANG, "thread_create", {"title": TITLE6, "description": DESC6})
    s.send("prof_set", RADEO, "profile_meta", {"profile": PROF_SET})
    s.send("post_t", BOSSHI, "thread_post", {"thread_id": ctx.T, "body": POST_T})
    s.send("post_max", MOCHA, "thread_post", {"thread_id": ctx.T, "body": POST_MAX})
    p = wait_confirmed(state.txids(PHASE1))
    state.marks["T6"] = p["create"].height
    state.phase = 1
    state.save()
    print(f"  T6 = {state.marks['T6']}")


def prechecks(c: Checker, s: ApiSender, ctx: Context, start: int) -> None:
    """Tx を送らずに確かめる拒否（T6 が waiting の間に行う）。結果は状態ファイルにも残す"""
    print("\n[事前の検査] 送らずに確かめる拒否")
    api, state = s.api, s.state
    ensure_db(start)
    T6 = state.marks["T6"]
    h = db_latest(DB_PATH) or 0
    results: list[JsonDict] = []

    def rec(name: str, cond: bool, detail: str) -> None:
        c.ok(name, cond, detail)
        results.append({"name": name, "ok": cond, "detail": detail})

    def expect(name: str, r: Resp, status: int, needle: str = "") -> None:
        rec(f"{name}: {status}", r.status == status and needle in r.detail, f"{r.status} {r.detail}")

    d = api.get(f"/thread/{T6}").json()
    if h + 1 < T6 + K:
        rec("T6: state = waiting、postable_height = T6+K",
            (d["state"], d["postable_height"]) == ("waiting", T6 + K), f"{d['state']} {d['postable_height']} (H={h})")
        expect("waiting の T6 へのレスの build", s.build("thread_post", RADEO, {"thread_id": T6, "body": "早すぎ"}),
               409, f"高さ {T6 + K}")
    else:
        c.info(f"T6 はすでに書き込める高さです（H={h}）。waiting の検査は飛ばします")
    expect("作成者ではない radeo の T6 のメタの build",
           s.build("thread_meta", RADEO, {"thread_id": T6, "meta": {"description": "乗っ取り"}}), 409)
    stxid = state.sent["post_t"].txid[:8]
    expect("自分のレスへの投げ銭の build",
           s.build("thread_tipping", BOSSHI, {"thread_id": ctx.T, "target_stxid": stxid, "amount": TIP_MULTI}),
           400, "自分")
    small = small_utxos(state)
    expect("残高不足（候補が 200,000 wat の1つだけ）の build",
           s.build("thread_tipping", MOCHA, {"thread_id": ctx.T, "target_stxid": stxid, "amount": TIP_MULTI},
                   cands=small[:1]), 400, "残高")
    expect("dust 未満の投げ銭の build",
           s.build("thread_tipping", MOCHA, {"thread_id": ctx.T, "target_stxid": stxid, "amount": DUST - 1}), 400)
    yang_cands = s.candidates(YANG, 1)
    if ctx.seg is not None:
        expect("P2PKH 以外の送信者（seg）の build",
               api.post("/tx/build/thread_post", {"address": ctx.seg, "utxos": [u.api() for u in yang_cands],
                                                  "thread_id": ctx.T, "body": "x"}), 422)
    expect("未定義のフィールド（comment）がある build",
           api.post("/tx/build/thread_tipping", {**s.request(MOCHA, small, {
               "thread_id": ctx.T, "target_stxid": stxid, "amount": TIP_MULTI}), "comment": "x"}), 422)

    # broadcast の検査（ノードに届く前に止まる）
    r = s.build("thread_post", YANG, {"thread_id": ctx.T, "body": "送らない Tx"}, cands=yang_cands)
    unsigned = text(r.json()["unsigned_tx"])
    expect("未署名の Tx（build の結果のまま）の broadcast",
           api.post("/tx/broadcast", {"signed_tx": unsigned}), 400, "署名されていません")
    # 別の世代の magic で、同じ形のレスを build_unsigned_tx で直接組む（WebAPI の build は自分の magic でしか組まない）
    gen = (MAGIC + 1) & 0xFF
    other = 0xDE00 | (gen if gen != 0xDE else (gen + 1) & 0xFF)
    body = ctx.T.to_bytes(4, "big") + b"\x00" + "別の magic".encode()
    data = struct.pack(">HBBH", other, 0x10, 1, len(body)) + body
    u = yang_cands[0]
    raw = build_unsigned_tx([(Txid.fromhex(u.txid), u.vout, ScriptSig(YANG.script), u.value)],
                            Address.from_string(YANG.addr), data).binary
    signed, _ = sign(raw.hex())
    expect(f"別の magic（{other:#06x}）の署名済み Tx の broadcast",
           api.post("/tx/broadcast", {"signed_tx": signed}), 400, "この掲示板の Tx ではありません")
    rec("別の magic の Tx はノードに届いていない", not tx_known(txid_of(bytes.fromhex(signed))), "")
    state.results["prechecks"] = {"items": results}
    state.save()


def phase2(c: Checker, s: ApiSender, ctx: Context, start: int) -> None:
    state = s.state
    T6 = state.marks["T6"]
    wait_height(T6 + K - 1, f"次のブロックから T6={T6} へのレスが有効")
    ensure_db(start)
    d = s.api.get(f"/thread/{T6}").json()
    c.eq("T6: T6+K-1 に達したので state = open", d["state"], "open")
    print("[2/2] メタ・T6 へのレス・入力が複数の投げ銭・segwit の投稿者への投げ銭・プロフィールの削除")
    s.send("meta", YANG, "thread_meta", {"thread_id": T6, "meta": {"description": DESC6_NEW, "tags": TAGS_IN}})
    s.send("post_t6", RADEO, "thread_post", {"thread_id": T6, "body": POST_T6})
    stxid = state.sent["post_t"].txid[:8]
    s.send("tip_multi", MOCHA, "thread_tipping", {"thread_id": ctx.T, "target_stxid": stxid, "amount": TIP_MULTI},
           cands=small_utxos(state))
    if ctx.has_seg and ctx.s_post is not None:
        s.send("tip_seg", BOSSHI, "thread_tipping",
               {"thread_id": ctx.T3, "target_stxid": ctx.s_post[:8].upper(), "amount": TIP_SEG})
    else:
        c.info("inputs.py の状態ファイルが無いので、segwit の投稿者への投げ銭は飛ばします")
    s.send("prof_del", RADEO, "profile_meta", {"profile": PROF_DEL})
    wait_confirmed(state.txids(ctx.phase2()))
    state.phase = 2
    state.save()


# ================================================================================
# 検証
# ================================================================================

def check_tx(c: Checker, sent: SentTx, user: User, recipient: Optional[bytes]) -> None:
    """build の応答と、チェーンに入った Tx を比べる"""
    n = sent.name
    b = sent.build
    raw = bytes.fromhex(sent.signed)
    ins, outs = decode_tx(raw)
    p = tx_pos(sent.txid)
    c.ok(f"{n}: 承認済み（broadcast の txid = 署名済み Tx の txid）", p is not None and sent.broadcast)
    prev = [prevout(t, v) for t, v, _ in ins]
    in_sum = sum(v for _, v in prev)
    fee = in_sum - sum(a for _, a in outs)
    stream = read_data_stream([sc for sc, _ in outs], MAGIC)
    if not c.ok(f"{n}: データ出力を読める（この掲示板の magic）", stream is not None):
        return
    assert stream is not None
    header, body, n_data = stream
    dust = sum(a for sc, a in outs[:n_data] if Container(sc).kind == "multisig")
    tip = outs[n_data][1] if recipient is not None else 0
    change_script, change_value = outs[-1]
    keys = ("data_size", "fee", "dust_total", "tip_amount", "total_cost", "inputs_used")
    c.eq(f"{n}: 費用の内訳（{', '.join(keys)}）= 実際の Tx", {k: b[k] for k in keys}, {
        "data_size": HEADER_SIZE + len(body), "fee": fee, "dust_total": dust, "tip_amount": tip,
        "total_cost": in_sum - change_value, "inputs_used": len(ins)})
    c.eq(f"{n}: message_type・proto_ver", (header.message_type, header.proto_ver), (MTYPE[sent.kind], 1))
    n_out = n_data + (1 if recipient is not None else 0) + 1
    c.eq(f"{n}: 出力の並び（データ {n_data} → 投げ銭 → お釣り）とお釣りの送り先",
         (len(outs), change_script.hex(), change_value >= DUST), (n_out, user.script.hex(), True))
    if recipient is not None:
        amount = num(obj(sent.request)["amount"])
        c.eq(f"{n}: 投げ銭の出力（データ出力の直後）= 対象レスの投稿者・額",
             (outs[n_data][0].hex(), tip), (recipient.hex(), amount))
    c.ok(f"{n}: 入力はすべて送信者の UTXO", all(s == user.script for s, _ in prev))
    cands = sent.candidates
    by_outpoint = {u.outpoint: u.value for u in cands}
    used = [f"{t}:{v}" for t, v, _ in ins]
    c.ok(f"{n}: 使った入力はすべて候補の中", all(o in by_outpoint for o in used), f"{used}")
    vals = sorted((u.value for u in cands), reverse=True)
    used_vals = sorted((by_outpoint.get(o, -1) for o in used), reverse=True)
    c.eq(f"{n}: 候補 {len(cands)} 個のうち、大きい順に {len(used)} 個を使う", used_vals, vals[:len(used)])
    if len(used) > 1:
        c.ok(f"{n}: {len(used) - 1} 個では足りない（最少の入力数）",
             sum(vals[:len(used) - 1]) < num(b["total_cost"]) + DUST)
    size, vsize = tx_vsize(sent.txid)
    est = fee * 1000 // FEE_BY_KB
    c.ok(f"{n}: 見積もり（{est}）≥ vsize（{vsize}）、差は 2×入力数 以下",
         0 <= est - vsize <= 2 * len(ins), f"差 {est - vsize}、入力 {len(ins)}、size {size}")
    c.info(f"{n}: 入力 {len(ins)}  見積もり {est}  size {size}  vsize {vsize}  fee {fee}  署名 {sent.sign_mode}")


def fee_of(sent: SentTx) -> int:
    ins, outs = decode_tx(bytes.fromhex(sent.signed))
    return sum(prevout(t, v)[1] for t, v, _ in ins) - sum(a for _, a in outs)


def verify(c: Checker, api: ApiServer, state: DState, ctx: Context, start: int) -> None:
    S = state.sent
    T6 = state.marks["T6"]
    h = ensure_db(start)
    print(f"\n[検証] 高さ {start}..{h}  T={ctx.T}  T6={T6}")
    pre = state.results.get("prechecks")
    if pre is not None:
        c.section("事前の検査（記録）")
        for x in arr(pre["items"]):
            d = obj(x)
            c.ok(f"（記録）{text(d['name'])}", d["ok"] is True, text(d["detail"]))

    c.section("build の応答と実際の Tx")
    seg_script = bytes(Address.from_string(ctx.seg)) if ctx.seg is not None else None
    recipients: dict[str, Optional[bytes]] = {"tip_multi": BOSSHI.script, "tip_seg": seg_script}
    users = {u.name: u for u in (YANG, BOSSHI, MOCHA, RADEO)}
    for name in ("create", "prof_set", "post_t", "post_max", *ctx.phase2()):
        sent = S[name]
        check_tx(c, sent, users[sent.user], recipients.get(name))

    c.section("読み取りAPI")
    info = api.get("/info").json()
    c.eq("info: height = 同期した末尾", info["height"], h)
    d = api.get(f"/thread/{T6}").json()
    c.eq("T6: title・更新後の description・tags（空白を除いて保存）・author・state・post_count・txid",
         {k: d[k] for k in ("title", "description", "meta", "author", "state", "post_count", "txid")},
         {"title": TITLE6, "description": DESC6_NEW, "meta": {"tags": TAGS_OUT}, "author": YANG.addr,
          "state": "open", "post_count": 1, "txid": S["create"].txid})
    p6 = [obj(x) for x in arr(api.get(f"/thread/{T6}/posts").json()["posts"])]
    c.eq("T6 のレス: no・author・body・fee・txid",
         [(x["no"], x["author"], x["body"], x["fee"], x["txid"]) for x in p6],
         [(1, RADEO.addr, POST_T6, fee_of(S["post_t6"]), S["post_t6"].txid)])
    pt = {text(obj(x)["txid"]): obj(x) for x in arr(api.get(f"/thread/{ctx.T}/posts", {"limit": 1000}).json()["posts"])}
    for name, user, body, tip_total in (("post_t", BOSSHI, POST_T, TIP_MULTI), ("post_max", MOCHA, POST_MAX, 0)):
        x = pt.get(S[name].txid)
        c.eq(f"T のレス {name}: author・body・fee・投げ銭の合計",
             (x["author"], x["body"], x["fee"], x["tip_total"]) if x is not None else None,
             (user.addr, body, fee_of(S[name]), tip_total))
    c.eq("radeo のプロフィール: 全 key を設定した後、bio と url2 を削除（空文字は出ない）",
         api.get(f"/user/{RADEO.addr}").json()["profile"], PROF_FINAL)

    def tip_rows(a: str) -> dict[str, JsonDict]:
        return {text(obj(t)["txid"]): obj(t) for t in arr(api.get(f"/user/{a}/tips", {"limit": 100}).json()["tips"])}

    want_row = {"direction": "sent", "counterparty": BOSSHI.addr, "amount": TIP_MULTI, "thread_id": ctx.T,
                "target_stxid": S["post_t"].txid[:8], "comment": ""}
    got = tip_rows(MOCHA.addr).get(S["tip_multi"].txid)
    c.eq("mocha の投げ銭履歴: tip_multi が sent（相手 bosshi）",
         {k: got[k] for k in want_row} if got is not None else None, want_row)
    got = tip_rows(BOSSHI.addr).get(S["tip_multi"].txid)
    c.eq("bosshi の投げ銭履歴: tip_multi が received（相手 mocha）",
         (got["direction"], got["counterparty"]) if got is not None else None, ("received", MOCHA.addr))
    if ctx.has_seg and ctx.seg is not None:
        got = tip_rows(ctx.seg).get(S["tip_seg"].txid)
        c.eq("seg の投げ銭履歴: tip_seg が received（相手 bosshi、segwit の投稿者への投げ銭）",
             (got["direction"], got["counterparty"], got["amount"]) if got is not None else None,
             ("received", BOSSHI.addr, TIP_SEG))
    modes = sorted({s.sign_mode for s in S.values()})
    c.info(f"wallet の署名の方法: {modes}（placeholder = build の仮の scriptSig のまま署名できた）")


# ================================================================================

def run(command: str, from_height: Optional[int], yes: bool) -> int:
    start = start_height(from_height)
    ctx = Context()
    state = DState(STATE)
    c = Checker()
    last = 2
    with ApiServer(DB_PATH, LOG) as api:
        s = ApiSender(api, state)
        if command in ("all", "send") and state.phase < last:
            preflight()
            if not yes:
                print(f"\nWebAPI を通してテストネットに約12件の Tx を送ります（T={ctx.T} へのレス、新しいスレッド T6 など）。"
                      "K ブロックの待ちを含めて20〜30分ほどかかります。")
                if input("続けますか [y/N]: ").strip().lower() != "y":
                    print("中止しました")
                    return 2
            try:
                ensure_db(start)
                if state.phase < 1:
                    phase1(s, ctx)
                if "prechecks" not in state.results:
                    prechecks(c, s, ctx, start)
                if state.phase < 2:
                    phase2(c, s, ctx, start)
            except KeyboardInterrupt:
                print("\n中断しました。もう一度実行すると続きから再開します")
                return 2
        if command in ("all", "verify"):
            if state.phase < last:
                print("送信が最後まで済んでいません（run_d.py d2 で続きから再開できます）")
                return 2
            verify(c, api, state, ctx, start)
    return c.summary("D2")
