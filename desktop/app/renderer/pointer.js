// Zoro's on-screen pointer (click-through): beside your cursor while Zoro is busy, and
// it flies to the spot Zoro clicks or types into, with a ripple when it lands.
'use strict';
(function () {
  const ripple = document.getElementById('ripple');
  window.overlay.onPointer((p) => {
    if (p.state) document.body.className = p.state;
    if (p.click) { ripple.classList.remove('go'); void ripple.offsetWidth; ripple.classList.add('go'); }
  });
})();
