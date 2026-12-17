// Zoro desktop app — Electron main process.
// Starts the local Python engine (desktop/onepiece_desktop, `serve`), gives the window
// the engine's local port + one-time secret, and owns the tray / notifications.
'use strict';
const { app, BrowserWindow, Tray, Menu, Notification, ipcMain, globalShortcut,
        nativeImage, shell, protocol, session, net, dialog, screen } = require('electron');
const { spawn } = require('child_process');
const crypto = require('crypto');
const path = require('path');
const fs = require('fs');
const https = require('https');

// Voice: the offline wake-word model (Vosk, small English) is downloaded once, verified by
// SHA-256, and served to the window on a private scheme. Nothing else is fetched.
const VOICE_MODEL = {
  url: 'https://ccoreilly.github.io/vosk-browser/models/vosk-model-small-en-us-0.15.tar.gz',
  sha256: 'f0b24bb92a48ca575b6a96500d6b543f0f079c573dfe85bbe16001fc0404e1d8',
  file: 'vosk-model-small-en-us-0.15.tar.gz',
};
protocol.registerSchemesAsPrivileged([{ scheme: 'zoro-wake',
  privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true } }]);

const ASSETS = path.join(__dirname, 'assets');
const TOKEN = crypto.randomBytes(24).toString('base64url');   // per launch, never stored
let win = null, tray = null, engine = null, enginePort = 0, quitting = false;
let engineRestarts = 0;

// Tests run their own instance (separate data dir => separate single-instance lock), so a
// Zoro the user has open is never touched.
if (process.env.ZORO_USER_DATA) app.setPath('userData', process.env.ZORO_USER_DATA);
if (!app.requestSingleInstanceLock()) { app.quit(); }
app.on('second-instance', () => showWindow());
app.setAppUserModelId('ai.onepiece.zoro');

// ---------------------------------------------------------------------------- engine
function engineCommand() {
  // 1) explicit override (tests / custom installs)
  if (process.env.ZORO_ENGINE_CMD) {
    return { cmd: process.env.ZORO_ENGINE_CMD, args: [], cwd: undefined, shell: true };
  }
  // 2) packaged: a bundled engine executable next to the app resources
  const bundled = path.join(process.resourcesPath || '', 'engine', 'zoro-engine.exe');
  if (app.isPackaged && fs.existsSync(bundled)) {
    return { cmd: bundled, args: [], cwd: path.dirname(bundled) };
  }
  // 3) development: the repo's Python (desktop/ is the package root)
  const repo = path.resolve(__dirname, '..', '..');
  const py = process.env.ZORO_PYTHON ||
    path.join(repo, 'backend', '.venv', 'Scripts', 'python.exe');
  return { cmd: py, args: ['-u', '-m', 'onepiece_desktop'], cwd: path.join(repo, 'desktop') };
}

function startEngine() {
  const c = engineCommand();
  const args = [...c.args, 'serve', '--port', '0'];
  if (process.env.ZORO_BACKGROUND_ONLY) args.push('--background-only');   // tests: no real input
  const env = { ...process.env, ZORO_ENGINE_TOKEN: TOKEN, PYTHONIOENCODING: 'utf-8' };
  engine = spawn(c.shell ? `${c.cmd} ${args.join(' ')}` : c.cmd, c.shell ? [] : args,
                 { cwd: c.cwd, env, windowsHide: true, shell: !!c.shell });
  let buf = '';
  engine.stdout.on('data', (d) => {
    buf += d.toString();
    const m = buf.match(/ENGINE_READY (\d+)/);
    if (m && !enginePort) {
      enginePort = parseInt(m[1], 10);
      engineRestarts = 0;
      send('engine-status', { ready: true, port: enginePort });
    }
    if (buf.length > 10000) buf = buf.slice(-2000);
  });
  engine.stderr.on('data', (d) => { if (process.env.ZORO_DEBUG) process.stderr.write(d); });
  engine.on('exit', (code) => {
    enginePort = 0;
    engine = null;
    send('engine-status', { ready: false, code });
    if (!quitting && engineRestarts < 5) {                // self-heal, with backoff
      engineRestarts += 1;
      setTimeout(startEngine, 1000 * engineRestarts);
    }
  });
}

function send(channel, payload) {
  if (win && !win.isDestroyed()) win.webContents.send(channel, payload);
}

// ---------------------------------------------------------------------------- window
function createWindow() {
  win = new BrowserWindow({
    width: 1080, height: 780, minWidth: 420, minHeight: 520,
    title: 'Zoro', icon: path.join(ASSETS, 'icon.ico'), show: false,
    backgroundColor: '#0f1311', autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false, sandbox: true,
      backgroundThrottling: false,      // voice + the dock keep working while it's hidden
    },
  });
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  win.once('ready-to-show', () => {
    if (process.env.ZORO_OFFSCREEN) {          // tests: render (for screenshots) without
      win.setPosition(-4000, -4000);           // covering the desktop or taking focus
      win.showInactive();
    } else if (!process.env.ZORO_HIDDEN) {
      win.show();
    }
  });
  // Links open in the user's browser, never inside the app.
  win.webContents.setWindowOpenHandler(({ url }) => { shell.openExternal(url); return { action: 'deny' }; });
  win.webContents.on('will-navigate', (e) => e.preventDefault());
  win.on('close', (e) => {
    if (!quitting) {                                     // keep running in the tray
      e.preventDefault();
      win.hide();
      notify('Zoro is still running', 'Find it in the tray. Right-click it to quit.');
    }
  });
}

// ---------------------------------------------------------------------------- overlays
// Two small always-on-top windows (never in tests):
//  * the DOCK: Zoro's face in the bottom-right corner; click it or press Ctrl+Alt+Space to
//    type or talk. It shows what Zoro is doing and can stop it.
//  * the POINTER: a click-through Zoro teardrop beside your cursor while Zoro is busy; it
//    flies to the spot Zoro clicks or types into on your screen.
let dockWin = null, pointerWin = null, edgeWin = null, edgeTimer = null, overlayState = { state: 'idle' }, dockOpen = false;
let overlaysOn = true;
const DOCK = { w: 360, h: 60, openH: 96 };
const PTR = { w: 300, h: 130 }, PTR_TIP = { x: 70, y: 50 };   // pointer window; its tip sits at (70, 50)
const overlaysAllowed = () => !process.env.ZORO_OFFSCREEN && !process.env.ZORO_HIDDEN && overlaysOn;
const alive = (w) => w && !w.isDestroyed();

function overlayWindow(file, extra) {
  const w = new BrowserWindow({
    frame: false, transparent: true, resizable: false, movable: false, minimizable: false,
    maximizable: false, fullscreenable: false, skipTaskbar: true, focusable: false,
    alwaysOnTop: true, show: false, hasShadow: false, ...extra,
    webPreferences: { preload: path.join(__dirname, 'overlay-preload.js'),
                      contextIsolation: true, nodeIntegration: false, sandbox: true,
                      backgroundThrottling: false },
  });
  w.setAlwaysOnTop(true, 'screen-saver');
  // Invisible to screen capture (WDA_EXCLUDEFROMCAPTURE): Zoro's computer use works from
  // screenshots, and its own dock/pointer/glow in them only confuse the model.
  try { w.setContentProtection(true); } catch { /* older Windows: still shown */ }
  w.loadFile(path.join(__dirname, 'renderer', file));
  w.webContents.on('will-navigate', (e) => e.preventDefault());
  return w;
}

function placeDock() {
  const wa = screen.getPrimaryDisplay().workArea;
  const h = dockOpen ? DOCK.openH : DOCK.h;
  dockWin.setBounds({ x: wa.x + wa.width - DOCK.w - 6, y: wa.y + wa.height - h - 6, width: DOCK.w, height: h });
}
function ensureDock() {
  if (!overlaysAllowed()) { if (alive(dockWin)) dockWin.hide(); return null; }
  if (!alive(dockWin)) {
    dockWin = overlayWindow('dock.html', { width: DOCK.w, height: DOCK.h });
    dockWin.setIgnoreMouseEvents(true, { forward: true });     // transparent parts click through
    dockWin.webContents.on('did-finish-load', () => dockWin.webContents.send('overlay-state', overlayState));
    dockWin.on('blur', () => { if (dockOpen) setDockOpen(false); });
    placeDock();
  }
  if (!dockWin.isVisible()) dockWin.showInactive();
  return dockWin;
}
function setDockOpen(on) {
  const d = ensureDock();
  if (!d) return;
  dockOpen = !!on;
  placeDock();
  d.webContents.send('dock-expand', dockOpen);
  // Clicks on the empty (transparent) area always pass through to the windows below;
  // only the box and the face take the mouse (dock-hover toggles it).
  d.setIgnoreMouseEvents(true, { forward: true });
  if (dockOpen) {                        // typing needs keyboard focus — only when asked
    d.setFocusable(true);
    d.show();
    d.focus();
  } else {
    d.setFocusable(false);
  }
}

// ---- pointer: follows the cursor while busy; flies to action points ----
let ptrPos = null, ptrFlight = null, ptrHoldUntil = 0, ptrTimer = null, ptrHideTimer = null;
function ensurePointer() {
  if (!alive(pointerWin)) {
    pointerWin = overlayWindow('pointer.html', { width: PTR.w, height: PTR.h });
    pointerWin.setIgnoreMouseEvents(true);                     // never in the way of clicks
  }
  return pointerWin;
}
function movePointer(x, y) {
  // Only touch the window when it actually moves (live: a 60 fps setBounds on this
  // always-on-top window while Zoro typed into the Start menu closed the Start menu).
  if (ptrPos && Math.round(ptrPos.x) === Math.round(x) && Math.round(ptrPos.y) === Math.round(y)) return;
  ptrPos = { x, y };
  pointerWin.setBounds({ x: Math.round(x - PTR_TIP.x), y: Math.round(y - PTR_TIP.y), width: PTR.w, height: PTR.h });
}
function pointerTick() {
  if (!alive(pointerWin) || !pointerWin.isVisible()) return;
  const now = Date.now();
  if (ptrFlight) {                       // ease toward the target
    const f = Math.min(1, (now - ptrFlight.t0) / ptrFlight.ms), e = 1 - Math.pow(1 - f, 3);
    movePointer(ptrFlight.from.x + (ptrFlight.to.x - ptrFlight.from.x) * e,
                ptrFlight.from.y + (ptrFlight.to.y - ptrFlight.from.y) * e);
    if (f >= 1) {
      ptrFlight = null;
      ptrHoldUntil = now + 1400;          // stay on the spot a moment, ripple
      pointerWin.webContents.send('pointer', { click: true });
    }
    return;
  }
  if (now < ptrHoldUntil) return;
  const c = screen.getCursorScreenPoint();  // otherwise: sit beside the user's cursor
  const tx = c.x + 16, ty = c.y + 18;
  const p = ptrPos || { x: tx, y: ty };
  movePointer(p.x + (tx - p.x) * 0.35, p.y + (ty - p.y) * 0.35);
}
function showPointer(state) {
  clearTimeout(ptrHideTimer);
  if (!overlaysAllowed()) return hidePointer();
  const w = ensurePointer();
  w.webContents.send('pointer', { state, label: overlayState.text || '' });
  if (!w.isVisible()) {
    const c = screen.getCursorScreenPoint();
    movePointer(c.x + 16, c.y + 18);
    w.showInactive();
  }
  if (!ptrTimer) ptrTimer = setInterval(pointerTick, 16);
}
function hidePointer() {
  clearInterval(ptrTimer); ptrTimer = null; ptrFlight = null;
  if (alive(pointerWin)) pointerWin.hide();
  hideEdge();
}
// ---- edge glow: a soft green frame round the screen while Zoro is clicking/typing on it ----
function showEdge() {
  clearTimeout(edgeTimer);
  edgeTimer = setTimeout(hideEdge, 10000);      // no action for a while: drop the frame
  if (!overlaysAllowed()) return;
  const b = screen.getPrimaryDisplay().bounds;
  if (!alive(edgeWin)) {
    edgeWin = overlayWindow('control.html', { ...b });
    edgeWin.setIgnoreMouseEvents(true);
  }
  edgeWin.setBounds(b);
  if (!edgeWin.isVisible()) edgeWin.showInactive();
  if (alive(pointerWin)) pointerWin.moveTop();
  if (alive(dockWin)) dockWin.moveTop();
}
function hideEdge() {
  clearTimeout(edgeTimer); edgeTimer = null;
  if (alive(edgeWin)) edgeWin.hide();
}
function pointAt(pt) {                   // pt: physical screen pixels from the engine
  if (!overlaysAllowed() || !Array.isArray(pt)) return;
  let to = { x: pt[0], y: pt[1] };
  try { if (process.platform === 'win32') to = screen.screenToDipPoint(to); } catch { /* keep */ }
  const orphan = overlayState.state === 'idle';   // an action for a task this window isn't showing
  showPointer(orphan ? 'working' : overlayState.state);
  // ...never leave that pointer "working" forever: hide it once the actions stop.
  if (orphan) ptrHideTimer = setTimeout(hidePointer, 5000);
  const from = ptrPos || to, dx = to.x - from.x, dy = to.y - from.y;
  ptrFlight = { from, to, t0: Date.now(), ms: 420 };
  pointerWin.webContents.send('pointer', { fly: { angle: Math.atan2(dy, dx), dist: Math.hypot(dx, dy) } });
  showEdge();
}

function syncOverlays() {
  const d = ensureDock();
  if (d) d.webContents.send('overlay-state', overlayState);
  const st = overlayState.state;
  if (['listening', 'thinking', 'working', 'paused'].includes(st)) {
    showPointer(st);
    if (st === 'paused' || st === 'listening') hideEdge();   // your turn: hand the screen back
  }
  else if (st === 'done' || st === 'error') {
    if (alive(pointerWin) && pointerWin.isVisible()) pointerWin.webContents.send('pointer', { state: st, label: overlayState.text || '' });
    hideEdge();
    clearTimeout(ptrHideTimer);
    ptrHideTimer = setTimeout(hidePointer, 2500);
  } else hidePointer();
}
ipcMain.on('badge', (_e, s) => {
  s = s || {};
  if (typeof s.enabled === 'boolean') {
    overlaysOn = s.enabled;
    if (!overlaysOn) { hidePointer(); if (alive(dockWin)) dockWin.hide(); }
  }
  overlayState = { state: s.state || 'idle', text: s.text || '', task: s.task || '', running: !!s.running };
  syncOverlays();
});
ipcMain.on('point', (_e, pt) => pointAt(pt));
// Computer use: Zoro works on the real screen — get this window out of its way (the dock
// in the corner still shows progress and Stop).
ipcMain.on('control', (_e, on) => {
  if (on && win && !win.isDestroyed() && win.isVisible() && !win.isMinimized()) win.minimize();
});
ipcMain.on('dock-hover', (_e, on) => {
  if (alive(dockWin)) dockWin.setIgnoreMouseEvents(!on, { forward: true });
});
ipcMain.on('dock-expand', (_e, on) => setDockOpen(on));
ipcMain.on('dock-submit', (_e, text) => send('dock-submit', text));
ipcMain.on('dock-talk', () => send('command', { type: 'talk' }));
ipcMain.on('badge-open', () => showWindow());
ipcMain.on('badge-stop', () => send('badge-stop'));

function showWindow() {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function notify(title, body) {
  if (!Notification.isSupported()) return;
  const n = new Notification({ title, body, icon: path.join(ASSETS, 'icon.png') });
  n.on('click', showWindow);
  n.show();
}

// ---------------------------------------------------------------------------- voice
const prefsFile = () => path.join(app.getPath('userData'), 'voice.json');
function voicePrefs() {
  try { return { wake: false, ...JSON.parse(fs.readFileSync(prefsFile(), 'utf8')) }; }
  catch { return { wake: false }; }
}
function setVoicePrefs(p) {
  const next = { ...voicePrefs(), ...p };
  fs.writeFileSync(prefsFile(), JSON.stringify(next));
  buildTrayMenu();
  return next;
}
const modelPath = () => path.join(app.getPath('userData'), 'models', VOICE_MODEL.file);

function sha256(file) {
  return new Promise((resolve, reject) => {
    const h = crypto.createHash('sha256');
    fs.createReadStream(file).on('data', (d) => h.update(d)).on('end', () => resolve(h.digest('hex')))
      .on('error', reject);
  });
}

function download(url, dest, onProgress, hops = 0) {
  return new Promise((resolve, reject) => {
    https.get(url, (res) => {
      if ([301, 302, 307, 308].includes(res.statusCode) && res.headers.location && hops < 5) {
        res.resume();
        return resolve(download(new URL(res.headers.location, url).toString(), dest, onProgress, hops + 1));
      }
      if (res.statusCode !== 200) { res.resume(); return reject(new Error(`HTTP ${res.statusCode}`)); }
      const total = +res.headers['content-length'] || 0;
      let got = 0;
      const out = fs.createWriteStream(dest);
      res.on('data', (d) => { got += d.length; if (total) onProgress(got / total); });
      res.pipe(out);
      out.on('finish', () => out.close(resolve));
      out.on('error', reject);
    }).on('error', reject);
  });
}

let modelReady = null;
function ensureVoiceModel() {
  // One download at a time; a file that fails the checksum is deleted, never used.
  if (modelReady) return modelReady;
  modelReady = (async () => {
    const file = modelPath();
    if (fs.existsSync(file) && await sha256(file) === VOICE_MODEL.sha256) return true;
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = file + '.part';
    await download(VOICE_MODEL.url, tmp, (f) => send('voice-model-progress', f));
    if (await sha256(tmp) !== VOICE_MODEL.sha256) {
      fs.rmSync(tmp, { force: true });
      throw new Error('the wake-word model failed its checksum — not used');
    }
    fs.renameSync(tmp, file);
    return true;
  })().catch((e) => { modelReady = null; throw e; });
  return modelReady;
}

function setupVoice() {
  // zoro-wake://local/... serves ONLY the isolated wake-word frame (wake.html + its two
  // scripts) and the verified model. A sandboxed frame can't read app files from disk.
  const WAKE_FILES = {
    '/wake.html': [path.join(__dirname, 'renderer', 'wake.html'), 'text/html'],
    '/wake.js': [path.join(__dirname, 'renderer', 'wake.js'), 'text/javascript'],
    '/vosk.js': [path.join(__dirname, 'node_modules', 'vosk-browser', 'dist', 'vosk.js'), 'text/javascript'],
  };
  protocol.handle('zoro-wake', async (req) => {
    const u = new URL(req.url);
    let file = null, type = '';
    if (u.host === 'local' && WAKE_FILES[u.pathname]) [file, type] = WAKE_FILES[u.pathname];
    else if (u.host === 'local' && u.pathname === '/model.tar.gz') [file, type] = [modelPath(), 'application/gzip'];
    if (!file || !fs.existsSync(file)) return new Response('not found', { status: 404 });
    const res = await net.fetch(require('url').pathToFileURL(file).toString());
    return new Response(res.body, { headers: { 'content-type': type,
                                              'access-control-allow-origin': '*',
                                              // app updates must take effect (no stale frame code)
                                              'cache-control': 'no-store' } });
  });
  // Microphone + camera: only for Zoro's own window (never screen capture). The page opens
  // the camera only for a "take a photo / video" request, with a visible preview + countdown.
  const ok = (wc, perm, details) => wc === (win && win.webContents) && perm === 'media' &&
    (!details || !details.mediaTypes ||
     details.mediaTypes.every((t) => t === 'audio' || t === 'video'));
  session.defaultSession.setPermissionRequestHandler((wc, perm, cb, details) => cb(ok(wc, perm, details)));
  session.defaultSession.setPermissionCheckHandler((wc, perm) =>
    perm === 'media' ? wc === (win && win.webContents) : false);
}

function buildTrayMenu() {
  if (!tray) return;
  const wake = voicePrefs().wake;
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: 'Open Zoro', click: showWindow },
    { label: 'Talk to Zoro  (Ctrl+Alt+Z)', click: () => send('command', { type: 'talk' }) },
    { label: 'Listen for "Hey Zoro"', type: 'checkbox', checked: wake,
      click: (item) => { setVoicePrefs({ wake: item.checked });
                         send('command', { type: 'wake', on: item.checked }); } },
    { type: 'separator' },
    { label: "Show Zoro's desktop", click: () => send('command', { type: 'zoro_desktop', show: true }) },
    { label: 'Back to my desktop', click: () => send('command', { type: 'zoro_desktop', show: false }) },
    { type: 'separator' },
    { label: 'Stop current task', click: () => send('command', { type: 'stop' }) },
    { label: 'Emergency stop (kill switch)', click: () => send('command', { type: 'kill' }) },
    { type: 'separator' },
    { label: 'Quit Zoro', click: () => { quitting = true; app.quit(); } },
  ]));
}

function createTray() {
  tray = new Tray(nativeImage.createFromPath(path.join(ASSETS, 'tray.png')));
  tray.setToolTip('Zoro');
  buildTrayMenu();
  tray.on('click', showWindow);
}

// ---------------------------------------------------------------------------- IPC
ipcMain.handle('engine-info', () => ({ port: enginePort, token: TOKEN }));
ipcMain.on('attention', (_e, { title, body }) => {
  // Zoro needs the user (permission / approval / question): notify if not in front.
  if (!win || !win.isVisible() || !win.isFocused()) notify(title, body);
  if (tray) tray.setToolTip(`Zoro — ${title}`);
});
ipcMain.on('show', showWindow);
// Requirement documents for Zoro (it reads them; Claude Code builds from them).
ipcMain.handle('pick-files', async () => {
  const r = await dialog.showOpenDialog(win, {
    title: 'Attach files for Zoro', properties: ['openFile', 'multiSelections'],
    filters: [{ name: 'Documents', extensions: ['pdf', 'docx', 'txt', 'md', 'markdown', 'csv', 'json', 'yaml', 'yml', 'html'] },
              { name: 'All files', extensions: ['*'] }],
  });
  return r.canceled ? [] : r.filePaths.slice(0, 10);
});
ipcMain.handle('voice-prefs', () => voicePrefs());
ipcMain.handle('voice-set-wake', (_e, on) => setVoicePrefs({ wake: !!on }));
ipcMain.handle('voice-model', async () => {
  await ensureVoiceModel();
  return 'zoro-wake://local/model.tar.gz';
});

// ---------------------------------------------------------------------------- lifecycle
app.whenReady().then(() => {
  setupVoice();
  startEngine();
  createWindow();
  createTray();
  // Emergency stop from anywhere: Ctrl+Alt+Esc engages the kill switch.
  globalShortcut.register('Control+Alt+Escape', () => send('command', { type: 'kill' }));
  // Talk to Zoro from anywhere (no wake word needed).
  globalShortcut.register('Control+Alt+Z', () => send('command', { type: 'talk' }));
  // Type to Zoro from anywhere: opens the corner box.
  globalShortcut.register('Control+Alt+Space', () => setDockOpen(!dockOpen));
  ensureDock();
  screen.on('display-metrics-changed', () => { if (alive(dockWin)) placeDock(); });
});
app.on('before-quit', () => { quitting = true; });
app.on('will-quit', () => {
  globalShortcut.unregisterAll();
  if (engine) engine.kill();
});
app.on('window-all-closed', (e) => { /* stay in the tray */ });
