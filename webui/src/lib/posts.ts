// スレッド閲覧のポストの扱い（Vue に依存しない部分）。
// 読み込み済みのポストは「ある位置から最新まで連続した範囲」として持つ（途中に穴を作らない）。

import type { Post } from "@/api/types";

/** pos で重複を除き、昇順に並べる（同じ pos は incoming を優先） */
export function mergePosts(current: readonly Post[], incoming: readonly Post[]): Post[] {
  const byPos = new Map<number, Post>();
  for (const p of current) byPos.set(p.pos, p);
  for (const p of incoming) byPos.set(p.pos, p);
  return [...byPos.values()].sort((a, b) => a.pos - b.pos);
}

/** これより古いポストがまだある（先頭のレス番号が 1 でない） */
export function hasOlder(posts: readonly Post[]): boolean {
  const first = posts[0];
  return first !== undefined && first.no > 1;
}

/** stxid が一致する最古のポスト（REFERENCE.md 9章）。読み込み済みの範囲から探す */
export function oldestByStxid(posts: readonly Post[], stxid: string): Post | undefined {
  let best: Post | undefined;
  for (const p of posts) if (p.stxid === stxid && (best === undefined || p.pos < best.pos)) best = p;
  return best;
}

/**
 * 読み込み済みの範囲で、stxid が同じ別のポスト（pos が違うもの）の件数。
 * 引用は最古のレスに解決される（REFERENCE.md 9章）ので、1以上なら、引用した人が意図したレスとは
 * 違うかもしれない（stxid を先回りされた場合など。REFERENCE.md 13章5）
 */
export function otherPostsWithStxid(posts: readonly Post[], stxid: string, pos: number): number {
  let n = 0;
  for (const p of posts) if (p.stxid === stxid && p.pos !== pos) n++;
  return n;
}

/** stxid ごとの最古のポストの pos。要素の id（s-<stxid>）は、この pos のポストにだけ付ける */
export function anchorOwners(posts: readonly Post[]): Map<string, number> {
  const out = new Map<string, number>();
  for (const p of posts) {
    const cur = out.get(p.stxid);
    if (cur === undefined || p.pos < cur) out.set(p.stxid, p.pos);
  }
  return out;
}

/**
 * target まで遡って読み込むときの limit。読み込み済みの先頭より古ければ「先頭のレス番号 − target のレス番号」
 * （target を含めて、先頭の直前までの件数）。読み込み済み・それより新しいなら null。
 * 1スレッドは最大1000件なので、API の limit の上限（1000）に収まる。
 */
export function olderLimitToReach(posts: readonly Post[], target: Post): number | null {
  const first = posts[0];
  if (first === undefined || target.pos >= first.pos) return null;
  return Math.max(1, first.no - target.no);
}

/** 書き込みが有効になるまでのブロック数（Tx が入るのは最新の高さ + 1 以降） */
export function blocksUntilPostable(postableHeight: number, height: number): number {
  return Math.max(0, postableHeight - (height + 1));
}
