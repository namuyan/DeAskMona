"""層E：E1 Mpurse 単体の確認（送信しない・費用ゼロ）

ブラウザの Mpurse で、次のことを確かめて記録する（WEBUI_private.md の [要確認]）。
メインネット（公開版の Mpurse）とテストネット（テストネット用に整えた Mpurse）のどちらでも動く（BBS_NETWORK）。
  * getAddress の形（P2PKH か）と、window.mpurse に何があるか
  * counterParty('get_unspent_txouts') の返り値の形（value / amount、未承認の扱い）と、ノードの UTXO との一致・かかる時間
  * WebAPI の build が作った未署名Tx（仮の scriptSig ＝ 送信元の scriptPubKey）を、Mpurse がそのまま署名できるか
  * 署名済み Tx が、入力・出力を変えずに署名だけを足したものか。WebAPI の broadcast の検査を通るか。
    ノードの testmempoolaccept で有効か（送信はしない）。署名の長さと手数料の見積もり（入力あたり 108 バイト）

構成：このプロセスの中で
  1. indexer で検証用の DB（e_<network>.db）を開始高から末尾まで同期し、裏のスレッドで追いかけ続ける
     （WebAPI の build は、DB がノードに追いついていないと 503 を返すため）
  2. WebAPI（webapi.create_app）に確認用のページ（/e1/）と記録用の API（/e1/*）を足し、uvicorn で HTTPS で動かす
     （Mpurse は HTTPS のページでしか動かない。証明書は mkcert で作る）
  ページと WebAPI は同じオリジンなので、ページは /api/v1/tx/build/* をそのまま呼べる。

送信の禁止：WebAPI に渡す RPC は sendrawtransaction を拒否する（/api/v1/tx/broadcast を呼ばれても送らない）。
記録：test_e/e1_results_<network>.json（自分のアドレスと UTXO が入る。共有しないこと）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from elib import (API, DB_PATH, HERE, MAGIC, NET_LABEL, NETWORK, START_HEIGHT, SUFFIX, Checks, JsonDict,
                  address_script, arr, block_count, load_json, mona_to_wat, num, obj, parse_tx, rpc, rpc_long,
                  save_json, text, txid_of)

# fastapi はモジュールの先頭で import する。from __future__ import annotations で型注釈が文字列になり、
# FastAPI はそれをモジュールの名前から解決するので、関数の中で import した Request は見つからず、
# 引数 request がクエリ引数と見なされる（422 "query.request: Field required"）
from fastapi import Request                             # noqa: E402
from fastapi.concurrency import run_in_threadpool       # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse  # noqa: E402

import webapi                                           # noqa: E402
import webapi_core as core                              # noqa: E402
from address import Address, ScriptSig                  # noqa: E402
from database import Database                           # noqa: E402
from indexer import Indexer, to_wat                     # noqa: E402
from protocol import Protocol                           # noqa: E402
from transaction import MINIMUM_FEE_BY_KB, SIGNED_P2PKH_SCRIPTSIG_MAX, decode_binary_tx  # noqa: E402

RESULTS = HERE / f"e1_results_{SUFFIX}.json"
PAGE = HERE / "e1_probe.html"
SIGHASH_ALL = 0x01

log = logging.getLogger("e1")


# ================================================================================
# 記録
# ================================================================================

_record_lock = threading.Lock()


def record(kind: str, data: JsonDict, checks: Checks) -> list[object]:
    with _record_lock:
        d = load_json(RESULTS) or {"runs": []}
        runs = arr(d["runs"])
        runs.append({"at": datetime.now().isoformat(timespec="seconds"), "kind": kind, "data": data,
                     "checks": checks.to_json()})
        save_json(RESULTS, {"runs": runs})
    return checks.to_json()


# ================================================================================
# アドレス
# ================================================================================

def check_address(data: JsonDict) -> Checks:
    c = Checks()
    address = data.get("address")
    if not c.ok("getAddress が文字列を返す", isinstance(address, str), repr(address)):
        return c
    try:
        addr = Address.from_string(text(address))
    except ValueError as e:
        c.ok(f"{NET_LABEL}のアドレスとして読める", False, str(e))
        return c
    c.ok(f"{NET_LABEL}のアドレスとして読める", True, text(address))
    c.ok("P2PKH（サイトの書き込みに使える形）", addr.kind == "p2pkh", addr.kind)
    c.info("getAddress にかかった時間", f"{data.get('ms')} ms")
    c.info("window.mpurse のメンバー", ", ".join(str(k) for k in arr(data.get("members", []))))
    return c


# ================================================================================
# UTXO（Mpurse → Counterparty のサーバー）
# ================================================================================

def normalize_utxos(raw: object, c: Checks, label: str) -> Optional[list[JsonDict]]:
    """Mpurse の返り値を {txid, vout, value(wat), confirmations?} にそろえる。WebUI の normalizeUtxos と同じ考え方：
    配列か {result: 配列}、金額は value（wat の整数）か amount（MONA の小数）、両方あれば一致すること"""
    lst = raw
    if isinstance(raw, dict) and isinstance(obj(raw).get("result"), list):
        lst = obj(raw)["result"]
    if not c.ok(f"{label}: 配列（または result が配列）", isinstance(lst, list), repr(raw)[:300]):
        return None
    items = arr(lst)
    keys = sorted({k for it in items if isinstance(it, dict) for k in obj(it)})
    c.info(f"{label}: 件数 {len(items)}、項目のキー", ", ".join(keys))
    if items:
        c.info(f"{label}: 1件目の例", repr(items[0])[:500])
    out: list[JsonDict] = []
    bad: list[str] = []
    for it in items:
        if not isinstance(it, dict):
            bad.append(repr(it)[:100])
            continue
        d = obj(it)
        txid, vout = d.get("txid"), d.get("vout")
        value = d.get("value")
        v_int = value if isinstance(value, int) and not isinstance(value, bool) else None
        v_amt = mona_to_wat(d["amount"]) if "amount" in d else None
        if not isinstance(txid, str) or len(txid) != 64 or not isinstance(vout, int) or isinstance(vout, bool):
            bad.append(repr(d)[:100])
            continue
        if v_int is not None and v_amt is not None and v_int != v_amt:
            bad.append(f"{txid}:{vout} value={value} amount={d['amount']}（食い違い）")
            continue
        wat = v_int if v_int is not None else v_amt
        if wat is None:
            bad.append(f"{txid}:{vout} 金額が読めない（value={value!r}, amount={d.get('amount')!r}）")
            continue
        out.append({"txid": txid.lower(), "vout": vout, "value": wat, "confirmations": d.get("confirmations")})
    c.ok(f"{label}: すべての項目が txid・vout・金額として読める", not bad, "\n".join(bad[:10]))
    kinds = sorted({type(obj(it).get("value")).__name__ for it in items if isinstance(it, dict) and "value" in obj(it)})
    c.info(f"{label}: value の型", ", ".join(kinds) or "（value なし）")
    return out


def compare_with_node(utxos: list[JsonDict], address: str, c: Checks, label: str) -> None:
    """各 UTXO がノードで未使用か（mempool を含む）、金額と scriptPubKey が一致するか"""
    script = address_script(address).hex()
    missing, wrong = [], []
    unconfirmed = 0
    for u in utxos:
        txid, vout, value = text(u["txid"]), num(u["vout"]), num(u["value"])
        r = rpc("gettxout", [txid, vout, True])
        if r is None:
            missing.append(f"{txid}:{vout}")
            continue
        o = obj(r)
        spk = text(obj(o["scriptPubKey"])["hex"])
        node_value = to_wat(o["value"])
        if spk != script or node_value != value:
            wrong.append(f"{txid}:{vout} Mpurse={value} ノード={node_value} script一致={spk == script}")
        if num(o["confirmations"]) == 0:
            unconfirmed += 1
    c.ok(f"{label}: すべてノードで未使用（使用済み・存在しないものが無い）", not missing, ", ".join(missing[:10]))
    c.ok(f"{label}: 金額と scriptPubKey がノードと一致", not wrong, "\n".join(wrong[:10]))
    c.info(f"{label}: うち未承認（mempool）", str(unconfirmed))


def check_utxos(data: JsonDict) -> tuple[Checks, list[JsonDict]]:
    c = Checks()
    address = text(data["address"])
    candidates: list[JsonDict] = []
    for key, label in (("default", "既定（address だけ）"), ("unconfirmed", "unconfirmed: true")):
        res = obj(data.get(key, {}))
        c.info(f"{label}: かかった時間", f"{res.get('ms')} ms")
        if res.get("error") is not None:
            c.ok(f"{label}: 取得できる", False, repr(res["error"])[:500])
            continue
        utxos = normalize_utxos(res.get("result"), c, label)
        if utxos is None:
            continue
        compare_with_node(utxos, address, c, label)
        if key == "default":
            candidates = utxos
    return c, candidates


def check_scan(data: JsonDict) -> Checks:
    """ノードの scantxoutset（承認済みの UTXO を全部数える）と、Mpurse の一覧を比べる"""
    c = Checks()
    address = text(data["address"])
    mp = {f"{text(obj(u)['txid'])}:{num(obj(u)['vout'])}" for u in arr(data.get("utxos", []))}
    t0 = time.monotonic()
    r = obj(rpc_long("scantxoutset", ["start", [f"addr({address})"]]))
    c.info("scantxoutset にかかった時間", f"{time.monotonic() - t0:.1f} 秒")
    node = {f"{text(obj(u)['txid'])}:{num(obj(u)['vout'])}" for u in arr(r["unspents"])}
    c.info("ノードの承認済み UTXO", f"{len(node)} 件、合計 {to_wat(r['total_amount'])} wat")
    c.ok("ノードの承認済み UTXO が、すべて Mpurse の一覧にある", node <= mp, ", ".join(sorted(node - mp)[:10]))
    c.info("Mpurse にだけあるもの（未承認か、Counterparty のサーバーの遅れ）", ", ".join(sorted(mp - node)[:10]) or "なし")
    return c


# ================================================================================
# 署名
# ================================================================================

def signed_hex_of(signed: object) -> Optional[str]:
    """Mpurse の signRawTransaction の返り値から hex を取り出す（形が違えば None）"""
    if isinstance(signed, str):
        return signed
    if isinstance(signed, dict):
        for k in ("hex", "signedTx", "signed_tx", "tx"):
            v = obj(signed).get(k)
            if isinstance(v, str):
                return v
    return None


def check_signed(data: JsonDict) -> Checks:
    c = Checks()
    case = text(data.get("case", "?"))
    address = text(data["address"])
    c.info("ケース", case)
    if data.get("candidates_note") is not None:
        c.info("候補の絞り込み（multi）", text(data["candidates_note"]))
    if data.get("build_error") is not None:
        c.ok("WebAPI の build が成功する", False, repr(data["build_error"])[:500])
        return c
    build = obj(data["build"])
    c.info("build", f"inputs_used={build['inputs_used']} data_size={build['data_size']} fee={build['fee']} "
                    f"dust_total={build['dust_total']}（{data.get('ms_build')} ms）")
    if case == "multi":
        c.ok("複数の入力（multi の前提）", num(build["inputs_used"]) >= 2,
             f"inputs_used={build['inputs_used']}。1つでは足りない小さい UTXO が2つ以上要ります")
    if case == "long":
        c.ok("マルチシグのデータ出力がある（long の前提）", num(build["dust_total"]) > 0)
    if data.get("sign_error") is not None:
        c.ok("Mpurse が署名する", False, repr(data["sign_error"])[:800])
        c.info("署名の拒否・失敗のときの例外の形（WebUI の sign_rejected の判定に使う）", repr(data["sign_error"])[:800])
        return c
    signed_raw = data.get("signed")
    c.info("signRawTransaction の返り値の型", type(signed_raw).__name__)
    c.info("署名にかかった時間（確認画面で承認するまでを含む）", f"{data.get('ms_sign')} ms")
    hx = signed_hex_of(signed_raw)
    if not c.ok("返り値から署名済み Tx の hex を取り出せる", hx is not None, repr(signed_raw)[:300]):
        return c
    assert hx is not None
    unsigned_hex = text(build["unsigned_tx"])
    try:
        raw = bytes.fromhex(hx)
        signed = parse_tx(raw)
        unsigned = parse_tx(bytes.fromhex(unsigned_hex))
        decode_binary_tx(raw)                   # プロジェクトのデコーダでも読める
    except ValueError as e:
        c.ok("署名済み Tx を解析できる（witness なしのレガシー形式）", False, str(e))
        return c
    c.ok("署名済み Tx を解析できる（witness なしのレガシー形式）", True)

    # --- 署名だけが足されたか ---
    c.ok("version・locktime が同じ", (signed.version, signed.locktime) == (unsigned.version, unsigned.locktime),
         f"署名済み {(signed.version, signed.locktime)} / 未署名 {(unsigned.version, unsigned.locktime)}")
    c.ok("入力の outpoint・順序・sequence が同じ",
         [(i.txid, i.vout, i.sequence) for i in signed.inputs] == [(i.txid, i.vout, i.sequence) for i in unsigned.inputs])
    c.ok("出力（scriptPubKey・金額・順序）が同じ", signed.outputs == unsigned.outputs)
    want = address_script(address)
    c.ok("未署名Tx の scriptSig は仮の値（送信元の scriptPubKey）", all(i.script == want for i in unsigned.inputs))

    # --- 各入力の署名 ---
    lens, problems = [], []
    for n, i in enumerate(signed.inputs):
        sig = ScriptSig(i.script)
        if sig.kind != "p2pkh":
            problems.append(f"入力{n}: scriptSig が P2PKH の署名の形ではない（{i.script.hex()[:80]}）")
            continue
        if bytes(sig.address) != want:
            problems.append(f"入力{n}: 公開鍵のアドレスが {address} と違う（{sig.address.encode()}）")
        if sig.sighash_type != SIGHASH_ALL:
            problems.append(f"入力{n}: sighash が SIGHASH_ALL ではない（{sig.sighash_type:#04x}）")
        if len(sig.pubkey) != 33:
            problems.append(f"入力{n}: 非圧縮の公開鍵（{len(sig.pubkey)} バイト）。手数料の見積もりは圧縮鍵が前提")
        lens.append(len(i.script))
    c.ok("すべての入力が P2PKH の署名（公開鍵＝このアドレス、SIGHASH_ALL、圧縮鍵）", not problems, "\n".join(problems))
    if lens:
        c.info("scriptSig の長さ（バイト）", ", ".join(map(str, lens)))
        c.ok(f"scriptSig が見積もり（{SIGNED_P2PKH_SCRIPTSIG_MAX} バイト）以下", max(lens) <= SIGNED_P2PKH_SCRIPTSIG_MAX,
             str(max(lens)))

    # --- 手数料 ---
    fee = num(build["fee"])
    size = len(raw)
    est = fee * 1000 // MINIMUM_FEE_BY_KB          # build が見積もったサイズ（端数の切り上げ分を除く）
    c.info("サイズ", f"実際 {size} バイト、見積もり 約{est} バイト（入力あたり {(est - size) / len(signed.inputs):.1f} バイト多い）")
    c.ok(f"手数料率がサイトの値（{MINIMUM_FEE_BY_KB:,} wat/kB）以上", fee * 1000 >= MINIMUM_FEE_BY_KB * size,
         f"{fee * 1000 // size:,} wat/kB")

    # --- WebAPI の broadcast の検査（送らない） ---
    txid = txid_of(raw)
    sent: list[str] = []

    def no_send(method: str, params: list[object]) -> object:
        sent.append(method)
        if method == "sendrawtransaction":
            return txid                         # 送ったことにする（実際には送らない）
        raise RuntimeError({"code": -1, "message": f"E1 では {method} を呼ばない"})

    try:
        # 手数料率の検査（段階5）は gettxout を呼ぶ。ここでは答えないので、検査は飛ばされる（ノードに任せる）
        with Database(DB_PATH) as db:
            r = core.broadcast(db, webapi.config_from_env(), core.BroadcastRequest(signed_tx=hx), no_send)
        c.ok("WebAPI の broadcast の検査（サイズ・構造・署名・データストリーム）を通る（送信はしない）",
             r.txid == txid and sent[-1:] == ["sendrawtransaction"])
    except core.ApiError as e:
        c.ok("WebAPI の broadcast の検査（サイズ・構造・署名・データストリーム）を通る（送信はしない）", False,
             f"{e.status} {e.detail}")

    # --- ノードの検証（送信しない） ---
    res = obj(arr(rpc("testmempoolaccept", [[hx]]))[0])
    c.ok("ノードの testmempoolaccept で有効（署名・入力・手数料。送信はしない）", res.get("allowed") is True,
         repr(res))
    c.info("txid", txid)
    return c


# ================================================================================
# WebAPI ＋ 確認用ページ
# ================================================================================

def no_broadcast_rpc(method: str, params: list[object]) -> object:
    """WebAPI に渡す RPC。E1 では Tx を送らない"""
    if method == "sendrawtransaction":
        raise RuntimeError({"code": -1, "message": "層E1 では送信しません（署名の確認だけ）"})
    return rpc(method, params)


def make_app() -> "webapi.FastAPI":
    app =webapi.create_app(DB_PATH, webapi.config_from_env(), rpc=no_broadcast_rpc)

    @app.get("/e1/", response_class=HTMLResponse)
    def page() -> str:
        return PAGE.read_text(encoding="utf-8")

    @app.get("/e1/config")
    def config() -> JsonDict:
        return {"network": NETWORK.name, "network_label": NET_LABEL, "magic": f"{MAGIC:04x}",
                "start_height": START_HEIGHT, "api": API, "results": RESULTS.name}

    async def body_of(request: Request) -> JsonDict:
        data: object = await request.json()
        return obj(data)

    @app.post("/e1/address")
    async def address(request: Request) -> JSONResponse:
        data = await body_of(request)
        checks = await run_in_threadpool(check_address, data)
        return JSONResponse({"checks": record("address", data, checks)})

    @app.post("/e1/utxos")
    async def utxos(request: Request) -> JSONResponse:
        data = await body_of(request)
        checks, cands = await run_in_threadpool(check_utxos, data)
        return JSONResponse({"checks": record("utxos", data, checks), "utxos": cands})

    @app.post("/e1/sign")
    async def sign(request: Request) -> JSONResponse:
        data = await body_of(request)
        checks = await run_in_threadpool(check_signed, data)
        return JSONResponse({"checks": record("sign", data, checks)})

    @app.post("/e1/scan")
    async def scan(request: Request) -> JSONResponse:
        data = await body_of(request)
        checks = await run_in_threadpool(check_scan, data)
        return JSONResponse({"checks": record("scan", data, checks)})

    return app


class Follower:
    """検証用の DB を末尾まで同期し、裏のスレッドで追いかけ続ける（build が 503 にならないように）"""

    def __init__(self) -> None:
        self.stop = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def catch_up(self) -> int:
        with Database(DB_PATH) as db:
            ix = Indexer(db, Protocol(db, MAGIC), start_height=START_HEIGHT)
            total = 0
            while True:
                n = ix.sync()
                total += n
                if n == 0:
                    return total

    def start(self) -> None:
        def work() -> None:
            with Database(DB_PATH) as db:
                Indexer(db, Protocol(db, MAGIC), start_height=START_HEIGHT, stop=self.stop).run(poll_interval=5)
        self.thread = threading.Thread(target=work, name="e1-indexer", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(35)


class IgnoreConnectionReset(logging.Filter):
    """Windows の asyncio（Proactor）は、ブラウザが切った接続の後始末で ConnectionResetError（WinError 10054）を
    ERROR として出す。処理には影響しないノイズなので表示しない"""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, ConnectionResetError)


def serve(host: str, port: int, cert: Path, key: Path) -> int:
    import uvicorn

    logging.getLogger("asyncio").addFilter(IgnoreConnectionReset())

    for p, what in ((cert, "証明書"), (key, "秘密鍵")):
        if not p.exists():
            print(f"{what}が見つかりません: {p}\n"
                  f"  mkcert -key-file {HERE.name}/dev-key.pem -cert-file {HERE.name}/dev-cert.pem localhost 127.0.0.1\n"
                  "で作るか、--cert / --key で指定してください（WEBUI の開発用と同じ mkcert の証明書でよい）")
            return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    tip = block_count()
    print(f"{NET_LABEL}（magic {MAGIC:#06x}）の末尾 {tip}。検証用の DB {DB_PATH.name} を {START_HEIGHT} から同期します")
    if tip < START_HEIGHT:
        print(f"ノードの末尾が開始高 {START_HEIGHT} より手前です。ノードの同期を待ってください")
        return 2
    f = Follower()
    n = f.catch_up()
    print(f"同期しました（今回 {n} ブロック）。以後は裏で新しいブロックを追いかけます")
    f.start()
    print(f"\nブラウザ（{NET_LABEL}用の Mpurse を入れたもの）で https://localhost:{port}/e1/ を開いてください。"
          "終わったら Ctrl+C\n送信はしません（sendrawtransaction は拒否します）。"
          f"記録は {RESULTS.relative_to(HERE.parent)}\n")
    try:
        uvicorn.run(make_app(), host=host, port=port, ssl_certfile=str(cert), ssl_keyfile=str(key),
                    log_level="warning")
    finally:
        f.close()
    return 0


# ================================================================================
# 記録のまとめ
# ================================================================================

def report() -> int:
    d = load_json(RESULTS)
    if d is None:
        print(f"{RESULTS.name} がありません（先に run_e.py e1 でページから確かめてください）")
        return 2
    runs = [obj(r) for r in arr(d["runs"])]
    failed = passed = 0
    for r in runs:
        data = obj(r["data"])
        label = text(r["kind"]) + (f"（{text(data['case'])}）" if r["kind"] == "sign" and "case" in data else "")
        print(f"\n== {r['at']} {label}")
        for ch in arr(r["checks"]):
            c = obj(ch)
            res = text(c["result"])
            passed += res == "PASS"
            failed += res == "FAIL"
            print(f"[{res}] {c['name']}" + (f"\n       {c['detail']}" if c["detail"] else ""))
    kinds = {text(r["kind"]) for r in runs}
    cases = {text(obj(r["data"]).get("case", "")) for r in runs if r["kind"] == "sign"}
    print(f"\nE1（{NET_LABEL}）記録: PASS {passed} / FAIL {failed}（記録 {len(runs)} 件、{RESULTS.name}）")
    for need, what in (("address", "アドレス"), ("utxos", "UTXO"), ("sign", "署名"), ("scan", "ノードとの照合")):
        if need not in kinds:
            print(f"  未実施: {what}")
    for case in ("short", "long", "multi"):
        if case not in cases:
            print(f"  未実施の署名ケース: {case}")
    return 1 if failed else 0


__all__ = ["check_address", "check_utxos", "check_scan", "check_signed", "normalize_utxos", "signed_hex_of",
           "Follower", "IgnoreConnectionReset",
           "serve", "report"]
