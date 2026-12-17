// Floating badge: shows Zoro's state (listening / thinking / working / needs you / error /
// done). Click opens Zoro; the square stops the running task.
'use strict';
(function () {
  const b = document.getElementById('badge'), text = document.getElementById('text');
  const mark = document.getElementById('mark'), stop = document.getElementById('stop');
  const MARKS = { done: '✓', error: '!', paused: 'Ⅱ' };
  window.badge.onState((s) => {
    const state = s.state || 'idle';
    b.className = 'badge ' + state;
    text.textContent = s.text || { listening: 'Listening', thinking: 'Thinking', working: 'Working',
                                   paused: 'Needs you', error: 'Error', done: 'Done' }[state] || 'Zoro';
    mark.textContent = MARKS[state] || '';
    stop.hidden = !['thinking', 'working', 'paused'].includes(state);
    if (state === 'error') { b.classList.remove('shake'); void b.offsetWidth; b.classList.add('shake'); }
  });
  b.addEventListener('click', () => window.badge.open());
  stop.addEventListener('click', (e) => { e.stopPropagation(); window.badge.stop(); });
})();
