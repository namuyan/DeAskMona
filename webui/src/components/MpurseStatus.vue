<script setup lang="ts">
// ヘッダーの Mpurse の状態：接続済み（短縮アドレス → 自分のページ、ログアウト）／接続ボタン／未導入
import { RouterLink } from "vue-router";
import { useMpurse } from "@/composables/useMpurse";
import { shortAddress } from "@/lib/address";

const { present, checked, address, connecting, connect, logout } = useMpurse();
</script>

<template>
  <span class="mpurse">
    <template v-if="address !== null">
      <RouterLink
        :to="{ name: 'user', params: { address } }"
        class="me"
        :title="address"
      >{{ shortAddress(address) }}</RouterLink>
      <button
        type="button"
        class="logout"
        title="このサイトでの接続を解除します（Mpurse 自体はロックされません）"
        @click="logout()"
      >ログアウト</button>
    </template>
    <button v-else-if="present" type="button" :disabled="connecting" @click="connect()">Mpurse に接続</button>
    <span v-else-if="checked" class="muted" title="書き込みには Mpurse（ブラウザ拡張）が必要です">Mpurse 未導入</span>
  </span>
</template>

<style scoped>
.mpurse { display: inline-flex; align-items: center; gap: 8px; font-size: 0.85em; }
.me { font-family: ui-monospace, monospace; }
.logout {
  padding: 0 6px;
  border: 1px solid var(--line);
  border-radius: 4px;
  background: transparent;
  color: var(--muted);
  font-size: 0.95em;
  cursor: pointer;
}
.logout:hover { color: var(--fg); }
.muted { color: var(--muted); }
</style>
