// Zoro desktop app — UI. Talks only to the local engine (ws://127.0.0.1, secret token).
// Everything shown comes from the engine; all text is rendered with textContent.
'use strict';
(function () {
  const $ = (id) => document.getElementById(id);
  const APP_NAMES = {
    'chrome.exe': 'Google Chrome', 'msedge.exe': 'Microsoft Edge', 'notepad.exe': 'Notepad',
    'mspaint.exe': 'Paint', 'powershell.exe': 'Windows PowerShell', 'excel.exe': 'Excel',
    'winword.exe': 'Word', 'code.exe': 'Visual Studio Code', 'explorer.exe': 'File Explorer',
    'calculatorapp.exe': 'Calculator', 'firefox.exe': 'Firefox', 'outlook.exe': 'Outlook',
  };
  const appName = (exe) => APP_NAMES[(exe || '').toLowerCase()] || exe || 'this app';

  let ws = null, hello = null, taskId = '', taskState = '', current = null, reconnectTimer = null;

  // ------------------------------------------------------------------ helpers
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }
  function button(label, cls, onClick) {
    const b = el('button', cls, label);
    b.type = 'button';
    b.addEventListener('click', onClick);
    return b;
  }
  // Newest task on top (the prompt bar is above it); keep its latest line in view.
  function scrollDown() {
    const last = current && current.root && current.root.lastElementChild;
    if (last) last.scrollIntoView({ block: 'nearest' });
  }

  // ---- floating badge: Zoro's state, outside this window (never takes focus) ----
  let badgeOn = localStorage.getItem('badge') !== 'off', badgeTimer = null;
  function badge(state, text) {
    clearTimeout(badgeTimer);
    const task = current && current.head ? current.head.querySelector('.task-title').textContent : '';
    window.zoro.badge({ state, text: text || '', task: state === 'idle' ? '' : task,
                        running: !!running(), enabled: badgeOn });
    if (state === 'done' || state === 'error')            // land, then get out of the way
      badgeTimer = setTimeout(() => window.zoro.badge({ state: 'idle', running: false, enabled: badgeOn }), 6000);
  }
  const short = (t, n = 34) => { t = String(t || '').replace(/\s+/g, ' ').trim(); return t.length > n ? t.slice(0, n - 1) + '…' : t; };
  function send(msg) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(msg)); }
  function setStatus(kind, text) {
    $('status').className = 'status ' + kind;
    $('statusText').textContent = text;
  }
  function running() { return taskId && !['COMPLETED', 'FAILED', 'CANCELLED'].includes(taskState); }
  function syncButtons() {
    const r = running();
    $('stopBtn').classList.toggle('hidden', !r);
    // While Zoro works, the box stays usable: what you type goes to the running task
    // (live: corrections couldn't be given mid-task at all).
    $('sendBtn').textContent = r ? 'Tell Zoro' : 'Send';
    $('prompt').placeholder = r ? 'Add an instruction or correction…'
                                : 'Ask Zoro to do something';
  }

  // ------------------------------------------------------------------ connection
  async function connect() {
    clearTimeout(reconnectTimer);
    const info = await window.zoro.engineInfo();
    if (!info.port) { setStatus('warn', 'Starting Zoro engine…'); reconnectTimer = setTimeout(connect, 700); return; }
    ws = new WebSocket(`ws://127.0.0.1:${info.port}/?token=${encodeURIComponent(info.token)}`);
    ws.binaryType = 'arraybuffer';
    ws.onmessage = (e) => {
      if (e.data instanceof ArrayBuffer) { voice.playFrame(e.data); return; }   // Zoro's speech
      try { handle(JSON.parse(e.data)); } catch (err) { console.error(err); }
    };
    ws.onclose = () => { setStatus('bad', 'Engine disconnected — reconnecting…'); reconnectTimer = setTimeout(connect, 1000); };
  }
  window.zoro.onEngineStatus((s) => { if (s.ready) connect(); else setStatus('bad', 'Engine stopped — restarting…'); });
  window.zoro.onCommand((c) => {
    if (c.type === 'talk') return voice.talk();
    if (c.type === 'wake') { $('wakeToggle').checked = !!c.on; return voice.setWake(c.on); }
    send(c);
  });

  // ------------------------------------------------------------------ camera
  const camera = window.createZoroCamera({ send, show: () => window.zoro.show() });

  // ------------------------------------------------------------------ voice
  const voice = window.createZoroVoice({
    sendJson: send,
    sendBinary: (buf) => { if (ws && ws.readyState === 1) ws.send(buf); },
    status: (kind, text) => {
      $('voiceStatus').textContent = text || '';
      $('voiceStatus').className = 'voice-status small ' + kind;
      const live = kind === 'live';
      $('micBtn').classList.toggle('live', live);
      $('micBtn').setAttribute('aria-pressed', String(live));
      $('micLabel').textContent = live ? 'Listening' : 'Talk';
      if (live) badge('listening', 'Listening');
      else if (!running()) badge('idle');
    },
    caption: (who, text) => {
      if (!/[a-z0-9]/i.test(text || '')) return;       // "." — nothing was said
      if (who === 'you' && !running()) return;        // a new request shows up as its task
      const line = el('div', 'voice-line ' + who, (who === 'you' ? 'You said: ' : 'Zoro: ') + text);
      if (!current) newAgentMessage('');
      current.root.appendChild(line);
      scrollDown();
    },
  });
  $('micBtn').addEventListener('click', () => voice.talk());

  // "Only my voice": read 3 sentences; the server keeps only a voiceprint (no audio).
  const VP_LINES = ['Hey Zoro, open YouTube and play some music for me.',
                    'Please send a message to my friend saying I will be late today.',
                    'What is the weather like in my city this evening?'];
  function renderVoiceprint(clips) {
    $('vpState').textContent = clips > 0
      ? `Zoro knows your voice (${clips} sample${clips > 1 ? 's' : ''}) — it ignores other people.`
      : "Zoro listens to anyone's voice.";
    $('vpForget').classList.toggle('hidden', !clips);
    $('vpTeach').textContent = clips > 0 ? 'Retrain my voice' : 'Teach Zoro my voice';
  }
  $('vpTeach').addEventListener('click', async () => {
    $('vpTeach').disabled = true;
    try {
      send({ type: 'voiceprint_clear' });
      for (let i = 0; i < VP_LINES.length; i++) {
        $('vpPrompt').classList.remove('hidden');
        $('vpPrompt').textContent = `Read aloud (${i + 1}/${VP_LINES.length}): "${VP_LINES[i]}"`;
        await new Promise((r) => setTimeout(r, 900));
        const pcm = await voice.recordClip(5000);
        send({ type: 'voiceprint_add', pcm_b64: pcm });
      }
      $('vpPrompt').textContent = 'Done — Zoro will now focus on your voice.';
    } catch (e) {
      $('vpPrompt').textContent = `Couldn't record: ${e.message || e}`;
    } finally {
      $('vpTeach').disabled = false;
    }
  });
  $('vpForget').addEventListener('click', () => send({ type: 'voiceprint_clear' }));
  $('wakeToggle').addEventListener('change', async (e) => {
    await window.zoro.setWake(e.target.checked);
    voice.setWake(e.target.checked);
  });
  window.zoro.onVoiceModelProgress((f) =>
    voice.state !== 'live' && ($('voiceStatus').textContent = `Downloading wake-word model ${Math.round(f * 100)}%`));
  window.zoro.voicePrefs().then((p) => {
    $('wakeToggle').checked = !!p.wake;
    if (p.wake) voice.setWake(true);
  });

  // ------------------------------------------------------------------ events
  function handle(ev) {
    switch (ev.type) {
      case 'hello': return onHello(ev);
      case 'server':
        if (ev.auth_rejected) {
          // Session expired or signed out elsewhere: back to the sign-in screen.
          setStatus('bad', 'Signed out — please sign in again');
          $('mainView').classList.add('hidden');
          $('pairView').classList.remove('hidden');
          $('pairBtn').disabled = false;
        }
        else setStatus(ev.connected ? 'ok' : 'warn', ev.connected ? 'Connected' : 'Connecting to server…');
        return;
      case 'task': return onTask(ev);
      case 'reply': return onReply(ev);
      case 'step': return onStep(ev);
      case 'control': return window.zoro.control && window.zoro.control(ev.on);
      case 'track': return onTrack(ev);
      case 'screen': return onScreen(ev);
      case 'permission_request': return onPermission(ev);
      case 'permission_decided': return onPermissionDecided(ev);
      case 'approval_request': return onApproval(ev);
      case 'question': return onQuestion(ev);
      case 'handoff': return onHandoff(ev);
      case 'result': return onResult(ev);
      case 'permissions': return renderPerms(ev.always || []);
      case 'chrome_profiles': return renderProfiles(ev);
      case 'canva': return onCanva(ev);
      case 'zoro_desktop': $('watchBtn').textContent = ev.watching ? 'Back to mine' : 'Watch'; return;
      case 'voiceprint': return renderVoiceprint(ev.clips || 0);
      case 'error': return onError(ev);
      case 'voice': return voice.onServerEvent(ev.event);
      case 'camera_capture': return camera.start(ev);
      case 'camera_cancel': return camera.cancel(ev.id);
    }
  }

  function renderCanva(connected, text) {
    $('canvaState').textContent = text || (connected ? 'Connected — Zoro designs with Canva directly'
                                                     : 'Not connected');
    $('canvaConnect').classList.toggle('hidden', !!connected);
    $('canvaDisconnect').classList.toggle('hidden', !connected);
  }
  function onCanva(ev) {
    if (ev.state === 'signing_in') {
      $('canvaConnect').disabled = true;
      return renderCanva(false, 'Finish signing in to Canva in your browser…');
    }
    $('canvaConnect').disabled = false;
    if (ev.state === 'error') renderCanva(false, `Couldn't connect: ${ev.message || 'unknown error'}`);
  }

  function onHello(h) {
    hello = h;
    renderCanva(!!h.canva_connected);
    $('ownDesktop').checked = h.own_desktop !== false;
    renderMode(h.own_desktop !== false);
    $('watchBtn').classList.toggle('hidden', h.own_desktop === false);
    $('showDesk').disabled = $('backDesk').disabled = h.own_desktop === false;
    if (h.paired) send({ type: 'voiceprint_status' });
    $('pairView').classList.toggle('hidden', h.paired);
    $('mainView').classList.toggle('hidden', !h.paired);
    if (!h.paired) { setStatus('warn', 'Signed out'); $('pairServer').value = h.server || ''; $('pairBtn').disabled = false; }
    else setStatus(h.connected ? 'ok' : 'warn', h.connected ? 'Connected' : 'Connecting to server…');
    $('connInfo').textContent = h.paired ? `${h.device_id} → ${h.server}` : 'Signed out';
    renderPerms(h.permissions || []);
    $('killState').textContent = h.kill_switch ? `Kill switch ON: ${h.kill_switch}` : 'Kill switch off';
    if (h.kill_switch) setStatus('bad', 'Kill switch on — reset in Settings');
    if (h.task_id && !taskId) { taskId = h.task_id; taskState = h.task_state; }
    syncButtons();
  }

  // A task card: title + timer + Stop, then steps / questions / the result in order.
  // The newest card goes on top; earlier ones fold into one line (click to open).
  let timerIv = null;
  function newAgentMessage(prompt, isTask = !!prompt) {
    $('empty').classList.add('hidden');
    const box = $('messages');
    box.querySelectorAll('.task:not(.past)').forEach((c) => {
      c.classList.add('past');
      const s = c.querySelector('.step.now');
      if (s) { s.classList.remove('now'); s.classList.add('done'); }
    });
    const card = el('div', 'msg task');
    const head = el('div', 'task-head');
    const title = el('span', 'task-title', prompt || 'Conversation');
    title.title = prompt || '';
    const timer = el('span', 'timer', '0:00');
    head.append(title, timer);
    head.addEventListener('click', () => { if (card.classList.contains('past')) card.classList.toggle('open'); });
    const m = el('div', 'timeline');
    card.append(head, m);
    box.insertBefore(card, box.querySelector('.task') || null);
    let label = $('earlierLabel');
    if (!label) { label = el('div', 'earlier', 'Earlier'); label.id = 'earlierLabel'; }
    if (card.nextElementSibling && card.nextElementSibling !== label) box.insertBefore(label, card.nextElementSibling);
    current = { root: m, card, head, timer, t0: Date.now(), lastStep: null };
    clearInterval(timerIv);
    if (isTask) {
      head.appendChild($('stopBtn'));                  // Stop sits in the running card
      timerIv = setInterval(tick, 1000);
    } else timer.classList.add('hidden');            // a chat reply: no clock
    box.scrollTop = 0;
  }
  const clock = (ms) => { const s = Math.max(0, Math.round(ms / 1000));
                          return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
  const secs = (ms) => ms < 60000 ? `${(ms / 1000).toFixed(1)} s` : clock(ms);
  function tick() {
    if (!current || !current.timer) return;
    current.timer.textContent = clock(Date.now() - current.t0);
    const s = current.lastStep;
    if (s && s.classList.contains('now')) s.querySelector('.t').textContent = secs(Date.now() - s._t0);
  }
  function closeStep(finalState) {
    const s = current && current.lastStep;
    if (!s) return;
    s.classList.remove('now');
    s.classList.add(finalState || 'done');
    s.querySelector('.t').textContent = secs(Date.now() - s._t0);
  }

  function onTask(ev) {
    if (ev.prompt !== undefined) {                 // a new task started
      taskId = ev.task_id;
      if (!current || current.taskId !== ev.task_id) newAgentMessage(ev.prompt);
      current.taskId = ev.task_id;
      if (ev.via === 'elsewhere') {                // started on the phone (or another app)
        addStep('From another device', `"${short(ev.prompt, 60)}"`);
        badge('working', 'Working');
      } else {
        addStep('Heard', `"${short(ev.prompt, 60)}"`);
        if (ev.understood) addStep('Understood', ev.understood);
        addStep('Thinking', '');
        badge('thinking', 'Thinking');
      }
    }
    taskState = ev.state || taskState;
    syncButtons();
  }

  // The conversational brain's answer to something typed (chat, a correction, an answer…).
  function onReply(ev) {
    if (!ev.new_task && !ev.mid_task) newAgentMessage(ev.you, false);
    if (ev.text) zoroLine(ev.text);
    else if (/^ignored/.test(ev.intent || '') && !ev.new_task)
      zoroLine("I didn't take that as a request — tell me what you'd like me to do.");
  }
  function zoroLine(text) {
    if (!current) newAgentMessage('');
    current.root.appendChild(el('div', 'voice-line zoro', 'Zoro: ' + text));
    scrollDown();
  }

  // One timeline row: the previous step is ticked with how long it took; this one is "now".
  function addStep(head, text) {
    if (!current) newAgentMessage('');
    closeStep();
    const s = el('div', 'step now');
    const what = el('span', 'what');
    if (head) what.appendChild(el('b', '', head + ' '));
    what.appendChild(document.createTextNode(text || ''));
    s.append(what, el('span', 't', ''));
    s._t0 = Date.now();
    current.root.appendChild(s);
    current.lastStep = s;
    $('liveStep').textContent = (head ? head + ': ' : '') + (text || '');
    if (running()) badge('working', short((head ? head + ' ' : '') + (text || '')));
    scrollDown();
  }

  const VERBS = { tap: 'Click', tap_xy: 'Click', double_tap: 'Double-click', type: 'Type', enter: 'Enter', scroll: 'Scroll',
                  swipe: 'Scroll', open_app: 'Open', wait: 'Wait', back: 'Back',
                  key: 'Press', drag: 'Drag', move: 'Point at' };
  function onStep(ev) {
    if (ev.point) window.zoro.point(ev.point);       // fly Zoro's pointer to the spot
    if (ev.kind === 'action') addStep(VERBS[ev.action] || ev.action || 'Step', ev.text);
    else if (ev.text && !/^(OCR|validate|scroll had)/i.test(ev.text)) addStep('', ev.text);
  }

  // How far the task is: its stages (a build on this PC) or its plan, the current one marked.
  function onTrack(ev) {
    const stages = ev.stages || [];
    if (!stages.length) return;
    if (!current) newAgentMessage('');
    if (ev.kind !== 'job' && current.trackJob) return;     // the build's own stages win
    if (!current.track) {
      const t = el('div', 'tracker');
      t.appendChild(el('div', 'tracker-title', 'Working on it'));
      t.appendChild(el('ol', 'tracker-stages'));
      t.appendChild(el('div', 'tracker-stats muted small'));
      current.root.insertBefore(t, current.root.querySelector('.step') || null);
      current.track = t; current.trackT0 = Date.now();
    }
    if (ev.kind === 'job') current.trackJob = true;
    const t = current.track, at = Math.max(0, ev.at || 0);
    const ol = t.querySelector('.tracker-stages');
    ol.textContent = '';
    stages.forEach((s, i) => {
      const li = el('li', i < at ? 'done' : i === at ? 'now' : 'todo',
                    s + (i === at && ev.detail ? ` — ${ev.detail}` : ''));
      ol.appendChild(li);
    });
    const min = Math.floor((Date.now() - current.trackT0) / 60000);
    t.querySelector('.tracker-title').textContent = `Stage ${at + 1} of ${stages.length}: ${stages[at]}`;
    const bits = [];
    if (ev.files) bits.push(`${ev.files} files written`);
    if (ev.commands) bits.push(`${ev.commands} commands run`);
    const m = ev.minutes != null ? ev.minutes : min;
    if (m) bits.push(`${m} min`);
    t.querySelector('.tracker-stats').textContent = bits.join(' · ');
    $('liveStep').textContent = `Stage ${at + 1} of ${stages.length}: ${stages[at]}`;
  }

  function onScreen(ev) {
    $('liveApp').textContent = ev.app === 'desktop' ? 'Choosing an app…' : `${appName(ev.app)} — ${ev.title || ''}`;
    if (ev.image) {
      $('screenImg').src = 'data:image/jpeg;base64,' + ev.image;
      $('screenImg').classList.remove('hidden');
      $('screenHint').classList.add('hidden');
    }
  }

  // Cards ---------------------------------------------------------------
  function card(kind, title, lines) {
    if (!current) newAgentMessage('');
    badge('paused', short(title, 30));
    const c = el('div', 'ask ' + (kind || ''));
    c.appendChild(el('h3', '', title));
    (lines || []).forEach((l) => { if (l) c.appendChild(el('p', '', l)); });
    current.root.appendChild(c);
    scrollDown();
    return c;
  }
  function settle(c, text) {
    c.classList.add('done');
    c.querySelectorAll('button, input').forEach((b) => { b.disabled = true; });
    c.appendChild(el('div', 'decided', text));
  }

  function onPermission(ev) {
    const name = appName(ev.exe);
    const c = card('', `Allow Zoro to use ${name}?`,
      [`Zoro will be able to see and control ${name} (${ev.exe}) to do your task.`]);
    const row = el('div', 'row');
    const decide = (d, label) => () => { send({ type: 'permission', id: ev.id, decision: d }); settle(c, label); };
    row.appendChild(button('Allow once', 'primary', decide('once', 'Allowed for this task')));
    row.appendChild(button('Always allow', '', decide('always', 'Always allowed (change in Settings)')));
    row.appendChild(button('Deny', '', decide('deny', 'Denied')));
    c.appendChild(row);
    permCards[ev.id] = c;
    window.zoro.attention('Zoro needs permission', `Allow Zoro to use ${name}?`);
  }

  // Answered by voice ("allow", "always allow", "deny"): close the card the same way.
  const permCards = {};
  function onPermissionDecided(ev) {
    const c = permCards[ev.id];
    delete permCards[ev.id];
    if (!c || c.classList.contains('done')) return;
    settle(c, { once: 'Allowed for this task (by voice)', always: 'Always allowed (by voice)',
                deny: 'Denied (by voice)' }[ev.decision] || 'Answered by voice');
  }

  function onApproval(ev) {
    const pay = (ev.risk_level || 0) >= 4;
    const lines = [friendlyReason(ev.reason), ev.amount ? `Amount: ₹${ev.amount}` : '',
      pay ? 'This is a payment or sign-in step. If you approve, Zoro stops and hands it to you — you complete it yourself.'
          : 'Zoro will do exactly this step if you approve.'];
    const c = card(pay ? 'danger' : 'warn', ev.title || 'Approval needed',
                   ev.code ? ['Zoro wants to run this on your PC (in its workspace folder). '
                              + 'Read it first — approve only if it does what you asked.'] : lines);
    if (ev.code) {
      const pre = el('pre', 'code-block', ev.code);   // shown verbatim (textContent, never HTML)
      c.appendChild(pre);
    }
    const row = el('div', 'row');
    row.appendChild(button(pay ? 'Approve and take over' : ev.code ? 'Run it' : 'Approve', 'primary', () => {
      send({ type: 'approval', task_id: ev.task_id, approved: true }); settle(c, 'Approved');
    }));
    row.appendChild(button('Deny', '', () => {
      send({ type: 'approval', task_id: ev.task_id, approved: false }); settle(c, 'Denied');
    }));
    c.appendChild(row);
    window.zoro.attention('Zoro needs your approval', ev.reason || ev.title || 'Approval needed');
  }

  // "financial action: 'proceed to pay  paybtn'" -> "Zoro wants to press: Proceed to pay"
  function friendlyReason(reason) {
    if (!reason) return '';
    const m = /^(financial action|external commitment):\s*'?(.*?)'?$/i.exec(reason);
    if (!m) return reason;
    let label = m[2].split(/\s{2,}/)[0].trim();
    label = label.charAt(0).toUpperCase() + label.slice(1);
    return label ? `Zoro wants to press: ${label}` : reason;
  }

  function onQuestion(ev) {
    const qs = (ev.questions || []).join(' ');
    const c = card('', 'Zoro has a question', [qs]);
    const choices = (ev.choices || [])[0] || [];
    const row = el('div', 'row');
    const answer = (text) => { send({ type: 'answer', task_id: ev.task_id, text }); settle(c, `You answered: ${text}`); };
    choices.forEach((ch) => row.appendChild(button(ch, '', () => answer(ch))));
    const input = el('input');
    input.placeholder = 'Type an answer…';
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && input.value.trim()) answer(input.value.trim()); });
    row.appendChild(input);
    row.appendChild(button('Answer', 'primary', () => { if (input.value.trim()) answer(input.value.trim()); }));
    c.appendChild(row);
    window.zoro.attention('Zoro has a question', qs);
  }

  function onHandoff(ev) {
    const c = card('danger', 'Your turn', [ev.summary || '',
      'Finish this step yourself (for example the payment), then press Done so Zoro can continue.']);
    c.appendChild(button('Done — continue', 'primary', () => { send({ type: 'resume' }); settle(c, 'Resumed'); }));
    window.zoro.attention('Your turn', 'Finish the step, then press Done in Zoro');
  }

  function onResult(ev) {
    taskState = ev.state;
    if (current && current.track) current.track.classList.add('finished');
    clearInterval(timerIv);
    if (current) {
      closeStep();
      const ok = ev.state === 'COMPLETED' || ev.state === 'WAITING_FOR_USER';
      const tag = el('span', 'state-tag ' + (ok ? 'ok' : ev.state === 'FAILED' ? 'bad' : ''),
                     { COMPLETED: 'Done', WAITING_FOR_USER: 'Check', FAILED: 'Failed', CANCELLED: 'Stopped' }[ev.state] || ev.state);
      current.head.insertBefore(tag, current.timer);
      if (current.timer) current.timer.textContent = clock(Date.now() - current.t0);
    }
    if (ev.state === 'COMPLETED') badge('done', 'Done');
    else if (ev.state === 'FAILED') badge('error', short(ev.text || 'Could not finish', 30));
    else if (ev.state === 'WAITING_FOR_USER') badge('done', 'Check the result');
    else badge('idle');
    const failed = ev.state === 'FAILED' || ev.state === 'CANCELLED';
    const r = el('div', 'result' + (failed ? ' failed' : ''));
    const tag = { COMPLETED: 'Done', WAITING_FOR_USER: 'Result', FAILED: 'Could not finish', CANCELLED: 'Stopped' }[ev.state] || ev.state;
    r.appendChild(el('div', 'tag', tag));
    r.appendChild(el('div', '', ev.text || ''));
    if (ev.state === 'COMPLETED' || ev.state === 'WAITING_FOR_USER') {
      // Teaches Zoro: "Worked" keeps the how-to it learned from this task for next time.
      const fb = el('div', 'row feedback');
      const done = (msg) => { fb.textContent = ''; fb.appendChild(el('span', 'muted small', msg)); };
      fb.appendChild(button('Worked', 'ghost', () => {
        send({ type: 'feedback', task_id: ev.task_id, worked: true });
        done('Thanks — Zoro will reuse what worked next time.');
      }));
      fb.appendChild(button("Didn't work", 'ghost', () => {
        send({ type: 'feedback', task_id: ev.task_id, worked: false });
        done("Got it — Zoro won't reuse this approach.");
      }));
      r.appendChild(fb);
    }
    if (!current) newAgentMessage('');
    current.root.appendChild(r);
    if (ev.state === 'WAITING_FOR_USER') taskState = 'COMPLETED';   // answer delivered
    current = null;
    syncButtons();
    scrollDown();
    $('prompt').focus();
  }

  function onError(ev) {
    if ($('pairView').classList.contains('hidden')) {
      if (!current) newAgentMessage('');
      current.root.appendChild(el('div', 'result failed', ev.message));
      scrollDown();
    } else {
      $('pairError').textContent = ev.message;
    }
    $('pairBtn').disabled = false;
  }

  function renderPerms(list) {
    const ul = $('permList');
    ul.textContent = '';
    if (!list.length) { ul.appendChild(el('li', 'muted', 'None yet')); return; }
    list.forEach((exe) => {
      const li = el('li');
      li.appendChild(el('span', '', `${appName(exe)} (${exe})`));
      li.appendChild(button('Remove', 'ghost', () => send({ type: 'permission_revoke', exe })));
      ul.appendChild(li);
    });
  }

  function renderProfiles(ev) {
    const sel = $('chromeProfile');
    sel.textContent = '';
    const auto = el('option', '', 'Last used (Chrome decides)');
    auto.value = '';
    sel.appendChild(auto);
    (ev.profiles || []).forEach((p) => {
      const o = el('option', '', p.email ? `${p.name} (${p.email})` : p.name);
      o.value = p.dir;
      sel.appendChild(o);
    });
    sel.value = ev.current || '';
  }

  // ------------------------------------------------------------------ UI actions
  // Attached files (requirement documents): picked with the clip button or dropped.
  let attached = [];
  function renderAttached() {
    const box = $('attachments');
    box.textContent = '';
    box.classList.toggle('hidden', !attached.length);
    attached.forEach((f, i) => {
      const chip = el('span', 'attach-chip', f.split(/[\\/]/).pop());
      const x = el('button', 'ghost', '×');
      x.type = 'button'; x.title = 'Remove';
      x.addEventListener('click', () => { attached.splice(i, 1); renderAttached(); });
      chip.appendChild(x);
      box.appendChild(chip);
    });
  }
  function addFiles(paths) {
    paths.filter(Boolean).forEach((p) => { if (!attached.includes(p) && attached.length < 10) attached.push(p); });
    renderAttached();
  }
  $('attachBtn').addEventListener('click', async () => addFiles(await window.zoro.pickFiles()));
  // A file dropped on the window must not replace the app page with it.
  window.addEventListener('dragover', (e) => e.preventDefault());
  window.addEventListener('drop', (e) => {
    e.preventDefault();
    addFiles([...(e.dataTransfer?.files || [])].map((f) => window.zoro.pathForFile(f)));
  });

  $('composer').addEventListener('submit', (e) => {
    e.preventDefault();
    const p = $('prompt').value.trim();
    if (attached.length && !running()) {
      $('prompt').value = '';
      send({ type: 'start_task', prompt: p, files: attached });
      attached = []; renderAttached();
      return;
    }
    if (!p) return;
    $('prompt').value = '';
    if (running()) {
      send({ type: 'guide', task_id: taskId, text: p });
      if (!current) newAgentMessage('');
      current.root.appendChild(el('div', 'voice-line you', 'You added: ' + p));
      scrollDown();
      return;
    }
    send({ type: 'start_task', prompt: p });
  });
  $('prompt').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); $('composer').requestSubmit(); }
  });
  $('prompt').addEventListener('input', () => {
    const t = $('prompt'); t.style.height = 'auto'; t.style.height = Math.min(t.scrollHeight, 160) + 'px';
  });
  document.querySelectorAll('.chip-btn').forEach((b) => b.addEventListener('click', () => {
    $('prompt').value = b.textContent; $('prompt').focus();
  }));
  $('stopBtn').addEventListener('click', (e) => { e.stopPropagation(); send({ type: 'stop' }); addStep('Stop', 'requested by you'); });
  window.zoro.onBadgeStop(() => { if (running()) { send({ type: 'stop' }); addStep('Stop', 'from the badge'); } });

  // Where Zoro works: its own virtual desktop (websites) or right on your screen.
  function renderMode(own) {
    $('modeOwn').setAttribute('aria-checked', String(own));
    $('modeMine').setAttribute('aria-checked', String(!own));
    $('modeHint').textContent = own
      ? "Websites open on Zoro's own desktop. Your screen and mouse stay yours."
      : 'Zoro works right on your screen — you see every click and keystroke.';
  }
  const setMode = (own) => { renderMode(own); $('ownDesktop').checked = own;
                             send({ type: 'set_own_desktop', on: own }); };
  $('modeOwn').addEventListener('click', () => setMode(true));
  $('modeMine').addEventListener('click', () => setMode(false));
  $('liveHead').addEventListener('click', (e) => {
    if (e.target.closest('button')) return;
    $('liveBox').classList.toggle('open');
  });
  $('badgeToggle').checked = badgeOn;
  $('badgeToggle').addEventListener('change', (e) => {
    badgeOn = e.target.checked;
    localStorage.setItem('badge', badgeOn ? 'on' : 'off');
    window.zoro.badge({ state: 'idle', enabled: badgeOn });
  });
  window.zoro.badge({ state: 'idle', enabled: badgeOn });

  // Typed into the corner box: same as the prompt bar (a new task, or guidance mid-task).
  window.zoro.onDockSubmit((text) => {
    $('prompt').value = text;
    $('composer').requestSubmit();
  });
  let useCode = false;
  $('useCodeBtn').addEventListener('click', () => {
    useCode = !useCode;
    $('loginFields').classList.toggle('hidden', useCode);
    $('codeField').classList.toggle('hidden', !useCode);
    $('pairBtn').textContent = useCode ? 'Connect' : 'Sign in';
    $('useCodeBtn').textContent = useCode ? 'Sign in with username and password' : 'Use a pairing code instead';
    $('pairHint').textContent = useCode ? 'Get a 6-digit pairing code from your server (an admin starts pairing).'
                                        : 'Sign in with the owner account set up on your server.';
    $('pairError').textContent = '';
  });
  function submitLogin() {
    $('pairError').textContent = '';
    const server = $('pairServer').value.trim();
    if (!/^https?:\/\//.test(server)) { $('pairError').textContent = 'Enter the server address, e.g. http://host:8033'; return; }
    if (useCode) {
      const code = $('pairCode').value.trim();
      if (!/^\d{6}$/.test(code)) { $('pairError').textContent = 'The pairing code has 6 digits.'; return; }
      $('pairBtn').disabled = true;
      send({ type: 'pair', server, code });
      return;
    }
    const username = $('loginUser').value.trim(), password = $('loginPass').value;
    if (!username || !password) { $('pairError').textContent = 'Enter your username and password.'; return; }
    $('pairBtn').disabled = true;
    send({ type: 'login', server, username, password });
    $('loginPass').value = '';               // never kept in the page
  }
  $('pairBtn').addEventListener('click', submitLogin);
  $('loginPass').addEventListener('keydown', (e) => { if (e.key === 'Enter') submitLogin(); });
  $('settingsBtn').addEventListener('click', () => {
    $('drawer').classList.remove('hidden');
    send({ type: 'permissions_list' });
    send({ type: 'chrome_profiles' });
  });
  $('chromeProfile').addEventListener('change', (e) => send({ type: 'set_chrome_profile', dir: e.target.value }));
  $('closeDrawer').addEventListener('click', () => $('drawer').classList.add('hidden'));
  $('killBtn').addEventListener('click', () => send({ type: 'kill' }));
  $('canvaConnect').addEventListener('click', () => send({ type: 'canva_connect' }));
  $('ownDesktop').addEventListener('change', (e) => { renderMode(e.target.checked);
                                                       send({ type: 'set_own_desktop', on: e.target.checked }); });
  $('showDesk').addEventListener('click', () => send({ type: 'zoro_desktop', show: true }));
  $('backDesk').addEventListener('click', () => send({ type: 'zoro_desktop', show: false }));
  $('watchBtn').addEventListener('click', () =>
    send({ type: 'zoro_desktop', show: $('watchBtn').textContent === 'Watch' }));
  $('canvaDisconnect').addEventListener('click', () => send({ type: 'canva_disconnect' }));
  $('resetKillBtn').addEventListener('click', () => send({ type: 'reset_kill' }));
  $('logoutBtn').addEventListener('click', () => {
    $('drawer').classList.add('hidden');
    send({ type: 'logout' });                // the engine revokes the token, then says hello
  });

  connect();
})();
