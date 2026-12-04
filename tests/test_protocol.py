"""protocol.py のテスト

DB は Protocol が使うメソッドだけを持つ FakeDB に差し替える（database.py には依存しない）。
Tx の出力スクリプトはテスト内で直接組み立てる（txobj.py の組み立て関数は使わない）。
"""
import struct
from typing import cast

import pytest

from database import Database
from network import MAINNET, TESTNET
from protocol import (MessageType, Protocol, TxContext, make_magic, is_candidate_first_output,
                      read_data_stream, decode_text, decode_kv, Header,
                      AUTHOR_KINDS, MAX_DECODED_SIZE, POST_DELAY_K, MAX_THREADS_PER_BLOCK,
                      MAX_THREAD_HEIGHT, make_thread_id, thread_height)
from transaction import MINIMUM_FEE_BY_KB
from txobj import Txid

MAGIC = 0xDEDE
A = b"\x76\xa9\x14" + b"\xaa" * 20 + b"\x88\xac"     # P2PKH
B = b"\x00\x14" + b"\xbb" * 20                       # P2WPKH
C = b"\xa9\x14" + b"\xcc" * 20 + b"\x87"             # P2SH
P2WSH = b"\x00\x20" + b"\xee" * 32                   # 投稿者として無効（v0.52）
P2TR = b"\x51\x20" + b"\xdd" * 32                    # 投稿者として無効
H = 3_500_000                                        # スレッドを作るブロックの高さ
TID = H << 6                                         # その最初のスレッドの thread_id（仕様 第4章）
VSIZE = 200                                          # ctx() の Tx の vsize
MIN_FEE = VSIZE * MINIMUM_FEE_BY_KB // 1000          # その最低手数料（1,000 wat/byte × 200 = 200,000 wat）


# ---- スクリプト・ストリームの組み立て ----------------------------------------------------------

def op_return(data: bytes) -> bytes:
    if len(data) <= 75:
        return bytes([0x6A, len(data)]) + data
    return bytes([0x6A, 0x4C, len(data)]) + data


def multisig(data: bytes, m: int = 1, prefix: int = 0x02) -> bytes:
    """data（32の倍数、32〜96バイト）を 1-of-N の鍵に詰める"""
    assert len(data) % 32 == 0 and 1 <= len(data) // 32 <= 3
    n = len(data) // 32
    keys = b"".join(bytes([0x21, prefix]) + data[i * 32:(i + 1) * 32] for i in range(n))
    return bytes([0x50 + m]) + keys + bytes([0x50 + n, 0xAE])


def stream(mtype: int, body: bytes, magic: int = MAGIC, ver: int = 1,
           body_size: int = None) -> bytes:
    size = len(body) if body_size is None else body_size
    return struct.pack(">HBBH", magic, mtype, ver, size) + body


def to_scripts(data: bytes) -> list[bytes]:
    """OP_RETURN（1〜80）＋ 残りを32バイト単位のマルチシグ。余りなくぴったり（仕様 2.2）"""
    if len(data) <= 80:
        return [op_return(data)]
    k = -(-(len(data) - 80) // 32)          # マルチシグの鍵の数
    first = len(data) - 32 * k              # OP_RETURN の長さ（49〜80）
    scripts = [op_return(data[:first])]
    rest = data[first:]
    for i in range(0, len(rest), 96):
        scripts.append(multisig(rest[i:i + 96]))
    return scripts


def kv(*pairs: tuple[bytes, bytes]) -> bytes:
    out = b""
    for k, v in pairs:
        entry = k + b"\n" + v
        assert len(entry) < 0xFD
        out += bytes([len(entry)]) + entry
    return out


def tid4(tid: int = TID) -> bytes:
    return tid.to_bytes(4, "big")


def txid_with_short(short_hex: str, fill: str = "00") -> Txid:
    return Txid.fromhex((short_hex + fill * 32)[:64])


# ---- Tx コンテキストと FakeDB ---------------------------------------------------------

class Resolver:
    def __init__(self, author: bytes = A, value: int = 1_000_000):
        self.author, self.value, self.calls = author, value, 0

    def __call__(self, txid, n):
        self.calls += 1
        return self.author, self.value


def ctx(scripts, height=H + POST_DELAY_K, txindex=1, author=A, extra=(), txid=None,
        input_value=1_000_000, n_inputs=1, amounts=None, vsize=VSIZE):
    """scripts: データ出力。extra: その後ろの (script, amount)。"""
    outputs = [(s, 0 if s[0] == 0x6A else 78_000) for s in scripts]
    if amounts is not None:
        outputs = [(s, a) for (s, _), a in zip(outputs, amounts)]
    outputs += list(extra)
    txid = txid or Txid.fromhex(f"{height:016x}{txindex:08x}".ljust(64, "f"))
    inputs = [(Txid.fromhex("ab" * 32), i) for i in range(n_inputs)]
    return TxContext(height, txindex, txid, 1_700_000_000, outputs, inputs,
                     Resolver(author, input_value), vsize)


class FakeDB:
    def __init__(self):
        self.threads = {}
        self.meta = []
        self.posts = []
        self.tips = []
        self.profiles = []
        self.fee_epochs = {}        # 決定ブロックの高さ -> fee_by_kb（手数料率の調整）

    def get_fee_epoch(self, at_or_before):
        hs = [h for h in self.fee_epochs if h <= at_or_before]
        if not hs:
            return None
        n = max(hs)
        return {"height": n, "used_vsize": 0, "fee_by_kb": self.fee_epochs[n]}

    def thread_exists(self, tid):
        return tid in self.threads

    def get_thread(self, tid):
        return self.threads.get(tid)

    def insert_thread(self, tid, height, txindex, author, txid, title, description, ts):
        if tid in self.threads:
            return False
        self.threads[tid] = {"thread_id": tid, "height": height, "author": author, "title": title,
                             "txindex": txindex}
        self.meta.append((tid, height, txindex, "description", description))
        return True

    def count_threads_between(self, first_id, last_id):
        return sum(first_id <= t <= last_id for t in self.threads)

    def insert_thread_meta(self, tid, height, txindex, txid, k, v, ts):
        self.meta.append((tid, height, txindex, k, v))
        return True

    def count_posts(self, tid):
        return sum(p["thread_id"] == tid for p in self.posts)

    def insert_post(self, tid, height, txindex, txid, author, body, fee, ts):
        self.posts.append({"thread_id": tid, "height": height, "txindex": txindex,
                           "txid": txid, "author": author, "body": body, "fee": fee})
        return True

    def get_post_by_stxid(self, tid, stxid):
        for p in sorted(self.posts, key=lambda p: (p["height"], p["txindex"])):
            if p["thread_id"] == tid and p["txid"][-4:][::-1] == bytes(stxid):
                return p
        return None

    def insert_tip(self, tid, height, txindex, txid, author, amount, target, stxid, body, fee, ts):
        self.tips.append({"thread_id": tid, "author": author, "amount": amount,
                          "target": target, "stxid": stxid, "body": body, "fee": fee})
        return True

    def insert_profile(self, author, height, txindex, txid, k, v, ts):
        self.profiles.append((author, height, txindex, k, v))
        return True


@pytest.fixture
def db():
    return FakeDB()


@pytest.fixture
def proto(db):
    # FakeDB は Database の必要なメソッドだけを持つ偽物（型チェッカー向けに cast。実行時は何もしない）
    return Protocol(cast(Database, db), MAGIC)


def send(proto, mtype, body, **kw):
    return proto.process_tx(ctx(to_scripts(stream(mtype, body)), **kw))


def create_thread(proto, title=b"title", desc=b"desc", height=H, author=A, txindex=1):
    return send(proto, 0x01, b"\x00" + title + b"\n" + desc,
                height=height, author=author, txindex=txindex)


def post(proto, text=b"hello", tid=TID, height=H + POST_DELAY_K, author=A, txindex=1, txid=None):
    return send(proto, 0x10, tid4(tid) + b"\x00" + text,
                height=height, author=author, txindex=txindex, txid=txid)


# ================================================================================
# magic
# ================================================================================

def test_make_magic_mainnet():
    assert make_magic(MAINNET) == 0xDEDE
    assert make_magic(MAINNET, 0x01) == 0xDEDE      # メインネットは世代バイトを無視


@pytest.mark.parametrize("gen, magic", [(0x00, 0xDE00), (0x01, 0xDE01), (0xFF, 0xDEFF)])
def test_make_magic_testnet(gen, magic):
    assert make_magic(TESTNET, gen) == magic


@pytest.mark.parametrize("gen", [None, 0xDE, -1, 0x100])
def test_make_magic_testnet_invalid(gen):
    with pytest.raises(ValueError):
        make_magic(TESTNET, gen)


# ================================================================================
# データストリーム（第2章）
# ================================================================================

@pytest.mark.parametrize("script, expected", [
    (b"\x6a\x01\x00", True), (multisig(bytes(32)), True),
    (multisig(bytes(64), m=2), True), (multisig(bytes(96), m=3), True),
    (b"\x54", False), (A, False), (B, False), (b"", False),
])
def test_is_candidate_first_output(script, expected):
    assert is_candidate_first_output(script) is expected


def test_stream_opreturn_only():
    s = stream(0x10, b"abc")
    assert read_data_stream([op_return(s)], MAGIC) == (Header(MAGIC, 0x10, 1, 3), b"abc", 1)


def test_stream_body_size_zero():
    assert read_data_stream([op_return(stream(0x10, b""))], MAGIC)[1] == b""


@pytest.mark.parametrize("n", [75, 80, 81, 112, 176, 272, 368])
def test_stream_lengths(n):
    data = stream(0x10, bytes((i % 251) + 1 for i in range(n - 6)))
    scripts = to_scripts(data)
    header, body, used = read_data_stream(scripts + [A], MAGIC)
    assert header.body_size == n - 6
    assert body == data[6:]
    assert used == len(scripts)       # お釣り出力は読まない


def test_stream_multisig_first():
    """vout 0 がマルチシグでもよい（仕様 2.1）"""
    data = stream(0x10, bytes(range(1, 91)))         # 96バイト
    header, body, used = read_data_stream([multisig(data)], MAGIC)
    assert body == data[6:] and used == 1


def test_stream_header_split_across_outputs():
    data = stream(0x10, bytes(range(1, 63)))         # 68バイト = 4 + 64
    scripts = [op_return(data[:4]), multisig(data[4:])]
    assert read_data_stream(scripts, MAGIC)[1] == data[6:]


@pytest.mark.parametrize("fill", [0x00, 0xFF])
def test_stream_trailing_data_rejected_multisig(fill):
    """Header + body_size より後ろにデータがあるものは無効（仕様 2.2。0x00 埋めも不可）"""
    data = stream(0x10, b"x" * 26)                   # 32バイト = ちょうど1鍵
    assert read_data_stream([multisig(data)], MAGIC) is not None
    assert read_data_stream([multisig(data + bytes([fill]) * 32)], MAGIC) is None      # 余りが1鍵ぶん
    short = stream(0x10, b"x" * 20)                  # 26バイト
    assert read_data_stream([op_return(short[:10]), multisig(short[10:] + bytes([fill]) * 16)], MAGIC) is None


@pytest.mark.parametrize("pad", [b"\x00", b"\xff", b"x" * 20])
def test_stream_trailing_data_rejected_opreturn(pad):
    """OP_RETURN の末尾の余りも無効"""
    data = stream(0x10, b"hi")
    assert read_data_stream([op_return(data)], MAGIC) is not None
    assert read_data_stream([op_return(data + pad)], MAGIC) is None


def test_stream_trailing_data_rejected_header_in_first_output():
    """body_size 0 の Header（6バイト）に余りが付く"""
    assert read_data_stream([op_return(stream(0x10, b"") + b"\x00")], MAGIC) is None


def test_stream_stops_at_length():
    data = stream(0x10, b"hi")
    # 長さに達した後の出力は（マルチシグでも）データではない
    assert read_data_stream([op_return(data), multisig(bytes(32))], MAGIC)[2] == 1


@pytest.mark.parametrize("m", [1, 2, 3])
def test_stream_multisig_m_any(m):
    """multisig の m は 1〜N のいずれでも有効（仕様 2.1）"""
    data = stream(0x10, bytes(range(1, 91)))         # 96バイト
    assert read_data_stream([multisig(data, m=m)], MAGIC)[1] == data[6:]


def test_stream_opreturn_after_length_reached_ignored():
    """長さに達した後の出力は、OP_RETURN でも読まない"""
    data = stream(0x10, b"hi")
    assert read_data_stream([op_return(data), op_return(b"x")], MAGIC)[2] == 1


def test_stream_key_prefix_ignored():
    data = stream(0x10, bytes(range(1, 27)))         # 32バイト
    assert read_data_stream([multisig(data, prefix=0xFF)], MAGIC)[1] == data[6:]


@pytest.mark.parametrize("scripts", [
    [],
    [A],                                                         # vout 0 がデータでない
    [op_return(b"")],                                            # OP_RETURN 0バイト
    [b"\x6a"],
    [op_return(stream(0x10, b"x" * 10)[:8])],                    # 長さ不足のまま終わる
    [op_return(stream(0x10, b"x" * 90)[:80]), A],                # 途中にマルチシグ以外
    [op_return(stream(0x10, b"x" * 90)[:80]), op_return(b"x" * 16)],   # 2個目の OP_RETURN
    [multisig(stream(0x10, b"x" * 100)[:96]), op_return(stream(0x10, b"x" * 100)[96:])],  # vout 1 以降の OP_RETURN
    [b"\x6a\x4d\x03\x00abc"],                                    # PUSHDATA2
])
def test_stream_invalid(scripts):
    assert read_data_stream(scripts, MAGIC) is None


def test_stream_opreturn_over_80():
    data = stream(0x10, b"x" * 75)                  # 81バイト
    assert read_data_stream([op_return(data)], MAGIC) is None


def test_stream_magic_mismatch():
    assert read_data_stream([op_return(stream(0x10, b"x", magic=0xDE01))], MAGIC) is None
    assert read_data_stream([op_return(stream(0x10, b"x", magic=0xDE01))], 0xDE01) is not None


def test_stream_body_size_over_limit():
    data = stream(0x10, b"", body_size=363)
    assert read_data_stream([op_return(data)], MAGIC) is None


# ================================================================================
# 文字列（第3章）
# ================================================================================

@pytest.mark.parametrize("raw", ["こんにちは", "a\nb", "", " ", "\u0080 絵文字😀"])
def test_decode_text_valid(raw):
    assert decode_text(0, raw.encode()) == raw


@pytest.mark.parametrize("raw", [b"\x00", b"a\tb", b"a\rb", b"\x1f", b"\x7f", b"\x1b[31m"])
def test_decode_text_control_chars(raw):
    assert decode_text(0, raw) is None


@pytest.mark.parametrize("raw", [b"\xff", b"\xe3\x81", b"\xc0\xaf", b"\xed\xa0\x80"])
def test_decode_text_invalid_utf8(raw):
    assert decode_text(0, raw) is None


@pytest.mark.parametrize("ver", [1, 2, 255])
def test_decode_text_undefined_compress(ver):
    assert decode_text(ver, b"abc") is None


def test_decode_text_size_limit():
    assert decode_text(0, b"a" * MAX_DECODED_SIZE) is not None
    assert decode_text(0, b"a" * (MAX_DECODED_SIZE + 1)) is None


# ================================================================================
# key-value blob（第3章）
# ================================================================================

def test_decode_kv_spec_example():
    """仕様 第5章の例の blob 部分"""
    blob = bytes.fromhex(
        "1B686F6D6570616765" "0A" "687474703A2F2F6578616D706C652E636F6D"
        "1E636F6D6D656E74" "0A" "E38182E3819DE381B3E381AB0AE3818DE381A6E381AD")
    assert decode_kv(0, blob) == {"homepage": "http://example.com", "comment": "あそびに\nきてね"}


def test_decode_kv_duplicate_key_invalid():
    """同じ key が2つ以上あれば無効（仕様 3.1）"""
    assert decode_kv(0, kv((b"k", b"1"), (b"k", b"2"))) is None
    assert decode_kv(0, kv((b"k", b"1"), (b"x", b"y"), (b"k", b""))) is None    # 削除との組み合わせも無効
    assert decode_kv(0, kv((b"k", b"1"), (b"K", b"2"))) == {"k": "1", "K": "2"}  # 大文字小文字は別の key


def test_decode_kv_empty_value():
    assert decode_kv(0, kv((b"name", b""))) == {"name": ""}


def test_decode_kv_key_length():
    assert decode_kv(0, kv((b"k" * 200, b"v"))) is not None
    long_key = b"k" * 252
    entry = long_key + b"\n"
    blob = b"\xfd" + len(entry).to_bytes(2, "little") + entry
    assert decode_kv(0, blob) == {"k" * 252: ""}
    entry = b"k" * 253 + b"\n"
    assert decode_kv(0, b"\xfd" + len(entry).to_bytes(2, "little") + entry) is None


def test_decode_kv_multibyte_compact_size():
    v = "あ" * 100                         # 300バイト
    entry = b"bio\n" + v.encode()
    blob = b"\xfd" + len(entry).to_bytes(2, "little") + entry
    assert decode_kv(0, blob) == {"bio": v}


@pytest.mark.parametrize("blob", [
    b"",                                    # エントリ0個
    kv((b"", b"v")),                        # key が空
    b"\x03abc",                             # 改行が無い
    b"\x05k\nv",                            # 長さが残りを超える
    kv((b"k", b"v")) + b"\x00",             # 末尾の余り（長さ0のエントリ = 改行なし）
    kv((b"k", b"v")) + b"\x05",             # 末尾の余り
    b"\xfd\x03\x00k\nv",                    # CompactSize が最短形でない
    kv((b"k\tx", b"v")),                    # key に制御文字
    kv((b"k", b"v\x00")),                   # value に制御文字
    kv((b"\xff", b"v")),                    # key が UTF-8 でない
    kv((b"k", b"\xe3\x81")),                # value が UTF-8 でない
])
def test_decode_kv_invalid(blob):
    assert decode_kv(0, blob) is None


def test_decode_kv_undefined_compress():
    assert decode_kv(1, kv((b"k", b"v"))) is None


def test_decode_kv_size_limit():
    assert decode_kv(0, b"\x00" * (MAX_DECODED_SIZE + 1)) is None


# ================================================================================
# TxContext
# ================================================================================

def test_author_kinds():
    """投稿者は P2PKH / P2SH / P2WPKH の3形式だけ（仕様 第1章、v0.52）"""
    assert AUTHOR_KINDS == {"p2pkh", "p2sh", "p2wpkh"}


@pytest.mark.parametrize("script", [A, B, C], ids=["p2pkh", "p2wpkh", "p2sh"])
def test_author_valid_forms(script):
    assert ctx([op_return(b"x")], author=script).author == script


@pytest.mark.parametrize("script", [
    P2WSH,                                  # Address としては読めるが投稿者としては無効
    P2TR,
    b"\x6a",
    b"\x51",
    multisig(bytes(32)),
    b"\x00\x14" + b"\xbb" * 19,             # P2WPKH の長さ違い
], ids=["p2wsh", "p2tr", "op_return", "op_1", "multisig", "short_p2wpkh"])
def test_author_invalid_forms(script):
    assert ctx([op_return(b"x")], author=script).author is None


@pytest.mark.parametrize("script", [P2WSH, P2TR], ids=["p2wsh", "p2tr"])
def test_invalid_author_rejected_by_all_messages(proto, db, script):
    """投稿者が無効なら、どのメッセージも反映しない"""
    create_thread(proto, author=A)
    assert create_thread(proto, height=H + 1, author=script) is None
    assert post(proto, author=script) is None
    assert send(proto, 0x20, b"\x00" + kv((b"name", b"x")), author=script) is None
    assert list(db.threads) == [TID]
    assert db.posts == [] and db.profiles == [] and len(db.meta) == 1


def test_invalid_author_thread_meta(proto, db):
    """スレッド作成者が無効な形式になることはないので、THREAD_META も通らない"""
    create_thread(proto, author=P2WSH)
    assert db.threads == {}
    body = tid4() + b"\x00" + kv((b"k", b"v"))
    assert send(proto, 0x02, body, author=P2WSH) is None


def test_prevout_resolved_once():
    c = ctx([op_return(b"x")], n_inputs=2)
    _ = c.author
    _ = c.author
    _ = c.fee
    assert c.resolve_prevout.calls == 2  # type: ignore[attr-defined]  # 入力ごとに1回だけ


def test_fee():
    c = ctx([op_return(b"x"), multisig(bytes(32))], extra=[(A, 500_000)],
            input_value=400_000, n_inputs=2)
    assert c.fee == 800_000 - (0 + 78_000 + 500_000)


def test_resolver_error_propagates(proto):
    """前Txを取得できないのは無効ではなくインフラの問題（例外のまま上げる）"""
    create_thread(proto)
    c = ctx(to_scripts(stream(0x10, tid4() + b"\x00hi")))

    def broken(*_):
        raise ConnectionError("rpc down")
    c.resolve_prevout = broken
    with pytest.raises(ConnectionError):
        proto.process_tx(c)


# ================================================================================
# 最低手数料率（仕様 第1章）：下回る Tx は、種別を問わず無効
# ================================================================================

def test_min_fee_is_exact():
    assert MIN_FEE == 200_000       # MINIMUM_FEE_BY_KB = 1,000,000 wat/kB なので 1 byte = 1,000 wat


@pytest.mark.parametrize("mtype, body, height, needs_thread", [
    (0x01, b"\x00t\nd", H, False),                                      # THREAD_CREATE
    (0x02, tid4() + b"\x00" + kv((b"k", b"v")), H + POST_DELAY_K, True),  # THREAD_META
    (0x10, tid4() + b"\x00hi", H + POST_DELAY_K, True),                  # THREAD_POST
    (0x20, b"\x00" + kv((b"name", b"n")), H, False),                     # PROFILE_META
])
@pytest.mark.parametrize("delta, valid", [(0, True), (1, True), (-1, False)])
def test_min_fee_rate_boundary(proto, db, mtype, body, height, needs_thread, delta, valid):
    """最低手数料ちょうどは有効、1 wat 不足は無効"""
    if needs_thread:
        create_thread(proto)
    c = ctx(to_scripts(stream(mtype, body)), height=height, input_value=MIN_FEE + delta)
    assert c.fee == MIN_FEE + delta
    assert (proto.process_tx(c) is not None) is valid


@pytest.mark.parametrize("delta, valid", [(0, True), (-1, False)])
def test_tip_min_fee_rate_boundary(thread_with_post, db, delta, valid):
    """THREAD_TIPPING も同じ。投げ銭の出力（100,000 wat）は手数料ではない"""
    assert (tip(thread_with_post, input_value=100_000 + MIN_FEE + delta) is not None) is valid
    assert len(db.tips) == int(valid)


def test_min_fee_rate_scales_with_vsize(proto, db):
    """同じ手数料でも、vsize が 1 byte 大きければ手数料率が足りない"""
    create_thread(proto)
    body = tid4() + b"\x00hi"
    big = ctx(to_scripts(stream(0x10, body)), input_value=MIN_FEE, vsize=VSIZE + 1)
    assert proto.process_tx(big) is None
    ok = ctx(to_scripts(stream(0x10, body)), input_value=MIN_FEE + 1_000, vsize=VSIZE + 1)
    assert proto.process_tx(ok) == MessageType.THREAD_POST


def test_low_fee_does_not_apply_message(proto, db):
    """手数料率が低い Tx は、DB に何も残さない"""
    create_thread(proto)
    low = ctx(to_scripts(stream(0x10, tid4() + b"\x00hi")), input_value=MIN_FEE - 1)
    assert proto.process_tx(low) is None
    assert db.posts == []
    assert proto.take_dirty_threads() == []


def test_low_fee_thread_create_does_not_use_slot(proto, db):
    """手数料率が低い THREAD_CREATE は、1ブロック64件の枠を使わない"""
    low = ctx(to_scripts(stream(0x01, b"\x00t\nd")), height=H, txindex=1, input_value=MIN_FEE - 1)
    assert proto.process_tx(low) is None
    for i in range(MAX_THREADS_PER_BLOCK):
        assert create_thread(proto, height=H, txindex=i + 2) == MessageType.THREAD_CREATE
    assert len(db.threads) == MAX_THREADS_PER_BLOCK


def test_fee_rate_checked_after_cheap_checks(proto):
    """手数料率の判定も前Txの参照（RPC）が要るので、無効なメッセージでは行わない"""
    c = ctx(to_scripts(stream(0x10, tid4() + b"\x00hi")), input_value=1)     # スレッドが無い
    assert proto.process_tx(c) is None
    assert c.resolve_prevout.calls == 0  # type: ignore[attr-defined]


# ================================================================================
# 共通（ヘッダ）
# ================================================================================

@pytest.mark.parametrize("mtype", [0x00, 0x03, 0x0F, 0x12, 0x21, 0xFF])
def test_unknown_message_type(proto, db, mtype):
    assert send(proto, mtype, b"\x00title\n") is None


def test_unknown_proto_ver(proto, db):
    c = ctx(to_scripts(stream(0x01, b"\x00title\n", ver=2)), height=H)
    assert proto.process_tx(c) is None
    assert not db.threads


def test_wrong_magic(proto, db):
    c = ctx(to_scripts(stream(0x01, b"\x00title\n", magic=0xDE01)), height=H)
    assert proto.process_tx(c) is None


def test_non_bbs_tx_does_not_resolve(proto):
    c = ctx([A])
    assert proto.process_tx(c) is None
    assert c.resolve_prevout.calls == 0  # type: ignore[attr-defined]


# ================================================================================
# THREAD_CREATE（0x01）
# ================================================================================

def test_thread_create(proto, db):
    assert create_thread(proto, b"t", b"d") == MessageType.THREAD_CREATE
    assert db.threads[TID]["title"] == "t"
    assert db.threads[TID]["author"] == A
    assert db.meta == [(TID, H, 1, "description", "d")]


def test_thread_create_empty_description(proto, db):
    assert create_thread(proto, b"t", b"") == MessageType.THREAD_CREATE
    assert db.meta[-1][-1] == ""


def test_thread_create_description_with_newlines(proto, db):
    assert create_thread(proto, b"t", b"a\nb\n") == MessageType.THREAD_CREATE
    assert db.meta[-1][-1] == "a\nb\n"


def test_thread_create_title_length(proto, db):
    assert create_thread(proto, "あ".encode() * 32, height=H) is not None   # 96バイト
    assert create_thread(proto, b"a" * 97, b"", height=H + 1) is None


def test_thread_create_max_size(proto, db):
    """title 96 + description 264 = 360（区切りの改行を除く）"""
    body = b"\x00" + b"t" * 96 + b"\n" + b"d" * 264
    assert len(body) == 362
    assert send(proto, 0x01, body, height=H) == MessageType.THREAD_CREATE


@pytest.mark.parametrize("body", [
    b"",                     # compress_ver なし
    b"\x00",                 # 空
    b"\x00title",            # 改行なし
    b"\x00\ndesc",           # title が空
    b"\x01title\n",          # 未定義の compress_ver
    b"\x00ti\ttle\n",        # 制御文字
    b"\x00\xfftitle\n",      # 不正な UTF-8
])
def test_thread_create_invalid(proto, db, body):
    assert send(proto, 0x01, body, height=H) is None
    assert not db.threads


def test_thread_create_same_block_numbered(proto, db):
    """同じブロックの THREAD_CREATE は、有効になった順に通番 0, 1, ... が付く"""
    assert create_thread(proto, b"first", txindex=1) is not None
    assert create_thread(proto, b"second", author=B, txindex=2) is not None
    assert db.threads[TID]["title"] == "first"
    assert db.threads[TID | 1]["title"] == "second"
    assert db.threads[TID | 1]["height"] == H
    # 次のブロックは通番 0 から
    assert create_thread(proto, b"next", height=H + 1, txindex=1) is not None
    assert db.threads[(H + 1) << 6]["title"] == "next"


def test_thread_create_block_limit(proto, db):
    """1ブロックで有効な THREAD_CREATE は64件まで。65件目以降は無効"""
    for i in range(MAX_THREADS_PER_BLOCK):
        assert create_thread(proto, f"t{i}".encode(), txindex=i + 1) is not None
    assert create_thread(proto, b"over", txindex=100) is None
    assert sorted(db.threads) == [TID | i for i in range(MAX_THREADS_PER_BLOCK)]
    assert all(t["title"] != "over" for t in db.threads.values())


def test_thread_create_invalid_does_not_take_a_number(proto, db):
    """無効な THREAD_CREATE は通番を使わない（有効になったものだけで数える）"""
    assert send(proto, 0x01, b"\x00\ndesc", height=H, txindex=1) is None     # title が空
    assert create_thread(proto, b"ok", txindex=2) is not None
    assert db.threads[TID]["title"] == "ok"


def test_thread_create_height_limit(proto, db):
    """thread_id（uint32）に収まらない高さでは作れない"""
    assert create_thread(proto, height=MAX_THREAD_HEIGHT) is not None
    assert (MAX_THREAD_HEIGHT << 6) <= 0xFFFFFFFF
    assert create_thread(proto, height=MAX_THREAD_HEIGHT + 1) is None


def test_make_thread_id():
    assert make_thread_id(H, 0) == TID
    assert make_thread_id(H, 63) == TID | 63
    assert thread_height(make_thread_id(H, 63)) == H
    for bad in [(H, 64), (H, -1), (MAX_THREAD_HEIGHT + 1, 0), (-1, 0)]:
        with pytest.raises(ValueError):
            make_thread_id(*bad)


@pytest.mark.parametrize("script", [P2TR, P2WSH], ids=["p2tr", "p2wsh"])
def test_thread_create_invalid_author(proto, db, script):
    assert create_thread(proto, author=script) is None
    # 投稿者が無効なTxはスレッドを作らないので、同じブロックの次のTxが有効
    assert create_thread(proto, b"next", txindex=2) is not None


def test_thread_create_not_a_post(proto, db):
    create_thread(proto)
    assert db.posts == []
    assert proto.take_dirty_threads() == []


# ================================================================================
# THREAD_META（0x02）
# ================================================================================

def test_thread_meta_spec_example(proto, db):
    create_thread(proto)
    data = bytes.fromhex(
        "DEDE02010040" "0D59F800" "00"
        "1B686F6D6570616765" "0A" "687474703A2F2F6578616D706C652E636F6D"
        "1E636F6D6D656E74" "0A" "E38182E3819DE381B3E381AB0AE3818DE381A6E381AD")
    assert len(data) == 70
    c = ctx([op_return(data)], height=H + 1, txindex=3)
    assert proto.process_tx(c) == MessageType.THREAD_META
    assert db.meta[1:] == [(TID, H + 1, 3, "homepage", "http://example.com"),
                           (TID, H + 1, 3, "comment", "あそびに\nきてね")]


def test_thread_meta_no_k_delay(proto, db):
    create_thread(proto)
    body = tid4() + b"\x00" + kv((b"description", b"new"))
    assert send(proto, 0x02, body, height=H, txindex=5) == MessageType.THREAD_META


def test_thread_meta_delete(proto, db):
    create_thread(proto)
    assert send(proto, 0x02, tid4() + b"\x00" + kv((b"description", b""))) is not None
    assert db.meta[-1][-2:] == ("description", "")


def test_thread_meta_duplicate_key(proto, db):
    """同じ key が2つ以上あればメッセージ全体が無効（他の key も反映しない）"""
    create_thread(proto)
    body = tid4() + b"\x00" + kv((b"k", b"1"), (b"x", b"y"), (b"k", b"2"))
    assert send(proto, 0x02, body) is None
    assert len(db.meta) == 1


def test_thread_meta_not_author(proto, db):
    create_thread(proto, author=A)
    assert send(proto, 0x02, tid4() + b"\x00" + kv((b"k", b"v")), author=B) is None
    assert len(db.meta) == 1


def test_thread_meta_title_forbidden(proto, db):
    create_thread(proto)
    body = tid4() + b"\x00" + kv((b"k", b"v"), (b"title", b"new"))
    assert send(proto, 0x02, body) is None
    assert len(db.meta) == 1                    # 他の key も反映しない


@pytest.mark.parametrize("body", [
    tid4(TID + 1) + b"\x00" + kv((b"k", b"v")),    # スレッドが無い
    tid4() + b"\x00",                               # エントリ0個
    tid4() + b"\x01" + kv((b"k", b"v")),           # 未定義の compress_ver
    tid4(),                                         # 短すぎる
])
def test_thread_meta_invalid(proto, db, body):
    create_thread(proto)
    assert send(proto, 0x02, body) is None
    assert len(db.meta) == 1


# ================================================================================
# THREAD_POST（0x10）
# ================================================================================

def test_thread_post_spec_example(proto, db):
    create_thread(proto)
    data = bytes.fromhex("DEDE10010014" "0D59F800" "00" "E38193E38293E381ABE381A1E381AF")
    assert len(data) == 26
    c = ctx([op_return(data)], extra=[(A, 750_000)])
    assert proto.process_tx(c) == MessageType.THREAD_POST
    p = db.posts[0]
    assert (p["thread_id"], p["body"], p["author"]) == (TID, "こんにちは", A)
    assert p["fee"] == 1_000_000 - 750_000
    assert proto.take_dirty_threads() == [TID]
    assert proto.take_dirty_threads() == []


def test_thread_post_k_boundary(proto, db):
    create_thread(proto)
    assert post(proto, height=H + POST_DELAY_K - 1) is None
    assert post(proto, height=H + POST_DELAY_K) == MessageType.THREAD_POST


def test_thread_post_k_uses_creation_height(proto, db):
    """K は thread_id ではなく作成ブロックの高さ（thread_id >> 6）から数える。通番があっても同じ"""
    create_thread(proto, txindex=1)
    create_thread(proto, b"second", txindex=2)
    assert post(proto, tid=TID | 1, height=H + POST_DELAY_K - 1) is None
    assert post(proto, tid=TID | 1, height=H + POST_DELAY_K) == MessageType.THREAD_POST


def test_thread_post_long_text(proto, db):
    create_thread(proto)
    text = "あ".encode() * 119      # 357バイト
    assert post(proto, text) == MessageType.THREAD_POST
    assert db.posts[0]["body"] == "あ" * 119


@pytest.mark.parametrize("body", [
    tid4() + b"\x00",               # 本文が空
    tid4() + b"\x01hi",             # 未定義の compress_ver
    tid4() + b"\x00h\x00i",         # 制御文字
    tid4(),                         # 短すぎる
    tid4(TID + 1) + b"\x00hi",      # スレッドが無い
])
def test_thread_post_invalid(proto, db, body):
    create_thread(proto)
    assert send(proto, 0x10, body) is None
    assert db.posts == []
    assert proto.take_dirty_threads() == []


def test_thread_post_limit(proto, db):
    create_thread(proto)
    db.posts = [{"thread_id": TID, "height": 0, "txindex": i, "txid": b"", "author": A}
                for i in range(999)]
    assert post(proto) == MessageType.THREAD_POST          # 1000番目は有効
    assert post(proto, txindex=2) is None                  # 1001番目は無効


@pytest.mark.parametrize("script", [P2TR, P2WSH], ids=["p2tr", "p2wsh"])
def test_thread_post_invalid_author(proto, db, script):
    create_thread(proto)
    assert post(proto, author=script) is None
    assert proto.take_dirty_threads() == []


@pytest.mark.parametrize("script", [A, B, C], ids=["p2pkh", "p2wpkh", "p2sh"])
def test_thread_post_valid_author_forms(proto, db, script):
    create_thread(proto)
    assert post(proto, author=script) == MessageType.THREAD_POST
    assert db.posts[0]["author"] == script


def test_thread_post_cheap_checks_before_rpc(proto, db):
    """スレッドが無いなど安い検証で落ちるときは、前Txを引かない"""
    c = ctx(to_scripts(stream(0x10, tid4() + b"\x00hi")))
    assert proto.process_tx(c) is None
    assert c.resolve_prevout.calls == 0  # type: ignore[attr-defined]


# ================================================================================
# THREAD_TIPPING（0x11）
# ================================================================================

TARGET_TXID = txid_with_short("49fcf731", "11")
TIP_HEIGHT = H + POST_DELAY_K + 1


@pytest.fixture
def thread_with_post(proto, db):
    create_thread(proto)
    post(proto, author=B, txid=TARGET_TXID)
    proto.take_dirty_threads()
    return proto


def tip(proto, stxid=b"\x49\xfc\xf7\x31", pay=(B, 100_000), author=A, comment=b"",
        tid=TID, ver=b"\x00", after=(), input_value=1_000_000):
    body = tid4(tid) + stxid + ver + comment
    extra = ([pay] if pay else []) + list(after)
    return proto.process_tx(ctx(to_scripts(stream(0x11, body)), height=TIP_HEIGHT,
                                author=author, extra=extra, input_value=input_value))


def test_tip(thread_with_post, db):
    assert tip(thread_with_post) == MessageType.THREAD_TIPPING
    t = db.tips[0]
    assert (t["author"], t["target"], t["amount"], t["stxid"]) == \
        (A, B, 100_000, bytes.fromhex("49fcf731"))
    assert thread_with_post.take_dirty_threads() == [TID]


def test_tip_with_comment(thread_with_post, db):
    assert tip(thread_with_post, comment="ありがとう".encode()) is not None
    assert db.tips[0]["body"] == "ありがとう"


def test_tip_change_after_recipient_ignored(thread_with_post, db):
    """vout k+1 以降は何であっても見ない"""
    assert tip(thread_with_post, after=[(A, 5_000_000), (B, 1)], input_value=10_000_000) is not None
    assert db.tips[0]["amount"] == 100_000


def test_tip_after_multisig_data(thread_with_post, db):
    """データ出力が複数でも、投げ銭先はその直後の出力"""
    comment = "あ".encode() * 40     # 120バイト → OP_RETURN + マルチシグ
    body = tid4() + b"\x49\xfc\xf7\x31\x00" + comment
    scripts = to_scripts(stream(0x11, body))
    assert len(scripts) == 2
    c = ctx(scripts, height=TIP_HEIGHT, extra=[(B, 7)])
    assert thread_with_post.process_tx(c) == MessageType.THREAD_TIPPING
    assert db.tips[0]["amount"] == 7


def test_tip_oldest_matching_post(proto, db):
    create_thread(proto)
    post(proto, author=C, height=H + 8, txid=txid_with_short("49fcf731", "22"))
    post(proto, author=B, height=H + 7, txid=txid_with_short("49fcf731", "33"))
    assert tip(proto, pay=(B, 1)) is not None       # 古い方（B）が対象
    assert tip(proto, pay=(C, 1)) is None


@pytest.mark.parametrize("kw", [
    {"pay": (C, 100_000)},              # 受取人が対象レスの投稿者でない
    {"pay": (B, 0)},                    # 金額 0
    {"pay": None},                      # vout k が存在しない
    {"author": B},                      # 自己投げ銭
    {"author": P2TR},                   # 投げ主が無効
    {"author": P2WSH},                  # 投げ主が無効（v0.52）
    {"stxid": b"\x00\x00\x00\x00"},     # 対象レスが無い
    {"tid": TID + 1},                   # スレッドが無い
    {"ver": b"\x01"},                   # 未定義の compress_ver
    {"comment": b"\x07"},               # 制御文字
])
def test_tip_invalid(thread_with_post, db, kw):
    assert tip(thread_with_post, **kw) is None
    assert db.tips == []


def test_tip_cannot_target_thread_description(proto, db):
    create_thread(proto)
    thread_txid = Txid.fromhex(f"{H:016x}{1:08x}".ljust(64, "f"))
    stxid = bytes.fromhex(thread_txid.hex()[:8])
    assert tip(proto, stxid=stxid, pay=(A, 1), author=B) is None


def test_tip_short_body(thread_with_post):
    assert thread_with_post.process_tx(
        ctx(to_scripts(stream(0x11, tid4() + b"\x49\xfc\xf7")), extra=[(B, 1)])) is None


# ================================================================================
# PROFILE_META（0x20）
# ================================================================================

def test_profile_meta(proto, db):
    body = b"\x00" + kv((b"name", "モナ".encode()), (b"bio", b""))
    assert send(proto, 0x20, body, height=1, txindex=4, author=C) == MessageType.PROFILE_META
    assert db.profiles == [(C, 1, 4, "name", "モナ"), (C, 1, 4, "bio", "")]


def test_profile_meta_any_key(proto, db):
    assert send(proto, 0x20, b"\x00" + kv((b"twitter", b"@x"))) is not None


@pytest.mark.parametrize("body", [b"", b"\x00", b"\x01" + kv((b"name", b"x")), b"\x00\x03abc"])
def test_profile_meta_invalid(proto, db, body):
    assert send(proto, 0x20, body) is None
    assert db.profiles == []


def test_profile_meta_duplicate_key(proto, db):
    """同じ key が2つ以上あればメッセージ全体が無効"""
    body = b"\x00" + kv((b"name", b"a"), (b"bio", b"b"), (b"name", b"c"))
    assert send(proto, 0x20, body) is None
    assert db.profiles == []


@pytest.mark.parametrize("script", [P2TR, P2WSH], ids=["p2tr", "p2wsh"])
def test_profile_meta_invalid_author(proto, db, script):
    assert send(proto, 0x20, b"\x00" + kv((b"name", b"x")), author=script) is None
    assert db.profiles == []
