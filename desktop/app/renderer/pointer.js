// Zoro's on-screen pointer (click-through): beside your cursor while Zoro is busy, with a
// label saying what it's doing; it streaks to the spot Zoro clicks or types into and
// lands with a press and a ripple.
'use strict';
(function () {
  const $ = (id) => document.getElementById(id);
  const restart = (el, cls) => { el.classList.remove(cls); void el.offsetWidth; el.classList.add(cls); };
  let state = 'idle', flying = false;
  const paint = () => { document.body.className = state + (flying ? ' flying' : ''); };
  window.overlay.onPointer((p) => {
    if (p.state) { state = p.state; paint(); }
    if (typeof p.label === 'string') $('what').textContent = p.label;
    if (p.fly) {                         // {angle (radians, direction of travel), dist}
      const t = $('trail');
      t.style.transform = `rotate(${p.fly.angle + Math.PI}rad)`;
      t.style.setProperty('--len', Math.min(60, Math.max(14, p.fly.dist * 0.25)) + 'px');
      restart(t, 'go');
      flying = true; paint();
    }
    if (p.click) {
      flying = false; paint();
      restart($('cursor'), 'press');
      restart($('r1'), 'go'); restart($('r2'), 'go');
    }
  });
})();
