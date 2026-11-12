// broadcast の失敗の分類（WEBUI_private.md 5.3）。
// WebAPI はノードの拒否を「400 ノードが拒否しました: <理由>」で返す。理由の文字列で分ける。

export type BroadcastRejection =
  | "stale_inputs"     // 入力が使用済み・見つからない → UTXO を取り直して組み直し、再署名
  | "already_sent"     // 同じ Tx が既にある → 成功として扱う
  | "other";           // 手数料・dust・スクリプトなど → そのまま表示

export const NODE_REJECT_PREFIX = "ノードが拒否しました";

const STALE = ["missingorspent", "missing inputs", "missing-inputs", "txn-mempool-conflict"];
const ALREADY = ["already in block chain", "txn-already-in-mempool", "txn-already-known", "already have transaction"];

export function isNodeRejection(detail: string): boolean {
  return detail.startsWith(NODE_REJECT_PREFIX);
}

export function classifyNodeRejection(detail: string): BroadcastRejection {
  const s = detail.toLowerCase();
  if (ALREADY.some((k) => s.includes(k))) return "already_sent";
  if (STALE.some((k) => s.includes(k))) return "stale_inputs";
  return "other";
}
