<script setup lang="ts">
// 設定 /settings（WEBUI_private.md 6.7）：投げ銭のプリセット4つ。保存先はこのブラウザ（localStorage）
import { computed, ref, watch } from "vue";
import { RouterLink } from "vue-router";
import { useAppStorage } from "@/composables/useAppStorage";
import { useInfo } from "@/composables/useInfo";
import { useMpurse } from "@/composables/useMpurse";
import { parsePresets } from "@/lib/forms";
import { DUST } from "@/lib/limits";
import { formatMona } from "@/lib/money";
import { DEFAULT_TIP_PRESETS } from "@/storage/app-storage";

const storage = useAppStorage();
const { info } = useInfo();
const { address } = useMpurse();

const inputs = ref<string[]>(DEFAULT_TIP_PRESETS.map(formatMona));
const errors = ref<(string | null)[]>([null, null, null, null]);
const message = ref<string | null>(null);
const dust = computed(() => info.value?.dust ?? DUST);

function load(): void {
  const st = storage.value;
  if (st !== null) inputs.value = st.tipPresets.get().map(formatMona);
}

watch(storage, load, { immediate: true });

function save(): void {
  message.value = null;
  const r = parsePresets(inputs.value, dust.value);
  if (!r.ok) {
    errors.value = r.errors;
    return;
  }
  errors.value = [null, null, null, null];
  message.value = storage.value?.tipPresets.set(r.values)
    ? "保存しました"
    : "保存できませんでした（ブラウザの保存領域が使えません）";
}

function reset(): void {
  storage.value?.tipPresets.reset();
  load();
  errors.value = [null, null, null, null];
  message.value = "既定の額に戻しました";
}
</script>

<template>
  <h1>設定</h1>

  <section>
    <h2>プロフィール</h2>
    <p>
      <RouterLink to="/settings/profile">プロフィールを変更する</RouterLink>
      <template v-if="address !== null">
        ／ <RouterLink :to="{ name: 'user', params: { address } }">自分のページを見る</RouterLink>
      </template>
    </p>
  </section>

  <section>
    <h2>投げ銭のボタンの額</h2>
    <p class="muted">投げ銭のときに出る4つのボタンの額です。このブラウザにだけ保存されます（{{ formatMona(dust) }} MONA 以上）。</p>
    <form class="presets" @submit.prevent="save">
      <label v-for="(_, i) in inputs" :key="i" class="preset">
        <span>ボタン {{ i + 1 }}</span>
        <input v-model="inputs[i]" inputmode="decimal" autocomplete="off" />
        <span>MONA</span>
        <span v-if="errors[i]" class="error">{{ errors[i] }}</span>
      </label>
      <div class="actions">
        <button type="submit">保存</button>
        <button type="button" @click="reset">既定に戻す</button>
      </div>
      <p v-if="message !== null" class="message">{{ message }}</p>
    </form>
  </section>
</template>

<style scoped>
h1 { font-size: 1.3em; }
h2 { font-size: 1.1em; margin: 20px 0 8px; }
.presets { display: flex; flex-direction: column; gap: 8px; }
.preset { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.preset input { width: 9em; font: inherit; padding: 4px 6px; }
.actions { display: flex; gap: 8px; margin-top: 4px; }
.muted { color: var(--muted); }
.error { color: var(--error); font-size: 0.9em; }
.message { color: var(--muted); }
</style>
