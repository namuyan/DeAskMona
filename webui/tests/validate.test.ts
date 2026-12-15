import { describe, expect, it } from "vitest";
import { anchorsIn, parseBody, trimUrlTail } from "@/lib/body";
import { isSingleEmoji } from "@/lib/emoji";
import { isValidUrl } from "@/lib/url";
import emojiCases from "../../testdata/emoji_cases.json";
import {
  checkBio, checkDescription, checkIcon, checkKvSize, checkName, checkPostBody, checkTags, checkTipAmount,
  checkTitle, checkUrl, descriptionMaxBytes, kvDataSize, splitTags,
} from "@/lib/validate";

describe("validate", () => {
  it("タイトル：1〜30文字かつ96バイト、改行不可", () => {
    expect(checkTitle("雑談スレ")).toEqual({ ok: true, value: "雑談スレ" });
    expect(checkTitle("").ok).toBe(false);
    expect(checkTitle("a".repeat(30)).ok).toBe(true);
    expect(checkTitle("a".repeat(31)).ok).toBe(false);
    expect(checkTitle("😀".repeat(24)).ok).toBe(true);      // 96 バイト
    expect(checkTitle("😀".repeat(25)).ok).toBe(false);     // 25 文字だが 100 バイト
    expect(checkTitle("a\nb").ok).toBe(false);
    expect(checkTitle("a\r\nb").ok).toBe(false);
    expect(checkTitle("a\tb").ok).toBe(false);
  });
  it("説明：タイトルとの合計 360 バイト", () => {
    expect(descriptionMaxBytes("a".repeat(96))).toBe(264);
    expect(checkDescription("x".repeat(264), "a".repeat(96)).ok).toBe(true);
    expect(checkDescription("x".repeat(265), "a".repeat(96)).ok).toBe(false);
    expect(checkDescription("", "t")).toEqual({ ok: true, value: "" });
    expect(checkDescription("a\r\nb", "t")).toEqual({ ok: true, value: "a\nb" });
  });
  it("本文：1〜340バイト、改行可", () => {
    expect(checkPostBody("こんにちは\n>>49fcf731")).toMatchObject({ ok: true });
    expect(checkPostBody("").ok).toBe(false);
    expect(checkPostBody(" \n ").ok).toBe(false);
    expect(checkPostBody("あ".repeat(113)).ok).toBe(true);   // 339 バイト
    expect(checkPostBody("a".repeat(340)).ok).toBe(true);
    expect(checkPostBody("a".repeat(341)).ok).toBe(false);
    expect(checkPostBody("a\u0000").ok).toBe(false);
    expect(checkPostBody("\uD83D").ok).toBe(false);
  });
  it("タグ：正規化・空・重複・5個まで", () => {
    expect(checkTags(" 雑談 , monacoin ")).toEqual({ ok: true, value: "雑談,monacoin" });
    expect(checkTags("")).toEqual({ ok: true, value: "" });
    expect(checkTags("a,,b").ok).toBe(false);
    expect(checkTags("a,b,a").ok).toBe(false);
    expect(checkTags("a,b,c,d,e").ok).toBe(true);
    expect(checkTags("a,b,c,d,e,f").ok).toBe(false);
    expect(checkTags("a\nb").ok).toBe(false);
    expect(splitTags("a, b,,c")).toEqual(["a", "b", "c"]);
    expect(splitTags(undefined)).toEqual([]);
  });
  it("名前：15文字かつ48バイト、空は削除", () => {
    expect(checkName("")).toEqual({ ok: true, value: "" });
    expect(checkName("あ".repeat(15)).ok).toBe(true);        // 45 バイト
    expect(checkName("あ".repeat(16)).ok).toBe(false);
    expect(checkName("😀".repeat(12)).ok).toBe(true);        // 48 バイト
    expect(checkName("😀".repeat(13)).ok).toBe(false);       // 13 文字だが 52 バイト
    expect(checkName("a\nb").ok).toBe(false);
  });
  it("自己紹介：改行可、制御文字不可", () => {
    expect(checkBio("よろしく\nお願いします").ok).toBe(true);
    expect(checkBio("a\u0007").ok).toBe(false);
  });
  it("アイコンと URL", () => {
    expect(checkIcon(" 😀 ")).toEqual({ ok: true, value: "😀" });
    expect(checkIcon("").ok).toBe(true);
    expect(checkIcon("あ").ok).toBe(false);
    expect(checkUrl("https://example.com/").ok).toBe(true);
    expect(checkUrl("javascript:alert(1)").ok).toBe(false);
    expect(checkUrl("").ok).toBe(true);
  });
  it("投げ銭額", () => {
    expect(checkTipAmount(78_000)).toEqual({ ok: true, value: 78_000 });
    expect(checkTipAmount(77_999).ok).toBe(false);
    expect(checkTipAmount(null).ok).toBe(false);
  });
  it("key-value のデータ長（サーバーの encode_kv と同じ）", () => {
    // Header 6 + thread_id 4 + compress 1 + (1 + "tags\na,b" 8) = 20
    expect(kvDataSize({ tags: "a,b" }, true)).toBe(20);
    // 253 バイトのエントリは CompactSize が 3 バイト
    expect(kvDataSize({ bio: "x".repeat(249) }, false)).toBe(6 + 1 + 3 + 253);
    expect(checkKvSize({ bio: "x".repeat(354) }, false)).toBeNull();   // 368
    expect(checkKvSize({ bio: "x".repeat(355) }, false)).toContain("長すぎます");
  });
});

describe("url", () => {
  it("通るもの", () => {
    for (const s of [
      "http://example.com", "https://example.com/a?b=1#c", "HTTPS://Example.COM", "https://example.com:8080/",
      "https://例え.jp/パス", "https://x.com/user_name", "https://example.com/(foo)",
    ]) expect(isValidUrl(s)).toBe(true);
  });
  it("通らないもの", () => {
    for (const s of [
      "", "example.com", "ftp://example.com", "javascript:alert(1)", "https://", "https:///path",
      "https://good@evil.com", "https://@evil.com", "https://a:b@evil.com", "https://exa mple.com",
      "https://example.com/　", "https://example.com/\"x", "https://example.com/'x", "https://example.com/<x>",
      "https://example.com/`x", "https://example.com\\@evil", "https://example.com:99999/", "https:example.com",
      "http://example.com/\n",
    ]) expect(isValidUrl(s)).toBe(false);
  });
});

describe("emoji", () => {
  // testdata/emoji_cases.json は emoji_checker.py のテストと共有する（FABLE_REPORT_PERI の P-4）
  for (const c of emojiCases.ok) {
    it(`通る：${c.note}`, () => expect(isSingleEmoji(c.s)).toBe(true));
  }
  for (const c of emojiCases.ng) {
    it(`通らない：${c.note}`, () => expect(isSingleEmoji(c.s)).toBe(false));
  }
  it("ケースが読めている", () => {
    expect(emojiCases.ok.length).toBeGreaterThanOrEqual(10);
    expect(emojiCases.ng.length).toBeGreaterThanOrEqual(10);
  });
});

describe("body", () => {
  it("テキストだけ", () => {
    expect(parseBody("こんにちは")).toEqual([{ kind: "text", text: "こんにちは" }]);
    expect(parseBody("")).toEqual([]);
  });
  it("引用アンカー：小文字8桁、9桁以上は不可", () => {
    expect(parseBody(">>49fcf731 どうも")).toEqual([
      { kind: "anchor", text: ">>49fcf731", stxid: "49fcf731" },
      { kind: "text", text: " どうも" },
    ]);
    expect(parseBody(">>49FCF731")).toEqual([{ kind: "text", text: ">>49FCF731" }]);
    expect(parseBody(">>49fcf731a")).toEqual([{ kind: "text", text: ">>49fcf731a" }]);
    expect(parseBody(">>49fcf73")).toEqual([{ kind: "text", text: ">>49fcf73" }]);
    expect(parseBody(">>>49fcf731")).toEqual([
      { kind: "text", text: ">" },
      { kind: "anchor", text: ">>49fcf731", stxid: "49fcf731" },
    ]);
    expect(parseBody(">>49fcf731です")[0]).toEqual({ kind: "anchor", text: ">>49fcf731", stxid: "49fcf731" });
  });
  it("自己紹介ではアンカーを作らない", () => {
    expect(parseBody(">>49fcf731", { anchors: false })).toEqual([{ kind: "text", text: ">>49fcf731" }]);
  });
  it("URL：日本語・空白で終わり、末尾の句読点は含めない", () => {
    expect(parseBody("見て https://example.com/a?b=1 です")).toEqual([
      { kind: "text", text: "見て " },
      { kind: "url", text: "https://example.com/a?b=1", href: "https://example.com/a?b=1" },
      { kind: "text", text: " です" },
    ]);
    expect(parseBody("https://example.com/です")).toEqual([
      { kind: "url", text: "https://example.com/", href: "https://example.com/" },
      { kind: "text", text: "です" },
    ]);
    expect(parseBody("（https://example.com）")[1]).toEqual(
      { kind: "url", text: "https://example.com", href: "https://example.com" });
    expect(parseBody("see https://example.com.")).toEqual([
      { kind: "text", text: "see " },
      { kind: "url", text: "https://example.com", href: "https://example.com" },
      { kind: "text", text: "." },
    ]);
    expect(parseBody("(https://en.wikipedia.org/wiki/Foo_(bar))")).toEqual([
      { kind: "text", text: "(" },
      { kind: "url", text: "https://en.wikipedia.org/wiki/Foo_(bar)", href: "https://en.wikipedia.org/wiki/Foo_(bar)" },
      { kind: "text", text: ")" },
    ]);
  });
  it("危ない URL はリンクにしない", () => {
    expect(parseBody("https://good@evil.com")).toEqual([{ kind: "text", text: "https://good@evil.com" }]);
    expect(parseBody("javascript:alert(1)")).toEqual([{ kind: "text", text: "javascript:alert(1)" }]);
    expect(parseBody("https://")).toEqual([{ kind: "text", text: "https://" }]);
    expect(parseBody("<a href=\"https://x.com\">")).toEqual([
      { kind: "text", text: "<a href=\"" },
      { kind: "url", text: "https://x.com", href: "https://x.com" },
      { kind: "text", text: "\">" },
    ]);
  });
  it("アンカーと URL の混在", () => {
    const segs = parseBody(">>49fcf731\nhttps://example.com\n>>0000000a");
    expect(segs.map((s) => s.kind)).toEqual(["anchor", "text", "url", "text", "anchor"]);
    expect(anchorsIn(">>49fcf731 >>0000000a >>49fcf731")).toEqual(["49fcf731", "0000000a"]);
  });
  it("trimUrlTail", () => {
    expect(trimUrlTail("https://a.com/x).")).toBe("https://a.com/x");
    expect(trimUrlTail("https://a.com/[x]")).toBe("https://a.com/[x]");
  });
});
