// 新しいブロック（blockhash の変化。reorg も含む）が来たら cb を呼ぶ。最初の読み込みでは呼ばない。

import { watch } from "vue";
import { useInfo } from "./useInfo";

export function useBlockChange(cb: () => void): void {
  const { info } = useInfo();
  watch(
    () => info.value?.blockhash ?? null,
    (now, before) => {
      if (now !== null && before !== null && now !== before) cb();
    },
  );
}
