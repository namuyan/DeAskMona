<script setup lang="ts">
import { computed } from "vue";
import { RouterView, useRoute } from "vue-router";
import AppHeader from "./components/AppHeader.vue";
import { useFlash } from "./composables/useFlash";
import { useThreadCreateWatch } from "./composables/useThreadCreateWatch";

// パスかクエリが変わったら、ページを作り直す（ページは作られたときに1回だけ読み込む）。
// ハッシュ（#s-<stxid>）だけの変化では作り直さない
const route = useRoute();
const routeKey = computed(() => route.path + JSON.stringify(route.query));
const { flash, clear } = useFlash();
// 自分が送ったスレッド作成の結果（作成された・同じブロックの上限で無効になった）を知らせる
useThreadCreateWatch();
</script>

<template>
  <AppHeader />
  <main class="app-main">
    <div v-if="flash !== null" class="flash" :class="flash.level" role="status">
      <span>{{ flash.text }}</span>
      <button type="button" class="flash-close" aria-label="閉じる" @click="clear">×</button>
    </div>
    <RouterView :key="routeKey" />
  </main>
</template>

<style>
:root {
  --bg: #fafaf7;
  --bg-raised: #ffffff;
  --fg: #222222;
  --muted: #6b6b6b;
  --line: #dddddd;
  --accent: #1f6feb;
  --highlight: #fff3c4;
  --tip: #b4690e;
  --sent: #6b4fbb;
  --warn: #b35900;
  --error: #c62828;
  --testnet: #8a5a00;
  --fee-low: #1f6feb;     /* 混雑度：下がる（青） */
  --fee-mid: #b8860b;     /* 据え置き（黄） */
  --fee-high: #c62828;    /* 上がる（赤） */
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #17181a;
    --bg-raised: #222326;
    --fg: #e6e6e6;
    --muted: #9a9a9a;
    --line: #333333;
    --accent: #58a6ff;
    --highlight: #3d3517;
    --tip: #e3a54a;
    --sent: #b39dfa;
    --warn: #f0a050;
    --error: #ff6b6b;
    --fee-low: #58a6ff;
    --fee-mid: #f2c94c;
    --fee-high: #ff6b6b;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--fg);
  font-family: system-ui, -apple-system, "Hiragino Sans", "Noto Sans JP", sans-serif;
  line-height: 1.6;
}
a { color: var(--accent); }
button { font: inherit; }
.flash {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  padding: 8px 12px;
  border: 1px solid var(--accent);
  border-radius: 6px;
}
.flash.warn { border-color: var(--warn); }
.flash-close { all: unset; cursor: pointer; padding: 0 4px; }
.app-main {
  max-width: 860px;
  margin: 0 auto;
  padding: 16px;
}
</style>
