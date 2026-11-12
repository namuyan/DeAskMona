// /info のポーリング（WEBUI_private.md 8章）。アプリ全体で1つだけ動かす。
// * 20秒ごと。タブが隠れている間は止め、戻ったらすぐ1回
// * 新しいブロック（blockhash が変わった＝reorg も含む）は、各ページが blockhash を watch して知る
// * 未承認の予告（/pending）の変化は pending_rev で知る（usePending）。予告を早めに出すため、
//   ブロック間隔（約90秒）より短くしている。/info はサーバーで RPC を待たないので軽い

import { computed, shallowRef } from "vue";
import { ApiFailure, api } from "@/api/client";
import type { InfoResponse } from "@/api/types";

export const POLL_INTERVAL_MS = 20_000;

const info = shallowRef<InfoResponse | null>(null);
const failed = shallowRef(false);
let started = false;

async function refresh(): Promise<void> {
  try {
    info.value = await api.getInfo();
    failed.value = false;
  } catch (e) {
    if (!(e instanceof ApiFailure)) throw e;
    failed.value = true;
  }
}

function start(): void {
  if (started) return;
  started = true;
  void refresh();
  setInterval(() => {
    if (!document.hidden) void refresh();
  }, POLL_INTERVAL_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void refresh();
  });
}

export function useInfo() {
  start();
  return { info: computed(() => info.value), failed: computed(() => failed.value), refresh };
}
