// ページの読み込み。失敗したらエラー表示用の情報を出し、一時的な問題なら自動で再試行する
// （30秒から倍々で最大5回。WEBUI_private.md 5.2）。
// load は結果を自分でページの状態に入れる。ページを離れた後の結果は捨てる。

import { onBeforeUnmount, ref, shallowRef } from "vue";
import { describeReadError, RETRY_DELAYS_MS, type ReadErrorView } from "@/lib/errors";

export function useLoader(load: () => Promise<void>, notFoundText: string) {
  const loading = ref(false);
  const error = shallowRef<ReadErrorView | null>(null);
  const retryInSec = ref<number | null>(null);
  let attempt = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let alive = true;

  onBeforeUnmount(() => {
    alive = false;
    clearTimeout(timer);
  });

  async function run(): Promise<void> {
    clearTimeout(timer);
    retryInSec.value = null;
    loading.value = true;
    try {
      await load();
      if (!alive) return;
      error.value = null;
      attempt = 0;
    } catch (e) {
      if (!alive) return;
      const view = describeReadError(e, notFoundText);
      error.value = view;
      const delay = RETRY_DELAYS_MS[attempt];
      if (view.retryable && delay !== undefined) {
        attempt++;
        retryInSec.value = delay / 1000;
        timer = setTimeout(() => void run(), delay);
      }
    } finally {
      if (alive) loading.value = false;
    }
  }

  /** 利用者が「再試行」を押したとき（自動再試行の回数は数え直す） */
  function retryNow(): void {
    attempt = 0;
    void run();
  }

  return { loading, error, retryInSec, run, retryNow };
}
