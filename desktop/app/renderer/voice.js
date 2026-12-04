// Zoro voice: "Hey Zoro" (offline wake word) or Ctrl+Alt+Z -> a spoken conversation.
//
// States:  off   - microphone closed
//          wake  - mic open, audio goes ONLY to the local Vosk recogniser (offline, in this
//                  window); nothing leaves the PC
//          live  - a conversation: mic frames stream (via the local engine) to the server's
//                  voice session, which transcribes, runs the task and answers; Zoro's
//                  speech is played here. Ends by itself when the conversation goes quiet.
'use strict';
(function () {
  const RATE = 16000;
  const FRAME = 320;                  // 20 ms at 16 kHz -> 640-byte PCM16 frames
  const PREROLL_MS = 1500;            // send the words said just before the wake was spotted
  const IDLE_MS = 20000;              // quiet this long (nobody speaking, Zoro silent) -> end
  const SPEECH_DBFS = -45;            // local "someone is talking" level (keeps live open)
  const WAKE = /\bhey zorr?o\b/;      // the offline model hears "Hey Zoro" as "hey zorro"

  window.createZoroVoice = function createZoroVoice(link) {
    // link: { sendJson(obj), sendBinary(ArrayBuffer), status(state, text), caption(who, text) }
    let state = 'off', wakeOn = false;
    let ctx = null, stream = null, node = null;
    let rec = null, modelLoading = null;
    let pending = new Int16Array(0);
    let preroll = [];                 // recent Float32 chunks (wake mode)
    let lastActivity = 0, idleTimer = null;
    let play = null, playUntil = 0, nextAt = 0, sources = [];
    let speaking = false;

    // ---------------------------------------------------------------- microphone
    async function openMic() {
      if (ctx) return;
      stream = await navigator.mediaDevices.getUserMedia({ audio: {
        channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      ctx = new AudioContext({ sampleRate: RATE });
      await ctx.audioWorklet.addModule('pcm-worklet.js');
      node = new AudioWorkletNode(ctx, 'pcm-capture');
      node.port.onmessage = (e) => onAudio(e.data);
      ctx.createMediaStreamSource(stream).connect(node);
    }
    function closeMic() {
      try { if (stream) stream.getTracks().forEach((t) => t.stop()); } catch {}
      try { if (ctx) ctx.close(); } catch {}
      ctx = stream = node = null;
      preroll = [];
    }

    function dbfs(f32) {
      let s = 0;
      for (let i = 0; i < f32.length; i++) s += f32[i] * f32[i];
      return 10 * Math.log10(s / f32.length + 1e-12);
    }

    // Voice enrolment ("teach Zoro my voice"): capture a clip of raw mic audio locally.
    let recBuf = null;
    async function recordClip(ms) {
      if (state === 'live') throw new Error('finish the conversation first');
      const wasOff = state === 'off';
      await openMic();
      recBuf = [];
      await new Promise((r) => setTimeout(r, ms));
      const chunks = recBuf; recBuf = null;
      if (wasOff && !wakeOn) closeMic();
      const n = chunks.reduce((a, c) => a + c.length, 0);
      const pcm = new Int16Array(n);
      let o = 0;
      for (const c of chunks) for (let i = 0; i < c.length; i++) {
        const v = Math.max(-1, Math.min(1, c[i])); pcm[o++] = v < 0 ? v * 0x8000 : v * 0x7fff;
      }
      let bin = '';
      const bytes = new Uint8Array(pcm.buffer);
      for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
      return btoa(bin);
    }

    function onAudio(f32) {
      if (recBuf) recBuf.push(f32.slice(0));
      if (state === 'wake') {
        preroll.push(f32);
        let ms = 0;
        for (let i = preroll.length - 1; i >= 0; i--) ms += preroll[i].length / 16;
        while (ms > PREROLL_MS + 100 && preroll.length > 1) { ms -= preroll[0].length / 16; preroll.shift(); }
        if (rec) rec.feed(f32);
      } else if (state === 'live') {
        if (zoroSpeaking()) {
          // Half-duplex while Zoro talks: its own voice from the speakers reached the
          // server as "speech" and cut it off mid-sentence (live: "Chris." -> echo, plus
          // "Thank you." phantoms). The mic is NOT streamed now; "Hey Zoro" (recognised
          // locally) or Ctrl+Alt+Z interrupts instead.
          if (rec) rec.feed(f32);
          pending = new Int16Array(0);
          return;
        }
        if (dbfs(f32) > SPEECH_DBFS) lastActivity = Date.now();
        sendPcm(f32);
      }
    }

    const ECHO_TAIL_MS = 400;           // room reverb after Zoro's last word
    function zoroSpeaking() { return speaking || Date.now() < playUntil + ECHO_TAIL_MS; }

    function interrupt() {
      stopPlayback();
      link.sendJson({ type: 'voice_ctl', msg: { type: 'interrupt' } });
      lastActivity = Date.now();
      link.status('live', 'Listening…');
      if (rec) rec.reset();
    }

    function sendPcm(f32) {
      const add = new Int16Array(f32.length);
      for (let i = 0; i < f32.length; i++) {
        const v = Math.max(-1, Math.min(1, f32[i]));
        add[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
      }
      const all = new Int16Array(pending.length + add.length);
      all.set(pending); all.set(add, pending.length);
      let off = 0;
      for (; off + FRAME <= all.length; off += FRAME) {
        link.sendBinary(all.slice(off, off + FRAME).buffer);
      }
      pending = all.slice(off);
    }

    // ---------------------------------------------------------------- wake word (offline)
    // The recogniser (Vosk) runs in a sandboxed, unprivileged frame (wake.html): its compiled
    // engine needs eval, which this window — holding the engine link — must never allow.
    let frame = null;
    window.addEventListener('message', (e) => {
      if (!frame || e.source !== frame.contentWindow) return;
      const m = e.data || {};
      if (m.type === 'woke' && WAKE.test(m.text || '')) {
        if (state === 'wake') goLive('wake');
        else if (state === 'live' && zoroSpeaking()) interrupt();     // "Hey Zoro" barges in
      }
      if (m.type === 'ready' && frameReady) { frameReady(); frameReady = null; }
      if (m.type === 'error') {
        if (frameFail) { frameFail(new Error(m.message)); frameFail = null; }
        else link.status('error', `Wake word: ${m.message}`);
      }
    });
    let frameReady = null, frameFail = null;

    async function loadWake() {
      if (rec) return;
      if (!modelLoading) {
        modelLoading = (async () => {
          link.status('wait', 'Getting the offline "Hey Zoro" model (once, ~40 MB)…');
          const url = await window.zoro.voiceModel();
          frame = document.createElement('iframe');
          // Its own origin (zoro-wake://local) — cross-origin to this window, so it can't
          // reach the Zoro bridge — but a real origin, so Vosk may cache in IndexedDB.
          frame.setAttribute('sandbox', 'allow-scripts allow-same-origin');
          frame.setAttribute('aria-hidden', 'true');
          frame.className = 'hidden';
          frame.src = 'zoro-wake://local/wake.html';
          await new Promise((res) => { frame.onload = res; document.body.appendChild(frame); });
          await new Promise((res, rej) => {
            frameReady = res; frameFail = rej;
            frame.contentWindow.postMessage({ type: 'load', url }, '*');
            setTimeout(() => rej(new Error('the wake-word model did not load')), 60000);
          });
          rec = { feed: (f32) => frame.contentWindow.postMessage({ type: 'audio', data: f32 }, '*'),
                  reset: () => frame.contentWindow.postMessage({ type: 'reset' }, '*') };
        })().catch((e) => { modelLoading = null; if (frame) frame.remove(); frame = null; throw e; });
      }
      await modelLoading;
    }

    async function setWake(on) {
      wakeOn = !!on;
      if (wakeOn) {
        try {
          await openMic();
          await loadWake();
          if (state !== 'live') { state = 'wake'; link.status('wake', 'Say "Hey Zoro"'); }
        } catch (e) {
          wakeOn = false;
          link.status('error', `Wake word unavailable: ${e.message || e}`);
          if (state !== 'live') { state = 'off'; closeMic(); }
        }
      } else if (state === 'wake') {
        state = 'off'; closeMic(); link.status('off', '');
      }
    }

    // ---------------------------------------------------------------- conversation
    async function goLive(why) {
      if (state === 'live') return;
      try { await openMic(); } catch (e) { link.status('error', `Microphone: ${e.message || e}`); return; }
      const before = preroll; preroll = [];
      state = 'live';
      lastActivity = Date.now();
      pending = new Int16Array(0);
      link.sendJson({ type: 'voice_start' });
      chime(880);
      link.status('live', 'Listening…');
      if (why === 'wake') before.forEach(sendPcm);          // the words around "Hey Zoro"
      clearInterval(idleTimer);
      idleTimer = setInterval(() => {
        const busy = speaking || Date.now() < playUntil + 500;
        if (!busy && Date.now() - lastActivity > IDLE_MS) endLive();
      }, 1000);
    }

    function endLive() {
      if (state !== 'live') return;
      clearInterval(idleTimer);
      link.sendJson({ type: 'voice_stop' });
      stopPlayback();
      chime(440);
      if (wakeOn && rec) { rec.reset(); state = 'wake'; link.status('wake', 'Say "Hey Zoro"'); }
      else { state = 'off'; closeMic(); link.status('off', ''); }
    }

    // Ctrl+Alt+Z / Talk: start; while Zoro speaks, interrupt it; otherwise end the talk.
    function talk() {
      if (state !== 'live') return goLive('key');
      if (zoroSpeaking()) return interrupt();
      endLive();
    }

    // ---------------------------------------------------------------- Zoro speaking
    function playFrame(buf) {
      if (state !== 'live') return;
      if (!play) play = new AudioContext({ sampleRate: RATE });
      const pcm = new Int16Array(buf);
      const ab = play.createBuffer(1, pcm.length, RATE);
      const ch = ab.getChannelData(0);
      for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 0x8000;
      const src = play.createBufferSource();
      src.buffer = ab;
      src.connect(play.destination);
      const at = Math.max(play.currentTime + 0.05, nextAt);   // back-to-back, no gaps
      src.start(at);
      nextAt = at + ab.duration;
      sources.push(src);
      src.onended = () => { sources = sources.filter((s) => s !== src); };
      playUntil = Date.now() + (nextAt - play.currentTime) * 1000;
      lastActivity = Date.now();
    }

    function sayLocally(text) {
      // The server's TTS is unavailable: speak with Windows' own voice (free, offline) and
      // tell the server while it plays, so "Zoro" can still be interrupted.
      if (!window.speechSynthesis || !text) return;
      const u = new SpeechSynthesisUtterance(text);
      u.rate = 1.05;
      u.onstart = () => { speaking = true;
        link.sendJson({ type: 'voice_ctl', msg: { type: 'playback', state: 'start',
                                                   ms: 600 + text.split(/\s+/).length * 380 } }); };
      u.onend = u.onerror = () => { speaking = false; lastActivity = Date.now();
        link.sendJson({ type: 'voice_ctl', msg: { type: 'playback', state: 'end' } }); };
      window.speechSynthesis.speak(u);
    }

    function stopPlayback() {
      sources.forEach((s) => { try { s.stop(); } catch {} });
      sources = []; playUntil = 0; nextAt = 0;
      if (window.speechSynthesis) window.speechSynthesis.cancel();
      speaking = false;
    }

    function chime(freq) {
      try {
        const c = new AudioContext();
        const o = c.createOscillator(), g = c.createGain();
        o.frequency.value = freq; g.gain.value = 0.05;
        o.connect(g); g.connect(c.destination);
        o.start(); o.stop(c.currentTime + 0.12);
        o.onended = () => c.close();
      } catch {}
    }

    // ---------------------------------------------------------------- server events
    function onServerEvent(ev) {
      if (!ev) return;
      lastActivity = Date.now();
      switch (ev.type) {
        case 'vad': if (ev.state === 'speech') link.status('live', 'Listening…'); break;
        case 'transcript': if (ev.final && ev.text) { link.caption('you', ev.text); link.status('live', 'Thinking…'); } break;
        case 'speak': link.caption('zoro', ev.text); link.status('live', 'Speaking…'); break;
        case 'say': link.caption('zoro', ev.text); sayLocally(ev.text); break;
        case 'speak_end': link.status('live', 'Listening…'); break;
        case 'barge_in': stopPlayback(); link.status('live', 'Listening…'); break;
        case 'error': link.status('error', ev.message || 'voice error'); endLive(); break;
        case 'closed': if (state === 'live') endLive(); break;
      }
    }

    return {
      talk, setWake, goLive, endLive, playFrame, onServerEvent, recordClip,
      get state() { return state; },
      get wake() { return wakeOn; },
    };
  };
})();
