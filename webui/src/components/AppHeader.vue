<script setup lang="ts">
// ヘッダー：サイト名・ネットワーク・サーバーの状態・Mpurse・設定（WEBUI_private.md 4.1）
import { computed } from "vue";
import { RouterLink } from "vue-router";
import { useInfo } from "@/composables/useInfo";
import { SITE_NAME } from "@/composables/useTitle";
import { describeSync } from "@/lib/sync";
import MpurseStatus from "./MpurseStatus.vue";

const { info, failed } = useInfo();
const sync = computed(() => describeSync(info.value, failed.value));
const testnet = computed(() => info.value?.network === "test");
</script>

<template>
  <div v-if="testnet" class="testnet-band">テストネット（magic {{ info?.magic }}）</div>
  <header class="app-header">
    <RouterLink to="/" class="site-name">{{ SITE_NAME }}</RouterLink>
    <div class="right">
      <span class="sync" :class="sync.level">{{ sync.text }}</span>
      <MpurseStatus />
      <RouterLink to="/settings" class="settings" title="設定">設定</RouterLink>
    </div>
  </header>
</template>

<style scoped>
.testnet-band {
  padding: 2px 16px;
  background: var(--testnet);
  color: #fff;
  font-size: 0.85em;
  font-weight: 700;
  text-align: center;
}
.app-header {
  position: sticky;
  top: 0;
  z-index: 10;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px 12px;
  padding: 8px 16px;
  background: var(--bg);
  border-bottom: 1px solid var(--line);
}
.site-name { font-weight: 700; text-decoration: none; color: var(--fg); }
.right { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; }
.sync { font-size: 0.85em; color: var(--muted); }
.sync.warn { color: var(--warn); }
.sync.error { color: var(--error); }
.settings { font-size: 0.85em; }
</style>
