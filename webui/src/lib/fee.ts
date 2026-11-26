// 手数料率（REFERENCE.md 1.1）の表示：現在の値と混雑度（/info の fee）

import type { FeeInfo } from "@/api/types";

/** 0.001 MONA/kB の wat（表示の最小単位） */
const WAT_PER_MILLI_MONA = 100_000;

/**
 * wat/kB → MONA/kB の文字列。小数点以下3桁に四捨五入し、末尾の0は付けない。
 * 1,000,000 → "0.01"、1,100,000 → "0.011"、1,464,100 → "0.015"、100,000,000 → "1"
 */
export function formatFeeRate(feeByKb: number): string {
  if (!Number.isSafeInteger(feeByKb) || feeByKb < 0) throw new RangeError(`fee_by_kb が不正です: ${feeByKb}`);
  const milli = Math.round(feeByKb / WAT_PER_MILLI_MONA);
  const int = Math.floor(milli / 1000);
  const frac = (milli % 1000).toString().padStart(3, "0").replace(/0+$/, "");
  return frac === "" ? int.toString() : `${int}.${frac}`;
}

/** 混雑度の段階。low：down_vbytes 未満（下がる）、mid：その間（据え置き）、high：up_vbytes 超（上がる） */
export type CongestionLevel = "low" | "mid" | "high";

export interface Congestion {
  level: CongestionLevel;
  /** epoch_used_vsize ÷ up_vbytes の百分率（整数に切り捨て。100 を超えることもある） */
  percent: number;
}

/** 現在の窓の使用量から混雑度を求める。段階の境界は手数料率の決定（仕様 1.1）と同じ */
export function describeCongestion(fee: FeeInfo): Congestion {
  const used = fee.epoch_used_vsize;
  const level: CongestionLevel = used > fee.up_vbytes ? "high" : used < fee.down_vbytes ? "low" : "mid";
  const percent = fee.up_vbytes > 0 ? Math.floor((used * 100) / fee.up_vbytes) : 0;
  return { level, percent };
}
