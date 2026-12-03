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
  // Voice: wake-word preference + the offline wake-word model (downloaded once, verified).
  voicePrefs: () => ipcRenderer.invoke('voice-prefs'),
  setWake: (on) => ipcRenderer.invoke('voice-set-wake', on),
  voiceModel: () => ipcRenderer.invoke('voice-model'),
  onVoiceModelProgress: (cb) => ipcRenderer.on('voice-model-progress', (_e, f) => cb(f)),
});
