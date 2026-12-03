/**
 * AudioWorkletProcessor: 将浏览器麦克风 float32 流（常见 48kHz / 44.1kHz）
 * 实时线性重采样为 16kHz / 16-bit signed LE / 单声道 PCM，每 200ms (3200 samples)
 * 向主线程投递一段 PCM ArrayBuffer 及音量 RMS。
 */
class EchoClassPcmProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.targetRate = 16000;
    this.targetBatchSamples = 3200; // 200ms @ 16kHz
    this.outBuffer = new Int16Array(this.targetBatchSamples);
    this.outIndex = 0;
    this.srcIndex = 0.0;
    this.lastSample = 0.0;
    this.hasLast = false;
  }

  process(inputs) {
    const input = inputs && inputs[0];
    if (!input || input.length === 0) {
      return true;
    }
    // 混音为单声道 float32
    const chCount = input.length;
    const ch0 = input[0];
    if (!ch0 || ch0.length === 0) {
      return true;
    }
    const len = ch0.length;
    const mono = new Float32Array(len);
    if (chCount === 1) {
      mono.set(ch0);
    } else {
      for (let i = 0; i < len; i++) {
        let sum = 0.0;
        for (let c = 0; c < chCount; c++) {
          sum += input[c][i] || 0.0;
        }
        mono[i] = sum / chCount;
      }
    }

    const ratio = sampleRate / this.targetRate;
    if (!this.hasLast) {
      this.lastSample = mono[0];
      this.hasLast = true;
    }

    while (this.srcIndex < len) {
      const idx0 = Math.floor(this.srcIndex);
      const frac = this.srcIndex - idx0;
      const s0 = idx0 < 0 ? this.lastSample : mono[idx0];
      const idx1 = idx0 + 1;
      let val;
      if (idx1 < len) {
        val = s0 + (mono[idx1] - s0) * frac;
      } else {
        val = s0;
      }
      const clamped = Math.max(-1, Math.min(1, val));
      this.outBuffer[this.outIndex++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;

      if (this.outIndex >= this.targetBatchSamples) {
        this._flushBatch();
      }
      this.srcIndex += ratio;
    }

    this.srcIndex -= len;
    this.lastSample = mono[len - 1];
    return true;
  }

  _flushBatch() {
    let sq = 0.0;
    for (let i = 0; i < this.outIndex; i++) {
      const n = this.outBuffer[i] / 32768.0;
      sq += n * n;
    }
    const rms = Math.sqrt(sq / Math.max(1, this.outIndex));
    const copy = new Int16Array(this.outBuffer.subarray(0, this.outIndex));
    this.port.postMessage({ pcm: copy.buffer, rms }, [copy.buffer]);
    this.outIndex = 0;
  }
}

registerProcessor("echoclass-pcm-processor", EchoClassPcmProcessor);
