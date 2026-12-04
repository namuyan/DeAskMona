"""サンプルスレッドの台本（thread_*.txt）の読み込みと検査

このファイルはプロジェクトのコードにもノードにも依存しない（`run_sample.py check` は環境変数なしで動く）。
書式は台本の先頭のコメントを参照。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Mapping, Optional, Union

COIN = 100_000_000
DUST = 78_000                   # wat。投げ銭の下限（WebAPI と同じ）
POST_MAX_BYTES = 340            # レス本文（UI・WebAPI の制限）
POST_MIN_CHARS = 3              # レス本文（引用を除く）。短い相づちも許す（台本の方針。プロトコルの下限は1バイト）
TITLE_MAX_CHARS = 30
TITLE_MAX_BYTES = 96
THREAD_TEXT_MAX_BYTES = 360     # title＋description（区切りの改行を除く）
NAME_MAX_CHARS = 15
NAME_MAX_BYTES = 48
MAX_POSTS = 1000
PROFILE_KEYS = ("name", "bio", "icon", "url1", "url2")
STXID_LEN = 8                   # 引用 >>xxxxxxxx の16進の桁数
OP_RETURN_MAX = 80
MULTISIG_BYTES = 96             # マルチシグ1出力（3鍵 × 32バイト）
POST_OVERHEAD = 6 + 4 + 1       # Header ＋ thread_id ＋ compress_ver

QUOTE_RE = re.compile(r">>(p\d+)")
_HEADER_RE = re.compile(r"^\[(thread|profile|tip|p\d+)\]\s*(.*)$")
_TIP_RE = re.compile(r"^(\S+)\s*->\s*(p\d+)\s+([0-9.]+)$")
_ROUND_RE = re.compile(r"^==\s*round\s+(\d+)\s*$")
_CONTROL = re.compile("[\x00-\x09\x0b-\x1f\x7f]")


class ScriptError(ValueError):
    pass


@dataclass(frozen=True)
class ThreadEntry:
    author: str
    title: str
    description: str
    line: int

    @property
    def key(self) -> str:
        return "thread"


@dataclass(frozen=True)
class ProfileEntry:
    author: str
    values: dict[str, str]
    line: int

    @property
    def key(self) -> str:
        return f"profile:{self.author}:{self.line}"


@dataclass(frozen=True)
class PostEntry:
    label: str          # p1, p2, ...
    author: str
    body: str           # >>pN を含む（送信時に置き換える）
    line: int

    @property
    def key(self) -> str:
        return self.label

    @property
    def quotes(self) -> list[str]:
        return QUOTE_RE.findall(self.body)


@dataclass(frozen=True)
class TipEntry:
    index: int          # 台本の中の通番（1から）
    author: str
    target: str         # レスの label
    amount: int         # wat
    line: int

    @property
    def key(self) -> str:
        return f"tip{self.index}"


Entry = Union[ThreadEntry, ProfileEntry, PostEntry, TipEntry]


@dataclass
class Round:
    index: int
    line: int
    entries: list[Entry] = field(default_factory=list)


@dataclass
class Script:
    path: Path
    rounds: list[Round]

    @property
    def thread(self) -> ThreadEntry:
        for r in self.rounds:
            for e in r.entries:
                if isinstance(e, ThreadEntry):
                    return e
        raise ScriptError("[thread] がありません")

    def entries(self) -> list[Entry]:
        return [e for r in self.rounds for e in r.entries]

    def posts(self) -> list[PostEntry]:
        return [e for e in self.entries() if isinstance(e, PostEntry)]

    def tips(self) -> list[TipEntry]:
        return [e for e in self.entries() if isinstance(e, TipEntry)]

    def profiles(self) -> list[ProfileEntry]:
        return [e for e in self.entries() if isinstance(e, ProfileEntry)]

    def round_of(self) -> dict[str, int]:
        """エントリの key → ラウンド番号"""
        return {e.key: r.index for r in self.rounds for e in r.entries}

    def authors(self) -> set[str]:
        return {e.author for e in self.entries()}


# ================================================================================
# 本文
# ================================================================================

def resolve_body(body: str, stxids: Mapping[str, str]) -> str:
    """>>pN を >>stxid（8桁）に置き換える。未送信の引用先があれば KeyError"""
    return QUOTE_RE.sub(lambda m: ">>" + stxids[m.group(1)], body)


def body_bytes(body: str) -> int:
    """置き換え後の UTF-8 のバイト数"""
    return len(QUOTE_RE.sub(">>" + "x" * STXID_LEN, body).encode("utf-8"))


def body_chars(body: str) -> int:
    """引用（>>pN と直後の空白）を除いた文字数（コードポイント）"""
    return len(re.sub(r">>p\d+\s*", "", body).strip())


def parse_amount(s: str) -> int:
    """MONA の小数 → wat"""
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ScriptError(f"金額が読めません: {s}") from None
    wat = d * COIN
    if wat != wat.to_integral_value():
        raise ScriptError(f"金額の小数が8桁を超えています: {s}")
    return int(wat)


def estimate_post_cost(data_size: int) -> tuple[int, int]:
    """(手数料, dust) の概算（wat）。層D の実測（短いレス 約222,000、340バイトのレス 609,000 + dust 234,000）に合わせた"""
    fee = 180_000 + 1_250 * data_size
    extra = max(0, data_size - OP_RETURN_MAX)
    outputs = -(-extra // MULTISIG_BYTES)
    return fee, outputs * DUST


# ================================================================================
# 読み込み
# ================================================================================

def parse(path: Path) -> Script:
    rounds: list[Round] = []
    current: Optional[tuple[str, str, int, list[str]]] = None     # (種類, ヘッダーの残り, 行, 本文)
    tip_no = 0

    def flush() -> None:
        nonlocal current, tip_no
        if current is None:
            return
        kind, head, line, lines = current
        current = None
        while lines and lines[-1] == "":
            lines.pop()
        if not rounds:
            raise ScriptError(f"{line} 行目: == round の前にエントリがあります")
        entry: Entry
        if kind == "tip":
            m = _TIP_RE.match(head)
            if m is None:
                raise ScriptError(f"{line} 行目: [tip] は「投げ主 -> pN 額」の形で書いてください: {head}")
            if lines:
                raise ScriptError(f"{line} 行目: [tip] に本文は書けません")
            tip_no += 1
            entry = TipEntry(tip_no, m.group(1), m.group(2), parse_amount(m.group(3)), line)
        else:
            author = head.strip()
            if not author or " " in author:
                raise ScriptError(f"{line} 行目: 投稿者を1つ書いてください: [{kind}] {head}")
            if kind == "thread":
                if not lines:
                    raise ScriptError(f"{line} 行目: [thread] の次の行にタイトルを書いてください")
                entry = ThreadEntry(author, lines[0], "\n".join(lines[1:]), line)
            elif kind == "profile":
                values: dict[str, str] = {}
                for i, s in enumerate(lines):
                    if "=" not in s:
                        raise ScriptError(f"{line + 1 + i} 行目: プロフィールは key=value で書いてください: {s}")
                    k, v = s.split("=", 1)
                    if k in values:
                        raise ScriptError(f"{line + 1 + i} 行目: key {k} が重複しています")
                    values[k] = v
                entry = ProfileEntry(author, values, line)
            else:
                entry = PostEntry(kind, author, "\n".join(lines), line)
        rounds[-1].entries.append(entry)

    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    for no, line in enumerate(text.split("\n"), start=1):
        if line.startswith("#"):
            continue
        m = _ROUND_RE.match(line)
        if m is not None:
            flush()
            rounds.append(Round(int(m.group(1)), no))
            continue
        h = _HEADER_RE.match(line)
        if h is not None:
            flush()
            current = (h.group(1), h.group(2), no, [])
            continue
        if current is not None:
            current[3].append(line)
        elif line.strip():
            raise ScriptError(f"{no} 行目: ヘッダーの外に文字があります: {line}")
    flush()
    return Script(path, rounds)


# ================================================================================
# 検査
# ================================================================================

def check(script: Script, users: Optional[set[str]] = None) -> list[str]:
    """規則に合わないところの一覧（空なら OK）。users を渡すと投稿者の名前も確かめる"""
    errors: list[str] = []

    def err(line: int, msg: str) -> None:
        errors.append(f"{line} 行目: {msg}")

    # ラウンド
    prev = -1
    for r in script.rounds:
        if r.index <= prev:
            err(r.line, f"round の番号は増えていく必要があります（{prev} の次が {r.index}）")
        prev = r.index
        if not r.entries:
            err(r.line, f"round {r.index} が空です")

    entries = script.entries()
    threads = [e for e in entries if isinstance(e, ThreadEntry)]
    if len(threads) != 1:
        errors.append(f"[thread] はちょうど1つ必要です（{len(threads)} 個）")
    round_of = script.round_of()
    first_round = script.rounds[0].index if script.rounds else 0

    for e in entries:
        if users is not None and e.author not in users:
            err(e.line, f"知らない投稿者です: {e.author}（使えるのは {', '.join(sorted(users))}）")

    # スレッド
    for th in threads:
        if round_of[th.key] != first_round:
            err(th.line, "[thread] は最初の round に置いてください")
        n, b = len(th.title), len(th.title.encode("utf-8"))
        if not 1 <= n <= TITLE_MAX_CHARS or b > TITLE_MAX_BYTES:
            err(th.line, f"タイトルは {TITLE_MAX_CHARS} 文字・{TITLE_MAX_BYTES} バイト以内です（{n} 文字・{b} バイト）")
        total = b + len(th.description.encode("utf-8"))
        if total > THREAD_TEXT_MAX_BYTES:
            err(th.line, f"タイトル＋説明は {THREAD_TEXT_MAX_BYTES} バイト以内です（{total}）")
        if _CONTROL.search(th.title + th.description):
            err(th.line, "タイトル・説明に制御文字があります")

    # プロフィール
    for pr in script.profiles():
        if not pr.values:
            err(pr.line, "プロフィールに key=value がありません")
        for k, v in pr.values.items():
            if k not in PROFILE_KEYS:
                err(pr.line, f"プロフィールの key {k} は使えません（{', '.join(PROFILE_KEYS)}）")
            if k == "name" and (len(v) > NAME_MAX_CHARS or len(v.encode("utf-8")) > NAME_MAX_BYTES):
                err(pr.line, f"name は {NAME_MAX_CHARS} 文字・{NAME_MAX_BYTES} バイト以内です: {v}")

    # レス
    posts = script.posts()
    labels: dict[str, PostEntry] = {}
    for post in posts:
        if post.label in labels:
            err(post.line, f"{post.label} が重複しています（{labels[post.label].line} 行目）")
        labels[post.label] = post
        if round_of[post.key] == first_round:
            err(post.line, "レスはスレ立ての次の round から置いてください（K ブロック待つため）")
        b = body_bytes(post.body)
        if not 1 <= b <= POST_MAX_BYTES:
            err(post.line, f"{post.label}: 本文は {POST_MAX_BYTES} バイト以内です（{b} バイト）")
        n = body_chars(post.body)
        if n < POST_MIN_CHARS:
            err(post.line, f"{post.label}: 本文は引用を除いて {POST_MIN_CHARS} 文字以上にしてください（{n} 文字）")
        if _CONTROL.search(post.body):
            err(post.line, f"{post.label}: 本文に制御文字があります")
    if len(posts) > MAX_POSTS:
        errors.append(f"レスは {MAX_POSTS} 件までです（{len(posts)} 件）")
    for post in posts:
        for q in post.quotes:
            if q not in labels:
                err(post.line, f"{post.label}: 引用先 {q} がありません")
            elif round_of[q] >= round_of[post.key]:
                err(post.line, f"{post.label}: 引用先 {q} は前の round のレスにしてください")

    # 投げ銭
    for tp in script.tips():
        target = labels.get(tp.target)
        if target is None:
            err(tp.line, f"投げ銭先 {tp.target} がありません")
            continue
        if round_of[tp.target] >= round_of[tp.key]:
            err(tp.line, f"投げ銭先 {tp.target} は前の round のレスにしてください")
        if target.author == tp.author:
            err(tp.line, f"自分のレス（{tp.target}）には投げ銭できません")
        if tp.amount < DUST:
            err(tp.line, f"投げ銭は {DUST / COIN:.8f} MONA（dust）以上です")
    return errors


def summary(script: Script) -> list[str]:
    """台本の概要（件数・長さ・費用の概算）"""
    posts, tips = script.posts(), script.tips()
    lines = [f"台本: {script.path.name}  タイトル「{script.thread.title}」（スレ主 {script.thread.author}）",
             f"  ラウンド {len(script.rounds)}  レス {len(posts)}  投げ銭 {len(tips)}  プロフィール {len(script.profiles())}"]
    by_author: dict[str, int] = {}
    for p in posts:
        by_author[p.author] = by_author.get(p.author, 0) + 1
    lines.append("  投稿者ごとのレス: " + "、".join(f"{a} {n}" for a, n in sorted(by_author.items())))
    sizes = [body_bytes(p.body) for p in posts]
    short = sum(1 for b in sizes if b + POST_OVERHEAD <= OP_RETURN_MAX)
    chars = [body_chars(p.body) for p in posts]
    if posts:
        lines.append(f"  本文: {min(chars)}〜{max(chars)} 文字（平均 {sum(chars) / len(chars):.0f}）、"
                     f"{min(sizes)}〜{max(sizes)} バイト。OP_RETURN だけで済むもの {short} 件")
    amounts: dict[int, int] = {}
    for t in tips:
        amounts[t.amount] = amounts.get(t.amount, 0) + 1
    lines.append("  投げ銭: " + "、".join(f"{a / COIN:.8f}".rstrip("0") + f" MONA × {n}"
                                          for a, n in sorted(amounts.items(), reverse=True)))
    fee = dust = 0
    for b in sizes:
        f, d = estimate_post_cost(b + POST_OVERHEAD)
        fee, dust = fee + f, dust + d
    other = (len(tips) + len(script.profiles()) + 1) * 260_000      # 投げ銭・プロフィール・スレ立て（概算）
    lines.append(f"  費用の概算: 手数料 {(fee + other) / COIN:.4f} MONA ＋ dust {dust / COIN:.4f} MONA"
                 f"（投げ銭 {sum(t.amount for t in tips) / COIN:.4f} MONA はアカウントの間を動くだけ）")
    return lines
