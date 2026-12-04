// 语音输入：点一下开始听，再点一下停。录的是 16 kHz 16-bit 单声道 PCM（见 pcm-worklet.js），
// 说完整段交给后端转成文字，填进输入框。不在说话的过程里往外冒字。
// 取消、换对话、页面关掉都要把麦克风停掉，已经写着的字不动。

const MAX_MS = 60_000;
const MIN_SAMPLES = 16000 * 0.3;
const MIN_RMS = 0.01; // 安静到几乎没声音就不送去识别

export function placeText(prev, said) {
  const add = (said || "").replace(/\s+/g, " ").trim();
  if (!add) return prev || "";
  if (!prev) return add;
  return /\s$/.test(prev) ? prev + add : `${prev} ${add}`;
}

export function speechErrorText(e) {
  const name = e?.name;
  if (name === "NotAllowedError" || name === "PermissionDeniedError" || name === "SecurityError") {
    return "没有麦克风权限，可以在浏览器里允许后再试";
  }
  if (name === "NotFoundError") return "没找到麦克风";
  if (name === "NotReadableError") return "麦克风打不开，稍后再试";
  if (name === "NotSupportedError") return "这个浏览器用不了语音输入";
  if (e?.detail?.code === "speech_empty") return "没听清，再说一次";
  if (e?.detail?.code === "speech_too_long") return "一次最多说 60 秒";
  return "没转成文字，稍后再试";
}

// 太短、或者整段几乎是静音：不送去识别
export function heard(chunks) {
  let n = 0;
  let energy = 0;
  for (const c of chunks) {
    n += c.length;
    for (let i = 0; i < c.length; i++) {
      const v = c[i] / 32768;
      energy += v * v;
    }
  }
  if (n < MIN_SAMPLES) return false;
  return Math.sqrt(energy / n) >= MIN_RMS;
}

// 小端 int16，和豆包要的 pcm_s16le 一致
export function pcmBytes(chunks) {
  let n = 0;
  for (const c of chunks) n += c.length;
  const out = new Int16Array(n);
  let at = 0;
  for (const c of chunks) {
    out.set(c, at);
    at += c.length;
  }
  return new Uint8Array(out.buffer, out.byteOffset, out.byteLength);
}

function rejected(name) {
  const err = new Error(name);
  err.name = name;
  return err;
}

// 点下去的这一下里就要拿到麦克风、把 AudioContext 叫醒（iOS 过了这一下就不认了）
export function startRecording() {
  let stopped = false;
  let stream = null;
  let ctx = null;
  let node = null;
  let timer = null;
  let resolve;
  let reject;
  const chunks = [];
  const done = new Promise((res, rej) => { resolve = res; reject = rej; });
  let flush = null;

  const cleanup = async () => {
    clearTimeout(timer);
    try { node?.disconnect(); } catch { /* 已经拆了 */ }
    try { stream?.getTracks().forEach((t) => t.stop()); } catch { /* 同上 */ }
    try { if (ctx && ctx.state !== "closed") await ctx.close(); } catch { /* 同上 */ }
    node = null;
    stream = null;
    ctx = null;
  };

  const finish = (mode) => {
    if (stopped) return;
    stopped = true;
    const end = () => {
      cleanup().finally(() => {
        if (mode === "cancel") reject(rejected("AbortError"));
        else resolve(chunks);
      });
    };
    if (mode === "stop" && node) {
      const wait = new Promise((res) => {
        const t = setTimeout(res, 80);
        flush = () => { clearTimeout(t); res(); };
      });
      try { node.port.postMessage("flush"); } catch { flush?.(); }
      wait.then(end);
      return;
    }
    end();
  };

  const session = { done, stop: () => finish("stop"), cancel: () => finish("cancel") };

  const AC = window.AudioContext || window.webkitAudioContext;
  if (!navigator.mediaDevices?.getUserMedia || !AC) {
    stopped = true;
    reject(rejected("NotSupportedError"));
    return session;
  }
  let streamP;
  try {
    streamP = navigator.mediaDevices.getUserMedia({
      audio: { channelCount: { ideal: 1 }, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      video: false,
    });
    ctx = new AC();
  } catch (e) {
    stopped = true;
    streamP?.then((s) => s.getTracks().forEach((t) => t.stop())).catch(() => {});
    try { ctx?.close(); } catch { /* 还没建起来 */ }
    reject(e);
    return session;
  }
  const resumeP = ctx.resume();

  (async () => {
    try {
      stream = await streamP;
      await resumeP;
      if (stopped) { await cleanup(); return; }
      await ctx.audioWorklet.addModule(new URL("./pcm-worklet.js", import.meta.url));
      if (stopped) { await cleanup(); return; }
      node = new AudioWorkletNode(ctx, "pcm-capture");
      node.port.onmessage = (e) => {
        if (e.data?.pcm) chunks.push(new Int16Array(e.data.pcm));
        if (e.data?.flushed) flush?.();
      };
      ctx.createMediaStreamSource(stream).connect(node); // 不接到扬声器，免得自己听见自己
      timer = setTimeout(() => finish("stop"), MAX_MS);
    } catch (e) {
      if (stopped) { await cleanup(); return; }
      stopped = true;
      await cleanup();
      reject(e);
    }
  })();

  return session;
}
