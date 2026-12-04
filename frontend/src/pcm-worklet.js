// 麦克风采集成 16 kHz、16-bit、单声道。跑在 AudioWorklet 里，不能 import。
// 按输出采样把进来的样点做个平均再收下，减轻直接抽点的混叠。凑够 100 毫秒送一块；收到 flush 把剩下的送出。
const TARGET = 16000;
const BLOCK = 1600;

class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.step = sampleRate / TARGET;
    this.acc = 0;
    this.sum = 0;
    this.count = 0;
    this.buf = new Int16Array(BLOCK);
    this.n = 0;
    this.port.onmessage = () => {
      if (this.n) {
        const rest = new Int16Array(this.buf.subarray(0, this.n));
        this.n = 0;
        this.port.postMessage({ pcm: rest.buffer }, [rest.buffer]);
      }
      this.port.postMessage({ flushed: true });
    };
  }

  push(sample) {
    const s = sample < -1 ? -1 : sample > 1 ? 1 : sample;
    this.buf[this.n++] = s < 0 ? s * 0x8000 : s * 0x7fff;
    if (this.n === BLOCK) {
      const pcm = this.buf;
      this.buf = new Int16Array(BLOCK);
      this.n = 0;
      this.port.postMessage({ pcm: pcm.buffer }, [pcm.buffer]);
    }
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      this.sum += ch[i];
      this.count += 1;
      this.acc += 1;
      if (this.acc >= this.step) {
        this.acc -= this.step;
        const s = this.count ? this.sum / this.count : 0;
        this.sum = 0;
        this.count = 0;
        this.push(s);
      }
    }
    return true;
  }
}

registerProcessor("pcm-capture", PcmCapture);
