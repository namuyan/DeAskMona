// 自分が送ったスレッド作成（THREAD_CREATE）の結果の扱い（Vue に依存しない部分）。WEB_API.md 4.8
// 1ブロックで有効な THREAD_CREATE は64件まで（REFERENCE.md 第4章）。それを超えた分は無効になるので、
// 送った本人に結果を知らせる。

import type { ThreadCreateStatus } from "@/api/types";
import type { PendingTx } from "@/storage/app-storage";

/** ノードに Tx が見つからない（unknown）状態がこれだけ続いたら、あきらめて知らせる */
export const UNKNOWN_GIVE_UP_MS = 60 * 60 * 1000;

export interface ThreadCreateNotice {
  text: string;
  level: "info" | "warn";
}

/** 結果を見る対象（自分の未承認のスレッド作成） */
export function pendingThreadCreates(list: readonly PendingTx[]): PendingTx[] {
  return list.filter((p) => p.kind === "thread_create");
}

/**
 * 結果に応じたお知らせと、記録を消すかどうか。まだ結果が出ていなければ notice は null、remove は false
 * （pending、または unknown になってから UNKNOWN_GIVE_UP_MS 経っていない）
 */
export function threadCreateOutcome(
  p: PendingTx, s: ThreadCreateStatus, now: number,
): { notice: ThreadCreateNotice | null; remove: boolean } {
  const title = `スレッド『${p.preview}』`;
  switch (s.status) {
    case "created":
      return { notice: { text: `${title}を作成しました。スレッド一覧に表示されます`, level: "info" }, remove: true };
    case "block_full":
      return {
        notice: {
          text: `${title}は、同じブロックで先に作成されたスレッドが上限（64件）に達していたため、無効になりました。` +
            "お手数ですが、もう一度作成してください",
          level: "warn",
        },
        remove: true,
      };
    case "invalid":
      return {
        notice: { text: `${title}の作成は無効になりました（ブロックに取り込まれましたが、スレッドになりませんでした）`, level: "warn" },
        remove: true,
      };
    case "unknown":
      if (now - p.createdAt < UNKNOWN_GIVE_UP_MS) return { notice: null, remove: false };
      return {
        notice: {
          text: `${title}の作成の Tx がノードに見つかりません。取り込まれなかった可能性があります。一覧に無ければ、もう一度作成してください`,
          level: "warn",
        },
        remove: true,
      };
    case "pending":
      return { notice: null, remove: false };
  }
}
