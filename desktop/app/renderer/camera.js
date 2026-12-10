// Zoro desktop app — camera. Opens the webcam ONLY when the engine asks for a capture
// ("take a photo in 5 seconds", "record a 10 second video"), shows the live preview and a
// countdown so you always see it coming, and closes the camera right after. Cancel stops it.
'use strict';
(function () {
  const MAX_VIDEO_BPS = 2500000;          // ~19 MB for the 60 s maximum

  window.createZoroCamera = function createZoroCamera(link) {
    // link: { send(msg), show() }
    const $ = (id) => document.getElementById(id);
    let active = null;                    // { id, stream, timers[], recorder, cancelled }

    function finish(result) {
      if (!active) return;
      const a = active;
      active = null;
      a.timers.forEach(clearTimeout);
      a.timers.forEach(clearInterval);
      if (a.stream) a.stream.getTracks().forEach((t) => t.stop());   // camera light off
      $('camVideo').srcObject = null;
      $('camOverlay').classList.add('hidden');
      link.send(Object.assign({ type: 'camera_result', id: a.id }, result));
    }

    function setLabel(text) { $('camCount').textContent = text; }

    function snap(a) {
      const v = $('camVideo');
      const c = document.createElement('canvas');
      c.width = v.videoWidth || 1280;
      c.height = v.videoHeight || 720;
      c.getContext('2d').drawImage(v, 0, 0, c.width, c.height);
      $('camFlash').classList.remove('flash');
      void $('camFlash').offsetWidth;                     // restart the flash animation
      $('camFlash').classList.add('flash');
      const url = c.toDataURL('image/jpeg', 0.92);
      setLabel('Saved');
      a.timers.push(setTimeout(() => finish({ ok: true, mime: 'image/jpeg',
                                              data: url.slice(url.indexOf(',') + 1) }), 500));
    }

    function record(a, seconds) {
      const types = ['video/webm;codecs=vp9,opus', 'video/webm;codecs=vp8,opus', 'video/webm'];
      const mime = types.find((t) => window.MediaRecorder && MediaRecorder.isTypeSupported(t)) || '';
      let rec;
      try {
        rec = new MediaRecorder(a.stream, { mimeType: mime, videoBitsPerSecond: MAX_VIDEO_BPS });
      } catch (e) {
        return finish({ ok: false, error: 'video recording is not available: ' + e.message });
      }
      a.recorder = rec;
      const chunks = [];
      rec.ondataavailable = (e) => { if (e.data && e.data.size) chunks.push(e.data); };
      rec.onstop = () => {
        if (a.cancelled) return;
        const blob = new Blob(chunks, { type: 'video/webm' });
        const fr = new FileReader();
        fr.onload = () => {
          const s = String(fr.result);
          finish({ ok: true, mime: 'video/webm', data: s.slice(s.indexOf(',') + 1) });
        };
        fr.onerror = () => finish({ ok: false, error: 'could not read the recording' });
        fr.readAsDataURL(blob);
      };
      $('camOverlay').classList.add('recording');
      rec.start(1000);
      let left = seconds;
      setLabel('● REC ' + left + 's');
      a.timers.push(setInterval(() => {
        left -= 1;
        if (left > 0) setLabel('● REC ' + left + 's');
      }, 1000));
      a.timers.push(setTimeout(() => {
        setLabel('Saving…');
        if (rec.state !== 'inactive') rec.stop();
      }, seconds * 1000));
    }

    async function start(req) {
      if (active) {
        link.send({ type: 'camera_result', id: req.id, ok: false, error: 'the camera is busy' });
        return;
      }
      const a = { id: req.id, stream: null, timers: [], recorder: null, cancelled: false };
      active = a;
      const video = req.mode === 'video';
      link.show();
      $('camOverlay').classList.remove('hidden', 'recording');
      $('camMode').textContent = video ? 'Video · ' + req.duration_s + 's' : 'Photo';
      setLabel('Opening camera…');
      try {
        a.stream = await navigator.mediaDevices.getUserMedia({
          video: { width: { ideal: 1280 }, height: { ideal: 720 } }, audio: video });
      } catch (e) {
        if (active !== a) { if (a.stream) a.stream.getTracks().forEach((t) => t.stop()); return; }
        const why = e && e.name === 'NotFoundError' ? 'no camera found on this PC'
          : e && e.name === 'NotAllowedError' ? 'camera access was blocked (Windows privacy settings)'
          : 'could not open the camera: ' + (e && e.message);
        return finish({ ok: false, error: why });
      }
      if (active !== a) { a.stream.getTracks().forEach((t) => t.stop()); return; }
      const v = $('camVideo');
      v.srcObject = a.stream;
      try { await v.play(); } catch (_) { /* muted autoplay always allowed */ }
      const go = () => (video ? record(a, req.duration_s) : snap(a));
      let left = req.delay_s;
      if (left <= 0) return go();
      setLabel(String(left));
      a.timers.push(setInterval(() => {
        left -= 1;
        if (left > 0) setLabel(String(left));
      }, 1000));
      a.timers.push(setTimeout(() => {
        a.timers.forEach(clearInterval);
        go();
      }, left * 1000));
    }

    function cancel(id) {
      if (!active || (id && active.id !== id)) return;
      active.cancelled = true;
      if (active.recorder && active.recorder.state !== 'inactive') active.recorder.stop();
      finish({ ok: false, error: 'cancelled by the user' });
    }

    $('camCancel').addEventListener('click', () => cancel());
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && active) cancel(); });

    return { start, cancel, busy: () => !!active };
  };
})();
