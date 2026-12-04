"""サンプルスレッドの送信・再開・検証（run_sample.py から使う）

流れ：台本を読む → 同じ題名のスレッドを探す（あれば停止、--resume ならその続き）→ UTXO の準備 →
ラウンドごとに WebAPI の /tx/build/* で組み、wallet で署名し、/tx/broadcast で送る → 承認を待って次のラウンドへ。
途中で止めても、状態ファイルから続きを再開する。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from script import (COIN, POST_OVERHEAD, Entry, PostEntry, ProfileEntry, Script, ThreadEntry, TipEntry,
                    estimate_post_cost, body_bytes, resolve_body)
from slib import (GEN, HERE, K, MAGIC, POLL, TESTNET_GEN, USER_BY_NAME, ApiServer, JsonDict, Resp, User, Utxo,
                  arr, block_count, load_json, num, obj, outpoints, rpc, save_json, serialize_tx, sign, sync_db,
                  text, tx_known, tx_pos, txid_of, unconfirmed_outputs, unspent, wait_confirmed, wait_height)

DB_PATH = HERE / f"sample_{GEN}.db"
LOG_PATH = HERE / f"sample_{GEN}.api.log"
MIN_UTXO = 1_000_000            # 0.01 MONA 未満の UTXO は候補にしない
MAX_CANDIDATES = 50             # WebAPI の候補の上限（1〜50件）。投げ銭（最大 0.7974 MONA）が小さい UTXO の束でも払えるように
SPLIT_VALUE = 50_000_000        # 準備の Tx で作る UTXO の額（0.5 MONA）
MARGIN = 5_000_000              # 残高の確認の余裕（0.05 MONA）
KIND_LABEL = {"thread_create": "スレ立て", "profile_meta": "プロフィール", "thread_post": "レス",
              "thread_tipping": "投げ銭", "split": "準備"}


# ================================================================================
# 状態ファイル
# ================================================================================

@dataclass
class SentTx:
    key: str
    user: str
    kind: str
    txid: str           # 引き継いだプロフィールは空（チェーン上で値が一致したことだけを確かめた）
    signed: str         # 引き継いだ Tx は空
    broadcast: bool
    fee: int
    adopted: bool = False       # --resume でチェーン上から見つけたもの

    def to_json(self) -> JsonDict:
        return {"key": self.key, "user": self.user, "kind": self.kind, "txid": self.txid, "signed": self.signed,
                "broadcast": self.broadcast, "fee": self.fee, "adopted": self.adopted}

    @classmethod
    def from_json(cls, x: object) -> SentTx:
        d = obj(x)
        return cls(text(d["key"]), text(d["user"]), text(d["kind"]), text(d["txid"]), text(d["signed"]),
                   d["broadcast"] is True, num(d["fee"]), d.get("adopted") is True)


class State:
    def __init__(self, path: Path, script: Script) -> None:
        self.path = path
        self.title = script.thread.title
        self.start_height = 0
        self.thread_txid = ""
        self.thread_id: Optional[int] = None
        self.round_done = -1
        self.sent: dict[str, SentTx] = {}
        self.used: set[str] = set()
        d = load_json(path)
        if d is None:
            return
        if num(d["gen"]) != TESTNET_GEN:
            raise SystemExit(f"{path.name} は世代 {num(d['gen']):02x} のものです（BBS_TESTNET_GEN={TESTNET_GEN:02x}）")
        if text(d["title"]) != self.title:
            raise SystemExit(f"{path.name} は別のタイトル「{text(d['title'])}」のものです。台本のタイトルを変えたなら、"
                             "状態ファイルを消すか別の名前に移してください")
        self.start_height = num(d["start_height"])
        self.thread_txid = text(d["thread_txid"])
        tid = d.get("thread_id")
        self.thread_id = None if tid is None else num(tid)
        self.round_done = num(d["round_done"])
        self.sent = {k: SentTx.from_json(v) for k, v in obj(d["sent"]).items()}
        self.used = {text(x) for x in arr(d["used"])}

    @property
    def exists(self) -> bool:
        return self.path.exists()

    def save(self) -> None:
        save_json(self.path, {
            "gen": TESTNET_GEN, "magic": f"{MAGIC:#06x}", "title": self.title, "start_height": self.start_height,
            "thread_txid": self.thread_txid, "thread_id": self.thread_id, "round_done": self.round_done,
            "sent": {k: v.to_json() for k, v in self.sent.items()}, "used": sorted(self.used)})

    def done(self, key: str) -> bool:
        s = self.sent.get(key)
        return s is not None and s.broadcast

    def stxids(self) -> dict[str, str]:
        return {k: s.txid[:8] for k, s in self.sent.items() if k.startswith("p") and s.txid}


def state_path(script: Script) -> Path:
    return HERE / f"state_{script.path.stem}_{GEN}.json"


# ================================================================================
# 送信
# ================================================================================

class Runner:
    def __init__(self, api: ApiServer, state: State, script: Script) -> None:
        self.api = api
        self.state = state
        self.script = script

    # ---- 共通 ----

    def user(self, name: str) -> User:
        return USER_BY_NAME[name]

    def ensure_db(self) -> None:
        n = sync_db(DB_PATH, self.state.start_height)
        if n:
            print(f"  DB を同期: {n} ブロック（{DB_PATH.name}）", flush=True)

    def threads_with_title(self, title: str) -> list[JsonDict]:
        """DB にある、同じタイトルのスレッドの一覧（新しい順）"""
        found: list[JsonDict] = []
        params: dict[str, object] = {"limit": 100}
        while True:
            rows = [obj(x) for x in arr(self.api.ok("/threads", params)["threads"])]
            found += [r for r in rows if r["title"] == title]
            if len(rows) < 100:
                return found
            params["before_pos"] = num(rows[-1]["last_pos"])

    def thread_detail(self, thread_id: int) -> JsonDict:
        return self.api.ok(f"/thread/{thread_id}")

    # ---- 同じ題名のスレッド ----

    def check_duplicate(self, resume: bool, choose: Optional[int]) -> bool:
        """同じタイトルのスレッドを調べる。続けてよければ True、止めるなら False"""
        same = self.threads_with_title(self.state.title)
        st = self.state
        if not st.thread_txid and "thread" in st.sent:     # 作成 Tx を署名した直後に止まった
            st.thread_txid = st.sent["thread"].txid
        if st.thread_txid:
            own = st.thread_id if st.thread_id is not None else self._created_id(st.thread_txid)
            where = f"thread_id {own}" if own is not None else f"作成 Tx {st.thread_txid}（承認待ち）"
            print(f"状態ファイルのスレッド（{where}）の続きから再開します（ラウンド {st.round_done + 1} から）")
            for t in same:
                if num(t["thread_id"]) != own:
                    print(f"  [注意] 同じタイトルのスレッドが他にもあります: thread_id {num(t['thread_id'])}"
                          f"（レス {num(t['post_count'])} 件）。このスレッドには書き込みません")
            return True
        if not same:
            return True
        print(f"\n同じタイトル「{st.title}」のスレッドがすでにあります（状態ファイルには記録がありません）:")
        for t in same:
            d = self.thread_detail(num(t["thread_id"]))
            print(f"  thread_id {num(d['thread_id'])}  作成者 {text(d['author'])}  レス {num(d['post_count'])} 件  "
                  f"txid {text(d['txid'])}")
        if not resume:
            print("\n停止しました。次のどちらかを選んでください:\n"
                  "  ・そのスレッドの続きから送る：--resume を付けて実行（台本と一致するレス・投げ銭をチェーンから探して飛ばす）\n"
                  "  ・新しく別のスレッドを建てる：台本のタイトルを変える")
            return False
        if choose is None and len(same) > 1:
            print("\n同じタイトルのスレッドが複数あります。--thread で thread_id を指定してください")
            return False
        tid = choose if choose is not None else num(same[0]["thread_id"])
        if all(num(t["thread_id"]) != tid for t in same):
            print(f"\nthread_id {tid} は同じタイトルのスレッドではありません")
            return False
        detail = self.thread_detail(tid)
        author = self.user(self.script.thread.author)
        if text(detail["author"]) != author.addr:
            print(f"\nthread_id {tid} の作成者は {text(detail['author'])} で、台本のスレ主（{author.name}）ではありません。"
                  "引き継げないので停止しました")
            return False
        self.adopt(detail)
        return True

    def _created_id(self, txid: str) -> Optional[int]:
        r = self.api.get(f"/tx/{txid}/thread")
        if r.status != 200:
            return None
        tid = r.json().get("thread_id")
        return None if tid is None else num(tid)

    def adopt(self, detail: JsonDict) -> None:
        """--resume：チェーン上のスレッドを引き継ぎ、台本と一致するものを送信済みにする"""
        st = self.state
        print("\nチェーン上のスレッドを引き継ぎます。未承認の Tx が無くなるのを待ちます（二重に送らないため）")
        while True:
            pending = [u.name for u in map(self.user, sorted(self.script.authors())) if unconfirmed_outputs(u)]
            if not pending:
                break
            print(f"  承認待ちの出力があるアカウント: {', '.join(pending)}", flush=True)
            time.sleep(POLL)
        self.ensure_db()
        tid = num(detail["thread_id"])
        st.thread_id, st.thread_txid = tid, text(detail["txid"])
        thread = self.script.thread
        st.sent["thread"] = SentTx("thread", thread.author, "thread_create", st.thread_txid, "", True, 0, True)

        posts = [obj(x) for x in arr(self.api.ok(f"/thread/{tid}/posts", {"limit": 1000})["posts"])]
        claimed: set[str] = set()
        tips: dict[str, list[JsonDict]] = {}
        found = {"profile": 0, "post": 0, "tip": 0}
        for e in self.script.entries():
            if isinstance(e, ThreadEntry) or st.done(e.key):
                continue
            addr = self.user(e.author).addr
            txid: Optional[str] = None
            kind = ""
            if isinstance(e, ProfileEntry):
                kind = "profile_meta"
                profile = obj(self.api.ok(f"/user/{addr}")["profile"])
                if all(profile.get(k) == v for k, v in e.values.items()):
                    txid = ""
                    found["profile"] += 1
            elif isinstance(e, PostEntry):
                kind = "thread_post"
                try:
                    body = resolve_body(e.body, st.stxids())
                except KeyError:
                    continue
                for p in posts:
                    t = text(p["txid"])
                    if t not in claimed and p["author"] == addr and p["body"] == body:
                        txid = t
                        found["post"] += 1
                        break
            elif isinstance(e, TipEntry):
                kind = "thread_tipping"
                target = st.sent.get(e.target)
                if target is None or not target.txid:
                    continue
                if e.author not in tips:
                    tips[e.author] = self.sent_tips(addr, tid)
                for row in tips[e.author]:
                    t = text(row["txid"])
                    if t not in claimed and row["target_stxid"] == target.txid[:8] and row["amount"] == e.amount:
                        txid = t
                        found["tip"] += 1
                        break
            if txid is not None:
                if txid:
                    claimed.add(txid)
                st.sent[e.key] = SentTx(e.key, e.author, kind, txid, "", True, 0, True)
        st.round_done = -1
        for r in self.script.rounds:
            if not all(st.done(e.key) for e in r.entries):
                break
            st.round_done = r.index
        st.save()
        print(f"  thread_id {tid}：見つかったもの レス {found['post']}・投げ銭 {found['tip']}・プロフィール {found['profile']}。"
              f"ラウンド {st.round_done} まで完了とみなし、続きから送ります")
        later = [e.key for r in self.script.rounds if r.index > st.round_done + 1 for e in r.entries if st.done(e.key)]
        if later:
            print(f"  [注意] 途中のラウンドが欠けているのに、後のラウンドのものが見つかりました: {', '.join(later[:10])}")

    def sent_tips(self, addr: str, thread_id: int) -> list[JsonDict]:
        """addr が送った、このスレッドの投げ銭（全件）"""
        rows: list[JsonDict] = []
        params: dict[str, object] = {"limit": 100}
        while True:
            page = [obj(x) for x in arr(self.api.ok(f"/user/{addr}/tips", params)["tips"])]
            rows += [r for r in page if r["direction"] == "sent" and r["thread_id"] == thread_id]
            if len(page) < 100:
                return rows
            params["before_pos"] = num(page[-1]["pos"])

    # ---- UTXO ----

    def candidates(self, user: User) -> list[Utxo]:
        us = unspent(user, MIN_UTXO, self.state.used)
        if not us:
            raise RuntimeError(f"{user.name}: 使える承認済みの UTXO がありません")
        return us[-MAX_CANDIDATES:]

    def txs_per_round(self) -> dict[str, int]:
        """残りのラウンドで、1ラウンドに同じアカウントが送る Tx の最大数"""
        need: dict[str, int] = {}
        for r in self.script.rounds:
            if r.index <= self.state.round_done:
                continue
            count: dict[str, int] = {}
            for e in r.entries:
                if not self.state.done(e.key):
                    count[e.author] = count.get(e.author, 0) + 1
            for a, n in count.items():
                need[a] = max(need.get(a, 0), n)
        return need

    def entry_cost(self, e: Entry) -> int:
        """1件を送るのに出ていく額の概算（wat）。投げ銭は額を含む"""
        if isinstance(e, PostEntry):
            fee, dust = estimate_post_cost(body_bytes(e.body) + POST_OVERHEAD)
            return fee + dust
        if isinstance(e, TipEntry):
            return e.amount + 300_000
        return 600_000

    def need_per_user(self) -> dict[str, int]:
        """残りの送信に要る手持ちの概算（wat）。
        受け取った投げ銭は次のラウンドから使えるものとして、台本の順に出入りを追い、いちばん減った時点の額を返す
        （投げ銭はアカウントの間を動くだけなので、合計ではなく途中の最大の持ち出しで見る）"""
        authors = {p.label: p.author for p in self.script.posts()}
        balance: dict[str, int] = {}
        lowest: dict[str, int] = {}
        for r in self.script.rounds:
            received: dict[str, int] = {}
            for e in r.entries:
                if self.state.done(e.key):
                    continue
                balance[e.author] = balance.get(e.author, 0) - self.entry_cost(e)
                lowest[e.author] = min(lowest.get(e.author, 0), balance[e.author])
                if isinstance(e, TipEntry):
                    to = authors[e.target]
                    received[to] = received.get(to, 0) + e.amount
            for name, amount in received.items():
                balance[name] = balance.get(name, 0) + amount
        return {name: -low for name, low in lowest.items()}

    def check_balance(self) -> bool:
        ok = True
        need = self.need_per_user()
        for name in sorted(self.script.authors()):
            u = self.user(name)
            have = sum(x.value for x in unspent(u, 0, set(), minconf=0))
            want = need.get(name, 0) + MARGIN
            mark = "OK" if have >= want else "不足"
            print(f"  {name:<7} 残高 {have / COIN:.8f} MONA  必要（概算）{want / COIN:.4f} MONA  {mark}")
            ok = ok and have >= want
        return ok

    def prepare_utxos(self) -> None:
        """1ラウンドに同じアカウントが複数の Tx を送れるよう、承認済みの UTXO の数を揃える"""
        need = self.txs_per_round()
        sent: dict[str, str] = {}
        for name, n in sorted(need.items()):
            u = self.user(name)
            have = unspent(u, MIN_UTXO, self.state.used)
            if len(have) >= n:
                continue
            values = [SPLIT_VALUE] * (n - len(have))
            sent[f"split:{name}:{len(self.state.sent)}"] = self.split(u, values)
        if sent:
            print("  準備の Tx の承認を待ちます")
            wait_confirmed(sent)

    def split(self, user: User, values: list[int]) -> str:
        """user の UTXO 1つから、user 宛てに values の額の UTXO を作る（WebAPI を通さない準備の Tx）"""
        total = sum(values)
        n_out = len(values) + 1
        size = 4 + 1 + (32 + 4 + 1 + 108 + 4) + 1 + n_out * (8 + 1 + 25) + 4
        fee = 1_000_000 * size // 1000 + 1
        src = next((x for x in reversed(unspent(user, total + fee + 78_000, self.state.used))), None)
        if src is None:
            raise RuntimeError(f"{user.name}: {(total + fee) / COIN:.8f} MONA 以上の UTXO がありません")
        outs = [(user.script, v) for v in values] + [(user.script, src.value - total - fee)]
        signed = sign(serialize_tx([(src.txid, src.vout, b"")], outs).hex())
        txid = text(rpc("sendrawtransaction", [signed]))
        self.state.used.add(src.outpoint)
        key = f"split:{user.name}:{len(self.state.sent)}"
        self.state.sent[key] = SentTx(key, user.name, "split", txid, signed, True, fee)
        self.state.save()
        print(f"  送信 準備     {txid[:16]}…  {user.name:<7} UTXO {len(values)} 個（各 {values[0] / COIN:g} MONA）")
        return txid

    # ---- 1件の送信 ----

    def params_of(self, e: Entry) -> tuple[str, dict[str, object]]:
        st = self.state
        if isinstance(e, ThreadEntry):
            return "thread_create", {"title": e.title, "description": e.description}
        if isinstance(e, ProfileEntry):
            return "profile_meta", {"profile": dict(e.values)}
        if st.thread_id is None:
            raise RuntimeError("thread_id がまだ分かりません")
        if isinstance(e, PostEntry):
            return "thread_post", {"thread_id": st.thread_id, "body": resolve_body(e.body, st.stxids())}
        target = st.sent[e.target].txid
        return "thread_tipping", {"thread_id": st.thread_id, "target_stxid": target[:8], "target_txid": target,
                                  "amount": e.amount}

    def build(self, kind: str, user: User, params: dict[str, object]) -> JsonDict:
        last: Optional[Resp] = None
        for _ in range(8):
            req: dict[str, object] = {"address": user.addr, "utxos": [u.api() for u in self.candidates(user)],
                                      **params}
            r = self.api.post(f"/tx/build/{kind}", req)
            if r.status == 200:
                return r.json()
            last = r
            if r.status == 503:                 # indexer（この DB）が遅れている
                print(f"  build が 503（{r.detail}）。DB を同期して再試行します", flush=True)
                self.ensure_db()
                time.sleep(3)
                continue
            if r.status == 409 and ("使用済み" in r.detail or "ノードと一致" in r.detail):
                print(f"  build が 409（{r.detail}）。UTXO を取り直して再試行します", flush=True)
                time.sleep(POLL)
                continue
            break
        raise RuntimeError(f"build（{kind}・{user.name}）が失敗しました: {last.show() if last else ''}")

    def broadcast(self, sent: SentTx) -> Resp:
        r = self.api.post("/tx/broadcast", {"signed_tx": sent.signed})
        if r.status == 200:
            if text(r.json()["txid"]) != sent.txid:
                raise RuntimeError(f"{sent.key}: broadcast の txid が署名済み Tx と違います")
            sent.broadcast = True
            self.state.save()
        return r

    def send_entry(self, e: Entry) -> None:
        st = self.state
        old = st.sent.get(e.key)
        if old is not None and old.broadcast:
            return
        if old is not None:                     # 署名したが送れたか分からない（前回の中断）
            r = self.broadcast(old)
            if r.status == 200:
                print(f"  再送 {e.key:<8} {old.txid[:16]}…")
                return
            if tx_known(old.txid):
                raise RuntimeError(f"{e.key}: 再送が拒否されました: {r.show()}")
            print(f"  {e.key}: 前回の Tx はノードに無く、再送も拒否されたので組み直します（{r.detail}）")
            del st.sent[e.key]
        user = self.user(e.author)
        kind, params = self.params_of(e)
        b = self.build(kind, user, params)
        signed = sign(text(b["unsigned_tx"]))
        raw = bytes.fromhex(signed)
        sent = SentTx(e.key, user.name, kind, txid_of(raw), signed, False, num(b["fee"]))
        st.used.update(outpoints(raw))
        st.sent[e.key] = sent
        st.save()
        r = self.broadcast(sent)
        if r.status != 200:
            raise RuntimeError(f"{e.key}: broadcast が失敗しました: {r.show()}")
        preview = ""
        if isinstance(e, PostEntry):
            preview = text(params["body"]).replace("\n", " ")
            preview = preview[:24] + ("…" if len(preview) > 24 else "")
        elif isinstance(e, TipEntry):
            preview = f"→ {e.target} {e.amount / COIN:g} MONA"
        elif isinstance(e, ThreadEntry):
            preview = e.title
        print(f"  送信 {e.key:<8} {sent.txid[:16]}…  {user.name:<7} {KIND_LABEL[kind]:<6} "
              f"手数料 {sent.fee:>7,} wat  {preview}", flush=True)

    # ---- ラウンド ----

    def resolve_thread(self) -> None:
        """送った THREAD_CREATE がスレッドになったかを WebAPI（4.8）で確かめ、thread_id を記録する"""
        st = self.state
        while st.thread_id is None:
            self.ensure_db()
            r = self.api.get(f"/tx/{st.thread_txid}/thread")
            if r.status != 200:
                raise RuntimeError(f"スレッド作成の結果を確かめられません: {r.show()}")
            d = r.json()
            status = text(d["status"])
            if status == "created":
                st.thread_id = num(d["thread_id"])
                st.save()
                print(f"  スレッドができました: thread_id {st.thread_id}（作成ブロック {st.thread_id >> 6}）")
                return
            if status != "pending":
                raise SystemExit(f"スレッドになりませんでした（{status}）。状態ファイルを消してからやり直してください")
            time.sleep(POLL)

    def wait_open(self) -> None:
        st = self.state
        assert st.thread_id is not None
        wait_height((st.thread_id >> 6) + K - 1, f"次のブロックから thread_id {st.thread_id} へのレスが有効")
        while True:
            self.ensure_db()
            if text(self.thread_detail(st.thread_id)["state"]) == "open":
                return
            time.sleep(POLL)

    def run_rounds(self) -> None:
        st = self.state
        total = len(self.script.rounds)
        n_posts, n_tips = len(self.script.posts()), len(self.script.tips())
        for i, rnd in enumerate(self.script.rounds, start=1):
            if rnd.index <= st.round_done:
                continue
            print(f"\n[ラウンド {rnd.index}]（{i}/{total}）")
            if any(isinstance(e, ThreadEntry) for e in rnd.entries):
                self.ensure_db()
                self.send_entry(self.script.thread)
                st.thread_txid = st.sent["thread"].txid
                st.save()
            if any(isinstance(e, (PostEntry, TipEntry)) for e in rnd.entries):
                self.resolve_thread()
            if any(isinstance(e, PostEntry) for e in rnd.entries):
                self.wait_open()
            self.ensure_db()
            for e in rnd.entries:
                self.send_entry(e)
            wait_confirmed({e.key: st.sent[e.key].txid for e in rnd.entries if st.sent[e.key].txid
                            and not st.sent[e.key].adopted})
            if st.thread_id is None:
                self.resolve_thread()
            st.round_done = rnd.index
            st.save()
            posts = sum(1 for p in self.script.posts() if st.done(p.key))
            tips = sum(1 for t in self.script.tips() if st.done(t.key))
            print(f"  完了（レス {posts}/{n_posts}、投げ銭 {tips}/{n_tips}）", flush=True)


# ================================================================================
# 検証
# ================================================================================

class Checker:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def ok(self, name: str, cond: bool, detail: str = "") -> None:
        if cond:
            self.passed += 1
            print(f"[PASS] {name}")
        else:
            self.failed += 1
            print(f"[FAIL] {name}" + (f"\n       {detail}" if detail else ""))


def verify(runner: Runner) -> int:
    st, sc, api = runner.state, runner.script, runner.api
    if st.thread_id is None:
        print("まだスレッドがありません（send を先に実行してください）")
        return 2
    runner.ensure_db()
    c = Checker()
    tid = st.thread_id
    d = runner.thread_detail(tid)
    t = sc.thread
    c.ok("スレッド: タイトル・説明・スレ主・作成 Tx",
         (d["title"], d["description"], d["author"], d["txid"])
         == (t.title, t.description, runner.user(t.author).addr, st.thread_txid),
         f"{d['title']!r} {d['description']!r} {d['author']} {d['txid']}")

    chain = {text(obj(p)["txid"]): obj(p) for p in arr(api.ok(f"/thread/{tid}/posts", {"limit": 1000})["posts"])}
    stx = st.stxids()
    ok_posts = 0
    bad: list[str] = []
    no_of: dict[str, int] = {}
    for p in sc.posts():
        s = st.sent.get(p.key)
        x = chain.get(s.txid) if s is not None else None
        if x is None:
            bad.append(f"{p.label}: チェーンに見つかりません")
            continue
        no_of[p.label] = num(x["no"])
        want = resolve_body(p.body, stx)
        if x["author"] != runner.user(p.author).addr or x["body"] != want:
            bad.append(f"{p.label}: 投稿者か本文が違います")
            continue
        ok_posts += 1
    c.ok(f"レス: {len(sc.posts())} 件すべてが投稿者・本文（引用を stxid に置き換えたもの）どおり", not bad,
         "\n       ".join(bad[:10]))
    others = len(chain) - ok_posts
    if others > 0:
        print(f"[INFO] 台本に無いレスが {others} 件あります（他の人の書き込みなど）")
    order_bad = [f"{p.label}（{no_of[p.label]}）→ {q}（{no_of[q]}）" for p in sc.posts() if p.label in no_of
                 for q in p.quotes if q in no_of and no_of[q] >= no_of[p.label]]
    c.ok("引用: 引用先はすべて前のレス", not order_bad, ", ".join(order_bad[:10]))
    lag = sorted((no_of[p.label] - i for i, p in enumerate(sc.posts(), start=1) if p.label in no_of))
    print(f"[INFO] レス番号と台本の順のずれ: 最大 {max(map(abs, lag), default=0)}（同じラウンドの中は順不同）")

    want_tip: dict[str, int] = {}
    for tip in sc.tips():
        want_tip[tip.target] = want_tip.get(tip.target, 0) + tip.amount
    tip_bad = []
    for p in sc.posts():
        s = st.sent.get(p.key)
        x = chain.get(s.txid) if s is not None else None
        if x is not None and num(x["tip_total"]) != want_tip.get(p.label, 0):
            tip_bad.append(f"{p.label}: {num(x['tip_total'])} ≠ {want_tip.get(p.label, 0)}")
    c.ok(f"投げ銭: {len(sc.tips())} 件の合計がレスごとに一致", not tip_bad, ", ".join(tip_bad[:10]))
    c.ok("スレッドの投げ銭の合計", num(d["tip_total"]) == sum(x.amount for x in sc.tips()),
         f"{num(d['tip_total'])} ≠ {sum(x.amount for x in sc.tips())}")

    final: dict[str, dict[str, str]] = {}
    for prof in sc.profiles():
        final.setdefault(prof.author, {}).update(prof.values)
    for name, values in sorted(final.items()):
        got = obj(api.ok(f"/user/{runner.user(name).addr}")["profile"])
        want_prof = {k: v for k, v in values.items() if v}
        c.ok(f"プロフィール {name}: {want_prof}", all(got.get(k) == v for k, v in want_prof.items()), f"{got}")
    print(f"\nthread_id {tid}（作成ブロック {tid >> 6}）  レス {len(chain)} 件  "
          f"手数料の合計 {num(d['fee_total']) / COIN:.4f} MONA（レス・投げ銭）")
    print(f"検証 結果: PASS {c.passed} / FAIL {c.failed}")
    return 1 if c.failed else 0


def status(state: State, script: Script) -> None:
    st = state
    print(f"状態: {st.path.name}  magic={MAGIC:#06x}  開始高 {st.start_height or '-'}  現在高 {block_count()}")
    print(f"  スレッド: thread_id {st.thread_id}  作成 Tx {st.thread_txid or '-'}")
    print(f"  ラウンド {st.round_done} まで完了（全 {len(script.rounds)}、最後は {script.rounds[-1].index}）")
    posts = sum(1 for p in script.posts() if st.done(p.key))
    tips = sum(1 for t in script.tips() if st.done(t.key))
    adopted = sum(1 for s in st.sent.values() if s.adopted)
    fee = sum(s.fee for s in st.sent.values())
    print(f"  送信済み: レス {posts}/{len(script.posts())}  投げ銭 {tips}/{len(script.tips())}  "
          f"（うち引き継ぎ {adopted}）  手数料 {fee / COIN:.4f} MONA")
    pending = [s.key for s in st.sent.values() if s.txid and not s.adopted and tx_pos(s.txid) is None]
    if pending:
        print(f"  承認待ち: {', '.join(pending)}")
