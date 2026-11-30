// Bridge between the sandboxed page and the main process. Exposes only what the UI
// needs: the local engine's address + secret, attention notifications, and commands
// from the tray / global shortcut.
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('zoro', {
  engineInfo: () => ipcRenderer.invoke('engine-info'),
  attention: (title, body) => ipcRenderer.send('attention', { title, body }),
  show: () => ipcRenderer.send('show'),
  onEngineStatus: (cb) => ipcRenderer.on('engine-status', (_e, s) => cb(s)),
  onCommand: (cb) => ipcRenderer.on('command', (_e, c) => cb(c)),
});
