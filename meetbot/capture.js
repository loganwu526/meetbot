// Injected into every page before the meeting app's own scripts run.
// Collects the meeting's incoming audio, mixes it in a private AudioContext and records it with
// MediaRecorder. Recorded chunks are handed to Python through the window.__meetbotChunk binding.
//
// Two capture paths, because platforms play remote audio differently:
//   1. <audio>/<video> elements whose srcObject is a MediaStream (Google Meet, Teams).
//   2. Anything connected to an AudioContext's destination (Zoom's web client), enabled with
//      window.__MEETBOT_TAP_AUDIOCONTEXT, which Python sets before this script.
(() => {
  if (window.top !== window || window.__meetbot) return;

  const origConnect = AudioNode.prototype.connect;
  const state = {
    ctx: null,
    dest: null,
    analyser: null,
    recorder: null,
    segment: 0,
    chain: Promise.resolve(),
    sources: new Map(), // track.id -> MediaStreamAudioSourceNode
    peak: 0,
  };

  function ensureCtx() {
    if (state.ctx) return state.ctx;
    const ctx = new AudioContext();
    state.ctx = ctx;
    state.dest = ctx.createMediaStreamDestination();
    state.analyser = ctx.createAnalyser();
    state.analyser.fftSize = 2048;
    origConnect.call(state.analyser, state.dest);
    const buf = new Float32Array(state.analyser.fftSize);
    setInterval(() => {
      if (ctx.state === "suspended") ctx.resume();
      state.analyser.getFloatTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      state.peak = Math.max(state.peak, Math.sqrt(sum / buf.length));
    }, 250);
    return ctx;
  }

  function addTrack(track) {
    if (track.kind !== "audio" || track.readyState === "ended" || state.sources.has(track.id)) return;
    const ctx = ensureCtx();
    const src = ctx.createMediaStreamSource(new MediaStream([track]));
    origConnect.call(src, state.analyser);
    state.sources.set(track.id, src);
    track.addEventListener("ended", () => {
      src.disconnect();
      state.sources.delete(track.id);
    });
  }

  function scanElements() {
    document.querySelectorAll("audio, video").forEach((el) => {
      const s = el.srcObject;
      if (s instanceof MediaStream) s.getAudioTracks().forEach(addTrack);
    });
  }
  setInterval(scanElements, 1000);

  if (window.__MEETBOT_TAP_AUDIOCONTEXT) {
    AudioNode.prototype.connect = function (target, ...rest) {
      const result = origConnect.call(this, target, ...rest);
      try {
        if (target instanceof AudioDestinationNode && this.context !== state.ctx) {
          let tap = this.context.__meetbotTap;
          if (!tap) {
            tap = this.context.createMediaStreamDestination();
            this.context.__meetbotTap = tap;
            tap.stream.getAudioTracks().forEach(addTrack);
          }
          origConnect.call(this, tap);
        }
      } catch (e) {
        // OfflineAudioContext and other exotic graphs cannot be tapped; ignore them.
      }
      return result;
    };
  }

  function toBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(binary);
  }

  window.__meetbot = {
    start(timesliceMs = 5000) {
      if (state.recorder && state.recorder.state !== "inactive") return state.segment;
      ensureCtx();
      scanElements();
      const segment = ++state.segment;
      const rec = new MediaRecorder(state.dest.stream, {
        mimeType: "audio/webm;codecs=opus",
        audioBitsPerSecond: 64000,
      });
      rec.ondataavailable = (e) => {
        if (!e.data || !e.data.size) return;
        state.chain = state.chain.then(async () =>
          window.__meetbotChunk(segment, toBase64(await e.data.arrayBuffer()))
        );
      };
      state.recorder = rec;
      rec.start(timesliceMs);
      return segment;
    },

    stop() {
      const rec = state.recorder;
      if (!rec || rec.state === "inactive") return state.chain;
      return new Promise((resolve) => {
        rec.addEventListener("stop", () => setTimeout(() => state.chain.then(resolve), 0), { once: true });
        rec.stop();
      });
    },

    // Called periodically by Python: recording state, number of captured tracks and the
    // loudest RMS level since the previous call.
    info() {
      const peak = state.peak;
      state.peak = 0;
      return {
        recording: !!state.recorder && state.recorder.state === "recording",
        tracks: state.sources.size,
        level: peak,
      };
    },
  };
})();
