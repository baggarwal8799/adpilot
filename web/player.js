// Gapless playback of 24 kHz mono Int16 PCM chunks, scheduled back to back on an AudioContext.
// flush() stops everything at once (barge-in). level() gives the current output RMS for the meter.

const SAMPLE_RATE = 24000;
const START_LEAD_S = 0.06; // headroom when the queue was empty, absorbs network jitter

export class PcmPlayer {
  constructor({ onSpeakingChange } = {}) {
    this.ctx = null;
    this.out = null;
    this.analyser = null;
    this.sources = new Set();
    this.nextTime = 0;
    this.speaking = false;
    this.onSpeakingChange = onSpeakingChange || (() => {});
    this.scratch = null;
  }

  /** Bind to an AudioContext created on a user gesture. Audio that arrives before this is dropped. */
  attach(ctx) {
    if (this.ctx === ctx) return;
    this.ctx = ctx;
    this.analyser = ctx.createAnalyser();
    this.analyser.fftSize = 512;
    this.scratch = new Float32Array(this.analyser.fftSize);
    this.out = ctx.createGain();
    this.out.connect(this.analyser);
    this.analyser.connect(ctx.destination);
  }

  /** Queue one chunk (ArrayBuffer of Int16 LE samples). */
  enqueue(buffer) {
    if (!this.ctx || !buffer || buffer.byteLength < 2) return;
    const samples = new Int16Array(buffer, 0, buffer.byteLength >> 1);
    const audio = this.ctx.createBuffer(1, samples.length, SAMPLE_RATE);
    const ch = audio.getChannelData(0);
    for (let i = 0; i < samples.length; i++) ch[i] = samples[i] / 32768;

    const src = this.ctx.createBufferSource();
    src.buffer = audio;
    src.connect(this.out);
    const now = this.ctx.currentTime;
    if (this.nextTime < now) this.nextTime = now + START_LEAD_S;
    src.start(this.nextTime);
    this.nextTime += audio.duration;
    this.sources.add(src);
    src.onended = () => {
      this.sources.delete(src);
      if (this.sources.size === 0) this.setSpeaking(false);
    };
    this.setSpeaking(true);
  }

  /** Stop all queued and playing audio immediately. */
  flush() {
    for (const src of this.sources) {
      src.onended = null;
      try { src.stop(); } catch { /* already stopped */ }
      src.disconnect();
    }
    this.sources.clear();
    this.nextTime = 0;
    this.setSpeaking(false);
  }

  /** Output RMS, 0..1. */
  level() {
    if (!this.analyser || !this.speaking) return 0;
    this.analyser.getFloatTimeDomainData(this.scratch);
    let sum = 0;
    for (let i = 0; i < this.scratch.length; i++) sum += this.scratch[i] * this.scratch[i];
    return Math.sqrt(sum / this.scratch.length);
  }

  setSpeaking(on) {
    if (this.speaking === on) return;
    this.speaking = on;
    this.onSpeakingChange(on);
  }
}
