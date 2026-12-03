// Microphone capture: hands 16 kHz mono Float32 chunks (the AudioContext runs at 16 kHz) to
// the page. Runs on the audio thread; the page decides where they go (local wake word, or
// the voice stream after "Hey Zoro").
class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buf = new Float32Array(1600);      // 100 ms batches keep message traffic low
    this.n = 0;
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch) {
      for (let i = 0; i < ch.length; i++) {
        this.buf[this.n++] = ch[i];
        if (this.n === this.buf.length) {
          this.port.postMessage(this.buf.slice(0));
          this.n = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor('pcm-capture', PcmCapture);
