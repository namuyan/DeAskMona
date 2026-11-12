<script setup lang="ts">
// 投げ銭の額を選ぶダイアログ（WEBUI_private.md 6.2）。プリセット4つ＋任意額。comment の入力欄は作らない
import { onBeforeUnmount, onMounted, ref } from "vue";
import type { Post } from "@/api/types";
import { formatMona, parseMona } from "@/lib/money";
import { checkTipAmount } from "@/lib/validate";
import AuthorName from "./AuthorName.vue";

const props = defineProps<{
  post: Post;
  presets: readonly number[];
  dust: number;
}>();
const emit = defineEmits<{ close: []; confirm: [amount: number] }>();

const custom = ref("");
const error = ref<string | null>(null);

function confirmCustom(): void {
  const r = checkTipAmount(parseMona(custom.value), props.dust);
  if (!r.ok) {
    error.value = r.error;
    return;
  }
  emit("confirm", r.value);
}

function onKey(e: KeyboardEvent): void {
  if (e.key === "Escape") emit("close");
}
onMounted(() => window.addEventListener("keydown", onKey));
onBeforeUnmount(() => window.removeEventListener("keydown", onKey));
</script>

<template>
  <div class="overlay" @click.self="emit('close')">
    <div class="dialog" role="dialog" aria-modal="true" aria-labelledby="tip-title">
      <h2 id="tip-title">{{ props.post.no }} 番のレスに投げ銭</h2>
      <p class="to">宛先：<AuthorName :address="props.post.author" /></p>
      <div class="presets">
        <button v-for="(w, i) in props.presets" :key="i" type="button" @click="emit('confirm', w)">
          {{ formatMona(w) }} MONA
        </button>
      </div>
      <form class="custom" @submit.prevent="confirmCustom">
        <label>
          任意の額
          <input v-model="custom" inputmode="decimal" autocomplete="off" :placeholder="formatMona(props.dust)" />
          MONA
        </label>
        <button type="submit">この額で投げる</button>
      </form>
      <p v-if="error !== null" class="error">{{ error }}</p>
      <p class="note">次の画面で Mpurse の確認があります。投げ銭とは別に手数料がかかります。</p>
      <div class="actions">
        <button type="button" @click="emit('close')">キャンセル</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.overlay {
  position: fixed;
  inset: 0;
  z-index: 30;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
  background: rgb(0 0 0 / 0.4);
}
.dialog {
  width: min(420px, 100%);
  padding: 16px;
  background: var(--bg-raised);
  border-radius: 8px;
}
h2 { margin: 0 0 8px; font-size: 1.1em; }
.to { margin: 0 0 12px; }
.presets { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.presets button { padding: 8px; }
.custom { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 12px; }
.custom input { width: 9em; }
.error { color: var(--error); }
.note { color: var(--muted); font-size: 0.85em; }
.actions { text-align: right; }
</style>
