/**
 * AudioWorkletProcessor: 将浏览器麦克风 float32 流（常见 48kHz / 44.1kHz）
 * 实时降采样为 16kHz / 16-bit signed LE / 单声道 PCM，每 200ms (3200 samples)
 * 向主线程投递一段 PCM ArrayBuffer 及音量 RMS。
 *
 * 降采样（sampleRate > 16kHz）使用区间加权均值（盒式抗混叠低通），
 * 避免点抽样线性插值导致的清辅音/高频混叠失真，并跨回调无缝衔接。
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
    this.accSum = 0.0;
    this.accWeight = 0.0;
  }

  _pushSample(val) {
    const clamped = Math.max(-1, Math.min(1, val));
    this.outBuffer[this.outIndex++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    if (this.outIndex >= this.targetBatchSamples) {
      this._flushBatch();
    }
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
    if (ratio > 1.0) {
      for (let i = 0; i < len; i++) {
        let rem = 1.0;
        const sample = mono[i];
        while (rem > 1e-9) {
          const need = ratio - this.accWeight;
          if (rem >= need - 1e-9) {
            const take = Math.min(rem, need);
            this.accSum += sample * take;
            this.accWeight += take;
            this._pushSample(this.accSum / Math.max(1e-9, this.accWeight));
            this.accSum = 0.0;
            this.accWeight = 0.0;
            rem -= take;
          } else {
            this.accSum += sample * rem;
            this.accWeight += rem;
            rem = 0.0;
          }
        }
      }
      return true;
    }

    if (!this.hasLast) {
      this.lastSample = mono[0];
      this.hasLast = true;
    }

    while (this.srcIndex < len) {
      const idx0 = Math.floor(this.srcIndex);
      const frac = this.srcIndex - idx0;
      const s0 = idx0 < 0 ? this.lastSample : mono[idx0];
      const idx1 = idx0 + 1;
      const val = idx1 < len ? s0 + (mono[idx1] - s0) * frac : s0;
      this._pushSample(val);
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
