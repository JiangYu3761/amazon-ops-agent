const {contextBridge, ipcRenderer} = require('electron');

contextBridge.exposeInMainWorld('homaConnection', {
  read: () => ipcRenderer.invoke('connection:read'),
  connect: address => ipcRenderer.invoke('connection:connect', address),
  resume: () => ipcRenderer.invoke('connection:resume'),
  sample: () => ipcRenderer.invoke('connection:sample'),
  onState: callback => { ipcRenderer.on('connection:state', (_event, state) => callback(state)); },
});
