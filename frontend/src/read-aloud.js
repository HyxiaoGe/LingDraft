// 语音朗读的播放：同一时间只念一条。点“朗读”开始，再点一下（或点别的回答的朗读、离开这段对话）停下。
// 要念的文字切成一段段（见 speakable.js），一段段问后端要 mp3，念着这段时先要下一段，接着念不卡。
// 用 Web Audio 放：AudioContext 在点按钮那一下建好、resume，之后异步拿到的音频也能出声（Safari 不在点击里的 audio.play() 会被拦）。
import { synthesizeSpeech } from "./api.js";
import { segments, speakable } from "./speakable.js";

// 每条回答的朗读状态：idle / loading（在要第一段）/ playing / error（没念成，一会儿回到 idle）/ empty（没有能念的字）
let cur = null; // {key, state, stop}
const listeners = new Set();
let ctx = null;

function set(next) {
  cur = next;
  listeners.forEach((fn) => fn());
}

export const readState = (key) => (cur?.key === key ? cur.state : "idle");
export function subscribeRead(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function stopReading(key) {
  if (!cur || (key && cur.key !== key)) return;
  cur.stop?.();
  set(null);
}

function audioContext() {
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return null;
  if (!ctx || ctx.state === "closed") ctx = new AC();
  ctx.resume?.().catch(() => {});
  return ctx;
}

// 在点击里调：markdown 是这条回答的正文（见 speakable.answerMarkdown）
export function toggleRead(key, markdown) {
  if (cur?.key === key && (cur.state === "loading" || cur.state === "playing")) {
    stopReading();
    return;
  }
  stopReading();
  const ac = audioContext();
  const parts = segments(speakable(markdown));
  if (!ac || !parts.length) {
    flash(key, ac ? "empty" : "error");
    return;
  }
  const abort = new AbortController();
  let source = null;
  const me = {
    key,
    state: "loading",
    stop: () => {
      abort.abort();
      try {
        source?.stop();
      } catch {
        // 还没开始或已经停了
      }
    },
  };
  set(me);
  const alive = () => cur === me && !abort.signal.aborted;
  const fetchPart = (i) => cachedSpeech(parts[i], abort.signal).then((buf) => ac.decodeAudioData(buf));
  const play = (buffer) => new Promise((resolve) => {
    source = ac.createBufferSource();
    source.buffer = buffer;
    source.connect(ac.destination);
    source.onended = resolve;
    source.start();
  });

  (async () => {
    let next = fetchPart(0);
    for (let i = 0; i < parts.length; i++) {
      const buffer = await next;
      if (!alive()) return;
      next = i + 1 < parts.length ? fetchPart(i + 1) : null;
      next?.catch(() => {}); // 先要着；出错等轮到它时再抛
      if (me.state !== "playing") {
        me.state = "playing";
        set(me);
      }
      await play(buffer);
      if (!alive()) return;
    }
    set(null);
  })().catch(() => {
    if (alive()) flash(key, "error");
  });
}

function flash(key, state) {
  const me = { key, state };
  set(me);
  setTimeout(() => cur === me && set(null), 2000);
}

// 这一页里念过的段：同一段再念不再问后端（后端也存着，见 app/tts.py，这层省的是来回）。存的是 mp3，
// 解码会把 ArrayBuffer 交出去，所以每次给一份拷贝。超过 MEM_MAX 字节从最久没用的删起，刷新就没了
const MEM_MAX = 20 * 1024 * 1024;
const mem = new Map(); // text → ArrayBuffer，Map 的顺序就是最近用过的在后面
let memBytes = 0;

export async function cachedSpeech(text, signal, fetcher = synthesizeSpeech) {
  const hit = mem.get(text);
  if (hit) {
    mem.delete(text);
    mem.set(text, hit);
    return hit.slice(0);
  }
  const buf = await fetcher(text, signal);
  if (!mem.has(text) && buf.byteLength <= MEM_MAX) {
    mem.set(text, buf.slice(0));
    memBytes += buf.byteLength;
    for (const [k, v] of mem) {
      if (memBytes <= MEM_MAX) break;
      mem.delete(k);
      memBytes -= v.byteLength;
    }
  }
  return buf;
}
