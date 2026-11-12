<script setup lang="ts">
// スレッドを立てる /thread/new（WEBUI.md 4.4）。送信は /sign が行う
import { computed, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { useAppStorage } from "@/composables/useAppStorage";
import { useInfo } from "@/composables/useInfo";
import { useMpurse } from "@/composables/useMpurse";
import { parseDraftForm } from "@/lib/forms";
import { TITLE_MAX_BYTES, TITLE_MAX_CHARS } from "@/lib/limits";
import { draftKeys, threadCreateRequest } from "@/lib/sign-request";
import { byteLength, charCount, normalizeNewlines } from "@/lib/text";
import { checkDescription, checkTitle, descriptionMaxBytes } from "@/lib/validate";

const DRAFT_KEYS = ["title", "description"] as const;

const router = useRouter();
const storage = useAppStorage();
const { info } = useInfo();
const mpurse = useMpurse();

const title = ref("");
const description = ref("");
const error = ref<string | null>(null);
let draftLoaded = false;

const titleChars = computed(() => charCount(title.value));
const titleBytes = computed(() => byteLength(title.value));
const descBytes = computed(() => byteLength(normalizeNewlines(description.value)));
const descMax = computed(() => descriptionMaxBytes(title.value));
const noMpurse = computed(() => mpurse.checked.value && !mpurse.present.value);
const k = computed(() => info.value?.k ?? 6);

watch(storage, (st) => {
  if (st === null || draftLoaded) return;
  draftLoaded = true;
  const d = parseDraftForm(DRAFT_KEYS, st.drafts.get(draftKeys.threadNew));
  if (d !== null) {
    title.value = d.title;
    description.value = d.description;
  }
}, { immediate: true });
watch([title, description], ([t, d]) => {
  storage.value?.drafts.set(draftKeys.threadNew, t === "" && d === "" ? "" : JSON.stringify({ title: t, description: d }));
});

async function submit(): Promise<void> {
  error.value = null;
  const t = checkTitle(title.value);
  if (!t.ok) {
    error.value = t.error;
    return;
  }
  const d = checkDescription(description.value, t.value);
  if (!d.ok) {
    error.value = d.error;
    return;
  }
  const st = storage.value;
  if (st === null || !st.signRequest.set(threadCreateRequest(t.value, d.value, Date.now()))) {
    error.value = "ブラウザの保存領域が使えないため送信できません（プライベートモードなど）";
    return;
  }
  await router.push({ name: "sign" });
}
</script>

<template>
  <h1>スレッドを立てる</h1>
  <form class="form" @submit.prevent="submit">
    <label class="field">
      <span class="label">タイトル</span>
      <input v-model="title" type="text" autocomplete="off" />
      <span class="counter" :class="{ over: titleChars > TITLE_MAX_CHARS || titleBytes > TITLE_MAX_BYTES }">
        {{ titleChars }} / {{ TITLE_MAX_CHARS }} 文字・{{ titleBytes }} / {{ TITLE_MAX_BYTES }} バイト
      </span>
    </label>
    <label class="field">
      <span class="label">説明（空でもかまいません）</span>
      <textarea v-model="description" rows="6"></textarea>
      <span class="counter" :class="{ over: descBytes > descMax }">{{ descBytes }} / {{ descMax }} バイト</span>
    </label>

    <ul class="notes">
      <li>タイトルは後から変えられません。説明とタグは、立てた後に変えられます。</li>
      <li>1つのブロックで作成できるスレッドは64件までです。同じブロックで先に64件が作成されていると、このスレッドは無効になります（手数料は戻りません）。結果は送信後にお知らせします。</li>
      <li>レスを書き込めるのは、スレッドが取り込まれてから {{ k }} ブロック後（約 {{ Math.ceil(k * 1.5) }} 分後）からです。</li>
    </ul>

    <p v-if="noMpurse" class="muted">スレッドを立てるには Mpurse（ブラウザ拡張）が必要です</p>
    <p v-if="error !== null" class="error">{{ error }}</p>
    <button type="submit" :disabled="noMpurse">確認して送信へ</button>
  </form>
</template>

<style scoped>
h1 { font-size: 1.3em; }
.form { display: flex; flex-direction: column; gap: 16px; }
.field { display: flex; flex-direction: column; gap: 4px; }
.label { font-weight: 600; }
.field input, .field textarea { font: inherit; padding: 6px 8px; }
.counter { color: var(--muted); font-size: 0.85em; text-align: right; }
.counter.over { color: var(--error); font-weight: 700; }
.notes { margin: 0; padding-left: 1.2em; color: var(--muted); font-size: 0.9em; }
.muted { color: var(--muted); }
.error { color: var(--error); }
.form button[type="submit"] { align-self: flex-start; padding: 6px 16px; }
</style>
