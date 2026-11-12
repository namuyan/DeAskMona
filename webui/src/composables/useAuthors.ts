// 投稿者の name と色のキャッシュ（アプリ全体で共有）。
// API の応答ごとの authors を合流させる。同じアドレスは新しい応答で上書き（名前の変更を反映するため）。

import { shallowReactive } from "vue";
import type { AuthorInfo, AuthorMap } from "@/api/types";

const authors = shallowReactive(new Map<string, AuthorInfo>());

export function mergeAuthors(map: AuthorMap): void {
  for (const [address, a] of Object.entries(map)) authors.set(address, a);
}

export function useAuthors() {
  return {
    get: (address: string): AuthorInfo | undefined => authors.get(address),
    merge: mergeAuthors,
  };
}
