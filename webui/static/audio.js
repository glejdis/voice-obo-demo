/* Browser audio: microphone capture (24 kHz PCM16 through an AudioWorklet) and playback of the agent's PCM16 audio. */
const RATE = 24000;
const CHUNK_SAMPLES = RATE / 10; // 100 ms
let context;
let workletLoaded = false;

export function audioContext() {
  if (!context) context = new AudioContext();
  if (context.state === 'suspended') context.resume();
  return context;
}

export function toBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

function fromBase64(text) {
  const binary = atob(text);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

export class Player {
  constructor() {
    this.next = 0; // audio-clock time at which the queued audio ends
    this.sources = new Set();
    this.onDrain = null;
  }

  get active() {
    return this.sources.size;
  }

  /** True while queued audio is still playing (plus a short tail, so the microphone does not hear the echo). */
  isPlaying() {
    return this.sources.size > 0 || (this.next > 0 && context && context.currentTime < this.next + 0.3);
  }

  enqueue(base64) {
    const ctx = audioContext();
    const bytes = fromBase64(base64);
    const samples = new Int16Array(bytes.buffer, 0, bytes.length >> 1);
    if (!samples.length) return;
    const buffer = ctx.createBuffer(1, samples.length, RATE);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < samples.length; i++) channel[i] = samples[i] / 32768;
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(ctx.destination);
    const startAt = Math.max(ctx.currentTime + 0.05, this.next);
    source.start(startAt);
    this.next = startAt + buffer.duration;
    this.sources.add(source);
    source.onended = () => {
      this.sources.delete(source);
      if (!this.sources.size && this.onDrain) this.onDrain();
    };
  }

  flush() {
    for (const source of this.sources) {
      source.onended = null;
      try {
        source.stop();
      } catch {
        /* already stopped */
      }
    }
    this.sources.clear();
    this.next = 0;
    if (this.onDrain) this.onDrain();
  }
}

export class Mic {
  constructor(onChunk) {
    this.onChunk = onChunk;
  }

  async start() {
    const ctx = audioContext();
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (!workletLoaded) {
      await ctx.audioWorklet.addModule('/static/capture-worklet.js');
      workletLoaded = true;
    }
    this.source = ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(ctx, 'pcm24k-capture', {
      processorOptions: { targetRate: RATE, chunkSamples: CHUNK_SAMPLES },
    });
    this.node.port.onmessage = (event) => this.onChunk(event.data);
    // Some browsers only run a node that is connected to the output, so route it there silently.
    this.silence = ctx.createGain();
    this.silence.gain.value = 0;
    this.source.connect(this.node);
    this.node.connect(this.silence);
    this.silence.connect(ctx.destination);
  }

  stop() {
    this.node?.port.postMessage('stop');
    this.source?.disconnect();
    this.node?.disconnect();
    this.silence?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
  }
}
