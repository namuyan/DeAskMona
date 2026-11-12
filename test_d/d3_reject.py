"""層D：D3 ノードの拒否の文言と、WebUI の分類（node-errors.ts）の照合（約5件の Tx を送る）

WebAPI はノードの拒否を「400 ノードが拒否しました: <理由>」で返し、WebUI は理由の文字列で
stale_inputs（UTXO を取り直して組み直し、再署名）/ already_sent（成功として扱う）/ other に分ける。
本物のノードで拒否を起こし、文言と分類を記録する（d3_rejections_gen<XX>.json）。

  r1  同じ Tx を、mempool にある間にもう一度送る                → 成功（同じ txid）か already_sent
  r2  A と同じ入力で内容の違う B を送る（A は mempool）           → stale_inputs
  r3  承認済みの A を送る（お釣りが UTXO に残っている）           → 成功か already_sent
  r4  承認済みの X を送る（出力が OP_RETURN とお釣りだけで、お釣りは Y で使用済み）
                                                                → 成功か already_sent であるべき。
                                                                  stale_inputs なら WebUI は組み直して再署名し、同じ書き込みが二重になる
  r5  承認後に B を送る（入力は A が使用済み）                    → stale_inputs
  r6  手数料が 100 wat の Tx                                      → other
  r7  ノードに接続できない WebAPI に送る                          → 503

  フェーズ1  A を送り r1・r2、X を送る → 承認待ち
  フェーズ2  X のお釣りだけを候補にして Y を送る → 承認待ち
  フェーズ3  r3〜r7

  recheck（run_d.py d3 recheck）：送信済みの A・X・B を、いまの WebAPI でもう一度送る（新しい Tx は作らない）。
  WebAPI の broadcast は、ノードが拒否しても同じ txid の Tx がノードにあれば成功を返すようにした（2026-11-09）。
  その確認に使う：r3・r4 → 200（同じ txid）、r5 → 400 で stale_inputs

WebAPI の build は、検証用の DB がノードより2ブロック以上遅れていると 503 を返す。
承認待ちの後は、build の前に DB を末尾まで同期する（ensure_db）。
"""
from __future__ import annotations

import sys
from typing import Optional

from dlib import (BOSSHI, C2_DIR, DB_PATH, GEN, HERE, MOCHA, NODE_REJECT_PREFIX, YANG, ApiSender, ApiServer,
                  Checker, DState, JsonDict, Resp, SentTx, classify_rejection, ensure_db, free_port, load_json,
                  decode_tx, num, obj, preflight, rpc, save_json, serialize_tx, sign, start_height, text,
                  tx_known, tx_pos, txid_of, wait_confirmed)
from address import Container

STATE = HERE / f"state_d3_{GEN}.json"
RESULTS = HERE / f"d3_rejections_{GEN}.json"
LOG = HERE / f"d3_{GEN}.api.log"
LOG_DOWN = HERE / f"d3_{GEN}.api_down.log"

TEXTS = {
    "a": "D3 A：同じ入力の1つ目",
    "b": "D3 B：A と同じ入力の2つ目",
    "x": "D3 X：出力は OP_RETURN とお釣りだけ",
    "y": "D3 Y：X のお釣りを使う",
    "z": "D3 Z：手数料が足りない",
}
LOW_FEE = 100
CASES: dict[str, str] = {
    "r1": "同じ Tx を mempool にある間にもう一度送る",
    "r2": "A と同じ入力で内容の違う B（A は mempool）",
    "r3": "承認済みの A（お釣りが UTXO に残っている）",
    "r4": "承認済みの X（出力がすべて使用済み：OP_RETURN と、Y で使ったお釣り）",
    "r5": "承認後の B（入力は A が使用済み）",
    "r6": f"手数料 {LOW_FEE} wat の Tx",
    "r7": "ノードに接続できない WebAPI",
    "re_r3": "recheck：承認済みの A をもう一度",
    "re_r4": "recheck：承認済みの X（出力がすべて使用済み）をもう一度",
    "re_r5": "recheck：承認後の B（入力は A が使用済み）をもう一度",
}
RECHECK = ("re_r3", "re_r4", "re_r5")


def thread_t() -> int:
    c2 = load_json(C2_DIR / f"state_{GEN}.json")
    if c2 is None or "T" not in obj(c2["marks"]):
        sys.exit("層C2 のスレッド T が分かりません（test_c2/state_gen01.json が要ります）")
    return num(obj(c2["marks"])["T"])


def record(state: DState, case: str, r: Resp, sent: Optional[SentTx], note: str = "") -> None:
    rejected = r.status == 400 and r.detail.startswith(NODE_REJECT_PREFIX)
    state.results[case] = {
        "case": case, "what": CASES[case], "status": r.status, "detail": r.detail,
        "class": classify_rejection(r.detail) if rejected else ("accepted" if r.status == 200 else "-"),
        "txid": sent.txid if sent is not None else "",
        "returned_txid": text(r.json()["txid"]) if r.status == 200 else "", "note": note}
    state.save()
    print(f"  {case} {CASES[case]}\n     → {r.status} {r.detail if r.status != 200 else r.json()['txid']}", flush=True)


# ================================================================================
# 送信
# ================================================================================

def phase1(s: ApiSender, T: int) -> None:
    print("[1/3] A を送って r1・r2、X を送る")
    state = s.state
    u1 = s.candidates(BOSSHI, 1)
    u2 = s.candidates(MOCHA, 1)
    a = s.prepare("a", BOSSHI, "thread_post", {"thread_id": T, "body": TEXTS["a"]}, u1)
    b = s.prepare("b", BOSSHI, "thread_post", {"thread_id": T, "body": TEXTS["b"]}, u1)
    x = s.prepare("x", MOCHA, "thread_post", {"thread_id": T, "body": TEXTS["x"]}, u2)
    outs = decode_tx(bytes.fromhex(x.signed))[1]
    if len(outs) != 2 or Container(outs[0][0]).kind != "opreturn":
        sys.exit(f"X の出力が OP_RETURN とお釣りの2つになっていません（{len(outs)} 個）")
    if not a.broadcast:
        r = s.broadcast(a)
        if r.status != 200:
            sys.exit(f"A を送れません: {r.show()}")
    if "r1" not in state.results:
        record(state, "r1", s.broadcast(a), a)
    if "r2" not in state.results:
        record(state, "r2", s.broadcast(b), b)
    if not x.broadcast:
        r = s.broadcast(x)
        if r.status != 200:
            sys.exit(f"X を送れません: {r.show()}")
    wait_confirmed(state.txids(["a", "x"]))
    state.phase = 1
    state.save()


def phase2(s: ApiSender, T: int) -> None:
    print("[2/3] X のお釣りだけを候補にして Y を送る")
    x = s.state.sent["x"]
    s.send("y", MOCHA, "thread_post", {"thread_id": T, "body": TEXTS["y"]}, [x.change()])
    wait_confirmed(s.state.txids(["y"]))
    s.state.phase = 2
    s.state.save()


def phase3(s: ApiSender, T: int) -> None:
    print("[3/3] 承認後の再送・手数料不足・ノードに接続できない WebAPI")
    state = s.state
    a, b, x = state.sent["a"], state.sent["b"], state.sent["x"]
    # r3・r4 の前提（お釣りが残っているか）は、最初に r3・r4 を送るときの状態で記録する。
    # 途中で止めて再実行したときに、その後の変化で上書きしない
    if "a_change_unspent" not in state.marks:
        state.marks["a_change_unspent"] = int(rpc("gettxout", [a.txid, 1]) is not None)
        state.marks["x_change_unspent"] = int(rpc("gettxout", [x.txid, 1]) is not None)
        state.save()
    a_change = state.marks["a_change_unspent"] == 1
    x_change = state.marks["x_change_unspent"] == 1
    if "r3" not in state.results:
        record(state, "r3", s.broadcast(a), a, "" if a_change else "A のお釣りも使われていた（r4 と同じ条件）")
    if "r4" not in state.results:
        record(state, "r4", s.broadcast(x), x, "X のお釣りが未使用のまま（前提が崩れた）" if x_change else "")
    if "r5" not in state.results:
        record(state, "r5", s.broadcast(b), b)
    if "r6" not in state.results:
        r = s.build("thread_post", YANG, {"thread_id": T, "body": TEXTS["z"]})
        if r.status != 200:
            sys.exit(f"Z を組めません: {r.show()}")
        unsigned = bytes.fromhex(text(r.json()["unsigned_tx"]))
        fee = num(r.json()["fee"])
        ins, outs = decode_tx(unsigned)
        change_script, change_value = outs[-1]
        low = serialize_tx(ins, outs[:-1] + [(change_script, change_value + fee - LOW_FEE)])
        signed, mode = sign(low.hex())
        z = SentTx("z", YANG.name, "thread_post", {"utxos": []}, obj(r.body), signed,
                   txid_of(bytes.fromhex(signed)), mode, False)
        state.sent["z"] = z
        rr = s.broadcast(z)
        record(state, "r6", rr, z)
    if "r7" not in state.results:
        with ApiServer(DB_PATH, LOG_DOWN, {"RPC_PORT": str(free_port())}) as down:
            record(state, "r7", down.post("/tx/broadcast", {"signed_tx": state.sent["a"].signed}), a)
    state.phase = 3
    state.save()


# ================================================================================
# 検証
# ================================================================================

def accepted_or_already(res: JsonDict) -> bool:
    if num(res["status"]) == 200:
        return res["returned_txid"] == res["txid"]
    return res["class"] == "already_sent"


def verify(c: Checker, state: DState) -> None:
    R = state.results
    print("\n[検証] 記録した応答と WebUI の分類")
    for case, res in R.items():
        if case in RECHECK:
            continue
        c.info(f"{case} {res['what']}: {res['status']} {res['detail']}（分類 {res['class']}）")

    c.section("mempool にある間")
    c.ok("r1 同じ Tx の再送: 成功（同じ txid）か already_sent", accepted_or_already(R["r1"]), str(R["r1"]))
    c.ok("r2 同じ入力の別の Tx: 400 で stale_inputs（組み直して再署名するのが正しい）",
         R["r2"]["status"] == 400 and R["r2"]["class"] == "stale_inputs", str(R["r2"]))

    c.section("承認後")
    if state.marks.get("a_change_unspent") == 1:
        c.ok("r3 承認済みの A（お釣りが残っている）: 成功か already_sent", accepted_or_already(R["r3"]), str(R["r3"]))
    else:
        c.info("r3: A のお釣りが使われていたので、出力が残っている場合は試せなかった")
    if state.marks.get("x_change_unspent") == 0:
        ok = c.ok("r4 承認済みの X（出力がすべて使用済み）: 成功か already_sent", accepted_or_already(R["r4"]),
                  str(R["r4"]))
        if not ok and R["r4"]["class"] == "stale_inputs":
            print("       → WebUI はこれを「入力が使用済み」と分類し、組み直して再署名する。"
                  "書き込みはすでにチェーンにあるので、同じ書き込みが二重になる")
            print("         （2026-11-09 の修正前に記録した応答なら、run_d.py d3 recheck でいまの WebAPI を確かめる）")
    else:
        c.info("r4: X のお釣りが未使用のままだったので、前提（出力がすべて使用済み）が崩れた")
    c.ok("r5 承認後の B（入力は A が使用済み）: 400 で stale_inputs",
         R["r5"]["status"] == 400 and R["r5"]["class"] == "stale_inputs", str(R["r5"]))

    c.section("その他")
    c.ok(f"r6 手数料 {LOW_FEE} wat: 400 で other（そのまま表示）",
         R["r6"]["status"] == 400 and R["r6"]["class"] == "other", str(R["r6"]))
    c.ok("r7 ノードに接続できない: 503「ノードに接続できません」",
         R["r7"]["status"] == 503 and "ノードに接続できません" in text(R["r7"]["detail"]), str(R["r7"]))
    for name in ("b", "z"):
        c.ok(f"{name} はノードに受け付けられていない", not tx_known(state.sent[name].txid))
    for name in ("a", "x", "y"):
        c.ok(f"{name} は承認済み（有効なレスとして T に入る）", tx_pos(state.sent[name].txid) is not None)

    save_json(RESULTS, {"gen": GEN, "note": "node-errors.ts のテストに使うノードの拒否の文言",
                        "results": [R[k] for k in sorted(R)]})
    print(f"\n記録: {RESULTS.name}")


def recheck(c: Checker, state: DState, api: ApiServer) -> None:
    """送信済みの A・X・B を、いまの WebAPI でもう一度送る（新しい Tx は作らない。何度でも実行できる）"""
    print("[recheck] 送信済みの A・X・B を、いまの WebAPI でもう一度送る")
    s = ApiSender(api, state)
    a, b, x = state.sent["a"], state.sent["b"], state.sent["x"]
    x_change = rpc("gettxout", [x.txid, 1]) is not None
    a_outputs = rpc("gettxout", [a.txid, 1]) is not None
    for case, sent in (("re_r3", a), ("re_r4", x), ("re_r5", b)):
        state.results.pop(case, None)
        record(state, case, s.broadcast(sent), sent)
    R = state.results

    c.section("recheck（txid の照会）")
    c.ok("前提：X のお釣りは使用済み（X の出力はすべて使われている）", not x_change)
    c.info(f"A のお釣りは {'未使用' if a_outputs else '使用済み'}")
    c.ok("re_r3 承認済みの A: 200（同じ txid）", num(R["re_r3"]["status"]) == 200 and accepted_or_already(R["re_r3"]),
         str(R["re_r3"]))
    c.ok("re_r4 承認済みの X（出力がすべて使用済み）: 200（同じ txid）。WebUI は成功として扱い、組み直さない",
         num(R["re_r4"]["status"]) == 200 and accepted_or_already(R["re_r4"]), str(R["re_r4"]))
    c.ok("re_r5 承認後の B（入力は A が使用済み）: 400 で stale_inputs（ノードに無い Tx は従来どおり）",
         R["re_r5"]["status"] == 400 and R["re_r5"]["class"] == "stale_inputs", str(R["re_r5"]))
    c.ok("B はノードに受け付けられていない", not tx_known(b.txid))
    save_json(RESULTS, {"gen": GEN, "note": "node-errors.ts のテストに使うノードの拒否の文言",
                        "results": [R[k] for k in sorted(R)]})
    print(f"\n記録: {RESULTS.name}")


def run(command: str, from_height: Optional[int], yes: bool) -> int:
    start = start_height(from_height)
    T = thread_t()
    state = DState(STATE)
    c = Checker()
    if command == "recheck":
        if state.phase < 3:
            print("recheck は d3 の送信が最後まで済んでから実行します（run_d.py d3）")
            return 2
        with ApiServer(DB_PATH, LOG) as api:
            recheck(c, state, api)
        return c.summary("D3 recheck")
    with ApiServer(DB_PATH, LOG) as api:
        s = ApiSender(api, state)
        if command in ("all", "send") and state.phase < 3:
            preflight()
            if not yes:
                print(f"\nWebAPI を通してテストネットに Tx を送り（T={T} へのレス3件が有効になる）、"
                      "ノードの拒否を起こします。承認待ちを含めて10〜20分ほどかかります。")
                if input("続けますか [y/N]: ").strip().lower() != "y":
                    print("中止しました")
                    return 2
            try:
                ensure_db(start)                    # build の検査（スレッドの存在・state・同期）に使う
                if state.phase < 1:
                    phase1(s, T)
                if state.phase < 2:
                    ensure_db(start)
                    phase2(s, T)
                if state.phase < 3:
                    ensure_db(start)                # r6 の build（承認待ちの間に DB が遅れているため）
                    phase3(s, T)
            except KeyboardInterrupt:
                print("\n中断しました。もう一度実行すると続きから再開します")
                return 2
        if command in ("all", "verify"):
            if state.phase < 3:
                print("送信が最後まで済んでいません（run_d.py d3 で続きから再開できます）")
                return 2
            verify(c, state)
    return c.summary("D3")
