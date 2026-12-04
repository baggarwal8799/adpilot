// AudioWorklet: microphone → 16 kHz mono Int16 PCM, posted to the main thread in ~100 ms chunks.
//
// The AudioContext runs at the device rate (usually 48 kHz or 44.1 kHz). Each output sample is the
// average of the input samples that fall inside its 1/16000 s window (a box filter), which is a cheap
// anti-aliasing step and works for any ratio, integer (48k → 3:1) or not (44.1k → 2.756:1).
// Each message carries { pcm: ArrayBuffer (Int16 LE), level: 0..1 RMS } and transfers the buffer.

class Pcm16Capture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = (options && options.processorOptions) || {};
    const targetRate = opts.targetRate || 16000;
    const chunkMs = opts.chunkMs || 100;
    this.ratio = sampleRate / targetRate;           // input samples per output sample
    this.chunk = new Int16Array(Math.round((targetRate * chunkMs) / 1000));
    this.filled = 0;
    this.phase = 0;      // input samples consumed since the last output sample (fractional)
    this.sum = 0;        // running sum of the current window
    this.count = 0;      // samples in the current window
    this.last = 0;       // last output value, reused if a window is empty (ratio < 1)
    this.sumSquares = 0; // for the level meter, over the current chunk
  }

  emit(value) {
    const clamped = value > 1 ? 1 : value < -1 ? -1 : value;
    this.chunk[this.filled++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    this.sumSquares += clamped * clamped;
    if (this.filled === this.chunk.length) {
      const level = Math.sqrt(this.sumSquares / this.chunk.length);
      const out = this.chunk.slice(0).buffer;
      this.port.postMessage({ pcm: out, level }, [out]);
      this.filled = 0;
      this.sumSquares = 0;
    }
  }

  process(inputs) {
    const channels = inputs[0];
    if (!channels || channels.length === 0) return true;
    const mono = channels[0];
    const extra = channels.length - 1;
    for (let i = 0; i < mono.length; i++) {
      let x = mono[i];
      for (let c = 1; c <= extra; c++) x += channels[c][i];
      if (extra) x /= extra + 1;
      this.sum += x;
      this.count++;
      this.phase += 1;
      while (this.phase >= this.ratio) {
        const value = this.count ? this.sum / this.count : this.last;
        this.last = value;
        this.emit(value);
        this.sum = 0;
        this.count = 0;
        this.phase -= this.ratio;
      }
    }
    return true;
  }
}

registerProcessor('pcm16-capture', Pcm16Capture);
