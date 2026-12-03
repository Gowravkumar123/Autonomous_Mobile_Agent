// Runs inside the sandboxed wake frame (wake.html). Messages from the Zoro window:
//   {type:'load', url}           load the offline model (zoro-wake://local/model.tar.gz)
//   {type:'audio', data:Float32} 16 kHz mic audio while waiting for the wake word
//   {type:'reset'}               start a fresh utterance (after a conversation)
// Replies: {type:'ready'} | {type:'woke', text} | {type:'error', message}
'use strict';
(function () {
  const WAKE = /\b(hey\s+)?zoro\b/;
  let model = null, rec = null;

  function reply(m) { window.parent.postMessage(m, '*'); }

  function newRecognizer() {
    if (rec) { try { rec.remove(); } catch {} }
    rec = new model.KaldiRecognizer(16000, JSON.stringify(['hey zoro', 'zoro', '[unk]']));
    let fired = false;
    const check = (text) => {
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
      }
    } catch (err) {
      reply({ type: 'error', message: String(err && err.message || err) });
    }
  });
})();
