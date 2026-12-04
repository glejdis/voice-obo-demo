// Runs on the audio thread: turns microphone audio (any sample rate) into 24 kHz 16-bit mono PCM, 100 ms per message.
class Pcm24kCapture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const { targetRate, chunkSamples } = options.processorOptions;
    this.step = sampleRate / targetRate; // input samples per output sample
    this.position = 0; // read position relative to the previous block's last sample
    this.last = 0; // last sample of the previous block
    this.size = chunkSamples;
    this.chunk = new Int16Array(this.size);
    this.filled = 0;
    this.stopped = false;
    this.port.onmessage = (event) => {
      if (event.data === 'stop') this.stopped = true;
    };
  }

  process(inputs) {
    const input = inputs[0][0];
    if (!input) return !this.stopped;
    let p = this.position;
    while (p < input.length) {
      const i = Math.floor(p);
      const before = i === 0 ? this.last : input[i - 1];
      const sample = before + (input[i] - before) * (p - i);
      this.chunk[this.filled++] = Math.max(-1, Math.min(1, sample)) * 32767;
      if (this.filled === this.size) {
        this.port.postMessage(this.chunk.buffer, [this.chunk.buffer]); // the buffer is transferred, so its view is now empty
        this.chunk = new Int16Array(this.size);
        this.filled = 0;
      }
      p += this.step;
    }
    this.position = p - input.length;
    this.last = input[input.length - 1];
    return !this.stopped;
  }
}

registerProcessor('pcm24k-capture', Pcm24kCapture);
