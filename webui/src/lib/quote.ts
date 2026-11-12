// 引用アンカー（>>stxid）の解決。
// 1. 読み込み済みのポストから stxid が一致する最古のものを探す
// 2. 無ければ GET /thread/{id}/post/{stxid}。結果（見つからない＝404 も）をキャッシュする
//
// 読み込み済みの範囲に一致があればそれを使う。読み込んでいない、さらに古いポストに同じ stxid がある可能性は
// 4バイトの一致なので無視できる（表示の誤りで済み、投げ銭などの判定には使わない）。

import type { Post } from "@/api/types";
import { oldestByStxid } from "./posts";

export type QuoteResult = { kind: "found"; post: Post } | { kind: "missing" };

/** ポップアップの表示状態 */
export type QuotePopupState = QuoteResult | { kind: "loading" } | { kind: "error"; message: string };

/** 見つからなければ null、それ以外の失敗は例外 */
export type FetchPost = (stxid: string) => Promise<Post | null>;

export class QuoteResolver {
  private readonly cache = new Map<string, Promise<QuoteResult>>();

  constructor(private readonly fetchPost: FetchPost) {}

  resolve(stxid: string, loaded: readonly Post[]): Promise<QuoteResult> {
    const local = oldestByStxid(loaded, stxid);
    if (local !== undefined) return Promise.resolve({ kind: "found", post: local });
    const cached = this.cache.get(stxid);
    if (cached !== undefined) return cached;
    const p: Promise<QuoteResult> = this.fetchPost(stxid).then((post) =>
      post === null ? { kind: "missing" } : { kind: "found", post });
    // 失敗（ネットワークなど）はキャッシュしない
    p.catch(() => {
      if (this.cache.get(stxid) === p) this.cache.delete(stxid);
    });
    this.cache.set(stxid, p);
    return p;
  }

  /** 新しいブロックが来たら呼ぶ。「見つからない」は、後から同じ stxid のレスが現れ得るので忘れる */
  forgetMissing(): void {
    for (const [stxid, p] of this.cache) {
      p.then((r) => {
        if (r.kind === "missing" && this.cache.get(stxid) === p) this.cache.delete(stxid);
      }, () => undefined);
    }
  }
}
