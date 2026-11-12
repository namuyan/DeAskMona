// アプリのストレージ（storage/app-storage.ts）。キーの prefix に magic を使うので、/info を読めるまでは null。

import { computed, type ComputedRef } from "vue";
import { createAppStorage, type AppStorage } from "@/storage/app-storage";
import { useInfo } from "./useInfo";

const byMagic = new Map<string, AppStorage>();

function storageFor(magic: string): AppStorage {
  let s = byMagic.get(magic);
  if (s === undefined) {
    s = createAppStorage(magic);
    byMagic.set(magic, s);
  }
  return s;
}

export function useAppStorage(): ComputedRef<AppStorage | null> {
  const { info } = useInfo();
  return computed(() => (info.value === null ? null : storageFor(info.value.magic)));
}

/** /info をまだ読めていなければ1回読んでから返す。読めなければ null */
export async function ensureAppStorage(): Promise<AppStorage | null> {
  const { info, refresh } = useInfo();
  if (info.value === null) await refresh();
  return info.value === null ? null : storageFor(info.value.magic);
}
