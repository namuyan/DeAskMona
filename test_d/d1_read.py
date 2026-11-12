"""層D：D1 読み取りAPI × 実データ（送信なし）

層C2 の開始高から末尾 H までを検証用の DB（d_gen<XX>.db）に同期し、WebAPI を uvicorn で起動して、
GET の全エンドポイントの応答を確かめる。

* 一般の照合：DB を API を通さずに SQL で直接読み、そこから計算した期待値（txid の表示順、アドレスの表記、色、
  集計、空文字の除外、レス番号、レスごとの投げ銭、ページング）と応答を比べる。DB の中身の正しさは層C2 で確認済み。
* 実データの手がかり（anchor）：層C2・層D の状態ファイルにある Tx（txid・送信者・本文）と応答を比べる。
  状態ファイルが無いものは飛ばす（INFO）。
* エラー：404 / 422（不正なアドレス・P2WSH・ネットワーク違いなど）

D2・D3 の後にもう一度実行すると、層D で送った Tx も同じ照合にかかる。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path
from typing import Optional

from dlib import (BOSSHI, C2_DIR, DB_PATH, GEN, HERE, MAGIC, MOCHA, RADEO, YANG, ApiServer, Checker,
                  JsonDict, Resp, User, arr, block_count, blockhash, ensure_db, fresh, load_json, num, obj,
                  start_height, text, tx_pos)
from address import Address
from lib import b58check_encode, segwit_encode
from network import get_network

NET = get_network()
K = 6
SYNC_TOLERANCE = 1                      # webapi_core.SYNC_TOLERANCE と同じ
LOG = HERE / f"d1_{GEN}.api.log"
D2_STATE = HERE / f"state_d2_{GEN}.json"


# ================================================================================
# 期待値の計算（API を通さずに DB を SQL で読む）
# ================================================================================

def display_txid(b: bytes) -> str:
    return bytes(b)[::-1].hex()


def pos_of(height: int, txindex: int) -> int:
    return (height << 20) | txindex


def color(script: bytes) -> str:
    return "#" + hashlib.sha256(bytes(script)).hexdigest()[:6]


def addr(script: bytes) -> str:
    return Address(bytes(script)).encode()


class Raw:
    def __init__(self, path: Path) -> None:
        self.con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        self.con.row_factory = sqlite3.Row

    def close(self) -> None:
        self.con.close()

    def rows(self, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
        return self.con.execute(sql, params).fetchall()

    def latest(self) -> tuple[int, bytes]:
        r = self.rows("SELECT height, blockhash FROM block ORDER BY height DESC LIMIT 1")[0]
        return int(r["height"]), bytes(r["blockhash"])

    def thread_ids(self) -> list[int]:
        return [int(r[0]) for r in self.rows("SELECT thread_id FROM thread")]

    def thread(self, tid: int) -> sqlite3.Row:
        return self.rows("SELECT * FROM thread WHERE thread_id = ?", (tid,))[0]

    def thread_kv(self, tid: int) -> dict[str, str]:
        """key ごとに最新の値（空文字も含む）"""
        kv: dict[str, str] = {}
        for r in self.rows("SELECT k, v FROM thread_meta WHERE thread_id = ? ORDER BY height, txindex", (tid,)):
            kv[str(r["k"])] = str(r["v"])
        return kv

    def posts(self, tid: int) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM post WHERE thread_id = ? ORDER BY height, txindex", (tid,))

    def tips_in(self, tid: int) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM tip WHERE thread_id = ? ORDER BY height, txindex", (tid,))

    def profile(self, author: bytes) -> dict[str, str]:
        kv: dict[str, str] = {}
        for r in self.rows("SELECT k, v FROM profile WHERE author = ? ORDER BY height, txindex", (bytes(author),)):
            kv[str(r["k"])] = str(r["v"])
        return kv

    def user_tips(self, me: bytes) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM tip WHERE author = ? OR target = ? ORDER BY height DESC, txindex DESC",
                         (bytes(me), bytes(me)))

    def scripts(self) -> list[bytes]:
        """どこかに出てくる scriptPubKey すべて（投稿者・投げ銭の受取人・プロフィール）"""
        rows = self.rows("SELECT author FROM thread UNION SELECT author FROM post UNION SELECT author FROM tip "
                         "UNION SELECT target FROM tip UNION SELECT author FROM profile")
        return sorted({bytes(r[0]) for r in rows})


def want_name(raw: Raw, script: bytes) -> Optional[str]:
    return raw.profile(script).get("name") or None


def want_authors(raw: Raw, scripts: list[bytes]) -> JsonDict:
    return {addr(s): {"name": want_name(raw, s), "color": color(s)} for s in dict.fromkeys(scripts)}


def want_summary(raw: Raw, tid: int) -> JsonDict:
    t = raw.thread(tid)
    posts, tips = raw.posts(tid), raw.tips_in(tid)
    return {"thread_id": tid, "title": t["title"], "description": raw.thread_kv(tid).get("description", ""),
            "created_at": t["timestamp"], "last_pos": t["last_pos"], "post_count": len(posts),
            "tip_total": sum(int(x["amount"]) for x in tips),
            "fee_total": sum(int(p["fee"]) for p in posts) + sum(int(x["fee"]) for x in tips)}


def want_state(tid: int, post_count: int, h: int) -> str:
    if post_count >= 1000:
        return "full"
    return "waiting" if h + 1 < tid + K else "open"


def want_detail(raw: Raw, tid: int, h: int) -> JsonDict:
    t = raw.thread(tid)
    s = want_summary(raw, tid)
    meta = {k: v for k, v in raw.thread_kv(tid).items() if k != "description" and v != ""}
    author = bytes(t["author"])
    return {**s, "txid": display_txid(t["txid"]), "author": addr(author), "meta": meta,
            "state": want_state(tid, num(s["post_count"]), h), "postable_height": tid + K,
            "authors": want_authors(raw, [author])}


def want_posts(raw: Raw, tid: int) -> list[JsonDict]:
    posts = raw.posts(tid)
    tip_sum: dict[str, int] = {}
    for x in raw.tips_in(tid):
        k = bytes(x["target_stxid"]).hex()
        tip_sum[k] = tip_sum.get(k, 0) + int(x["amount"])
    seen: set[str] = set()
    out: list[JsonDict] = []
    for no, p in enumerate(posts, start=1):
        txid = display_txid(p["txid"])
        stxid = txid[:8]
        first = stxid not in seen          # 同じ stxid のレスが複数あれば、最古のレスにだけ投げ銭の合計を載せる
        seen.add(stxid)
        out.append({"no": no, "pos": pos_of(int(p["height"]), int(p["txindex"])), "txid": txid, "stxid": stxid,
                    "author": addr(bytes(p["author"])), "body": p["body"], "fee": p["fee"],
                    "tip_total": tip_sum.get(stxid, 0) if first else 0, "timestamp": p["timestamp"]})
    return out


def posts_with_authors(raw: Raw, posts: list[JsonDict]) -> JsonDict:
    scripts = [bytes(Address.from_string(text(p["author"]))) for p in posts]
    return {"posts": posts, "authors": want_authors(raw, scripts)}


def want_user(raw: Raw, script: bytes) -> JsonDict:
    tips = raw.user_tips(script)
    return {"address": addr(script), "color": color(script),
            "profile": {k: v for k, v in raw.profile(script).items() if v != ""},
            "tip_sent_total": sum(int(x["amount"]) for x in tips if bytes(x["author"]) == script),
            "tip_received_total": sum(int(x["amount"]) for x in tips if bytes(x["target"]) == script)}


def want_tips(raw: Raw, script: bytes) -> list[JsonDict]:
    out: list[JsonDict] = []
    for x in raw.user_tips(script):
        sent = bytes(x["author"]) == script
        other = bytes(x["target"]) if sent else bytes(x["author"])
        out.append({"pos": pos_of(int(x["height"]), int(x["txindex"])), "txid": display_txid(x["txid"]),
                    "direction": "sent" if sent else "received", "counterparty": addr(other),
                    "amount": x["amount"], "thread_id": x["thread_id"],
                    "thread_title": raw.thread(int(x["thread_id"]))["title"],
                    "target_stxid": bytes(x["target_stxid"]).hex(), "comment": x["body"],
                    "timestamp": x["timestamp"]})
    return out


def tips_with_authors(raw: Raw, tips: list[JsonDict]) -> JsonDict:
    scripts = [bytes(Address.from_string(text(t["counterparty"]))) for t in tips]
    return {"tips": tips, "authors": want_authors(raw, scripts)}


# ================================================================================
# API の呼び出し
# ================================================================================

def ok_json(c: Checker, name: str, r: Resp) -> Optional[JsonDict]:
    if not c.ok(f"{name}: 200", r.status == 200, r.show()):
        return None
    return r.json()


def page_threads(api: ApiServer, limit: int) -> list[JsonDict]:
    out: list[JsonDict] = []
    before: Optional[int] = None
    for _ in range(100_000):
        params: dict[str, object] = {"limit": limit}
        if before is not None:
            params["before_pos"] = before
        page = [obj(t) for t in arr(api.get("/threads", params).json()["threads"])]
        out += page
        if len(page) < limit:
            return out
        before = num(page[-1]["last_pos"])
    raise RuntimeError("スレッド一覧のページングが終わりません")


def page_posts(api: ApiServer, tid: int, limit: int, forward: bool) -> list[JsonDict]:
    """forward なら after_pos で古い方から、そうでなければ before_pos で新しい方から1ページずつ"""
    out: list[JsonDict] = []
    cursor: Optional[int] = 0 if forward else None
    for _ in range(100_000):
        params: dict[str, object] = {"limit": limit}
        if cursor is not None:
            params["after_pos" if forward else "before_pos"] = cursor
        page = [obj(p) for p in arr(api.get(f"/thread/{tid}/posts", params).json()["posts"])]
        if not page:
            return out
        if forward:
            out += page
            cursor = num(page[-1]["pos"])
        else:
            out = page + out
            cursor = num(page[0]["pos"])
        if len(page) < limit:
            return out
    raise RuntimeError("ポスト一覧のページングが終わりません")


def page_tips(api: ApiServer, a: str, limit: int) -> list[JsonDict]:
    out: list[JsonDict] = []
    before: Optional[int] = None
    for _ in range(100_000):
        params: dict[str, object] = {"limit": limit}
        if before is not None:
            params["before_pos"] = before
        page = [obj(t) for t in arr(api.get(f"/user/{a}/tips", params).json()["tips"])]
        out += page
        if len(page) < limit:
            return out
        before = num(page[-1]["pos"])
    raise RuntimeError("投げ銭履歴のページングが終わりません")


# ================================================================================
# 一般の照合
# ================================================================================

def check_info(c: Checker, api: ApiServer, raw: Raw) -> None:
    c.section("/info")
    h, bh = raw.latest()
    body = ok_json(c, "info", api.get("/info"))
    if body is None:
        return
    keys = ("network", "magic", "height", "blockhash", "k", "max_posts", "dust", "min_fee_by_kb")
    c.eq("info: 値（network・magic・height・blockhash・定数）", {k: body.get(k) for k in keys}, {
        "network": "test", "magic": f"{MAGIC:04x}", "height": h, "blockhash": bh.hex(),
        "k": K, "max_posts": 1000, "dust": 78_000, "min_fee_by_kb": 1_000_000})
    c.eq("info: blockhash がノードと一致", body["blockhash"], blockhash(h))

    # ノードの末尾と同期の状態（WebAPI は BBS_CONFIRMATIONS を環境変数から引き継ぐ）
    node = body.get("node")
    if not c.ok("info: node がある（WebAPI がノードに接続できている）", isinstance(node, dict), repr(node)):
        return
    n = obj(node)
    nh = num(n["height"])
    tip = block_count()
    c.ok("info: node.height = ノードの末尾（キャッシュ 5 秒の間に1ブロック進むのは可）", tip - 1 <= nh <= tip,
         f"node.height {nh} / ノード {tip}")
    c.eq("info: node.blockhash = ノードのその高さのハッシュ", n["blockhash"], blockhash(nh))
    c.eq("info: node.initial_block_download", n["initial_block_download"], False)
    conf = int(os.environ.get("BBS_CONFIRMATIONS", "0"))
    behind = max(0, nh - conf - h)
    c.eq(f"info: behind = max(0, node.height − confirmations（{conf}）− height)", body["behind"], behind)
    c.eq(f"info: sync（遅れ {SYNC_TOLERANCE} ブロックまでは synced）", body["sync"],
         "synced" if behind <= SYNC_TOLERANCE else "syncing")


def check_threads(c: Checker, api: ApiServer, raw: Raw, h: int) -> None:
    c.section("/threads と /thread/{id}")
    ids = sorted(raw.thread_ids(), key=lambda i: int(raw.thread(i)["last_pos"]), reverse=True)
    c.info(f"スレッド {len(ids)} 件: {ids}")
    full = page_threads(api, 100)
    c.eq("threads: 全スレッドを last_pos の降順で返す", [t["thread_id"] for t in full], ids)
    c.eq("threads: 各項目（title・description・created_at・last_pos・post_count・tip_total・fee_total）",
         full, [want_summary(raw, i) for i in ids])
    c.eq("threads: 1件ずつのページングでも同じ", page_threads(api, 1), full)
    c.eq("threads: 既定（limit=20）は先頭の20件", arr(api.get("/threads").json()["threads"]), full[:20])
    bad = [i for i in ids if int(raw.thread(i)["last_pos"]) != max(
        [pos_of(i, int(raw.thread(i)["txindex"]))]
        + [pos_of(int(p["height"]), int(p["txindex"])) for p in raw.posts(i)]
        + [pos_of(int(x["height"]), int(x["txindex"])) for x in raw.tips_in(i)])]
    c.eq("threads: last_pos = max(作成, 最新レス, 最新チップ)", bad, [])
    for tid in ids:
        body = ok_json(c, f"thread/{tid}", api.get(f"/thread/{tid}"))
        if body is not None:
            c.eq(f"thread/{tid}: 詳細（txid・author・meta・state・postable_height・authors を含む）",
                 body, want_detail(raw, tid, h))
            c.ok(f"thread/{tid}: author の文字列から元の scriptPubKey に戻る",
                 bytes(Address.from_string(text(body["author"]))) == bytes(raw.thread(tid)["author"]))


def check_posts(c: Checker, api: ApiServer, raw: Raw) -> None:
    c.section("/thread/{id}/posts と /thread/{id}/post/{stxid}")
    for tid in sorted(raw.thread_ids()):
        want = want_posts(raw, tid)
        body = ok_json(c, f"thread/{tid}/posts?limit=1000", api.get(f"/thread/{tid}/posts", {"limit": 1000}))
        if body is None:
            continue
        c.eq(f"posts {tid}: 全件（{len(want)} 件。no・pos・txid・stxid・author・body・fee・tip_total・timestamp・authors）",
             body, posts_with_authors(raw, want))
        c.eq(f"posts {tid}: 既定（limit=50）は最新の50件を昇順で",
             api.get(f"/thread/{tid}/posts").json(), posts_with_authors(raw, want[-50:]))
        for limit in (1, 3):
            c.eq(f"posts {tid}: before_pos で{limit}件ずつ遡っても全件と同じ", page_posts(api, tid, limit, False), want)
            c.eq(f"posts {tid}: after_pos で{limit}件ずつ進んでも全件と同じ", page_posts(api, tid, limit, True), want)
        oldest: dict[str, JsonDict] = {}
        for p in want:
            oldest.setdefault(text(p["stxid"]), p)
        bad: list[str] = []
        for stxid, p in oldest.items():
            r = api.get(f"/thread/{tid}/post/{stxid}")
            want_one = {"post": p, "authors": posts_with_authors(raw, [p])["authors"]}
            if r.status != 200 or r.body != want_one:
                bad.append(f"{stxid}: {r.show()} {r.body!r}")
        c.eq(f"post/{{stxid}} {tid}: stxid ごとに最古のレスを返す（{len(oldest)} 件）", bad, [])
        if oldest:
            s = next(iter(oldest))
            r = api.get(f"/thread/{tid}/post/{s.upper()}")
            c.ok(f"post/{{stxid}} {tid}: 大文字の stxid も受け付ける", r.status == 200 and
                 obj(r.json()["post"])["stxid"] == s, r.show())


def check_users(c: Checker, api: ApiServer, raw: Raw) -> None:
    c.section("/user/{address} と /user/{address}/tips")
    scripts = raw.scripts()
    c.info(f"アドレス {len(scripts)} 件: " + ", ".join(f"{addr(s)}({Address(s).kind})" for s in scripts))
    for s in scripts:
        a = addr(s)
        body = ok_json(c, f"user {a}", api.get(f"/user/{a}"))
        if body is None:
            continue
        c.eq(f"user {a}: address・color・profile（空文字は除外）・送受信の合計", body, want_user(raw, s))
        c.ok(f"user {a}: 文字列から元の scriptPubKey に戻る", bytes(Address.from_string(a)) == s)
        want = want_tips(raw, s)
        if not want:
            c.eq(f"tips {a}: 投げ銭なし", api.get(f"/user/{a}/tips").json(), {"tips": [], "authors": {}})
            continue
        c.eq(f"tips {a}: 全件（{len(want)} 件。pos・txid・direction・counterparty・amount・thread・stxid・comment）",
             api.get(f"/user/{a}/tips", {"limit": 100}).json(), tips_with_authors(raw, want))
        c.eq(f"tips {a}: 既定（limit=25）は最新の25件",
             api.get(f"/user/{a}/tips").json(), tips_with_authors(raw, want[:25]))
        c.eq(f"tips {a}: 1件ずつのページングでも同じ", page_tips(api, a, 1), want)
        sent = sum(num(t["amount"]) for t in want if t["direction"] == "sent")
        recv = sum(num(t["amount"]) for t in want if t["direction"] == "received")
        c.eq(f"tips {a}: 履歴の合計 = user の送受信の合計", (sent, recv),
             (body["tip_sent_total"], body["tip_received_total"]))


def check_address_forms(c: Checker, api: ApiServer, raw: Raw) -> None:
    c.section("アドレスの形式")
    for s in raw.scripts():
        a = Address(s)
        if a.kind != "p2sh":
            continue
        old = b58check_encode(bytes([NET.p2sh_versions[1]]) + a.program)
        r = api.get(f"/user/{old}")
        c.ok(f"user: 旧形式の P2SH（{old}）も受け付け、address は新形式（{a.encode()}）",
             r.status == 200 and r.json()["address"] == a.encode() and r.json() == want_user(raw, s), r.show())
    p2wsh = segwit_encode(NET.hrp, 0, hashlib.sha256(b"d1-p2wsh").digest())
    taproot = segwit_encode(NET.hrp, 1, hashlib.sha256(b"d1-taproot").digest())
    mainnet = b58check_encode(bytes([0x32]) + hashlib.sha256(b"d1-main").digest()[:20])
    unused = b58check_encode(bytes([NET.p2pkh]) + hashlib.sha256(b"d1-unused").digest()[:20])
    for path, want, why in [
        (f"/user/{p2wsh}", 422, "P2WSH（投稿者になれない形式）"),
        (f"/user/{p2wsh}/tips", 422, "P2WSH の投げ銭履歴"),
        (f"/user/{taproot}", 422, "witness v1"),
        (f"/user/{mainnet}", 422, "メインネットのアドレス"),
        ("/user/not-an-address", 422, "アドレスではない"),
        (f"/user/{unused}/tips", 200, "使われていない P2PKH の投げ銭履歴"),
    ]:
        r = api.get(path)
        has_detail = isinstance(r.body, dict) and "detail" in r.body
        c.ok(f"{why}: {want}", r.status == want and has_detail == (want != 200), r.show())
    r = api.get(f"/user/{unused}")
    c.eq("使われていない P2PKH: 200・空のプロフィール・合計 0", (r.status, r.body),
         (200, {"address": unused, "color": color(bytes(Address.from_string(unused))), "profile": {},
                "tip_sent_total": 0, "tip_received_total": 0}))


def check_errors(c: Checker, api: ApiServer, raw: Raw) -> None:
    c.section("404 / 422")
    tid = max(raw.thread_ids())
    missing = next(i for i in range(1, 10_000) if i not in raw.thread_ids())
    stxids = {display_txid(p["txid"])[:8] for p in raw.posts(tid)}
    no_stxid = next(s for s in ("00000000", "ffffffff", "12345678") if s not in stxids)
    for path, params, want in [
        (f"/thread/{missing}", {}, 404),
        (f"/thread/{missing}/posts", {}, 404),
        (f"/thread/{tid}/post/{no_stxid}", {}, 404),
        (f"/thread/{tid}/post/zzzzzzzz", {}, 422),
        (f"/thread/{tid}/posts", {"before_pos": 1, "after_pos": 1}, 422),
        (f"/thread/{tid}/posts", {"limit": 1001}, 422),
        ("/threads", {"limit": 0}, 422),
        ("/threads", {"limit": 101}, 422),
        ("/thread/-1", {}, 422),
    ]:
        r = api.get(path, params)
        c.ok(f"{path} {params}: {want}", r.status == want and isinstance(r.body, dict) and "detail" in r.body,
             r.show())


# ================================================================================
# 実データの手がかり（状態ファイルの Tx と比べる）
# ================================================================================

def _sent(state: Optional[JsonDict], name: str) -> Optional[JsonDict]:
    if state is None:
        return None
    s = obj(state.get("sent", {})).get(name)
    return obj(s) if s is not None else None


def _txid(state: Optional[JsonDict], name: str) -> Optional[str]:
    s = _sent(state, name)
    return text(s["txid"]) if s is not None else None


def _mark(state: Optional[JsonDict], key: str) -> Optional[int]:
    if state is None:
        return None
    v = obj(state.get("marks", {})).get(key)
    return num(v) if v is not None else None


def _confirmed_by(state: Optional[JsonDict], name: str, h: int) -> bool:
    t = _txid(state, name)
    if t is None:
        return False
    p = tx_pos(t)
    return p is not None and p.height <= h


class Anchors:
    def __init__(self, c: Checker, api: ApiServer, h: int) -> None:
        self.c = c
        self.api = api
        self.h = h
        self.posts_cache: dict[int, dict[str, JsonDict]] = {}

    def thread(self, tid: int) -> Optional[JsonDict]:
        r = self.api.get(f"/thread/{tid}")
        return r.json() if r.status == 200 else None

    def post(self, tid: int, txid: Optional[str]) -> Optional[JsonDict]:
        if tid not in self.posts_cache:
            r = self.api.get(f"/thread/{tid}/posts", {"limit": 1000})
            ps = [obj(p) for p in arr(r.json()["posts"])] if r.status == 200 else []
            self.posts_cache[tid] = {text(p["txid"]): p for p in ps}
        return self.posts_cache[tid].get(txid or "")

    def profile(self, a: str) -> JsonDict:
        return obj(self.api.get(f"/user/{a}").json()["profile"])

    def thread_is(self, label: str, tid: Optional[int], want: JsonDict) -> None:
        if tid is None:
            self.c.info(f"{label}: 状態ファイルが無いので飛ばす")
            return
        t = self.thread(tid)
        got = {k: t.get(k) for k in want} if t is not None else None
        self.c.eq(f"{label}（thread {tid}）", got, want)

    def post_is(self, label: str, tid: Optional[int], txid: Optional[str], want: JsonDict) -> None:
        if tid is None or txid is None:
            self.c.info(f"{label}: 状態ファイルが無いので飛ばす")
            return
        p = self.post(tid, txid)
        got = {k: p.get(k) for k in want} if p is not None else None
        self.c.eq(f"{label}（{txid[:8]}）", got, want)

    def profile_is(self, label: str, a: Optional[str], want: dict[str, Optional[str]]) -> None:
        """want の key ごとに値を比べる（None は「その key が無い」）"""
        if a is None:
            self.c.info(f"{label}: 状態ファイルが無いので飛ばす")
            return
        p = self.profile(a)
        self.c.eq(f"{label}（{a}）", {k: p.get(k) for k in want}, want)


def check_anchors(c: Checker, api: ApiServer, h: int) -> None:
    c.section("実データの手がかり（状態ファイルの Tx）")
    c2 = load_json(C2_DIR / f"state_{GEN}.json")
    inp = load_json(C2_DIR / f"state_inputs_{GEN}.json")
    acc = load_json(C2_DIR / f"state_inputs_{GEN}.accounts.json")
    order = load_json(C2_DIR / f"state_order_{GEN}.json")
    live = load_json(C2_DIR / f"state_live_{GEN}.json")
    edges = load_json(C2_DIR / f"state_edges_{GEN}.json")
    d2 = load_json(D2_STATE)
    A = Anchors(c, api, h)

    # ---- 層C2 本体 ----
    T, T2 = _mark(c2, "T"), _mark(c2, "T2")
    A.thread_is("C2 T: title・更新後の description・meta（title入りと他人のメタは無効）・author", T, {
        "title": "C2雑談スレ", "description": "説明を更新", "meta": {"homepage": "http://example.com"},
        "author": YANG.addr})
    A.thread_is("C2 T2: title・空の description・author", T2,
                {"title": "2つ目のスレ", "description": "", "meta": {}, "author": RADEO.addr})
    A.post_is("C2 post1: author・本文・投げ銭の合計", T, _txid(c2, "post1"),
              {"author": BOSSHI.addr, "body": "こんにちは", "tip_total": 100_000})
    A.post_is("C2 post2: author・本文（330バイト）・投げ銭の合計", T, _txid(c2, "post2"),
              {"author": MOCHA.addr, "body": "あ" * 110, "tip_total": 50_000})
    A.post_is("C2 mixed: 投稿者は vin[0] の mocha", T, _txid(c2, "mixed"), {"author": MOCHA.addr})
    if c2 is not None and T is not None:
        for n in ("between_bad", "magic_main", "magic_other", "ver2"):
            c.eq(f"C2 {n}: 無効な Tx はポストに出ない", A.post(T, _txid(c2, n)), None)
        dup = tx_pos(_txid(c2, "create_dup") or "")
        if dup is not None and dup.height == T:
            titles = [obj(t)["title"] for t in arr(api.get("/threads", {"limit": 100}).json()["threads"])]
            c.ok("C2 create_dup: 同じブロックの2つ目のスレッドは一覧に出ない", "同じブロックの2つ目" not in titles)
    A.profile_is("C2 yang: name・削除した bio は出ない", YANG.addr if c2 else None, {"name": "やん", "bio": None})
    A.profile_is("C2 mocha: name", MOCHA.addr if c2 else None, {"name": "もか"})

    # ---- P2PKH 以外の入力（inputs.py）と同じブロック内の順序（order.py） ----
    T3 = _mark(inp, "T3")
    seg = text(acc["seg"]) if acc is not None else None
    nest = text(acc["nest"]) if acc is not None else None
    twin = acc.get("twin") if acc is not None else None
    if seg is not None and T3 is not None:
        A.thread_is("inputs T3: author は seg の bech32 の文字列のまま", T3, {"author": seg, "title": "入力の種類スレ"})
        A.post_is("inputs s_post: author = seg（P2WPKH）", T3, _txid(inp, "s_post"),
                  {"author": seg, "body": "bech32（P2WPKH）から"})
        p = A.post(T3, _txid(inp, "n_post"))
        if p is not None and nest is not None:
            if p["author"] == nest:
                c.ok(f"inputs n_post: author = nest（P2SH）の wallet の表記 {nest}", True)
            else:
                c.info(f"inputs n_post: author の表記 {p['author']}（wallet の表記 {nest}）")
                c.eq("inputs n_post: author が nest の scriptPubKey", bytes(Address.from_string(text(p["author"]))),
                     bytes(Address.from_string(nest)))
        if isinstance(twin, str):
            A.post_is("inputs t_post: author = twin（seg と同じ鍵の P2PKH）", T3, _txid(inp, "t_post"), {"author": twin})
        A.post_is("inputs mix_sy: 投稿者は vin[0] の seg", T3, _txid(inp, "mix_sy"), {"author": seg})
        has_order = order is not None and _confirmed_by(order, "o_tip2", h)
        A.thread_is("T3 の description（order.py の後勝ち、無ければ inputs.py の更新）", T3, {
            "description": "同じブロックの2つ目の説明" if has_order else "説明を更新（作成者 seg）"})
        if has_order:
            A.profile_is("seg の profile（order.py の後勝ち：name=B、1つ目の bio は残る）", seg,
                         {"name": "せぐB", "bio": "同じブロックの1つ目で書いた bio"})
        else:
            A.profile_is("seg の profile", seg, {"name": "せぐ"})
        A.profile_is("nest の profile", nest, {"name": "ねすと"})
        if has_order:
            A.post_is("order o_post: 同じブロックの投げ銭2件の合計", T3, _txid(order, "o_post"),
                      {"author": seg, "tip_total": 170_000})
        r = api.get(f"/user/{seg}/tips", {"limit": 100})
        senders = {obj(t)["counterparty"] for t in arr(r.json()["tips"]) if obj(t)["direction"] == "received"}
        c.ok("seg の投げ銭履歴: yang からの受け取りがある", YANG.addr in senders, str(senders))
    else:
        c.info("inputs: 状態ファイルが無いので飛ばす")

    # ---- 常駐 indexer（live.py） ----
    T4 = _mark(live, "T4")
    A.thread_is("live T4: title・更新後の description・作成者以外のメタは無効・レス4件", T4, {
        "title": "常駐テストスレ", "description": "説明を更新（常駐中）", "meta": {}, "post_count": 4,
        "tip_total": 150_000, "author": YANG.addr})
    A.profile_is("live bosshi: name", BOSSHI.addr if live else None, {"name": "ぼっし"})

    # ---- K の境界（edges.py） ----
    T5 = _mark(edges, "T5")
    if T5 is not None:
        posts = [obj(p) for p in arr(api.get(f"/thread/{T5}/posts", {"limit": 1000}).json()["posts"])]
        early, ontime = _txid(edges, "e_early"), _txid(edges, "e_ontime")
        pe, po = tx_pos(early or ""), tx_pos(ontime or "")
        want = [t for t, p in ((early, pe), (ontime, po)) if p is not None and p.height >= T5 + K]
        c.eq("edges T5: 高さ ≥ T5+K のレスだけが出る", [p["txid"] for p in posts], want)
        A.thread_is("edges T5: title・author", T5, {"title": "K の境界スレ", "author": YANG.addr})
    else:
        c.info("edges: 状態ファイルが無いので飛ばす")

    # ---- radeo の profile（live.py → 層D の D2 が上書き） ----
    if _confirmed_by(d2, "prof_del", h):
        A.profile_is("D2 radeo: 全 key を設定した後、bio と url2 を削除", RADEO.addr, {
            "name": "らでおD", "icon": "🐈", "url1": "https://example.com/d", "bio": None, "url2": None})
    elif _confirmed_by(d2, "prof_set", h):
        A.profile_is("D2 radeo: 全 key を設定", RADEO.addr, {
            "name": "らでおD", "bio": "層Dで設定\n2行目", "icon": "🐈", "url1": "https://example.com/d",
            "url2": "http://example.org/"})
    else:
        A.profile_is("live radeo: name・削除した bio は出ない", RADEO.addr if live else None,
                     {"name": "らでお", "bio": None})


# ================================================================================

def run(from_height: Optional[int], rebuild: bool) -> int:
    start = start_height(from_height)
    if rebuild:
        fresh(DB_PATH)
    h = ensure_db(start)
    print(f"D1 読み取りAPI: 高さ {start}..{h}  magic={MAGIC:#06x}  DB {DB_PATH.name}\n")
    c = Checker()
    raw = Raw(DB_PATH)
    try:
        with ApiServer(DB_PATH, LOG) as api:
            check_info(c, api, raw)
            check_threads(c, api, raw, h)
            check_posts(c, api, raw)
            check_users(c, api, raw)
            check_address_forms(c, api, raw)
            check_errors(c, api, raw)
            check_anchors(c, api, h)
    finally:
        raw.close()
    c.info(f"末尾 H = {h}、ノードの末尾 {block_count()}")
    return c.summary("D1")


__all__ = ["run", "User"]
