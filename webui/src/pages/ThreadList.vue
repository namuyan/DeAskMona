<script setup lang="ts">
// スレッド一覧 /（WEBUI_private.md 6.1）
// * 20件ずつ。最終レス・最終投げ銭の新しい順（API の last_pos の降順）
// * 新しいブロックで先頭ページが変わったら「新しい書き込みがあります」を出す（勝手に並びを変えない）
// * 未承認のスレッド作成（/pending）を、一覧の上に薄く「承認待ち」として出す（リンクは無い。thread_id は未定）
import { computed, onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import { api } from "@/api/client";
import type { ThreadSummary } from "@/api/types";
import AuthorName from "@/components/AuthorName.vue";
import ErrorBanner from "@/components/ErrorBanner.vue";
import { useBlockChange } from "@/composables/useBlockChange";
import { useLoader } from "@/composables/useLoader";
import { usePending } from "@/composables/usePending";
import { formatMona } from "@/lib/money";
import { pendingThreads } from "@/lib/pending";
import { firstLines } from "@/lib/text";
import { headSignature, mergeThreads } from "@/lib/threads";
import { formatBlockTime, formatRelative } from "@/lib/time";

const PAGE = 20;

const threads = shallowRef<ThreadSummary[]>([]);
const loaded = ref(false);
const hasMore = ref(false);
const loadingMore = ref(false);
const moreError = ref<string | null>(null);
const newArrivals = ref(false);
let headSig = "";
const { pending } = usePending();
const unconfirmed = computed(() => pendingThreads(pending.value));

const { loading, error, retryInSec, run, retryNow } = useLoader(async () => {
  const r = await api.getThreads({ limit: PAGE });
  threads.value = r.threads;
  hasMore.value = r.threads.length === PAGE;
  headSig = headSignature(r.threads);
  newArrivals.value = false;
  loaded.value = true;
}, "スレッドがありません");

async function loadMore(): Promise<void> {
  const last = threads.value.at(-1);
  if (last === undefined || loadingMore.value) return;
  loadingMore.value = true;
  moreError.value = null;
  try {
    const r = await api.getThreads({ beforePos: last.last_pos, limit: PAGE });
    threads.value = mergeThreads(threads.value, r.threads);
    hasMore.value = r.threads.length === PAGE;
  } catch (e) {
    moreError.value = e instanceof Error ? e.message : "読み込めませんでした";
  } finally {
    loadingMore.value = false;
  }
}

function reload(): void {
  window.scrollTo(0, 0);
  void run();
}

useBlockChange(async () => {
  if (!loaded.value || newArrivals.value) return;
  try {
    const r = await api.getThreads({ limit: PAGE });
    if (headSignature(r.threads) !== headSig) newArrivals.value = true;
  } catch {
    // 次のブロックでまた比べる
  }
});

onMounted(() => void run());
</script>

<template>
  <div class="list-head">
    <h1>スレッド一覧</h1>
    <RouterLink to="/thread/new" class="new-thread">スレッドを立てる</RouterLink>
  </div>

  <button v-if="newArrivals" type="button" class="new-arrivals" @click="reload">
    新しい書き込みがあります（クリックで更新）
  </button>

  <p v-if="!loaded && loading" class="muted">読み込み中…</p>
  <ErrorBanner
    v-else-if="!loaded && error !== null"
    :error="error"
    :retry-in-sec="retryInSec"
    :loading="loading"
    @retry="retryNow"
  />
  <template v-else-if="loaded">
    <ul v-if="unconfirmed.length > 0" class="threads pending" aria-label="承認待ちのスレッド">
      <li v-for="t in unconfirmed" :key="t.txid" class="thread-row">
        <span class="thread-title">{{ t.title }}</span>
        <p v-if="t.description !== ''" class="thread-desc">{{ firstLines(t.description, 2) }}</p>
        <div class="thread-meta">
          <span class="pending-label">承認待ち</span>
          <span>作成 <AuthorName :address="t.author" /></span>
          <span :title="t.txid">{{ t.txid.slice(0, 8) }}</span>
        </div>
      </li>
    </ul>
    <p v-if="threads.length === 0 && unconfirmed.length === 0" class="muted">まだスレッドがありません</p>
    <ul class="threads">
      <li v-for="t in threads" :key="t.thread_id" class="thread-row">
        <RouterLink :to="{ name: 'thread', params: { id: String(t.thread_id) } }" class="thread-title">{{ t.title }}</RouterLink>
        <p v-if="t.description !== ''" class="thread-desc">{{ firstLines(t.description, 2) }}</p>
        <div class="thread-meta">
          <span>レス {{ t.post_count }}</span>
          <span v-if="t.tip_total > 0" class="tip">投げ銭 {{ formatMona(t.tip_total) }} MONA</span>
          <span>手数料 {{ formatMona(t.fee_total) }} MONA</span>
          <time :title="formatBlockTime(t.created_at)">作成 {{ formatRelative(t.created_at) }}</time>
        </div>
      </li>
    </ul>
    <div v-if="hasMore || moreError !== null" class="more">
      <button v-if="hasMore" type="button" :disabled="loadingMore" @click="loadMore">
        {{ loadingMore ? "読み込み中…" : "さらに読み込む" }}
      </button>
      <span v-if="moreError !== null" class="muted">{{ moreError }}</span>
    </div>
  </template>
</template>

<style scoped>
.list-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
}
.list-head h1 { margin: 0 0 12px; font-size: 1.3em; }
.new-arrivals {
  display: block;
  width: 100%;
  margin-bottom: 12px;
  padding: 8px;
  cursor: pointer;
}
.threads { margin: 0; padding: 0; list-style: none; }
.thread-row {
  padding: 12px 0;
  border-bottom: 1px solid var(--line);
}
.thread-title {
  display: block;
  font-weight: 700;
  font-size: 1.05em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.thread-desc {
  margin: 4px 0 0;
  color: var(--muted);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.thread-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 14px;
  margin-top: 4px;
  color: var(--muted);
  font-size: 0.85em;
}
.thread-meta .tip { color: var(--tip); }
.pending { opacity: 0.55; }
.pending-label {
  padding: 0 6px;
  border: 1px dashed var(--muted);
  border-radius: 4px;
}
.more { padding: 16px 0; text-align: center; }
.muted { color: var(--muted); }
</style>
