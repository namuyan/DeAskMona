<script setup lang="ts">
// 引用先のポップアップ（マウスオーバー／タップ）。位置は画面（viewport）の座標で受け取る。
import { computed } from "vue";
import type { Post } from "@/api/types";
import type { QuotePopupState } from "@/lib/quote";
import { formatBlockTime } from "@/lib/time";
import AuthorName from "./AuthorName.vue";
import PostBody from "./PostBody.vue";

const props = defineProps<{
  state: QuotePopupState;
  /** 読み込み済みの範囲で、stxid が同じ別のレスの件数（引用は最古のレスを指す） */
  duplicates?: number;
  /** アンカーの位置（getBoundingClientRect の値） */
  rect: { top: number; bottom: number; left: number };
}>();

const emit = defineEmits<{
  jump: [post: Post];
  close: [];
  enter: [];
  leave: [];
}>();

const WIDTH = 420;
const style = computed(() => {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const width = Math.min(WIDTH, vw - 16);
  const left = Math.max(8, Math.min(props.rect.left, vw - width - 8));
  // 下に余裕が無ければ上に出す
  const below = vh - props.rect.bottom;
  return below >= 180 || below >= props.rect.top
    ? { left: `${left}px`, top: `${props.rect.bottom + 4}px`, width: `${width}px` }
    : { left: `${left}px`, bottom: `${vh - props.rect.top + 4}px`, width: `${width}px` };
});
</script>

<template>
  <div
    class="quote-popup"
    role="dialog"
    :style="style"
    @pointerenter="emit('enter')"
    @pointerleave="emit('leave')"
  >
    <template v-if="props.state.kind === 'found'">
      <div class="quote-head">
        <span class="quote-no">{{ props.state.post.no }}</span>
        <AuthorName :address="props.state.post.author" />
        <time class="quote-time">{{ formatBlockTime(props.state.post.timestamp) }}</time>
      </div>
      <p v-if="(props.duplicates ?? 0) > 0" class="quote-dup">
        同じ stxid のレスが、ほかに {{ props.duplicates }} 件あります。引用は最も古いこのレスを指します。
      </p>
      <PostBody :text="props.state.post.body" :anchors="false" />
      <div class="quote-actions">
        <button type="button" @click="props.state.kind === 'found' && emit('jump', props.state.post)">このレスへ移動</button>
        <button type="button" @click="emit('close')">閉じる</button>
      </div>
    </template>
    <p v-else-if="props.state.kind === 'loading'" class="quote-msg">読み込み中…</p>
    <p v-else-if="props.state.kind === 'missing'" class="quote-msg">引用先のレスがありません</p>
    <p v-else class="quote-msg">{{ props.state.message }}</p>
  </div>
</template>

<style scoped>
.quote-popup {
  position: fixed;
  z-index: 20;
  max-height: 50vh;
  overflow: auto;
  padding: 8px 12px;
  background: var(--bg-raised);
  border: 1px solid var(--line);
  border-radius: 6px;
  box-shadow: 0 4px 16px rgb(0 0 0 / 0.2);
}
.quote-head {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: baseline;
  margin-bottom: 4px;
  font-size: 0.9em;
}
.quote-no { font-weight: 700; }
.quote-time { color: var(--muted); }
.quote-actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}
.quote-msg { margin: 0; color: var(--muted); }
.quote-dup { margin: 0 0 4px; color: var(--muted); font-size: 0.85em; }
</style>
