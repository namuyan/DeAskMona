<script setup lang="ts">
// ユーザー /user/:address（WEBUI_private.md 6.5）
// * プロフィール（icon・name・●・アドレス・bio・url1/url2・投げ銭の合計）
// * 投げ銭の履歴（送った・受け取ったを1つの時系列、25件ずつ）。comment は表示しない
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { api } from "@/api/client";
import type { TipHistoryItem, UserResponse } from "@/api/types";
import AuthorName from "@/components/AuthorName.vue";
import ErrorBanner from "@/components/ErrorBanner.vue";
import PostBody from "@/components/PostBody.vue";
import { mergeAuthors } from "@/composables/useAuthors";
import { useLoader } from "@/composables/useLoader";
import { useMpurse } from "@/composables/useMpurse";
import { setTitle } from "@/composables/useTitle";
import { isSingleEmoji } from "@/lib/emoji";
import { DEFAULT_NAME } from "@/lib/limits";
import { formatMona } from "@/lib/money";
import { formatBlockTime } from "@/lib/time";
import { EXTERNAL_LINK_REL, isValidUrl, urlLabel } from "@/lib/url";

const PAGE = 25;

const route = useRoute();
const address = String(route.params.address);
const mpurse = useMpurse();
const isMe = computed(() => mpurse.address.value === address);

const user = shallowRef<UserResponse | null>(null);
const tips = shallowRef<TipHistoryItem[]>([]);
const hasMore = ref(false);
const loadingMore = ref(false);
const moreError = ref<string | null>(null);
const copied = ref(false);
let copiedTimer: ReturnType<typeof setTimeout> | undefined;

const name = computed(() => user.value?.profile.name || DEFAULT_NAME);
// チェーンにはこのサイトを通さない値も書けるので、表示の前にも検査する
const icon = computed(() => {
  const v = user.value?.profile.icon;
  return v !== undefined && isSingleEmoji(v) ? v : null;
});
const bio = computed(() => user.value?.profile.bio ?? "");
const links = computed(() => {
  const p = user.value?.profile;
  if (p === undefined) return [];
  return [p.url1, p.url2]
    .filter((u): u is string => u !== undefined && isValidUrl(u))
    .map((u) => ({ href: u, label: urlLabel(u) }));
});

const { loading, error, retryInSec, run, retryNow } = useLoader(async () => {
  const [u, t] = await Promise.all([api.getUser(address), api.getUserTips(address, { limit: PAGE })]);
  mergeAuthors(t.authors);
  user.value = u;
  tips.value = t.tips;
  hasMore.value = t.tips.length === PAGE;
  setTitle(u.profile.name || DEFAULT_NAME);
}, "ユーザーがいません");

async function loadMore(): Promise<void> {
  const last = tips.value.at(-1);
  if (last === undefined || loadingMore.value) return;
  loadingMore.value = true;
  moreError.value = null;
  try {
    const r = await api.getUserTips(address, { beforePos: last.pos, limit: PAGE });
    mergeAuthors(r.authors);
    tips.value = [...tips.value, ...r.tips];
    hasMore.value = r.tips.length === PAGE;
  } catch (e) {
    moreError.value = e instanceof Error ? e.message : "読み込めませんでした";
  } finally {
    loadingMore.value = false;
  }
}

async function copyAddress(): Promise<void> {
  try {
    await navigator.clipboard.writeText(address);
    copied.value = true;
    clearTimeout(copiedTimer);
    copiedTimer = setTimeout(() => (copied.value = false), 1500);
  } catch {
    copied.value = false;      // HTTPS でない・許可されていない
  }
}

onMounted(() => void run());
onBeforeUnmount(() => clearTimeout(copiedTimer));
</script>

<template>
  <p v-if="user === null && loading" class="muted">読み込み中…</p>
  <ErrorBanner
    v-else-if="user === null && error !== null"
    :error="error"
    :retry-in-sec="retryInSec"
    :loading="loading"
    @retry="retryNow"
  />
  <template v-else-if="user !== null">
    <section class="profile">
      <div class="profile-name">
        <span v-if="icon !== null" class="profile-icon">{{ icon }}</span>
        <h1>{{ name }}</h1>
        <span class="profile-dot" :style="{ color: user.color }" aria-hidden="true">●</span>
      </div>
      <div class="profile-addr">
        <code>{{ user.address }}</code>
        <button type="button" @click="copyAddress">{{ copied ? "コピーしました" : "コピー" }}</button>
      </div>
      <PostBody v-if="bio !== ''" class="profile-bio" :text="bio" :anchors="false" />
      <ul v-if="links.length > 0" class="profile-links">
        <li v-for="(l, i) in links" :key="i">
          <span class="link-label">{{ l.label }}</span>
          <a :href="l.href" :rel="EXTERNAL_LINK_REL" target="_blank">{{ l.href }}</a>
        </li>
      </ul>
      <p v-if="isMe"><RouterLink to="/settings/profile">プロフィールを編集</RouterLink></p>
      <div class="profile-totals">
        <span>送った投げ銭 {{ formatMona(user.tip_sent_total) }} MONA</span>
        <span>受け取った投げ銭 {{ formatMona(user.tip_received_total) }} MONA</span>
      </div>
    </section>

    <section>
      <h2>投げ銭の履歴</h2>
      <p v-if="tips.length === 0" class="muted">まだありません</p>
      <ul class="tips">
        <li v-for="t in tips" :key="t.txid" class="tip-row" :class="t.direction">
          <span class="tip-dir">{{ t.direction === "sent" ? "→ 送った" : "← 受け取った" }}</span>
          <AuthorName :address="t.counterparty" />
          <span class="tip-amount">{{ formatMona(t.amount) }} MONA</span>
          <RouterLink
            class="tip-thread"
            :to="{ name: 'thread', params: { id: String(t.thread_id) }, hash: `#s-${t.target_stxid}` }"
          >{{ t.thread_title }}</RouterLink>
          <time class="tip-time">{{ formatBlockTime(t.timestamp) }}</time>
        </li>
      </ul>
      <div v-if="hasMore || moreError !== null" class="more">
        <button v-if="hasMore" type="button" :disabled="loadingMore" @click="loadMore">
          {{ loadingMore ? "読み込み中…" : "さらに読み込む" }}
        </button>
        <span v-if="moreError !== null" class="muted">{{ moreError }}</span>
      </div>
    </section>
  </template>
</template>

<style scoped>
.profile {
  padding-bottom: 16px;
  border-bottom: 2px solid var(--line);
}
.profile-name {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
}
.profile-name h1 {
  margin: 0;
  font-size: 1.4em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
/* 絵文字1個の枠。文法上は1個でも複数に見える icon（ZWJ で任意に繋いだ列など）は、はみ出しを切り捨てる */
.profile-icon {
  display: inline-block; max-width: 1.5em; overflow: hidden; white-space: nowrap;
  vertical-align: middle; font-size: 1.6em; line-height: 1.2;
}
.profile-addr {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin: 6px 0;
}
.profile-addr code { overflow-wrap: anywhere; font-size: 0.9em; }
.profile-bio { margin: 8px 0; }
.profile-links { margin: 8px 0; padding: 0; list-style: none; }
.profile-links li { display: flex; gap: 8px; min-width: 0; }
.profile-links a { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.link-label { font-weight: 600; flex: none; }
.profile-totals {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  color: var(--muted);
  font-size: 0.9em;
}
h2 { font-size: 1.1em; margin: 16px 0 8px; }
.tips { margin: 0; padding: 0; list-style: none; }
.tip-row {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 12px;
  padding: 8px 0;
  border-bottom: 1px solid var(--line);
}
.tip-row.sent .tip-dir { color: var(--sent); }
.tip-row.received .tip-dir { color: var(--tip); }
.tip-dir { font-weight: 600; font-size: 0.9em; }
.tip-amount { font-weight: 600; }
.tip-thread { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 20em; }
.tip-time { color: var(--muted); font-size: 0.85em; }
.more { padding: 16px 0; text-align: center; }
.muted { color: var(--muted); }
</style>
