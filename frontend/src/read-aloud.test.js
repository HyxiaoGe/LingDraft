import { describe, expect, it, vi } from "vitest";

vi.mock("./api.js", () => ({ synthesizeSpeech: vi.fn() }));
const { cachedSpeech } = await import("./read-aloud.js");

const bytes = (...xs) => new Uint8Array(xs).buffer;

describe("cachedSpeech", () => {
  it("同一段只问一次后端，每次给一份拷贝（解码会把 ArrayBuffer 交出去）", async () => {
    const fetcher = vi.fn(async () => bytes(1, 2, 3));
    const a = await cachedSpeech("你好。", null, fetcher);
    const b = await cachedSpeech("你好。", null, fetcher);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect([...new Uint8Array(b)]).toEqual([1, 2, 3]);
    expect(a).not.toBe(b);
    structuredClone(b, { transfer: [b] }); // 模拟 decodeAudioData 把 b 交出去
    const c = await cachedSpeech("你好。", null, fetcher);
    expect([...new Uint8Array(c)]).toEqual([1, 2, 3]);
  });

  it("失败的不记", async () => {
    const fail = vi.fn(async () => { throw new Error("502"); });
    await expect(cachedSpeech("坏了。", null, fail)).rejects.toThrow("502");
    const ok = vi.fn(async () => bytes(9));
    expect([...new Uint8Array(await cachedSpeech("坏了。", null, ok))]).toEqual([9]);
    expect(ok).toHaveBeenCalledTimes(1);
  });
});
