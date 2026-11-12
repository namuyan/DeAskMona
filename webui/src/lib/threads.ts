// スレッド一覧の扱い（Vue に依存しない部分）

import type { ThreadSummary } from "@/api/types";

/**
 * 次のページを末尾に足す。ページを読む間に書き込みがあると、同じスレッドが前のページと次のページの両方に
 * 出ることがある（last_pos が変わって並びが動くため）。その場合は先に出ていた方を残す。
 */
export function mergeThreads(current: readonly ThreadSummary[], page: readonly ThreadSummary[]): ThreadSummary[] {
  const seen = new Set(current.map((t) => t.thread_id));
  return [...current, ...page.filter((t) => !seen.has(t.thread_id))];
}

/** 先頭ページの内容が変わったかを比べるための文字列（新着の表示に使う） */
export function headSignature(threads: readonly ThreadSummary[]): string {
  return threads.map((t) => `${t.thread_id}:${t.last_pos}:${t.post_count}:${t.tip_total}`).join(",");
}
