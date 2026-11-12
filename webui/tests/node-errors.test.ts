// node-errors：テストネットの monacoind が実際に返した文言（層D の D3、test_d/d3_rejections_gen01.json）で分類を確かめる
import { describe, expect, it } from "vitest";
import { classifyNodeRejection, isNodeRejection, NODE_REJECT_PREFIX } from "@/lib/node-errors";
 
// WebAPI の detail は「ノードが拒否しました: <ノードの理由>」
const detail = (reason: string) => `${NODE_REJECT_PREFIX}: ${reason}`;
 
describe("node-errors（D3 で記録した文言）", () => {
  it("r2 mempool にある Tx と同じ入力の別の Tx → 組み直し", () => {
    expect(classifyNodeRejection(detail("txn-mempool-conflict"))).toBe("stale_inputs");
  });
  it("r5 入力を別の承認済み Tx に使われた → 組み直し", () => {
    expect(classifyNodeRejection(detail("bad-txns-inputs-missingorspent"))).toBe("stale_inputs");
  });
  it("r3 承認済みの同じ Tx（出力が残っている）→ 成功として扱う", () => {
    expect(classifyNodeRejection(detail("Transaction already in block chain"))).toBe("already_sent");
  });
  it("r6 手数料不足 → そのまま表示", () => {
    expect(classifyNodeRejection(detail("min relay fee not met, 100 < 244"))).toBe("other");
  });
  it("WebAPI のプレフィックスで判定する", () => {
    for (const r of ["txn-mempool-conflict", "bad-txns-inputs-missingorspent", "min relay fee not met, 100 < 244"]) {
      expect(isNodeRejection(detail(r))).toBe(true);
    }
    expect(isNodeRejection("ノードに接続できません")).toBe(false);     // r7 は 503（拒否ではない）
    expect(isNodeRejection("Tx を解析できません")).toBe(false);         // WebAPI の検査で弾いたもの
  });
});
 