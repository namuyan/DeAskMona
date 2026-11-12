// 読み取り画面のエラー表示（WEBUI_private.md 5.2）

import { ApiFailure, describeFailure } from "@/api/client";

export interface ReadErrorView {
  title: string;
  detail?: string;
  /** サーバーやネットワークの一時的な問題で、自動で再試行してよい */
  retryable: boolean;
  notFound: boolean;
}

/** 自動再試行の間隔（30秒から倍々、最大5回） */
export const RETRY_DELAYS_MS: readonly number[] = [30_000, 60_000, 120_000, 240_000, 480_000];

export function describeReadError(e: unknown, notFound: string): ReadErrorView {
  if (e instanceof ApiFailure) {
    const info = e.info;
    if (info.kind === "http" && info.status === 404) {
      return { title: notFound, retryable: false, notFound: true };
    }
    if (info.kind === "http" && info.status === 422) {
      // パスの値（アドレス・stxid など）が不正。サーバーの文言（日本語）があれば添える
      return {
        title: "URL が正しくありません",
        detail: info.fields === undefined ? info.message : undefined,
        retryable: false,
        notFound: false,
      };
    }
    if (e.isUnavailable) {
      return { title: "サーバーが同期中か停止中です", detail: describeFailure(info), retryable: true, notFound: false };
    }
    return { title: e.message, retryable: false, notFound: false };
  }
  return {
    title: "表示中にエラーが起きました",
    detail: e instanceof Error ? e.message : undefined,
    retryable: true,
    notFound: false,
  };
}
