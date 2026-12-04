import { describe, expect, it } from "vitest";
import { heard, pcmBytes, placeText, speechErrorText } from "./speech.js";

describe("placeText：转出来的字接在已有的后面", () => {
  it("空着就用转出来的", () => {
    expect(placeText("", "  你好 ")).toBe("你好");
    expect(placeText("", "   ")).toBe("");
  });
  it("已有的字不动，中间补一个空格", () => {
    expect(placeText("已有", "你好")).toBe("已有 你好");
    expect(placeText("已有 ", "你好")).toBe("已有 你好");
    expect(placeText("已有\n", "你好")).toBe("已有\n你好");
  });
  it("没转出字就保持原样", () => {
    expect(placeText("已有", "  ")).toBe("已有");
  });
});

describe("heard：太短、几乎没声音的不送去识别", () => {
  it("一整秒的静音", () => {
    expect(heard([new Int16Array(16000)])).toBe(false);
  });
  it("有声音但不到 0.3 秒", () => {
    const short = new Int16Array(1600);
    short.fill(8000);
    expect(heard([short])).toBe(false);
  });
  it("够长、也听得见", () => {
    const loud = new Int16Array(16000);
    loud.fill(3000);
    expect(heard([loud])).toBe(true);
  });
});

describe("pcmBytes：小端 int16", () => {
  it("拼成一段", () => {
    const bytes = pcmBytes([Int16Array.of(1, -2), Int16Array.of(256)]);
    expect([...bytes]).toEqual([1, 0, 254, 255, 0, 1]);
  });
});

describe("speechErrorText：说人话，不露后端原话", () => {
  it("权限、设备和没听清", () => {
    expect(speechErrorText({ name: "NotAllowedError" })).toBe("没有麦克风权限，可以在浏览器里允许后再试");
    expect(speechErrorText({ name: "NotFoundError" })).toBe("没找到麦克风");
    expect(speechErrorText({ detail: { code: "speech_empty" } })).toBe("没听清，再说一次");
    expect(speechErrorText({ detail: { code: "speech_too_long" } })).toBe("一次最多说 60 秒");
  });
  it("别的失败用同一句，不用后端的原话", () => {
    expect(speechErrorText({ status: 502, message: "upstream exploded" })).toBe("没转成文字，稍后再试");
  });
});
