// Zoro desktop app — Electron main process.
// Starts the local Python engine (desktop/onepiece_desktop, `serve`), gives the window
// the engine's local port + one-time secret, and owns the tray / notifications.
'use strict';
const { app, BrowserWindow, Tray, Menu, Notification, ipcMain, globalShortcut,
        nativeImage, shell } = require('electron');
const { spawn } = require('child_process');
const crypto = require('crypto');
const path = require('path');
const fs = require('fs');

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
    width: 1180, height: 780, minWidth: 760, minHeight: 520,
    title: 'Zoro', icon: path.join(ASSETS, 'icon.png'), show: false,
    backgroundColor: '#f6f6f3', autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false, sandbox: true,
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

function createTray() {
  tray = new Tray(nativeImage.createFromPath(path.join(ASSETS, 'tray.png')));
  tray.setToolTip('Zoro');
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: 'Open Zoro', click: showWindow },
    { label: 'Stop current task', click: () => send('command', { type: 'stop' }) },
    { label: 'Emergency stop (kill switch)', click: () => send('command', { type: 'kill' }) },
    { type: 'separator' },
    { label: 'Quit Zoro', click: () => { quitting = true; app.quit(); } },
  ]));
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

// ---------------------------------------------------------------------------- lifecycle
app.whenReady().then(() => {
  startEngine();
  createWindow();
  createTray();
  // Emergency stop from anywhere: Ctrl+Alt+Esc engages the kill switch.
  globalShortcut.register('Control+Alt+Escape', () => send('command', { type: 'kill' }));
});
app.on('before-quit', () => { quitting = true; });
app.on('will-quit', () => {
  globalShortcut.unregisterAll();
  if (engine) engine.kill();
});
app.on('window-all-closed', (e) => { /* stay in the tray */ });
