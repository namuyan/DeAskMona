// Mpurse（ブラウザ拡張）のラッパ。window.mpurse を型付きで扱い、UTXO の形をそろえる。
//
// counterParty('get_unspent_txouts') の返り値（層E の E1 で確認、テストネット）：配列で、各項目は
//   { txid, vout, value(wat の整数), amount(MONA の小数), confirmations, height, coinbase(0/1) }。
// value（整数）と amount（小数）のどちらか、または両方を受け付け、両方あれば一致を確かめる。
// 公開版（mpchain）の形はメインネットで確かめる。
//
// 成熟していない coinbase（採掘の報酬で、承認が COINBASE_MATURITY 未満）は使えない
// （ノードが bad-txns-premature-spend-of-coinbase で拒否する。E2 で確認）。normalizeUtxos で除く。

import type { Utxo } from "@/api/types";
import { MAX_UTXOS } from "@/lib/limits";
import { monaNumberToWat, parseMona } from "@/lib/money";

/** coinbase の出力を使えるようになるまでの承認数（Monacoin は Bitcoin と同じ 100） */
export const COINBASE_MATURITY = 100;

export interface MpurseEmitter {
  on(event: "stateChanged", cb: (isUnlocked: boolean) => void): void;
  on(event: "addressChanged", cb: (address: string) => void): void;
  removeListener?(event: string, cb: (...args: never[]) => void): void;
}

export interface MpurseApi {
  getAddress(): Promise<string>;
  signRawTransaction(tx: string): Promise<string>;
  counterParty(method: string, params: Record<string, unknown>): Promise<unknown>;
  updateEmitter: MpurseEmitter;
}

declare global {
  interface Window {
    mpurse?: MpurseApi;
  }
}

/** 拡張が入っていなければ null（拡張はページの読み込み後に注入されることがあるので、使う直前に呼ぶ） */
export function getMpurse(): MpurseApi | null {
  return typeof window !== "undefined" && window.mpurse ? window.mpurse : null;
}

/**
 * 拡張がページに注入されるのを少し待つ（ページを再読み込みした直後は、まだ無いことがある）。
 * timeoutMs までに現れなければ null
 */
export async function waitForMpurse(timeoutMs = 1500, stepMs = 100): Promise<MpurseApi | null> {
  const end = Date.now() + timeoutMs;
  for (;;) {
    const mp = getMpurse();
    if (mp !== null || Date.now() >= end) return mp;
    await new Promise((res) => setTimeout(res, stepMs));
  }
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

const ADDRESS_RE = /^[1-9A-HJ-NP-Za-km-z]{26,35}$/;

/** アドレスの形の文字列か（Base58。種類・ネットワークの判定は looksLikeP2pkh とサーバーが行う） */
export function isAddressString(a: unknown): a is string {
  return typeof a === "string" && ADDRESS_RE.test(a);
}

/**
 * getAddress を、アドレスの形の値が返るまで間をあけて何回か呼ぶ。取れなければ null。
 * Mpurse は約30秒ごとに、しばらく getAddress が空文字列か undefined を返す（同時に stateChanged(false)・
 * addressChanged("") が届く。層E の E2 と別のプロジェクトで確認）。その間にたまたま呼んでも失敗しないようにする。
 * getAddress の拒否（例外。ロック解除の取り消しなど）はそのまま投げる
 */
export async function getAddressRetrying(mp: MpurseApi, tries = 4, delayMs = 750): Promise<string | null> {
  for (let i = 0; i < tries; i++) {
    const a: unknown = await mp.getAddress();
    if (isAddressString(a)) return a;
    console.debug("[mpurse] getAddress がアドレスを返しませんでした。取り直します", a);
    if (i + 1 < tries) await new Promise((res) => setTimeout(res, delayMs));
  }
  return null;
}

function toWat(item: Record<string, unknown>): number | null {
  const value = item.value;
  const amount = item.amount;
  let fromValue: number | null = null;
  let fromAmount: number | null = null;
  if (typeof value === "number" && Number.isSafeInteger(value) && value >= 0) fromValue = value;
  if (typeof amount === "number") fromAmount = monaNumberToWat(amount);
  else if (typeof amount === "string") fromAmount = parseMona(amount);
  if (fromValue !== null && fromAmount !== null && fromValue !== fromAmount) {
    throw new Error(`UTXO の金額が読めません（value=${String(value)}, amount=${String(amount)}）`);
  }
  return fromValue ?? fromAmount;
}

/**
 * 成熟していない coinbase か。coinbase の印（1 / true）があり、承認数が COINBASE_MATURITY 未満なら true。
 * 承認数が読めない coinbase も、使えるか分からないので true（除く）
 */
export function isImmatureCoinbase(item: Record<string, unknown>): boolean {
  const cb = item.coinbase;
  if (cb !== true && cb !== 1) return false;
  const conf = item.confirmations;
  return typeof conf !== "number" || !Number.isFinite(conf) || conf < COINBASE_MATURITY;
}

/**
 * Mpurse の UTXO 一覧を API の Utxo[] にそろえる。形が分からないものがあれば例外。
 * 成熟していない coinbase は除く（形の検査はしてから除く）
 */
export function normalizeUtxos(raw: unknown): Utxo[] {
  const list = isRecord(raw) && Array.isArray(raw.result) ? raw.result : raw;
  if (!Array.isArray(list)) throw new Error("UTXO の一覧の形が想定と違います");
  const out: Utxo[] = [];
  for (const item of list) {
    if (!isRecord(item)) throw new Error("UTXO の形が想定と違います");
    const txid = typeof item.txid === "string" ? item.txid : item.tx_hash;
    const vout = item.vout;
    const value = toWat(item);
    if (typeof txid !== "string" || !/^[0-9a-fA-F]{64}$/.test(txid) ||
        typeof vout !== "number" || !Number.isSafeInteger(vout) || vout < 0 || value === null) {
      throw new Error("UTXO の形が想定と違います");
    }
    if (isImmatureCoinbase(item)) continue;
    out.push({ txid: txid.toLowerCase(), vout, value });
  }
  return out;
}

/**
 * build に渡す候補：使用済み（送信したばかりの Tx の入力）を除き、重複を除き、金額の大きい順に最大50件。
 * サーバーも金額の大きい順に使う（入力の数を少なくして手数料を抑えるため）。
 */
export function selectCandidates(utxos: Utxo[], spent: Set<string>, max: number = MAX_UTXOS): Utxo[] {
  const seen = new Set<string>();
  const out: Utxo[] = [];
  for (const u of utxos) {
    const key = `${u.txid}:${u.vout}`;
    if (spent.has(key) || seen.has(key) || u.value <= 0) continue;
    seen.add(key);
    out.push(u);
  }
  return out.sort((a, b) => b.value - a.value).slice(0, max);
}

export async function fetchUtxos(mp: MpurseApi, address: string): Promise<Utxo[]> {
  return normalizeUtxos(await mp.counterParty("get_unspent_txouts", { address }));
}

/** 署名結果の形をそろえる（文字列の hex のはず。念のため { hex } / { signedTx } も受ける） */
export function normalizeSigned(raw: unknown): string {
  const s = typeof raw === "string" ? raw : isRecord(raw) ? (raw.hex ?? raw.signedTx ?? raw.tx) : undefined;
  if (typeof s !== "string" || !/^(?:[0-9a-fA-F]{2})+$/.test(s)) throw new Error("署名済み Tx の形が想定と違います");
  return s.toLowerCase();
}
