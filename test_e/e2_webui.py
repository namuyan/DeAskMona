"""層E：E2 WebUI を通した往復（テストネット）

WebUI（Vite の開発サーバー）と Mpurse を使って、実際に書き込みを送る。このプロセスは WebUI の裏側を受け持つ：
  1. 検証用の DB（e_test_genXX.db、E1 と同じ）を末尾まで同期し、裏のスレッドで追いかけ続ける
  2. WebAPI を HTTP（既定 127.0.0.1:8000 ＝ Vite の /api の中継先）で動かす。
     WebAPI に渡す RPC は sendrawtransaction を通す（実際に送る）が、送った Tx と結果（ノードの拒否を含む）を
     test_e/e2_results_<network>.json に記録する
  report で、記録した Tx がノードに入ったか、承認後に掲示板（検証用 DB）に反映されたかを確かめる。
  前の書き込みのお釣りを使ったか（未承認のお釣りを Mpurse が返したか）も表示する（連続投稿の確認）。

送信するので、テストネット専用（BBS_NETWORK=test）。メインネットでは起動しない。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime
from typing import Optional

from elib import (DB_PATH, HERE, IS_MAIN, MAGIC, NET_LABEL, SUFFIX, Checks, JsonDict, arr, block_count, load_json,
                  num, obj, parse_tx, rpc, save_json, text, txid_of)

import webapi                                           # noqa: E402
from address import ScriptSig                           # noqa: E402
from e1_mpurse import Follower, IgnoreConnectionReset   # noqa: E402
from protocol import MessageType, read_data_stream      # noqa: E402
from txobj import Txid                                  # noqa: E402

RESULTS = HERE / f"e2_results_{SUFFIX}.json"

# メッセージの種類ごとの反映先のテーブル
TABLES: dict[MessageType, str] = {
    MessageType.THREAD_CREATE: "thread",
    MessageType.THREAD_META: "thread_meta",
    MessageType.THREAD_POST: "post",
    MessageType.THREAD_TIPPING: "tip",
    MessageType.PROFILE_META: "profile",
}

log = logging.getLogger("e2")


# ================================================================================
# 送信の記録（WebAPI に渡す RPC）
# ================================================================================

_lock = threading.Lock()


def _append(entry: JsonDict) -> None:
    with _lock:
        d = load_json(RESULTS) or {"broadcasts": []}
        lst = arr(d["broadcasts"])
        lst.append(entry)
        save_json(RESULTS, {"broadcasts": lst})


def recording_rpc(method: str, params: list[object]) -> object:
    """WebAPI に渡す RPC。sendrawtransaction はそのまま送り、Tx と結果を記録する"""
    if method != "sendrawtransaction":
        return rpc(method, params)
    hx = text(params[0])
    entry: JsonDict = {"at": datetime.now().isoformat(timespec="seconds"), "txid": txid_of(bytes.fromhex(hx)),
                       "hex": hx}
    try:
        entry["height"] = block_count()             # 送信したときのノードの末尾
    except Exception as e:                          # noqa: BLE001  記録のための照会なので、失敗しても送信は続ける
        entry["height"] = None
        log.warning("getblockcount に失敗: %s", e)
    try:
        result = rpc(method, params)
    except Exception as e:
        entry["error"] = str(e)
        _append(entry)
        log.info("送信: ノードが拒否 %s… %s", text(entry["txid"])[:8], e)
        raise
    entry["result"] = result
    _append(entry)
    log.info("送信: %s…", text(entry["txid"])[:8])
    return result


# ================================================================================
# 起動
# ================================================================================

def serve(port: int) -> int:
    import uvicorn

    if IS_MAIN:
        print("E2 は実際に送信するので、テストネットで行います（BBS_NETWORK=test と BBS_TESTNET_GEN を設定してください）")
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("asyncio").addFilter(IgnoreConnectionReset())
    tip = block_count()
    print(f"{NET_LABEL}（magic {MAGIC:#06x}）の末尾 {tip}。検証用の DB {DB_PATH.name} を同期します")
    f = Follower()
    n = f.catch_up()
    print(f"同期しました（今回 {n} ブロック）。以後は裏で新しいブロックを追いかけます")
    f.start()
    print(f"\nWebAPI を http://127.0.0.1:{port} で動かします（Vite の API_TARGET と同じにすること）。\n"
          "WebUI のフォルダで npm run dev を実行し、表示された https://localhost:…/ を Mpurse を入れたブラウザで開いてください。\n"
          f"送信は実際に行い、{RESULTS.relative_to(HERE.parent)} に記録します。終わったら Ctrl+C\n")
    try:
        uvicorn.run(webapi.create_app(DB_PATH, webapi.config_from_env(), rpc=recording_rpc),
                    host="127.0.0.1", port=port, log_level="warning")
    finally:
        f.close()
    return 0


# ================================================================================
# 記録のまとめ
# ================================================================================

def _node_tx(txid: str) -> Optional[JsonDict]:
    try:
        return obj(rpc("getrawtransaction", [txid, True]))
    except RuntimeError:
        return None


def _height_of(node: Optional[JsonDict]) -> Optional[int]:
    """承認済みならブロックの高さ（未承認・ノードに無いなら None）"""
    if node is None or not isinstance(node.get("blockhash"), str):
        return None
    return num(obj(rpc("getblockheader", [text(node["blockhash"])]))["height"])


def _describe(raw: bytes) -> tuple[Optional[MessageType], str]:
    """メッセージの種類と投稿者（入力0の署名の公開鍵のアドレス）"""
    tx = parse_tx(raw)
    try:
        author = ScriptSig(tx.inputs[0].script).address.encode()
    except (ValueError, IndexError, AttributeError) as e:
        author = f"（読めない: {e}）"
    stream = read_data_stream([s for s, _ in tx.outputs], MAGIC)
    mtype: Optional[MessageType] = None
    if stream is not None:
        try:
            mtype = MessageType(stream[0].message_type)
        except ValueError:
            mtype = None
    return mtype, author


def report() -> int:
    d = load_json(RESULTS)
    if d is None:
        print(f"{RESULTS.name} がありません（先に run_e.py e2 を起動し、WebUI から書き込んでください）")
        return 2
    entries = [obj(e) for e in arr(d["broadcasts"])]
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) if DB_PATH.exists() else None
    db_tip: Optional[int] = None
    if con is not None:
        db_tip = con.execute("SELECT MAX(height) FROM block").fetchone()[0]
    node_tip = block_count()
    print(f"ノードの末尾 {node_tip}、検証用 DB の末尾 {db_tip}")

    sent_heights: dict[str, Optional[int]] = {}     # 送信できた txid → 承認された高さ
    passed = failed = 0
    done: set[MessageType] = set()
    chained_unconfirmed = stale = already = 0
    for n, e in enumerate(entries, 1):
        c = Checks()
        txid = text(e["txid"])
        raw = bytes.fromhex(text(e["hex"]))
        tx = parse_tx(raw)
        mtype, author = _describe(raw)
        sent_at = e.get("height")
        c.info("種類・投稿者", f"{mtype.name if mtype else '掲示板のメッセージではない'} / {author}")
        c.info("入力", ", ".join(f"{i.txid[:8]}…:{i.vout}" for i in tx.inputs))
        # 連続投稿：前に送った書き込みの出力（お釣り）を使ったか
        for i in tx.inputs:
            if i.txid in sent_heights:
                ph = sent_heights[i.txid]
                unconfirmed = ph is None or not isinstance(sent_at, int) or ph > sent_at
                chained_unconfirmed += unconfirmed
                c.info("前の書き込みの出力を使った",
                       f"{i.txid[:8]}…:{i.vout}（送信のとき{'未承認' if unconfirmed else '承認済み'}"
                       f"{'。Mpurse が未承認のお釣りを返した' if unconfirmed else ''}）")
        node = _node_tx(txid)
        h = _height_of(node)
        if "error" in e:
            msg = text(e["error"])
            c.info("ノードが拒否", msg)
            if "missingorspent" in msg or "mempool-conflict" in msg or "missing inputs" in msg:
                stale += 1
            if node is not None:
                already += 1
                c.info("この txid はチェーンか mempool にある", "送信済みの Tx の再送（WebAPI は 200 を返す）")
        else:
            sent_heights[txid] = h
        if node is None:
            if "error" not in e:
                c.ok("ノードにある", False, "送信は成功したがノードに見つからない（reorg か mempool から外れた）")
        elif h is None:
            c.info("状態", "未承認（mempool）。承認されてから report をもう一度")
        elif db_tip is None or db_tip < h:
            c.info("状態", f"承認済み（高さ {h}）。検証用 DB がまだ届いていない（DB の末尾 {db_tip}）")
        else:
            assert con is not None
            found = [t for t in TABLES.values()
                     if con.execute(f"SELECT 1 FROM {t} WHERE txid = ? LIMIT 1", (bytes(Txid.fromhex(txid)),)).fetchone()]
            want = TABLES.get(mtype) if mtype is not None else None
            ok = want is not None and want in found
            if c.ok(f"承認済み（高さ {h}、{node_tip - h + 1} 承認）で掲示板に反映", ok,
                    f"反映先 {', '.join(found) or 'なし'}（期待 {want}）") and mtype is not None:
                done.add(mtype)
        print(f"\n== #{n} {e['at']} txid {txid[:8]}…（送信のときの末尾 {sent_at}）")
        for ch in c.items:
            passed += ch.result == "PASS"
            failed += ch.result == "FAIL"
            print(f"[{ch.result}] {ch.name}" + (f"\n       {ch.detail}" if ch.detail else ""))
    if con is not None:
        con.close()

    print(f"\nE2（{NET_LABEL}）: PASS {passed} / FAIL {failed}（送信の記録 {len(entries)} 件）")
    for mt in MessageType:
        if mt not in done:
            print(f"  反映を確認していない種類: {mt.name}")
    print(f"  未承認のお釣りを使った書き込み {chained_unconfirmed} 件、入力が使用済みで拒否 {stale} 件、"
          f"送信済みの Tx の再送 {already} 件")
    return 1 if failed else 0


__all__ = ["recording_rpc", "serve", "report"]
