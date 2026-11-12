// 画面の上に一度だけ出すお知らせ（「送信しました」など）。閉じるか、次のページ移動の後のページ移動で消える。

import { ref } from "vue";

export interface Flash {
  text: string;
  level: "info" | "warn";
}

const flash = ref<Flash | null>(null);
let survivesNavigations = 0;

export function setFlash(text: string, level: Flash["level"] = "info"): void {
  flash.value = { text, level };
  survivesNavigations = 1;      // 直後の画面移動（/sign → 戻り先）では消さない
}

/** router.afterEach から呼ぶ */
export function onNavigated(): void {
  if (survivesNavigations > 0) survivesNavigations--;
  else flash.value = null;
}

export function useFlash() {
  return { flash, clear: () => (flash.value = null) };
}
