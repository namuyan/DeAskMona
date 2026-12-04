"""indexer メインスレッド

monacoind から確定ブロックを順に取得し、protocol.Protocol で解釈して SQLite に反映する。
* 1ブロック = 1トランザクション。途中で失敗したらそのブロックはROLLBACKされ、次のループで再試行する。
* reorg は、DBの末尾ブロックのhashとノードのhashを比べて検出し、分岐点まで rollback_to() で巻き戻す。
* mempool は扱わない。

環境変数
  BBS_NETWORK         main / test（network.py）
  BBS_START_HEIGHT    DBが空のときに読み始める高さ（必須。誤って全チェーン走査しないため）
  BBS_TESTNET_GEN     テストネットの世代バイト XX（16進。例 01）。testのとき必須
  BBS_DB              SQLiteファイル（既定 bbs_<network>.db）
  BBS_CONFIRMATIONS   末尾から何ブロック手前までを処理するか（既定 0）
  BBS_POLL_INTERVAL   新ブロックのポーリング間隔 秒（既定 10）
RPCは jsonrpc.py の環境変数（RPC_PORT など）。getrawtransaction のため monacoind は txindex=1 が必要。

止め方
  Ctrl+C（SIGINT）か SIGTERM。いまの作業（ブロック1つの取得・書き込み）を終えてから止まり、進み具合を表示する。
  もう一度 Ctrl+C を押すと強制終了する（処理中のブロックは書き込まれず、次の起動でそのブロックからやり直す）。
"""
import logging
import os
import signal
import sys
import threading
import time
from decimal import Decimal
from functools import lru_cache
from types import FrameType
from typing import Optional

from database import Database
from jsonrpc import rpc
from network import get_network
from protocol import (FEE_APPLY_DELAY, Protocol, TxContext, apply_fee_decision, is_candidate_first_output,
                      make_magic)
from txobj import Txid

log = logging.getLogger("indexer")

COIN = 100_000_000
RETRY_INTERVAL = 30     # エラー後の待ち時間（秒）
STUCK_ALERT_FAILURES = 10   # 同じ高さでこの回数続けて失敗したら ERROR で知らせる（30秒ごとなら約5分）
STUCK_REPEAT_FAILURES = 120 # 知らせた後は、この回数ごと（約1時間）に ERROR を出し直す


def to_wat(value) -> int:
    """RPCのMONA値（float/Decimal）をwatanabe（最小単位, 1MONA=1億wat）に。
    floatのままの乗算による誤差を避ける"""
    return int((Decimal(str(value)) * COIN).to_integral_value())


@lru_cache(maxsize=1024)
def _fetch_tx(txid_hex: str) -> dict:
    """確定済みTxのJSON（確定Txの内容は不変なのでキャッシュしてよい）。要 txindex=1"""
    return rpc("getrawtransaction", [txid_hex, True])


def _make_resolver(block_txs: dict[str, dict]):
    """前Txの出力を引く。同一ブロック内の親はブロックのJSONから、それ以外はRPCから。
    RPC失敗は例外のまま上げる（無効扱いにすると結果が環境依存になるため）"""
    def resolve(txid: Txid, n: int) -> tuple[bytes, int]:
        key = txid.hex()
        tx = block_txs.get(key) or _fetch_tx(key)
        out = tx["vout"][n]
        return bytes.fromhex(out["scriptPubKey"]["hex"]), to_wat(out["value"])
    return resolve


class Indexer:
    def __init__(self, db: Database, protocol: Protocol, start_height: int,
                 confirmations: int = 0, stop: Optional[threading.Event] = None) -> None:
        self.db = db
        self.protocol = protocol
        self.start_height = start_height
        self.confirmations = confirmations
        self.stop = stop or threading.Event()
        # いまの作業（停止を待つ間に表示する）。別のスレッドから読むだけなので str の代入で足りる
        self.activity = "起動中"
        self.last_height: Optional[int] = None     # このプロセスで最後に書き込んだブロック
        self._waiting: Optional[str] = None         # ノードを待っている理由（同じ警告を繰り返さないため）
        self._fail_height: Optional[int] = None     # 続けて失敗している高さ
        self._fail_count = 0

    # ---- 同期 ----------------------------------------------------------------

    def sync(self) -> int:
        """reorg対応 → 末尾まで追いつく。処理したブロック数を返す。"""
        self._handle_reorg()

        latest = self.db.get_latest_block()
        height = latest["height"] + 1 if latest else self.start_height
        self.activity = "ノードの末尾の確認"
        tip = rpc("getblockcount") - self.confirmations

        processed = 0
        while height <= tip and not self.stop.is_set():
            self.activity = f"ブロック {height} の取得"
            blockhash = rpc("getblockhash", [height])
            block = rpc("getblock", [blockhash, 2])     # verbosity 2: Txの全文つき

            # 直前のブロックと繋がらなければ reorg 発生。次のループで巻き戻す
            prev = self.db.get_block_hash(height - 1)
            if prev is not None and bytes.fromhex(block["previousblockhash"]) != prev:
                log.warning("chain changed while syncing at height %d", height)
                break

            self.activity = f"ブロック {height} の処理（DB への書き込み）"
            self._process_block(height, blockhash, block)
            self.last_height = height
            processed += 1
            height += 1
        return processed

    def _handle_reorg(self) -> None:
        latest = self.db.get_latest_block()
        if latest is None:
            return
        self.activity = "reorg の確認"
        info = rpc("getblockchaininfo")
        if info.get("initialblockdownload", False):
            # -reindex の直後など。ノードのチェーンが途中なので、DB と比べても reorg かどうか決められない
            self._wait_for_node("ノードが初回同期中（initialblockdownload）のため、reorg の確認を待ちます")
            return
        node_height = int(info["blocks"])
        top = latest["height"]
        if node_height < top and self._node_is_behind(node_height):
            self._wait_for_node(f"ノードの末尾 {node_height} が DB の末尾 {top} より低いため、"
                                "ノードが追いつくのを待ちます（巻き戻しはしません）")
            return
        self._waiting = None

        h = top
        while h >= self.start_height:
            if h <= node_height and bytes.fromhex(
                    rpc("getblockhash", [h])) == self.db.get_block_hash(h):
                break
            h -= 1
        if h < top:
            log.warning("reorg detected: rollback %d -> %d", top, h)
            with self.db.block_transaction():
                self.db.rollback_to(h)      # h = start_height - 1 なら全消去

    def _node_is_behind(self, node_height: int) -> bool:
        """ノードの末尾が DB の末尾より低いとき、ノードが遅れているだけ（同じチェーンの途中）か。
        ノードの末尾のブロックが DB と同じなら遅れているだけ。start_height より低ければ比べられないので、
        やはり待つ（全消去しない）。違えば、より短い別のチェーンに切り替わった reorg として扱う"""
        if node_height < self.start_height:
            return True
        ours = self.db.get_block_hash(node_height)
        if ours is None:
            return False
        return bytes.fromhex(rpc("getblockhash", [node_height])) == ours

    def _wait_for_node(self, reason: str) -> None:
        if self._waiting != reason:
            log.warning("%s", reason)
            self._waiting = reason
        self.activity = "ノードの待機"

    # ---- 1ブロックの処理 -------------------------------------------------------

    def _process_block(self, height: int, blockhash: str, block: dict) -> None:
        txs = block["tx"]
        resolver = _make_resolver({tx["txid"]: tx for tx in txs})
        timestamp = block["time"]
        applied: dict[str, int] = {}

        self.protocol.reset_block()
        with self.db.block_transaction():
            # Txは必ずチェーン順（txindex の昇順）に処理する
            for txindex, tx in enumerate(txs):
                ctx = self._build_context(height, txindex, tx, timestamp, resolver)
                if ctx is None:
                    continue
                mtype = self.protocol.process_tx(ctx)
                if mtype is not None:
                    applied[mtype.name] = applied.get(mtype.name, 0) + 1

            # post / tip を反映したスレッドの last_pos を再計算
            dirty = self.protocol.take_dirty_threads()
            if dirty and not self.db.update_thread_pos(dirty):
                raise RuntimeError(f"thread position update failed at {height}: {dirty}")

            # blockhash は RPC表記（16進テキスト）のバイト列をそのまま保存する。
            # vsize は有効になった Tx の合計（手数料率の調整の使用量。仕様 1.1）
            self.db.insert_block(height, bytes.fromhex(blockhash), self.protocol.take_block_vsize())
            # 決定ブロックなら次の手数料率を決める（このブロックの使用量を含めて数える）
            decision = apply_fee_decision(self.db, height)

        if decision is not None:
            log.info("fee epoch %d: used=%d vB, fee_by_kb %d -> %d (effective from %d)",
                     decision.height, decision.used_vsize, decision.prev, decision.fee_by_kb,
                     decision.height + FEE_APPLY_DELAY)
        if applied:
            log.info("block %d: %s", height, applied)
        elif height % 1000 == 0:
            log.info("block %d", height)

    @staticmethod
    def _build_context(height: int, txindex: int, tx: dict, timestamp: int,
                       resolver) -> Optional[TxContext]:
        vin, vout = tx["vin"], tx["vout"]
        if not vout or "coinbase" in vin[0]:
            return None
        # 大半のTxはここで弾く（vout 0 が OP_RETURN / 1-of-N multisig 以外）
        first = bytes.fromhex(vout[0]["scriptPubKey"]["hex"])
        if not is_candidate_first_output(first):
            return None
        outputs = [(first, to_wat(vout[0]["value"]))]
        outputs += [(bytes.fromhex(o["scriptPubKey"]["hex"]), to_wat(o["value"])) for o in vout[1:]]
        inputs = [(Txid.fromhex(i["txid"]), i["vout"]) for i in vin]
        # vsize は手数料率の判定と、手数料率の調整の使用量に使う。無ければ KeyError で止まる（indexer ごとに判定が食い違うよりよい）
        return TxContext(height, txindex, Txid.fromhex(tx["txid"]), timestamp,
                         outputs, inputs, resolver, int(tx["vsize"]))

    # ---- 失敗の記録 ----------------------------------------------------------

    def _record_failure(self) -> None:
        """同じ高さで失敗が続いたら ERROR で知らせる（止めはしない）。
        RPC の一時的な失敗はいずれ直るが、データやコードの問題（決定的な失敗）は何度やっても直らない。
        どちらか区別できないので、回数で知らせて、判断は運用者に任せる"""
        try:
            latest = self.db.get_latest_block()
        except Exception:       # DB 自体が読めないときも、回数だけは数える
            height: Optional[int] = self._fail_height
        else:
            height = latest["height"] + 1 if latest else self.start_height
        if height != self._fail_height:
            self._fail_height = height
            self._fail_count = 0
        self._fail_count += 1
        n = self._fail_count
        if n == STUCK_ALERT_FAILURES or (n > STUCK_ALERT_FAILURES
                                         and (n - STUCK_ALERT_FAILURES) % STUCK_REPEAT_FAILURES == 0):
            log.error("ブロック %d の処理に %d 回続けて失敗しています。ログの例外を確認してください"
                      "（RPC が復旧すれば自動で再開します）", height, n)

    # ---- メインループ ----------------------------------------------------------

    def run(self, poll_interval: float = 10.0) -> None:
        log.info("indexer started (start_height=%d)", self.start_height)
        while not self.stop.is_set():
            wait = poll_interval
            try:
                processed = self.sync()
            except Exception:
                log.exception("sync failed; retry in %ds", RETRY_INTERVAL)
                self._record_failure()
                wait = RETRY_INTERVAL
            else:
                self._fail_height = None
                self._fail_count = 0
                if processed > 0:
                    continue    # まだ追いついていないかもしれないので待たずに再確認
            self.activity = "新しいブロックの待機"
            self.stop.wait(wait)
        self.activity = "停止"
        if self.last_height is None:
            log.info("indexer stopped（このプロセスで書き込んだブロックなし）")
        else:
            log.info("indexer stopped（最後に書き込んだブロック %d）", self.last_height)


def _env_int(name: str, default: Optional[int] = None, base: int = 10) -> int:
    v = os.environ.get(name)
    if v is None:
        if default is None:
            raise EnvironmentError(f"{name} environment variable not set.")
        return default
    return int(v, base)


class _Service:
    """indexer を別のスレッドで動かし、メインスレッドはシグナル（Ctrl+C）を受けるだけにする。

    Python のシグナルハンドラはメインスレッドでしか動かず、メインスレッドが RPC の応答や Event.wait を
    待っている間は呼ばれない（Windows では待ちが終わるまで Ctrl+C に無反応に見える）。メインスレッドは
    短い間隔で join を繰り返すだけにして、すぐに反応し、停止までの進み具合を表示する"""

    NOTICE_INTERVAL = 3.0       # 停止を待つ間、進み具合を表示する間隔（秒）
    JOIN_INTERVAL = 0.25        # メインスレッドがシグナルに反応するまでの最大の遅れ（秒）

    def __init__(self, db_path: str, magic: int, start_height: int, confirmations: int,
                 poll_interval: float) -> None:
        self.db_path = db_path
        self.magic = magic
        self.start_height = start_height
        self.confirmations = confirmations
        self.poll_interval = poll_interval
        self.stop = threading.Event()
        self.indexer: Optional[Indexer] = None
        self.error: Optional[BaseException] = None
        self.requested_at: Optional[float] = None
        self.requests = 0

    def _work(self) -> None:
        """indexer のスレッド。SQLite の接続は使うスレッドで作る"""
        try:
            with Database(self.db_path) as db:
                self.indexer = Indexer(db, Protocol(db, self.magic), start_height=self.start_height,
                                       confirmations=self.confirmations, stop=self.stop)
                self.indexer.run(self.poll_interval)
            log.info("DB closed")
        except BaseException as e:      # 起動の失敗（スキーマの不一致など）をメインスレッドに渡す
            self.error = e

    def _activity(self) -> str:
        return self.indexer.activity if self.indexer is not None else "起動中"

    def on_signal(self, signum: int, _frame: Optional[FrameType]) -> None:
        name = "Ctrl+C" if signum == signal.SIGINT else signal.Signals(signum).name
        self.requests += 1
        if self.requests == 1:
            self.requested_at = time.monotonic()
            log.info("stop request has been received (%s), current task (%s) is processing.", name, self._activity())
            log.info("To stop immediately, Ctrl+C again and you can resume block processing.")
            self.stop.set()
            return
        log.warning("termination FORCED, goodby.")
        logging.shutdown()
        os._exit(130)       # 書きかけのトランザクションは SQLite が捨てる（層C2 の live.py で確認済み）

    def serve(self) -> int:
        worker = threading.Thread(target=self._work, name="indexer")
        worker.start()
        next_notice = self.NOTICE_INTERVAL
        while worker.is_alive():
            worker.join(self.JOIN_INTERVAL)
            if self.requested_at is None or not worker.is_alive() or self._activity() == "停止":
                continue
            elapsed = time.monotonic() - self.requested_at
            if elapsed >= next_notice:
                log.info("停止を待っています: %sの途中（%.0f 秒経過）", self._activity(), elapsed)
                next_notice += self.NOTICE_INTERVAL
        if self.error is not None:
            log.error("indexer を続けられません: %s", self.error)
            return 1
        if self.requested_at is not None:
            log.info("stop process completed（ %.1f sec）", time.monotonic() - self.requested_at)
        return 0


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    net = get_network()
    gen = _env_int("BBS_TESTNET_GEN", base=16) if net.name == "test" else None
    magic = make_magic(net, gen)
    log.info("network=%s magic=%#06x", net, magic)

    service = _Service(
        os.environ.get("BBS_DB", f"bbs_{net.name}.db"), magic,
        start_height=_env_int("BBS_START_HEIGHT"),
        confirmations=_env_int("BBS_CONFIRMATIONS", 0),
        poll_interval=float(os.environ.get("BBS_POLL_INTERVAL", 10)),
    )
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, service.on_signal)
    return service.serve()


if __name__ == "__main__":
    sys.exit(main())
