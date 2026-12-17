// The corner dock: Zoro's face in the bottom-right corner. Click it (or Ctrl+Alt+Space)
// to type or talk; it shows what Zoro is doing and can stop it.
'use strict';
(function () {
  const $ = (id) => document.getElementById(id);
  const LABEL = { idle: 'Ready', listening: 'Listening', thinking: 'Thinking', working: 'Working',
                  paused: 'Needs you', error: 'Error', done: 'Done' };
  const MARK = { done: '✓', error: '!', paused: 'Ⅱ' };
  let expanded = false, state = 'idle';

  // Clicks pass through the transparent parts of this window to whatever is below.
  document.querySelectorAll('.hit').forEach((e) => {
    e.addEventListener('mouseenter', () => window.overlay.hover(true));
    e.addEventListener('mouseleave', () => { if (!expanded) window.overlay.hover(false); });
  });

  window.overlay.onState((s) => {
    state = s.state || 'idle';
    document.body.className = state + (expanded ? ' open' : '');
    const label = s.text || LABEL[state] || 'Ready';
    $('pillText').textContent = label;
    $('status').textContent = LABEL[state] || 'Ready';
    $('mark').textContent = MARK[state] || '';
    const busy = ['thinking', 'working', 'paused', 'listening'].includes(state) && s.task;
    $('now').classList.toggle('show', !!(s.task && state !== 'idle'));
    $('task').textContent = s.task || '';
    $('step').textContent = s.text && state !== 'done' ? s.text : '';
    $('stop').hidden = !busy || state === 'listening';
    $('input').placeholder = s.running ? 'Add an instruction or correction…' : 'Ask Zoro to do something';
  });
  window.overlay.onExpand((on) => {
    expanded = on;
    document.body.className = state + (on ? ' open' : '');
    if (on) setTimeout(() => $('input').focus(), 30);
  });

  $('face').addEventListener('click', () => window.overlay.expand(!expanded));
  $('pill').addEventListener('click', () => window.overlay.expand(true));
  $('open').addEventListener('click', () => { window.overlay.expand(false); window.overlay.open(); });
  $('mic').addEventListener('click', () => window.overlay.talk());
  $('stop').addEventListener('click', () => window.overlay.stop());
  $('panel').addEventListener('submit', (e) => {
    e.preventDefault();
    const t = $('input').value.trim();
    if (!t) return;
    window.overlay.submit(t);
    $('input').value = '';
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') window.overlay.expand(false); });
})();
