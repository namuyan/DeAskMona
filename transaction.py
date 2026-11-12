from dataclasses import dataclass
from io import BytesIO
from typing import Optional, Sequence

from lib import encode_compact_size, read_exact, decode_compact_size
from txobj import (Txid, plan_output_layout, split_output_data,
                   make_opreturn_script, make_multisig_script, txout_serialized_size)
from address import ScriptPubkey, Address, decode_script_pubkey, ScriptSig

# [[txid, vout, sig(=addr), amount], ..]
InputType = tuple[Txid, int, ScriptSig, int]
InputsType = list[InputType]

# [[address, amount],..]
OutputType = tuple[ScriptPubkey, int]
OutputsType = list[OutputType]

MINIMUM_FEE_BY_KB = 100_0000  # 0.0100_0000mona
TX_VERSION = 1
TX_VERSION_BYTES = TX_VERSION.to_bytes(4, 'little')
MINIMUM_AMOUNT = 78_000
MINIMUM_AMOUNT_BYTES = MINIMUM_AMOUNT.to_bytes(8, "little")
# 署名済みP2PKHのscriptSigの最大長: push(1) + DER署名+sighash(<=73) + push(1) + 圧縮公開鍵(33)
# 手数料はすべての入力をこの大きさで見積もる（仕様 第12章）。
# * 非圧縮公開鍵（65bytes、scriptSig 最大140bytes）は想定しない。組み立てる時点では
#   公開鍵が圧縮か分からないため。非圧縮鍵の入力では1入力あたり最大32bytes少なく見積もる
# * segwit の入力（P2WPKH / p2sh-segwit）では実際の vsize より大きく見積もり、手数料を
#   多めに払う。安全側のずれなので補正しない
SIGNED_P2PKH_SCRIPTSIG_MAX = 108


class InsufficientFundsError(ValueError):
    """入力の合計が足りず、お釣りが MINIMUM_AMOUNT を下回る"""


@dataclass(frozen=True)
class TxBuildRes:
    """build_unsigned_tx() の結果。
    フィールドを名前で取り出すよう、NamedTuple ではなく frozen dataclass にしている
    （同じ int 型のフィールドを位置で取り違えないため。アンパックも添字アクセスもできない）"""
    binary: bytes       # 未署名Tx
    fee: int            # 手数料（wat）。お釣りを作らなかったときは、余りをすべて含む
    size: int           # 署名後の見積もりサイズ（bytes）。fee の計算に使ったもの
    dust_total: int     # データ出力（マルチシグ）に載せた額の合計（wat）
    change: int         # お釣りの額（wat）。お釣りの出力を作らなかったら 0


def _txout(amount: int, script: bytes) -> bytes:
    """出力1つ分の直列化（金額 8bytes LE ＋ scriptPubKey の長さ ＋ scriptPubKey）"""
    return amount.to_bytes(8, "little") + encode_compact_size(len(script)) + bytes(script)


def _fee_of(fee_by_kb: int, size: int) -> int:
    return (fee_by_kb * size + 999) // 1000


def build_unsigned_tx(inputs: Sequence[InputType], change_addr: Address, data: bytes,
                      outputs: Optional[Sequence[OutputType]] = None,
                      fee_by_kb: int = MINIMUM_FEE_BY_KB,
                      allow_no_change: bool = False) -> TxBuildRes:
    """未署名Txを組み立てる（レガシーの直列化。サイトが扱う入力は P2PKH のみ）。
    出力の並び：データ出力（OP_RETURN / マルチシグ）→ outputs → お釣り。
    入力の scriptSig には仮の値（空、または前出力の scriptPubKey）を入れる。手数料は署名後の
    最大サイズで見積もる（入力は圧縮鍵の P2PKH として。SIGNED_P2PKH_SCRIPTSIG_MAX 参照）。
    segwit の入力も wallet などで署名すれば使えるが、手数料は多めになる。

    お釣りが MINIMUM_AMOUNT 未満のとき
    * allow_no_change=False（既定）：InsufficientFundsError
    * allow_no_change=True：お釣りの出力を作らず、余りをすべて手数料にする。余りが、お釣り無しの
      Tx の手数料にも満たなければ InsufficientFundsError。上乗せは最大でも約 MINIMUM_AMOUNT
      ＋ お釣りの出力1つ分の手数料"""
    outputs = list(outputs or [])

    if fee_by_kb < MINIMUM_FEE_BY_KB:
        raise ValueError(f"fee_by_kb is too small: {fee_by_kb} < {MINIMUM_FEE_BY_KB}")

    head = bytearray(TX_VERSION_BYTES)
    head += encode_compact_size(len(inputs))  # input length

    # note: implement Legacy only
    incoming = 0
    input_sig_len = 0  # 仮のscriptSig（空 or 前出力のscriptPubKey）の合計長。手数料の見積りから除く
    for txid, vout, sig, amount in inputs:
        head += txid
        head += vout.to_bytes(4, "little")
        head += encode_compact_size(len(sig))  # Script length
        head += sig
        head += b'\xff\xff\xff\xff'  # Sequence
        input_sig_len += len(sig)
        incoming += amount

    # 出力（お釣り以外）。お釣りの有無で出力の個数が変わるので、先にリストにしてから連結する
    outs: list[bytes] = []
    outgoing = 0
    dust_total = 0
    plan = plan_output_layout(len(data))
    opreturn_data, groups = split_output_data(data, plan)
    if 0 < plan.opreturn_len:
        outs.append(_txout(0, make_opreturn_script(opreturn_data)))
    for keys in groups:
        outs.append(_txout(MINIMUM_AMOUNT, make_multisig_script(keys)))
        outgoing += MINIMUM_AMOUNT
        dust_total += MINIMUM_AMOUNT
    for addr, amount in outputs:
        outs.append(_txout(amount, addr))
        outgoing += amount

    def signed_size(n_outs: int, outs_size: int) -> int:
        """署名後の見積もりサイズ（仮の scriptSig を、署名済みの最大長に置き換える）＋ locktime 4bytes"""
        return (len(head) - input_sig_len + len(inputs) * SIGNED_P2PKH_SCRIPTSIG_MAX
                + len(encode_compact_size(n_outs)) + outs_size + 4)

    outs_size = sum(len(o) for o in outs)
    tx_size = signed_size(len(outs) + 1, outs_size + txout_serialized_size(len(change_addr)))
    fee = _fee_of(fee_by_kb, tx_size)
    change_amount = incoming - outgoing - fee
    if change_amount >= MINIMUM_AMOUNT:
        outs.append(_txout(change_amount, change_addr))
    else:
        if not allow_no_change:
            raise InsufficientFundsError(
                f"お釣りが {change_amount} wat になります（お釣りの最小額は {MINIMUM_AMOUNT} wat）")
        tx_size = signed_size(len(outs), outs_size)
        rest = incoming - outgoing
        need = _fee_of(fee_by_kb, tx_size)
        if rest < need:
            raise InsufficientFundsError(
                f"お釣りを作らなくても、手数料に {need - rest} wat 足りません")
        fee = rest      # 余りはすべて手数料
        change_amount = 0

    body = bytearray(head)
    body += encode_compact_size(len(outs))
    for o in outs:
        body += o
    body += b'\x00\x00\x00\x00'     # LockTime = 0

    return TxBuildRes(binary=bytes(body), fee=fee, size=tx_size, dust_total=dust_total,
                      change=change_amount)


def decode_binary_tx(data: bytes) -> tuple[InputsType, OutputsType]:
    """Txを解析する。形式が不正なら ValueError（末尾の余りも不正とする）。
    witness を含まない形式だけを読む（segwit の署名済みTxは正しく読めない）"""
    s = BytesIO(data)

    tx_version = int.from_bytes(read_exact(s, 4), "little")
    if tx_version != TX_VERSION:
        raise ValueError(f"tx_version={tx_version} != TX_VERSION={TX_VERSION}")

    input_len = decode_compact_size(s)
    inputs = []
    for _ in range(input_len):
        txid = Txid(read_exact(s,32))
        vout = int.from_bytes(read_exact(s, 4), "little")
        script_len = decode_compact_size(s)
        sig = ScriptSig(read_exact(s, script_len))
        _sequence = int.from_bytes(read_exact(s, 4), "little")
        inputs.append((txid, vout, sig, 0))

    output_len = decode_compact_size(s)
    outputs = []
    for _ in range(output_len):
        amount = int.from_bytes(read_exact(s,8), "little")
        script_len = decode_compact_size(s)
        addr = decode_script_pubkey(read_exact(s, script_len))
        outputs.append((addr, amount))

    _locktime = int.from_bytes(read_exact(s, 4), "little")
    if s.read(1):
        raise ValueError("trailing data after locktime")

    return inputs, outputs


__all__ = [
    'InputType',
    'InputsType',
    'OutputType',
    'OutputsType',
    'MINIMUM_FEE_BY_KB',
    'MINIMUM_AMOUNT',
    'SIGNED_P2PKH_SCRIPTSIG_MAX',
    'InsufficientFundsError',
    'TxBuildRes',
    'build_unsigned_tx',
    'decode_binary_tx',
]
