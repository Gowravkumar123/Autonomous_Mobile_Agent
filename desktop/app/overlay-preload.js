// Bridge for Zoro's two overlay windows (the corner dock and the on-screen pointer).
// State comes in; the dock can send a request, start voice, stop, or open Zoro.
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('overlay', {
  onState: (cb) => ipcRenderer.on('overlay-state', (_e, s) => cb(s)),
  onExpand: (cb) => ipcRenderer.on('dock-expand', (_e, on) => cb(on)),
  onPointer: (cb) => ipcRenderer.on('pointer', (_e, p) => cb(p)),
  expand: (on) => ipcRenderer.send('dock-expand', !!on),
  hover: (on) => ipcRenderer.send('dock-hover', !!on),
  submit: (text) => ipcRenderer.send('dock-submit', String(text || '').slice(0, 4000)),
  talk: () => ipcRenderer.send('dock-talk'),
  stop: () => ipcRenderer.send('badge-stop'),
  open: () => ipcRenderer.send('badge-open'),
});
