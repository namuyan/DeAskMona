// Mpurse の UTXO の正規化（層E の E1・E2 で確かめた実物の形）
import { describe, expect, it } from "vitest";
import { COINBASE_MATURITY, isImmatureCoinbase, normalizeUtxos } from "@/mpurse/mpurse";

const T1 = "7e78b862871842f5ee89f182e2129cc19d8deda94a3c9e65846ab40ca8234777";
const T2 = "d6155c09e14edf13ddccb1e2f5d1654845ccc1ac4b424bd51d74c5f9bd1fb3cc";
const T3 = "aa".repeat(32);

// E1（テストネット）で get_unspent_txouts が返した項目の形
const item = (txid: string, extra: Record<string, unknown> = {}) => ({
  value: 10000000, confirmations: 17, vout: 1, coinbase: 0, height: 2975200, amount: 0.1, txid, ...extra,
});

describe("normalizeUtxos（実物の形）", () => {
  it("配列・value と amount が一致", () => {
    expect(normalizeUtxos([item(T1), item(T2, { value: 199977275, amount: 1.99977275 })])).toEqual([
      { txid: T1, vout: 1, value: 10000000 },
      { txid: T2, vout: 1, value: 199977275 },
    ]);
  });
  it("成熟していない coinbase は除く（承認が 100 未満）", () => {
    const raw = [
      item(T1),
      item(T2, { coinbase: 1, confirmations: 5, value: 5000000000, amount: 50 }),
      item(T3, { coinbase: 1, confirmations: COINBASE_MATURITY, value: 5000000000, amount: 50 }),
    ];
    expect(normalizeUtxos(raw).map((u) => u.txid)).toEqual([T1, T3]);
  });
});

describe("isImmatureCoinbase", () => {
  it("coinbase の印と承認数で判定", () => {
    expect(isImmatureCoinbase({ coinbase: 0, confirmations: 0 })).toBe(false);
    expect(isImmatureCoinbase({ confirmations: 0 })).toBe(false);           // 印が無ければ通常の出力
    expect(isImmatureCoinbase({ coinbase: 1, confirmations: 99 })).toBe(true);
    expect(isImmatureCoinbase({ coinbase: true, confirmations: 5 })).toBe(true);
    expect(isImmatureCoinbase({ coinbase: 1, confirmations: 100 })).toBe(false);
    expect(isImmatureCoinbase({ coinbase: 1 })).toBe(true);                  // 承認数が読めなければ除く
    expect(isImmatureCoinbase({ coinbase: 1, confirmations: "120" })).toBe(true);
  });
});
