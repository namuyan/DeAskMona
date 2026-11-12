// Tx の最小限の解析。build が返した未署名Tx から使われた入力（outpoint）とお釣りの出力を読むのと、
// 署名済みTx から txid を計算するのに使う。対象はレガシー形式（witness なし）だけ
// （サイトの組み立ては P2PKH 入力のみで、broadcast も witness 付きを受け付けないため）。

import type { Utxo } from "@/api/types";

export function hexToBytes(hex: string): Uint8Array<ArrayBuffer> {
  if (hex.length % 2 !== 0 || !/^[0-9a-fA-F]*$/.test(hex)) throw new Error("16進文字列ではありません");
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  return out;
}

export function bytesToHex(b: Uint8Array): string {
  let s = "";
  for (const x of b) s += x.toString(16).padStart(2, "0");
  return s;
}

class Reader {
  private pos = 0;
  constructor(private readonly b: Uint8Array) {}
  bytes(n: number): Uint8Array {
    if (this.pos + n > this.b.length) throw new Error("Tx が途中で終わっています");
    const out = this.b.subarray(this.pos, this.pos + n);
    this.pos += n;
    return out;
  }
  u8(): number {
    return this.bytes(1)[0] ?? 0;
  }
  u32le(): number {
    const b = this.bytes(4);
    return ((b[0] ?? 0) | ((b[1] ?? 0) << 8) | ((b[2] ?? 0) << 16)) + (b[3] ?? 0) * 0x1000000;
  }
  /** 8バイトの金額（JS の安全な整数に収まらなければ例外） */
  u64le(): number {
    const lo = this.u32le();
    const hi = this.u32le();
    if (hi >= 0x200000) throw new Error("金額が大きすぎます");
    return hi * 0x100000000 + lo;
  }
  compactSize(): number {
    const first = this.u8();
    if (first < 0xfd) return first;
    if (first === 0xfd) {
      const b = this.bytes(2);
      return (b[0] ?? 0) | ((b[1] ?? 0) << 8);
    }
    if (first === 0xfe) return this.u32le();
    throw new Error("CompactSize が大きすぎます");
  }
}

export interface Outpoint {
  txid: string;   // 表示順の hex
  vout: number;
}

export function outpointKey(o: Outpoint): string {
  return `${o.txid}:${o.vout}`;
}

export interface TxInput extends Outpoint {
  scriptSig: string;    // hex
}

export interface TxOutput {
  value: number;        // wat
  script: string;       // scriptPubKey の hex
}

/** レガシー形式の Tx の入力と出力 */
export function decodeTx(hex: string): { inputs: TxInput[]; outputs: TxOutput[] } {
  const r = new Reader(hexToBytes(hex));
  r.bytes(4);                                   // version
  const n = r.compactSize();
  if (n === 0) throw new Error("入力がありません（witness 形式は扱いません）");
  const inputs: TxInput[] = [];
  for (let i = 0; i < n; i++) {
    const txid = bytesToHex(r.bytes(32).slice().reverse());
    const vout = r.u32le();
    const scriptSig = bytesToHex(r.bytes(r.compactSize()));
    r.bytes(4);                                 // sequence
    inputs.push({ txid, vout, scriptSig });
  }
  const m = r.compactSize();
  const outputs: TxOutput[] = [];
  for (let i = 0; i < m; i++) {
    const value = r.u64le();
    outputs.push({ value, script: bytesToHex(r.bytes(r.compactSize())) });
  }
  r.bytes(4);                                   // locktime
  return { inputs, outputs };
}

/** レガシー形式の Tx の入力（outpoint）の一覧 */
export function decodeTxInputs(hex: string): Outpoint[] {
  return decodeTx(hex).inputs.map(({ txid, vout }) => ({ txid, vout }));
}

/**
 * build が返した未署名Tx のお釣り（送信元に戻る出力）を、送った Tx（txid）の UTXO として返す。
 * build は未署名Tx の入力の scriptSig に、送信元の scriptPubKey を仮に入れている（署名で置き換わる。
 * 層E の E1 で Mpurse もこのまま署名できることを確認）。それと同じ scriptPubKey の出力がお釣り。
 * 投げ銭の宛先は送信元と違う（自分への投げ銭はサーバーが拒否する）ので、お釣りと取り違えない
 */
export function changeOutputs(unsignedTx: string, txid: string): Utxo[] {
  const { inputs, outputs } = decodeTx(unsignedTx);
  const self = inputs[0]?.scriptSig ?? "";
  if (self === "") return [];
  const out: Utxo[] = [];
  outputs.forEach((o, vout) => {
    if (o.script === self && o.value > 0) out.push({ txid, vout, value: o.value });
  });
  return out;
}

/** txid ＝ Tx 全体の SHA-256 を2回かけ、バイト順を反転した hex */
export async function computeTxid(hex: string): Promise<string> {
  const raw = hexToBytes(hex);
  const h1 = await crypto.subtle.digest("SHA-256", raw);
  const h2 = new Uint8Array(await crypto.subtle.digest("SHA-256", h1));
  return bytesToHex(h2.reverse());
}
