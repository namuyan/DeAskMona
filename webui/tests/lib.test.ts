import { describe, expect, it } from "vitest";
import type { FeeInfo } from "@/api/types";
import { looksLikeP2pkh, shortAddress } from "@/lib/address";
import { describeCongestion, formatFeeRate } from "@/lib/fee";
import { formatMona, formatMonaGrouped, monaNumberToWat, parseMona } from "@/lib/money";
import { classifyNodeRejection, isNodeRejection } from "@/lib/node-errors";
import { byteLength, charCount, hasForbiddenControl, isWellFormed, normalizeNewlines } from "@/lib/text";
import { blocksToMinutes, formatBlockTime, formatRelative } from "@/lib/time";
import { computeTxid, decodeTxInputs } from "@/lib/tx";

describe("money", () => {
  it("wat → MONA（末尾の0を省く）", () => {
    expect(formatMona(78_000)).toBe("0.00078");
    expect(formatMona(100_000_000)).toBe("1");
    expect(formatMona(123_456_789)).toBe("1.23456789");
    expect(formatMona(0)).toBe("0");
    expect(formatMona(-1)).toBe("-0.00000001");
    expect(formatMonaGrouped(123_456_700_000_000)).toBe("1,234,567");
  });
  it("安全な整数でなければ例外", () => {
    expect(() => formatMona(0.5)).toThrow();
  });
  it("MONA → wat（浮動小数点を通さない）", () => {
    expect(parseMona("0.00078")).toBe(78_000);
    expect(parseMona("0.1")).toBe(10_000_000);
    expect(parseMona(".5")).toBe(50_000_000);
    expect(parseMona("1.")).toBe(100_000_000);
    expect(parseMona(" 2 ")).toBe(200_000_000);
    expect(parseMona("０．００１")).toBe(100_000);
    expect(parseMona("0.123456789")).toBeNull();   // 9桁
    expect(parseMona("1e-3")).toBeNull();
    expect(parseMona("-1")).toBeNull();
    expect(parseMona("")).toBeNull();
    expect(parseMona(".")).toBeNull();
    expect(parseMona("99999999999")).toBeNull();   // 安全な整数を超える
  });
  it("Mpurse の数値の MONA", () => {
    expect(monaNumberToWat(0.1 + 0.2)).toBe(30_000_000);
    expect(monaNumberToWat(0.00078)).toBe(78_000);
    expect(monaNumberToWat(1e-8)).toBe(1);
    expect(monaNumberToWat(-1)).toBeNull();
    expect(monaNumberToWat(Number.NaN)).toBeNull();
  });
});

describe("text", () => {
  it("文字数はコードポイント数、バイト数は UTF-8", () => {
    expect(charCount("あ😀a")).toBe(3);
    expect("😀".length).toBe(2);
    expect(byteLength("あ😀a")).toBe(8);
  });
  it("制御文字（改行以外）", () => {
    expect(hasForbiddenControl("a\nb")).toBe(false);
    expect(hasForbiddenControl("a\tb")).toBe(true);
    expect(hasForbiddenControl("a\rb")).toBe(true);
    expect(hasForbiddenControl("\u007f")).toBe(true);
  });
  it("単独のサロゲート", () => {
    expect(isWellFormed("😀")).toBe(true);
    expect(isWellFormed("\uD83D")).toBe(false);
    expect(isWellFormed("a\uDE00")).toBe(false);
  });
  it("改行コード", () => {
    expect(normalizeNewlines("a\r\nb\rc\n")).toBe("a\nb\nc\n");
  });
});

describe("time", () => {
  it("日本時間で表示", () => {
    expect(formatBlockTime(0)).toBe("1970/01/01 09:00");
    expect(formatBlockTime(1_762_564_500)).toBe("2025/11/08 10:15");
  });
  it("相対表示", () => {
    const now = 1_000_000 * 1000;
    expect(formatRelative(1_000_000 + 30, now)).toBe("たった今");   // 未来にずれたブロック時刻
    expect(formatRelative(1_000_000 - 59, now)).toBe("たった今");
    expect(formatRelative(1_000_000 - 120, now)).toBe("2分前");
    expect(formatRelative(1_000_000 - 7200, now)).toBe("2時間前");
    expect(formatRelative(1_000_000 - 86400 * 3, now)).toBe("3日前");
  });
  it("ブロック数から分", () => {
    expect(blocksToMinutes(5)).toBe(8);
    expect(blocksToMinutes(-1)).toBe(0);
  });
});

describe("address", () => {
  it("短縮表示", () => {
    expect(shortAddress("mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA")).toBe("mpdrHN…LeYA");
  });
  it("P2PKH の簡易判定", () => {
    expect(looksLikeP2pkh("mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA", "test")).toBe(true);
    expect(looksLikeP2pkh("n4Voo2UWEgt4CRspg2J2pAhkC1YHY7hfiA", "test")).toBe(true);
    expect(looksLikeP2pkh("mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA", "main")).toBe(false);
    expect(looksLikeP2pkh("MLE2xGTq4qhZfTj1Ao6ma8YSsyyNjuDEPx", "main")).toBe(true);
    expect(looksLikeP2pkh("PHCEsP6od3WJ8K2WKWEDBYKhH95pc9kiZN", "main")).toBe(false);  // P2SH
    expect(looksLikeP2pkh("mona1qxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "main")).toBe(false);
  });
});

describe("node-errors", () => {
  it("分類", () => {
    expect(isNodeRejection("ノードが拒否しました: bad-txns-inputs-missingorspent")).toBe(true);
    expect(isNodeRejection("残高が足りません")).toBe(false);
    expect(classifyNodeRejection("ノードが拒否しました: bad-txns-inputs-missingorspent")).toBe("stale_inputs");
    expect(classifyNodeRejection("ノードが拒否しました: Missing inputs")).toBe("stale_inputs");
    expect(classifyNodeRejection("ノードが拒否しました: txn-mempool-conflict")).toBe("stale_inputs");
    expect(classifyNodeRejection("ノードが拒否しました: txn-already-in-mempool")).toBe("already_sent");
    expect(classifyNodeRejection("ノードが拒否しました: Transaction already in block chain")).toBe("already_sent");
    expect(classifyNodeRejection("ノードが拒否しました: min relay fee not met")).toBe("other");
  });
});

describe("tx", () => {
  // Python で作ったレガシー形式の Tx（入力2つ、OP_RETURN 出力1つ）
  const TX =
    "010000000211111111111111111111111111111111111111111111111111111111111111aa000000001900000000000000000000000000000000000000000000000000ffffffff22222222222222222222222222222222222222222222222222222222222222bb2c01000000ffffffff01a086010000000000036a010000000000";
  it("入力の outpoint（txid は表示順）", () => {
    expect(decodeTxInputs(TX)).toEqual([
      { txid: "aa11111111111111111111111111111111111111111111111111111111111111", vout: 0 },
      { txid: "bb22222222222222222222222222222222222222222222222222222222222222", vout: 300 },
    ]);
  });
  it("壊れた Tx は例外", () => {
    expect(() => decodeTxInputs(TX.slice(0, 40))).toThrow();
    expect(() => decodeTxInputs("zz")).toThrow();
  });
  it("txid（Python の hashlib と一致）", async () => {
    expect(await computeTxid(TX)).toBe("47a49c72269e9c8b17b677f5fc61cf53f1f5c7ceef557a6c9eda2c299766cad2");
  });
});

describe("fee", () => {
  it("wat/kB → MONA/kB（小数点以下3桁、末尾の0は付けない）", () => {
    expect(formatFeeRate(1_000_000)).toBe("0.01");
    expect(formatFeeRate(1_100_000)).toBe("0.011");
    expect(formatFeeRate(1_210_000)).toBe("0.012");
    expect(formatFeeRate(1_464_100)).toBe("0.015");      // 四捨五入
    expect(formatFeeRate(10_000_000)).toBe("0.1");
    expect(formatFeeRate(100_000_000)).toBe("1");
    expect(formatFeeRate(123_456_789)).toBe("1.235");
    expect(() => formatFeeRate(-1)).toThrow(RangeError);
  });
  const base: FeeInfo = {
    fee_by_kb: 1_000_000, next_fee_by_kb: 1_000_000, next_fee_fixed: false, next_fee_from: 2010,
    next_fee_in: 9, epoch_end: 1960, epoch_used_vsize: 0, up_vbytes: 600_000, down_vbytes: 300_000,
    max_fee_by_kb: 100_000_000,
  };
  it("混雑度：境界は手数料率の決定と同じ（Y 未満は青、X 超は赤、その間は黄）", () => {
    expect(describeCongestion(base)).toEqual({ level: "low", percent: 0 });
    expect(describeCongestion({ ...base, epoch_used_vsize: 299_999 }).level).toBe("low");
    expect(describeCongestion({ ...base, epoch_used_vsize: 300_000 })).toEqual({ level: "mid", percent: 50 });
    expect(describeCongestion({ ...base, epoch_used_vsize: 600_000 })).toEqual({ level: "mid", percent: 100 });
    expect(describeCongestion({ ...base, epoch_used_vsize: 600_001 })).toEqual({ level: "high", percent: 100 });
    expect(describeCongestion({ ...base, epoch_used_vsize: 1_500_000 }).percent).toBe(250);
  });
});
