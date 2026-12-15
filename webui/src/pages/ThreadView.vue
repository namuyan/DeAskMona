<script setup lang="ts">
// スレッド閲覧 /thread/:id（WEBUI_private.md 6.2）
// * 最新50件（?view=all なら全件）。上端の「前の50件」で遡る
// * 新しいブロックが来たら、ヘッダーの数値を更新し、読み込み済みの末尾より新しいレスを足す
// * 引用アンカー：マウスオーバー（タッチではタップ）でポップアップ、クリックでジャンプ
// * 書き込み欄（下端）・引用ボタン・投げ銭（TipDialog）。送信は /sign が行う
// * 未承認のレス（/pending）を末尾に薄く「承認待ち」として出す（番号・引用・投げ銭は無い）
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { ApiFailure, api } from "@/api/client";
import type { Post, ThreadDetail } from "@/api/types";
import AuthorName from "@/components/AuthorName.vue";
import ErrorBanner from "@/components/ErrorBanner.vue";
import PostBody from "@/components/PostBody.vue";
import PostItem from "@/components/PostItem.vue";
import QuotePopup from "@/components/QuotePopup.vue";
import TipDialog from "@/components/TipDialog.vue";
import { useAppStorage } from "@/composables/useAppStorage";
import { mergeAuthors } from "@/composables/useAuthors";
import { useBlockChange } from "@/composables/useBlockChange";
import { useInfo } from "@/composables/useInfo";
import { useLoader } from "@/composables/useLoader";
import { useMpurse } from "@/composables/useMpurse";
import { usePending } from "@/composables/usePending";
import { setTitle } from "@/composables/useTitle";
import { insertQuote } from "@/lib/forms";
import { DUST, MAX_POSTS, POST_MAX_BYTES, WARN_POSTS_FROM } from "@/lib/limits";
import { formatMona } from "@/lib/money";
import { pendingPostsOf } from "@/lib/pending";
import {
  anchorOwners, blocksUntilPostable, hasOlder, mergePosts, olderLimitToReach, otherPostsWithStxid,
} from "@/lib/posts";
import { QuoteResolver, type QuotePopupState } from "@/lib/quote";
import { draftKeys, postRequest, tipRequest } from "@/lib/sign-request";
import { byteLength } from "@/lib/text";
import { blocksToMinutes, formatBlockTime } from "@/lib/time";
import { checkPostBody, splitTags } from "@/lib/validate";

const PAGE = 50;
const HASH_RE = /^#s-([0-9a-f]{8})$/;

const route = useRoute();
const router = useRouter();
const { info } = useInfo();
const storage = useAppStorage();
const mpurse = useMpurse();
const { pending } = usePending();

// ルートが変わるとページごと作り直す（App.vue の RouterView の key）ので、ここで1回だけ読めばよい
const threadId = Number(route.params.id);
const viewAll = route.query.view === "all";
const firstLimit = viewAll ? MAX_POSTS : PAGE;

const thread = shallowRef<ThreadDetail | null>(null);
const posts = shallowRef<Post[]>([]);
const missing = shallowRef<ReadonlySet<string>>(new Set());
const highlightPos = ref<number | null>(null);
const loadingOlder = ref(false);
const olderError = ref<string | null>(null);
const jumpError = ref<string | null>(null);
let refreshing = false;

const owners = computed(() => anchorOwners(posts.value));
const unconfirmed = computed(() => pendingPostsOf(pending.value, threadId, posts.value));
const canLoadOlder = computed(() => hasOlder(posts.value));
const tags = computed(() => splitTags(thread.value?.meta.tags));
const waitBlocks = computed(() => {
  const h = info.value?.height;
  return thread.value !== null && h !== undefined && h !== null
    ? blocksUntilPostable(thread.value.postable_height, h)
    : null;
});

const { loading, error, retryInSec, run, retryNow } = useLoader(async () => {
  const [t, p] = await Promise.all([
    api.getThread(threadId),
    api.getPosts(threadId, { limit: firstLimit }),
  ]);
  mergeAuthors(t.authors);
  mergeAuthors(p.authors);
  thread.value = t;
  posts.value = p.posts;
  setTitle(t.title);
}, "スレッドがありません");

// ---- 読み込み ----

async function loadOlder(): Promise<void> {
  const first = posts.value[0];
  if (first === undefined || loadingOlder.value) return;
  loadingOlder.value = true;
  olderError.value = null;
  try {
    const r = await api.getPosts(threadId, { beforePos: first.pos, limit: PAGE });
    mergeAuthors(r.authors);
    // 先頭に足しても、いま見ている位置が動かないようにする
    const before = document.documentElement.scrollHeight;
    posts.value = mergePosts(posts.value, r.posts);
    await nextTick();
    window.scrollBy(0, document.documentElement.scrollHeight - before);
  } catch (e) {
    olderError.value = e instanceof Error ? e.message : "読み込めませんでした";
  } finally {
    loadingOlder.value = false;
  }
}

/** 新しいブロックの後：ヘッダーの数値と state を更新し、末尾より新しいレスを足す */
async function refreshNew(): Promise<void> {
  if (refreshing || thread.value === null) return;
  refreshing = true;
  try {
    const last = posts.value.at(-1);
    const [t, p] = await Promise.all([
      api.getThread(threadId),
      last !== undefined
        ? api.getPosts(threadId, { afterPos: last.pos, limit: MAX_POSTS })
        : api.getPosts(threadId, { limit: firstLimit }),
    ]);
    mergeAuthors(t.authors);
    mergeAuthors(p.authors);
    thread.value = t;
    posts.value = mergePosts(posts.value, p.posts);
  } catch {
    // 次のブロックでまた試す（サーバーの状態はヘッダーに出ている）
  } finally {
    refreshing = false;
  }
}

// ---- 引用の解決 ----

const resolver = new QuoteResolver(async (stxid) => {
  try {
    const r = await api.getPost(threadId, stxid);
    mergeAuthors(r.authors);
    return r.post;
  } catch (e) {
    if (e instanceof ApiFailure && e.status === 404) return null;
    throw e;
  }
});

function markMissing(stxid: string): void {
  const s = new Set(missing.value);
  s.add(stxid);
  missing.value = s;
}

useBlockChange(() => {
  resolver.forgetMissing();
  missing.value = new Set();
  void refreshNew();
});

// ---- ポップアップ ----

interface Popup {
  stxid: string;
  state: QuotePopupState;
  rect: { top: number; bottom: number; left: number };
}
const popup = shallowRef<Popup | null>(null);
let hideTimer: ReturnType<typeof setTimeout> | undefined;
// 引用先と stxid が同じ別のレスの件数（stxid の先回りで、引用が意図と違うレスを指していることがある）
const popupDuplicates = computed(() => {
  const p = popup.value;
  if (p === null || p.state.kind !== "found") return 0;
  return otherPostsWithStxid(posts.value, p.stxid, p.state.post.pos);
});

async function showPopup(stxid: string, el: HTMLElement): Promise<void> {
  clearTimeout(hideTimer);
  const r = el.getBoundingClientRect();
  const shown: Popup = { stxid, state: { kind: "loading" }, rect: { top: r.top, bottom: r.bottom, left: r.left } };
  popup.value = shown;
  let state: QuotePopupState;
  try {
    state = await resolver.resolve(stxid, posts.value);
  } catch (e) {
    state = { kind: "error", message: e instanceof Error ? e.message : "読み込めませんでした" };
  }
  if (popup.value !== shown) return;          // 別のアンカーに移った・閉じた
  popup.value = { ...shown, state };
  if (state.kind === "missing") {
    markMissing(stxid);                       // アンカーはテキストに戻る
    hideTimer = setTimeout(closePopup, 1500);
  }
}

function scheduleHide(): void {
  clearTimeout(hideTimer);
  hideTimer = setTimeout(closePopup, 250);
}
function cancelHide(): void {
  clearTimeout(hideTimer);
}
function closePopup(): void {
  clearTimeout(hideTimer);
  popup.value = null;
}

function onAnchorClick(stxid: string, el: HTMLElement, touch: boolean): void {
  // タッチでは1回目のタップでポップアップを出す（ポップアップの「このレスへ移動」でジャンプ）
  if (touch && popup.value?.stxid !== stxid) {
    void showPopup(stxid, el);
    return;
  }
  closePopup();
  void jumpTo(stxid, true);
}

function onPopupJump(p: Post): void {
  closePopup();
  void jumpTo(p.stxid, true);
}

// ---- ジャンプ ----

let highlightTimer: ReturnType<typeof setTimeout> | undefined;

async function jumpTo(stxid: string, updateHash: boolean): Promise<void> {
  jumpError.value = null;
  try {
    const r = await resolver.resolve(stxid, posts.value);
    if (r.kind === "missing") {
      markMissing(stxid);
      jumpError.value = `>>${stxid} のレスはこのスレッドにありません`;
      return;
    }
    const target = r.post;
    const first = posts.value[0];
    const limit = olderLimitToReach(posts.value, target);
    if (limit !== null && first !== undefined) {
      // 先頭から target まで、まとめて遡って読む（範囲を連続に保つ）
      const older = await api.getPosts(threadId, { beforePos: first.pos, limit });
      mergeAuthors(older.authors);
      posts.value = mergePosts(posts.value, older.posts);
    } else if (!posts.value.some((p) => p.pos === target.pos)) {
      await refreshNew();                     // 読み込んだ後に増えたレス
    }
    await nextTick();
    document.getElementById(`s-${target.stxid}`)?.scrollIntoView({ block: "start" });
    highlightPos.value = target.pos;
    clearTimeout(highlightTimer);
    highlightTimer = setTimeout(() => (highlightPos.value = null), 2000);
    if (updateHash) void router.replace({ hash: `#s-${target.stxid}` });
  } catch (e) {
    jumpError.value = e instanceof Error ? `引用先を読み込めませんでした（${e.message}）` : "引用先を読み込めませんでした";
  }
}

// ---- 書き込み欄 ----

const draft = ref("");
const formError = ref<string | null>(null);
const textarea = ref<HTMLTextAreaElement | null>(null);
const formSection = ref<HTMLElement | null>(null);
let draftLoaded = false;

/** 自分（Mpurse で接続中のアドレス）。表示の判定だけに使う */
const me = computed(() => mpurse.address.value);
const isAuthor = computed(() => me.value !== null && thread.value !== null && me.value === thread.value.author);
const canWrite = computed(() => thread.value?.state === "open");
const draftBytes = computed(() => byteLength(draft.value.replace(/\r\n?/g, "\n")));
const noMpurse = computed(() => mpurse.checked.value && !mpurse.present.value);

// 下書き：ストレージが使えるようになったら読み込み、以後は入力のたびに保存
watch(storage, (st) => {
  if (st === null || draftLoaded) return;
  draftLoaded = true;
  draft.value = st.drafts.get(draftKeys.post(threadId)) ?? draft.value;
}, { immediate: true });
watch(draft, (v) => storage.value?.drafts.set(draftKeys.post(threadId), v));

async function onQuote(stxid: string): Promise<void> {
  const el = textarea.value;
  const start = el?.selectionStart ?? draft.value.length;
  const end = el?.selectionEnd ?? draft.value.length;
  const r = insertQuote(draft.value, start, end, stxid);
  draft.value = r.text;
  await nextTick();
  formSection.value?.scrollIntoView({ block: "nearest" });
  el?.focus();
  el?.setSelectionRange(r.cursor, r.cursor);
}

async function submitPost(): Promise<void> {
  formError.value = null;
  const t = thread.value;
  const st = storage.value;
  if (t === null) return;
  const r = checkPostBody(draft.value);
  if (!r.ok) {
    formError.value = r.error;
    return;
  }
  if (st === null || !st.signRequest.set(postRequest(threadId, t.title, r.value, Date.now()))) {
    formError.value = "ブラウザの保存領域が使えないため送信できません（プライベートモードなど）";
    return;
  }
  await router.push({ name: "sign" });
}

// ---- 投げ銭 ----

const tipTarget = shallowRef<Post | null>(null);
const tipPresets = computed(() => storage.value?.tipPresets.get() ?? []);
const dust = computed(() => info.value?.dust ?? DUST);

function canTipTo(p: Post): boolean {
  return !noMpurse.value && p.author !== me.value;     // 自分のレスには投げられない（サーバーも 400 にする）
}

async function confirmTip(amount: number): Promise<void> {
  const t = thread.value;
  const target = tipTarget.value;
  const st = storage.value;
  tipTarget.value = null;
  if (t === null || target === null) return;
  if (owners.value.get(target.stxid) !== target.pos) return;    // 同じ stxid の古いレスがある（ボタンは無効）
  if (st === null || !st.signRequest.set(tipRequest(threadId, t.title, target, amount, Date.now()))) {
    jumpError.value = "ブラウザの保存領域が使えないため送信できません（プライベートモードなど）";
    return;
  }
  await router.push({ name: "sign" });
}

// ---- ライフサイクル ----

onMounted(async () => {
  window.addEventListener("scroll", closePopup, { passive: true });
  await run();
  const m = HASH_RE.exec(route.hash);
  if (m?.[1] !== undefined && thread.value !== null) await jumpTo(m[1], false);
});

onBeforeUnmount(() => {
  window.removeEventListener("scroll", closePopup);
  clearTimeout(hideTimer);
  clearTimeout(highlightTimer);
});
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
    <section class="thread-head">
      <h1 class="thread-title">{{ thread.title }}</h1>
      <PostBody
        v-if="thread.description !== ''"
        class="thread-desc"
        :text="thread.description"
        :missing="missing"
        @anchor-enter="showPopup"
        @anchor-leave="scheduleHide"
        @anchor-click="onAnchorClick"
      />
      <ul v-if="tags.length > 0" class="tags">
        <li v-for="t in tags" :key="t">{{ t }}</li>
      </ul>
      <div class="thread-meta">
        <span>作成 <AuthorName :address="thread.author" /></span>
        <time>{{ formatBlockTime(thread.created_at) }}</time>
        <span>レス {{ thread.post_count }}</span>
        <span>投げ銭 {{ formatMona(thread.tip_total) }} MONA</span>
        <span>手数料 {{ formatMona(thread.fee_total) }} MONA</span>
      </div>
      <nav class="view-switch">
        <RouterLink v-if="isAuthor" :to="{ name: 'thread-edit', params: { id: String(threadId) } }">説明を編集</RouterLink>
        <RouterLink v-if="!viewAll" :to="{ query: { view: 'all' } }">全件表示</RouterLink>
        <RouterLink v-else :to="{ query: {} }">最新{{ PAGE }}件に戻る</RouterLink>
      </nav>
    </section>

    <div v-if="canLoadOlder || olderError !== null" class="older">
      <button v-if="canLoadOlder" type="button" :disabled="loadingOlder" @click="loadOlder">
        {{ loadingOlder ? "読み込み中…" : `前の${PAGE}件` }}
      </button>
      <span v-if="olderError !== null" class="muted">{{ olderError }}</span>
    </div>

    <p v-if="posts.length === 0 && unconfirmed.length === 0" class="muted">まだレスがありません</p>
    <PostItem
      v-for="p in posts"
      :key="p.pos"
      :post="p"
      :anchor-id="owners.get(p.stxid) === p.pos ? `s-${p.stxid}` : undefined"
      :highlighted="highlightPos === p.pos"
      :missing="missing"
      :can-quote="canWrite"
      :can-tip="canTipTo(p)"
      :duplicate-stxid="owners.get(p.stxid) !== p.pos"
      @anchor-enter="showPopup"
      @anchor-leave="scheduleHide"
      @anchor-click="onAnchorClick"
      @quote="onQuote"
      @tip="tipTarget = $event"
    />

    <article v-for="p in unconfirmed" :key="p.txid" class="post pending" aria-label="承認待ちのレス">
      <header class="post-head">
        <span class="pending-label">承認待ち</span>
        <AuthorName :address="p.author" />
        <span class="post-stxid" :title="p.txid">{{ p.txid.slice(0, 8) }}</span>
      </header>
      <PostBody
        :text="p.body"
        :missing="missing"
        @anchor-enter="showPopup"
        @anchor-leave="scheduleHide"
        @anchor-click="onAnchorClick"
      />
    </article>

    <p v-if="jumpError !== null" class="notice">{{ jumpError }}</p>

    <section class="post-state">
      <p v-if="thread.state === 'full'" class="warn">{{ MAX_POSTS }}件に達しました。新しいスレを建ててください</p>
      <template v-else>
        <p v-if="thread.post_count >= WARN_POSTS_FROM" class="warn">
          新しいスレを建ててください。書き込みが重複する可能性があります（{{ MAX_POSTS }}件を超えた分は無効になります）
        </p>
        <p v-if="thread.state === 'waiting'" class="muted">
          高さ {{ thread.postable_height }} から書き込めます<template v-if="waitBlocks !== null">（あと {{ waitBlocks }} ブロック、約 {{ blocksToMinutes(waitBlocks) }} 分）</template>
        </p>
      </template>
    </section>

    <section v-if="canWrite" ref="formSection" class="post-form">
      <form @submit.prevent="submitPost">
        <textarea
          ref="textarea"
          v-model="draft"
          rows="5"
          placeholder="本文（引用はレスの「引用」ボタンで入れられます）"
          :disabled="noMpurse"
        ></textarea>
        <div class="form-foot">
          <span class="counter" :class="{ over: draftBytes > POST_MAX_BYTES }">{{ draftBytes }} / {{ POST_MAX_BYTES }} バイト</span>
          <button type="submit" :disabled="noMpurse || draftBytes === 0 || draftBytes > POST_MAX_BYTES">書き込む</button>
        </div>
        <p v-if="noMpurse" class="muted">書き込みには Mpurse（ブラウザ拡張）が必要です</p>
        <p v-if="formError !== null" class="error">{{ formError }}</p>
      </form>
    </section>
  </template>

  <TipDialog
    v-if="tipTarget !== null"
    :post="tipTarget"
    :presets="tipPresets"
    :dust="dust"
    @close="tipTarget = null"
    @confirm="confirmTip"
  />

  <QuotePopup
    v-if="popup !== null"
    :state="popup.state"
    :duplicates="popupDuplicates"
    :rect="popup.rect"
    @enter="cancelHide"
    @leave="scheduleHide"
    @close="closePopup"
    @jump="onPopupJump"
  />
</template>

<style scoped>
.thread-head {
  padding-bottom: 12px;
  border-bottom: 2px solid var(--line);
}
.thread-title {
  margin: 0 0 8px;
  font-size: 1.4em;
  overflow-wrap: anywhere;
}
.thread-desc { margin-bottom: 8px; }
.tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 0 0 8px;
  padding: 0;
  list-style: none;
}
.tags li {
  padding: 0 8px;
  border: 1px solid var(--line);
  border-radius: 999px;
  font-size: 0.85em;
}
.thread-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  color: var(--muted);
  font-size: 0.9em;
}
.view-switch { margin-top: 8px; font-size: 0.9em; }
.older { padding: 10px 0; text-align: center; }
.post.pending {
  padding: 10px 0;
  border-bottom: 1px dashed var(--line);
  opacity: 0.55;
}
.post.pending .post-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 10px;
  margin-bottom: 4px;
  font-size: 0.9em;
}
.pending-label {
  padding: 0 6px;
  border: 1px dashed var(--muted);
  border-radius: 4px;
  color: var(--muted);
}
.post.pending .post-stxid { color: var(--muted); font-family: monospace; }
.post-state { padding: 16px 0; }
.warn { color: var(--warn); font-weight: 600; }
.notice { color: var(--warn); }
.post-form textarea {
  width: 100%;
  font: inherit;
  padding: 8px;
  resize: vertical;
}
.form-foot { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-top: 4px; }
.counter { color: var(--muted); font-size: 0.85em; }
.counter.over { color: var(--error); font-weight: 700; }
.error { color: var(--error); }
.muted { color: var(--muted); }
</style>
