// Bridge for the floating badge: state in, "open Zoro" / "stop" out. Nothing else.
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('badge', {
  onState: (cb) => ipcRenderer.on('badge-state', (_e, s) => cb(s)),
  open: () => ipcRenderer.send('badge-open'),
  stop: () => ipcRenderer.send('badge-stop'),
});
