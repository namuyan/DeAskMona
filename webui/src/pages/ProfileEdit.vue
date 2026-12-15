<script setup lang="ts">
// プロフィールの変更 /settings/profile（WEBUI_private.md 6.6）。送るのは変わった key だけ
// 対象は Mpurse で接続中のアドレス。接続していなければ接続ボタンを出す
import { computed, reactive, ref, shallowRef, watch } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { api } from "@/api/client";
import ErrorBanner from "@/components/ErrorBanner.vue";
import { ensureAppStorage, useAppStorage } from "@/composables/useAppStorage";
import { useLoader } from "@/composables/useLoader";
import { useMpurse } from "@/composables/useMpurse";
import { entriesRecord, formFrom, parseDraftForm, profileChanges, type ProfileForm } from "@/lib/forms";
import { DEFAULT_NAME, NAME_MAX_BYTES, NAME_MAX_CHARS, PROFILE_KEYS } from "@/lib/limits";
import { draftKeys, profileRequest } from "@/lib/sign-request";
import { byteLength, charCount } from "@/lib/text";
import { isValidUrl, urlLabel } from "@/lib/url";
import { checkKvSize } from "@/lib/validate";

const PALETTE = ["😀", "😎", "🐈", "🐕", "🦊", "🐧", "🐸", "🌸", "🍙", "🍣", "☕", "🎮", "🎵", "📚", "💻", "🚀", "⭐", "🔥", "🌙", "🪙"];
const DRAFT_KEYS = ["address", ...PROFILE_KEYS] as const;

const router = useRouter();
const storage = useAppStorage();
const { address, present, checked, connecting, error: connectError, connect } = useMpurse();

const loadedFor = ref<string | null>(null);
const original = shallowRef<Record<string, string>>({});
const form = reactive<ProfileForm>({ name: "", bio: "", icon: "", url1: "", url2: "" });
const submitError = ref<string | null>(null);

const changes = computed(() => profileChanges(original.value, form));
const sizeError = computed(() => checkKvSize(entriesRecord(changes.value), false));
const canSubmit = computed(() =>
  changes.value.count > 0 && Object.keys(changes.value.errors).length === 0 && sizeError.value === null);
const nameChars = computed(() => charCount(form.name));
const nameBytes = computed(() => byteLength(form.name));
const bioBytes = computed(() => byteLength(form.bio));
const urlLabels = computed(() => ({
  url1: isValidUrl(form.url1.trim()) ? urlLabel(form.url1.trim()) : null,
  url2: isValidUrl(form.url2.trim()) ? urlLabel(form.url2.trim()) : null,
}));

const { loading, error, retryInSec, run, retryNow } = useLoader(async () => {
  const a = address.value;
  if (a === null) return;
  const u = await api.getUser(a);
  original.value = u.profile;
  const st = await ensureAppStorage();
  const d = parseDraftForm(DRAFT_KEYS, st?.drafts.get(draftKeys.profile) ?? null);
  Object.assign(form, d !== null && d.address === a ? formFrom(PROFILE_KEYS, d) : formFrom(PROFILE_KEYS, u.profile));
  loadedFor.value = a;
}, "ユーザーがいません");

// 接続中のアドレスが変わったら読み直す
watch(address, (a) => {
  if (a !== null && a !== loadedFor.value) void run();
}, { immediate: true });

watch(form, (f) => {
  if (loadedFor.value !== null) storage.value?.drafts.set(draftKeys.profile, JSON.stringify({ address: loadedFor.value, ...f }));
});

function resetForm(): void {
  Object.assign(form, formFrom(PROFILE_KEYS, original.value));
  storage.value?.drafts.remove(draftKeys.profile);
}

async function submit(): Promise<void> {
  submitError.value = null;
  const a = loadedFor.value;
  const st = storage.value;
  if (a === null || !canSubmit.value) return;
  if (st === null || !st.signRequest.set(profileRequest(a, entriesRecord(changes.value), Date.now()))) {
    submitError.value = "ブラウザの保存領域が使えないため送信できません（プライベートモードなど）";
    return;
  }
  await router.push({ name: "sign" });
}
</script>

<template>
  <h1>プロフィールの変更</h1>

  <div v-if="address === null" class="box">
    <p v-if="checked && !present">プロフィールを変えるには Mpurse（ブラウザ拡張）が必要です。</p>
    <template v-else>
      <p>変更するアドレスを選ぶため、Mpurse に接続してください。</p>
      <button type="button" :disabled="connecting" @click="connect()">Mpurse に接続</button>
      <p v-if="connectError !== null" class="error">{{ connectError }}</p>
    </template>
  </div>

  <ErrorBanner
    v-else-if="loadedFor === null && error !== null"
    :error="error"
    :retry-in-sec="retryInSec"
    :loading="loading"
    @retry="retryNow"
  />
  <p v-else-if="loadedFor === null" class="muted">読み込み中…</p>

  <template v-else>
    <p class="muted">
      対象：<RouterLink :to="{ name: 'user', params: { address: loadedFor } }"><code>{{ loadedFor }}</code></RouterLink>
      （Mpurse で別のアドレスに切り替えると、そのアドレスを編集します）
    </p>
    <form class="form" @submit.prevent="submit">
      <label class="field">
        <span class="label">名前</span>
        <input v-model="form.name" type="text" autocomplete="off" :placeholder="DEFAULT_NAME" />
        <span class="counter" :class="{ over: nameChars > NAME_MAX_CHARS || nameBytes > NAME_MAX_BYTES }">
          {{ nameChars }} / {{ NAME_MAX_CHARS }} 文字・{{ nameBytes }} / {{ NAME_MAX_BYTES }} バイト
        </span>
        <span v-if="changes.errors.name" class="error">{{ changes.errors.name }}</span>
      </label>

      <div class="field">
        <label class="label" for="icon">アイコン（絵文字1個）</label>
        <div class="icon-row">
          <input id="icon" v-model="form.icon" class="icon-input" type="text" autocomplete="off" />
          <span class="icon-preview">{{ form.icon }}</span>
        </div>
        <div class="palette">
          <button v-for="e in PALETTE" :key="e" type="button" @click="form.icon = e">{{ e }}</button>
        </div>
        <span v-if="changes.errors.icon" class="error">{{ changes.errors.icon }}</span>
      </div>

      <label class="field">
        <span class="label">自己紹介</span>
        <textarea v-model="form.bio" rows="5"></textarea>
        <span class="counter">{{ bioBytes }} バイト</span>
        <span v-if="changes.errors.bio" class="error">{{ changes.errors.bio }}</span>
      </label>

      <label class="field">
        <span class="label">URL 1<span v-if="urlLabels.url1 !== null" class="url-label">（{{ urlLabels.url1 }}）</span></span>
        <input v-model="form.url1" type="url" autocomplete="off" placeholder="https://" />
        <span v-if="changes.errors.url1" class="error">{{ changes.errors.url1 }}</span>
      </label>
      <label class="field">
        <span class="label">URL 2<span v-if="urlLabels.url2 !== null" class="url-label">（{{ urlLabels.url2 }}）</span></span>
        <input v-model="form.url2" type="url" autocomplete="off" placeholder="https://" />
        <span v-if="changes.errors.url2" class="error">{{ changes.errors.url2 }}</span>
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
h1 { font-size: 1.3em; }
.box { padding: 12px 16px; border: 1px solid var(--line); border-radius: 6px; }
.form { display: flex; flex-direction: column; gap: 16px; }
.field { display: flex; flex-direction: column; gap: 4px; }
.label { font-weight: 600; }
.field input, .field textarea { font: inherit; padding: 6px 8px; }
.counter { color: var(--muted); font-size: 0.85em; text-align: right; }
.counter.over { color: var(--error); font-weight: 700; }
.icon-row { display: flex; align-items: center; gap: 8px; }
.icon-input { width: 6em; }
/* 表示（UserView の .profile-icon）と同じ枠で見せ、書き込む前に崩れ方が分かるようにする */
.icon-preview {
  display: inline-block; max-width: 1.5em; overflow: hidden; white-space: nowrap;
  vertical-align: middle; font-size: 1.6em; line-height: 1.2;
}
.palette { display: flex; flex-wrap: wrap; gap: 4px; }
.palette button { font-size: 1.2em; padding: 2px 6px; }
.url-label { font-weight: normal; color: var(--muted); }
.actions { display: flex; gap: 8px; }
code { overflow-wrap: anywhere; }
.muted { color: var(--muted); }
.error { color: var(--error); }
</style>
