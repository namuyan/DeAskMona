// 自分が送ったスレッド作成の結果を確かめる（WEB_API.md 4.8）。App.vue で1回だけ使う。
// 起動時と新しいブロックのたびに、記録してある未承認のスレッド作成ごとに /tx/{txid}/thread を呼ぶ。
// 結果が出たら（作成された・上限で無効になった など）お知らせを出し、記録を消す。

import { ApiFailure, api } from "@/api/client";
import type { ThreadCreateStatus } from "@/api/types";
import { pendingThreadCreates, threadCreateOutcome } from "@/lib/thread-create-watch";
import { ensureAppStorage } from "./useAppStorage";
import { useBlockChange } from "./useBlockChange";
import { setFlash } from "./useFlash";

let checking = false;

async function check(): Promise<void> {
  if (checking) return;
  checking = true;
  try {
    const st = await ensureAppStorage();
    if (st === null) return;
    for (const p of pendingThreadCreates(st.pending.list())) {
      let s: ThreadCreateStatus;
      try {
        s = await api.getThreadCreateStatus(p.txid);
      } catch (e) {
        if (!(e instanceof ApiFailure)) throw e;
        if (e.status === 404 || e.status === 422) st.pending.remove(p.txid);   // スレッド作成の Tx ではない
        continue;                                                              // 一時的な失敗は次のブロックで
      }
      const r = threadCreateOutcome(p, s, Date.now());
      if (r.remove) st.pending.remove(p.txid);
      if (r.notice !== null) setFlash(r.notice.text, r.notice.level);
    }
  } finally {
    checking = false;
  }
}

export function useThreadCreateWatch(): void {
  void check();
  useBlockChange(() => void check());
}
