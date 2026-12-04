import { describe, expect, it } from "vitest";
import { answerMarkdown, segments, speakable } from "./speakable.js";

describe("speakable", () => {
  it("只念文字，代码块、表格、公式、图片、分割线整块跳过", () => {
    const md = [
      "## 结论",
      "",
      "这是**重点**，见[官方文档](https://example.com)和 https://example.com/x 。",
      "",
      "```python\nprint('hi')\n```",
      "",
      "| 名称 | 价格 |\n|---|---|\n| A | 1 |",
      "",
      "$$\nE = mc^2\n$$",
      "",
      "质能方程是 $E=mc^2$，用 `useState` 管状态",
      "",
      "![图](a.png)",
      "",
      "---",
      "",
      "- 第一点",
      "- 第二点：*斜体*",
      "",
      "> 引用的话",
    ].join("\n");
    expect(speakable(md)).toBe([
      "结论。",
      "这是重点，见官方文档和。",
      "质能方程是，用 useState 管状态。",
      "第一点。",
      "第二点：斜体。",
      "引用的话。",
    ].join("\n"));
  });

  it("空的、只有代码的没有可念的", () => {
    expect(speakable("")).toBe("");
    expect(speakable("```js\nx()\n```\n\n| a |\n|---|\n| 1 |")).toBe("");
  });

  it("已有标点的不再补句号", () => {
    expect(speakable("好的！\n\n真的吗？")).toBe("好的！\n真的吗？");
  });
});

describe("answerMarkdown", () => {
  it("只要正文，去掉引用角标", () => {
    const items = [
      { type: "text", id: 1, text: "我先查一下" },
      { type: "step", id: 2 },
      { type: "thinking", id: 3, text: "想想" },
      { type: "text", id: 4, text: "答案是 42[s1a2b3c]。" },
    ];
    expect(answerMarkdown(items)).toBe("答案是 42。");
  });
});

describe("segments", () => {
  it("按句子攒段，第一段短一些", () => {
    const s = "一二三四五。".repeat(30);
    const got = segments(s, 30, 12);
    expect(got.join("")).toBe(s);
    expect(got[0].length).toBeLessThanOrEqual(12);
    expect(got.every((x) => x.length <= 30)).toBe(true);
    expect(got.every((x) => x.endsWith("。"))).toBe(true);
  });

  it("一句太长按逗号切，还长就硬切", () => {
    const long = "啊".repeat(25) + "，" + "哦".repeat(70) + "。";
    const got = segments(long, 30, 30);
    expect(got.join("")).toBe(long);
    expect(got.every((x) => x.length <= 30)).toBe(true);
  });

  it("空文字没有段", () => {
    expect(segments("")).toEqual([]);
    expect(segments("\n\n")).toEqual([]);
  });
});
