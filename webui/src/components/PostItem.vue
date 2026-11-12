<script setup lang="ts">
// 1件のレス。引用ボタン（書き込み欄に >>stxid を入れる）と投げ銭ボタンは、使えるときだけ出す
import type { Post } from "@/api/types";
import { formatMona } from "@/lib/money";
import { formatBlockTime } from "@/lib/time";
import AuthorName from "./AuthorName.vue";
import PostBody from "./PostBody.vue";

const props = defineProps<{
  post: Post;
  /** stxid が同じレスのうち最古のものだけ id（s-<stxid>）を持つ */
  anchorId?: string;
  highlighted?: boolean;
  missing: ReadonlySet<string>;
  canQuote?: boolean;
  canTip?: boolean;
  /** 同じ stxid の、より古いレスがある（投げ銭はプロトコル上そちらに付くので、ボタンを無効にする） */
  duplicateStxid?: boolean;
}>();

const emit = defineEmits<{
  anchorEnter: [stxid: string, el: HTMLElement];
  anchorLeave: [];
  anchorClick: [stxid: string, el: HTMLElement, touch: boolean];
  quote: [stxid: string];
  tip: [post: Post];
}>();
</script>

<template>
  <article :id="props.anchorId" class="post" :class="{ highlighted: props.highlighted }">
    <header class="post-head">
      <span class="post-no">{{ props.post.no }}</span>
      <AuthorName :address="props.post.author" />
      <time class="post-time">{{ formatBlockTime(props.post.timestamp) }}</time>
      <span class="post-stxid" :title="props.post.txid">{{ props.post.stxid }}</span>
      <span v-if="props.duplicateStxid" class="post-dup">stxid が重複しています</span>
      <span v-if="props.post.tip_total > 0" class="post-tip">投げ銭 {{ formatMona(props.post.tip_total) }} MONA</span>
      <span class="post-fee">手数料 {{ formatMona(props.post.fee) }}</span>
      <span class="post-actions">
        <button v-if="props.canQuote" type="button" @click="emit('quote', props.post.stxid)">引用</button>
        <button
          v-if="props.canTip"
          type="button"
          :disabled="props.duplicateStxid"
          :title="props.duplicateStxid ? 'stxid が同じ、より古いレスがあるため、このレスには投げ銭できません' : undefined"
          @click="emit('tip', props.post)"
        >投げ銭</button>
      </span>
    </header>
    <PostBody
      :text="props.post.body"
      :missing="props.missing"
      @anchor-enter="(s, el) => emit('anchorEnter', s, el)"
      @anchor-leave="emit('anchorLeave')"
      @anchor-click="(s, el, touch) => emit('anchorClick', s, el, touch)"
    />
  </article>
</template>

<style scoped>
.post {
  padding: 10px 0;
  border-bottom: 1px solid var(--line);
  scroll-margin-top: 72px;
}
.post.highlighted {
  background: var(--highlight);
  transition: background 1.5s;
}
.post-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 10px;
  margin-bottom: 4px;
  font-size: 0.9em;
}
.post-no { font-weight: 700; }
.post-time, .post-fee, .post-stxid { color: var(--muted); }
.post-stxid { font-family: ui-monospace, monospace; font-size: 0.85em; }
.post-fee { font-size: 0.85em; }
.post-tip { color: var(--tip); font-weight: 600; }
.post-dup { color: var(--muted); font-size: 0.85em; }
.post-actions { display: inline-flex; gap: 6px; margin-left: auto; }
.post-actions button { font-size: 0.85em; padding: 0 8px; }
</style>
