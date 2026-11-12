<script setup lang="ts">
// スレッドの説明・タグの変更 /thread/:id/edit（WEBUI_private.md 6.4）。送るのは変わった key だけ
import { computed, onMounted, reactive, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { api } from "@/api/client";
import type { ThreadDetail } from "@/api/types";
import ErrorBanner from "@/components/ErrorBanner.vue";
import { ensureAppStorage, useAppStorage } from "@/composables/useAppStorage";
import { mergeAuthors } from "@/composables/useAuthors";
import { useLoader } from "@/composables/useLoader";
import { useMpurse } from "@/composables/useMpurse";
import { setTitle } from "@/composables/useTitle";
import { entriesRecord, formFrom, parseDraftForm, threadMetaChanges, type ThreadMetaForm } from "@/lib/forms";
import { TAGS_MAX, THREAD_META_KEYS } from "@/lib/limits";
import { draftKeys, threadMetaRequest } from "@/lib/sign-request";
import { checkKvSize, splitTags } from "@/lib/validate";

const route = useRoute();
const router = useRouter();
const storage = useAppStorage();
const mpurse = useMpurse();

const threadId = Number(route.params.id);
const thread = shallowRef<ThreadDetail | null>(null);
const original = shallowRef<Record<string, string>>({});
const form = reactive<ThreadMetaForm>({ description: "", tags: "" });
const submitError = ref<string | null>(null);
let ready = false;

const changes = computed(() => threadMetaChanges(original.value, form));
const sizeError = computed(() => checkKvSize(entriesRecord(changes.value), true));
const tagPreview = computed(() => splitTags(form.tags));
const notAuthor = computed(() =>
  thread.value !== null && mpurse.address.value !== null && mpurse.address.value !== thread.value.author);
const canSubmit = computed(() =>
  changes.value.count > 0 && Object.keys(changes.value.errors).length === 0 && sizeError.value === null);

const { loading, error, retryInSec, run, retryNow } = useLoader(async () => {
  const t = await api.getThread(threadId);
  mergeAuthors(t.authors);
  thread.value = t;
  original.value = { ...t.meta, description: t.description };
  const st = await ensureAppStorage();
  const draft = parseDraftForm(THREAD_META_KEYS, st?.drafts.get(draftKeys.threadEdit(threadId)) ?? null);
  Object.assign(form, draft ?? formFrom(THREAD_META_KEYS, original.value));
  ready = true;
  setTitle(`${t.title} の編集`);
}, "スレッドがありません");

watch(form, (f) => {
  if (ready) storage.value?.drafts.set(draftKeys.threadEdit(threadId), JSON.stringify(f));
});

function resetForm(): void {
  Object.assign(form, formFrom(THREAD_META_KEYS, original.value));
  storage.value?.drafts.remove(draftKeys.threadEdit(threadId));
}

async function submit(): Promise<void> {
  submitError.value = null;
  const t = thread.value;
  const st = storage.value;
  if (t === null || !canSubmit.value) return;
  if (st === null || !st.signRequest.set(threadMetaRequest(threadId, t.title, entriesRecord(changes.value), Date.now()))) {
    submitError.value = "ブラウザの保存領域が使えないため送信できません（プライベートモードなど）";
    return;
  }
  await router.push({ name: "sign" });
}

onMounted(() => void run());
</script>

<template>
  <p v-if="thread === null && loading" class="muted">読み込み中…</p>
  <ErrorBanner
    v-else-if="thread === null && error !== null"
    :error="error"
    :retry-in-sec="retryInSec"
    :loading="loading"
    @retry="retryNow"
  />
  <template v-else-if="thread !== null">
    <h1>『{{ thread.title }}』の説明・タグ</h1>
    <p class="muted">
      <RouterLink :to="{ name: 'thread', params: { id: String(threadId) } }">スレッドに戻る</RouterLink>
      ／ タイトルは変えられません
    </p>
    <p v-if="notAuthor" class="warn">
      いま接続しているアドレスは、このスレッドの作成者ではありません。変更できるのは作成者だけです。
    </p>

    <form class="form" @submit.prevent="submit">
      <label class="field">
        <span class="label">説明</span>
        <textarea v-model="form.description" rows="6"></textarea>
        <span v-if="changes.errors.description" class="error">{{ changes.errors.description }}</span>
      </label>
      <label class="field">
        <span class="label">タグ（カンマ区切り、{{ TAGS_MAX }}個まで）</span>
        <input v-model="form.tags" type="text" autocomplete="off" placeholder="雑談, monacoin" />
        <ul v-if="tagPreview.length > 0" class="tags">
          <li v-for="t in tagPreview" :key="t">{{ t }}</li>
        </ul>
        <span v-if="changes.errors.tags" class="error">{{ changes.errors.tags }}</span>
      </label>

      <p class="muted">変更する項目：{{ changes.count === 0 ? "なし" : Object.keys(changes.entries).join("・") }}（空にした項目は削除されます）</p>
      <p v-if="sizeError !== null" class="error">{{ sizeError }}</p>
      <p v-if="submitError !== null" class="error">{{ submitError }}</p>
      <div class="actions">
        <button type="submit" :disabled="!canSubmit">確認して送信へ</button>
        <button type="button" @click="resetForm">元に戻す</button>
      </div>
    </form>
  </template>
</template>

<style scoped>
h1 { font-size: 1.3em; overflow-wrap: anywhere; }
.form { display: flex; flex-direction: column; gap: 16px; }
.field { display: flex; flex-direction: column; gap: 4px; }
.label { font-weight: 600; }
.field input, .field textarea { font: inherit; padding: 6px 8px; }
.tags { display: flex; flex-wrap: wrap; gap: 6px; margin: 0; padding: 0; list-style: none; }
.tags li { padding: 0 8px; border: 1px solid var(--line); border-radius: 999px; font-size: 0.85em; }
.actions { display: flex; gap: 8px; }
.muted { color: var(--muted); }
.warn { color: var(--warn); }
.error { color: var(--error); }
</style>
