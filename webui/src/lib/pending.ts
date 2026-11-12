// 未承認の予告（/pending、WEB_API.md 4.9）の扱い（Vue に依存しない部分）
// * 予告は確定データとは別のリクエストなので、ブロックをまたぐと同じ Tx が両方に出ることがある。
//   確定データにある txid は予告から除く（レス）
// * スレッドの一覧（ThreadSummary）には txid が無いので、スレッドの予告は除けない。
//   /pending 自体が取り込み済みの Tx を除いているので、重なるのは次の読み直しまでの短い間だけ

import type { PendingPost, PendingResponse, PendingThread, Post } from "@/api/types";

/** スレッド一覧に出す未承認のスレッド。新しいものを上に */
export function pendingThreads(p: PendingResponse | null): PendingThread[] {
  if (p === null || !p.available) return [];
  return [...p.threads].sort((a, b) => b.first_seen - a.first_seen || (a.txid < b.txid ? -1 : 1));
}

/** スレッド閲覧の末尾に出す未承認のレス。このスレッドのもので、読み込み済みのレスに無いもの。古いものを上に */
export function pendingPostsOf(p: PendingResponse | null, threadId: number, loaded: readonly Post[]): PendingPost[] {
  if (p === null || !p.available) return [];
  const confirmed = new Set(loaded.map((x) => x.txid));
  return p.posts
    .filter((x) => x.thread_id === threadId && !confirmed.has(x.txid))
    .sort((a, b) => a.first_seen - b.first_seen || (a.txid < b.txid ? -1 : 1));
}

/** /pending を読み直すべきか（/info の pending_rev か blockhash が変わった）。最初の値では読み直さない */
export function pendingChanged(
  now: { rev: number | null; blockhash: string | null },
  before: { rev: number | null; blockhash: string | null },
): boolean {
  if (now.rev === null || before.rev === null) return false;
  return now.rev !== before.rev || now.blockhash !== before.blockhash;
}
