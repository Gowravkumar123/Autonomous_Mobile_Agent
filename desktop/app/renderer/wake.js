// Runs inside the sandboxed wake frame (wake.html). Messages from the Zoro window:
//   {type:'load', url}           load the offline model (zoro-wake://local/model.tar.gz)
//   {type:'audio', data:Float32} 16 kHz mic audio while waiting for the wake word
//   {type:'reset'}               start a fresh utterance (after a conversation)
// Replies: {type:'ready'} | {type:'woke', text} | {type:'error', message}
'use strict';
(function () {
  // The small offline model has no word "Zoro"; "zorro" is in its vocabulary and sounds the
  // same. Tested in the app: "Hey Zoro (what is the status)" -> "hey zorro"; "Hello there,
  // how are you doing today" -> "hey [unk]" (no wake). The full "hey zorro" is required.
  const WAKE = /\bhey zorro\b/;
  const GRAMMAR = ['hey zorro', 'zorro', '[unk]'];
  let model = null, rec = null, debug = false, grammar = true;

  function reply(m) { window.parent.postMessage(m, '*'); }

  function newRecognizer() {
    if (rec) { try { rec.remove(); } catch {} }
    rec = grammar
      ? new model.KaldiRecognizer(16000, JSON.stringify(Array.isArray(grammar) ? grammar : GRAMMAR))
      : new model.KaldiRecognizer(16000);
    let fired = false;
    const check = (text) => {
      if (debug && text) reply({ type: 'heard', text });
      if (!fired && WAKE.test(text || '')) { fired = true; reply({ type: 'woke', text }); }
    };
    rec.on('partialresult', (m) => check(m.result && m.result.partial));
    rec.on('result', (m) => { check(m.result && m.result.text); fired = false; });
  }

  window.addEventListener('message', async (e) => {
    if (e.source !== window.parent) return;            // only the Zoro window talks to us
    const m = e.data || {};
    try {
      if (m.type === 'load' && !model) {
        if (!/^zoro-wake:\/\/local\/model\.tar\.gz$/.test(m.url || '')) throw new Error('bad model url');
        model = await window.Vosk.createModel(m.url);
        newRecognizer();
        reply({ type: 'ready' });
      } else if (m.type === 'audio' && rec && m.data instanceof Float32Array) {
        rec.acceptWaveformFloat(m.data, 16000);
      } else if (m.type === 'reset' && model) {
        newRecognizer();
      } else if (m.type === 'debug' && model) {        // diagnostics: report raw results
        debug = !!m.on;
        grammar = Array.isArray(m.grammar) ? m.grammar.slice(0, 20).map(String) : m.grammar !== false;
        newRecognizer();
      }
    } catch (err) {
      reply({ type: 'error', message: String(err && err.message || err) });
    }
  });
})();
