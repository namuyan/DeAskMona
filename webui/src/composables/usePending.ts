// 未承認の予告（/pending、WEB_API.md 4.9）。アプリ全体で1つの結果を共有する。
// * 使っているページ（スレッド一覧・スレッド閲覧）がある間だけ読む。ページを開いたときにすぐ1回
//   （ページ側の確定データの読み込みと同時に走る）
// * 以後は /info のポーリングで pending_rev か blockhash が変わったときだけ読み直す
// * 失敗したら予告を出さない（予告は無くても困らない。次の変化でまた読む）

import { computed, effectScope, onBeforeUnmount, onMounted, shallowRef, watch } from "vue";
import { ApiFailure, api } from "@/api/client";
import type { PendingResponse } from "@/api/types";
import { pendingChanged } from "@/lib/pending";
import { mergeAuthors } from "./useAuthors";
import { useInfo } from "./useInfo";

const pending = shallowRef<PendingResponse | null>(null);
let users = 0;
let watching = false;

async function refresh(): Promise<void> {
  try {
    const r = await api.getPending();
    mergeAuthors(r.authors);
    pending.value = r;
  } catch (e) {
    if (!(e instanceof ApiFailure)) throw e;
    pending.value = null;
  }
}

function watchInfo(): void {
  if (watching) return;
  watching = true;
  const { info } = useInfo();
  // ページの外（切り離したスコープ）で監視する。ページの中で watch すると、そのページを閉じたときに止まるため
  effectScope(true).run(() => watch(
    () => ({ rev: info.value?.pending_rev ?? null, blockhash: info.value?.blockhash ?? null }),
    (now, before) => {
      if (users > 0 && pendingChanged(now, before)) void refresh();
    },
  ));
}

export function usePending() {
  watchInfo();
  onMounted(() => {
    users += 1;
    void refresh();
  });
  onBeforeUnmount(() => {
    users -= 1;
  });
  return { pending: computed(() => pending.value) };
}
