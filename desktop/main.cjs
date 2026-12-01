const {app, BrowserWindow, Menu, dialog, ipcMain, protocol, session, shell} = require('electron');
const fs = require('node:fs/promises');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {setTimeout: delay} = require('node:timers/promises');
const {DEFAULT_ADDRESS, SAMPLE_ADDRESS, serverAddress, allowedPage, readSettings, saveSettings, verifyServer, sampleResource} = require('./workspace.cjs');
const {resumeProject} = require('./local-service.cjs');
const {createShortcut} = require('./shortcut.cjs');

const NAME = 'HOMA 运营工作台';
const ICON = path.join(__dirname, 'assets/icon.png');
const CONNECTION = path.join(__dirname, 'connection/index.html');
const CONNECTION_URL = pathToFileURL(CONNECTION).href;
app.setName(NAME);
app.setAppUserModelId('com.homa.ops.workbench');
protocol.registerSchemesAsPrivileged([{scheme: 'homa', privileges: {
  standard: true, secure: true, supportFetchAPI: true, corsEnabled: true,
}}]);

let workspace, connection, live, sample, references, settings;
let busy = false, message = '', isError = false, connectedMode = null;
const dataDir = () => app.getPath('userData');
const prefs = {sandbox: true, contextIsolation: true, nodeIntegration: false, webviewTag: false};

function focus(win) {
  if (!win || win.isDestroyed()) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function connectionState() {
  return {address: settings.address, busy, message, isError};
}

function setStatus(text, error = false) {
  message = text;
  isError = error;
  if (connection && !connection.isDestroyed()) connection.webContents.send('connection:state', connectionState());
}

function showConnection() {
  if (connection) { focus(connection); return; }
  const win = new BrowserWindow({
    title: '连接工作台 · HOMA', width: 560, height: 545, minWidth: 470, minHeight: 500,
    show: false, icon: ICON, backgroundColor: '#f5f6f9', autoHideMenuBar: true,
    webPreferences: {...prefs, partition: 'homa-settings', preload: path.join(__dirname, 'connection/preload.cjs')},
  });
  connection = win;
  if (process.platform !== 'darwin') win.removeMenu();
  win.webContents.setWindowOpenHandler(() => ({action: 'deny'}));
  win.webContents.on('will-navigate', event => event.preventDefault());
  win.webContents.on('will-redirect', event => event.preventDefault());
  win.once('ready-to-show', () => focus(win));
  win.on('closed', () => { connection = null; });
  win.loadFile(CONNECTION).catch(() => { if (!win.isDestroyed()) win.destroy(); });
}

function securePages(win, fromSample) {
  const contents = win.webContents;
  function guard(event) {
    if (!allowedPage(event.url, fromSample)) event.preventDefault();
  }
  contents.on('will-navigate', guard);
  contents.on('will-redirect', guard);
  contents.setWindowOpenHandler(({url}) => {
    if (allowedPage(url, fromSample)) {
      const asSample = fromSample && url.startsWith(SAMPLE_ADDRESS);
      const ses = fromSample && !asSample ? references : contents.session;
      const child = new BrowserWindow({
        parent: win, width: 1100, height: 800, icon: ICON, autoHideMenuBar: true,
        webPreferences: {...prefs, session: ses},
      });
      securePages(child, asSample);
      child.setTitle('工作资料 · HOMA');
      child.loadURL(url).catch(() => {
        if (!child.isDestroyed()) {
          dialog.showMessageBox(child, {type: 'info', message: '资料未能在应用内打开。'}).catch(() => {});
        }
      });
    }
    return {action: 'deny'};
  });
}

async function openWorkspace(mode, address) {
  const win = new BrowserWindow({
    title: NAME, width: 1440, height: 940, minWidth: 780, minHeight: 540, show: false,
    icon: ICON, backgroundColor: '#f5f6f9',
    webPreferences: {...prefs, session: mode === 'sample' ? sample : live},
  });
  securePages(win, mode === 'sample');
  win.webContents.on('did-fail-load', (_event, code, _description, _url, isMainFrame) => {
    if (workspace === win && isMainFrame && code !== -3) {
      setStatus('工作台连接已中断。可以重新连接，或更改服务地址。', true);
      showConnection();
    }
  });
  win.on('closed', () => { if (workspace === win) { workspace = null; connectedMode = null; } });
  try {
    await win.loadURL(mode === 'sample' ? SAMPLE_ADDRESS : address);
  } catch {
    if (!win.isDestroyed()) win.destroy();
    throw new Error('工作台页面加载失败，请检查部署地址后重试。');
  }
  const previous = workspace;
  workspace = win;
  connectedMode = mode;
  focus(win);
  if (previous && !previous.isDestroyed()) previous.close();
}

async function resumeAndWait(directory) {
  setStatus('正在启动本机已部署的服务…');
  await resumeProject(directory);
  for (let i = 0; i < 15; i++) {
    try {
      await verifyServer(live.fetch.bind(live), DEFAULT_ADDRESS, false);
      return;
    } catch {
      if (i < 14) await delay(1000);
    }
  }
  throw new Error('已请求启动容器，工作台尚未就绪。请稍后点「连接工作台」。');
}

async function connect(action, value, automatic = false) {
  if (busy) return false;
  busy = true;
  setStatus('正在打开工作台…');
  try {
    const next = {...settings};
    if (action === 'sample') {
      next.mode = 'sample';
    } else {
      next.mode = 'server';
      next.address = action === 'resume' ? DEFAULT_ADDRESS : serverAddress(value);
      next.localProject = next.address === settings.address ? settings.localProject : null;
      if (action === 'resume') {
        const picked = await dialog.showOpenDialog(connection, {title: '选择已部署的 HOMA 项目目录', properties: ['openDirectory']});
        if (picked.canceled) { setStatus(''); return false; }
        await resumeAndWait(picked.filePaths[0]);
        next.localProject = picked.filePaths[0];
      } else {
        try {
          await verifyServer(live.fetch.bind(live), next.address, !automatic || next.address !== DEFAULT_ADDRESS);
        } catch (error) {
          if (!automatic || !next.localProject) throw error;
          await resumeAndWait(next.localProject);
        }
      }
    }
    await openWorkspace(next.mode, next.address);
    settings = next;
    await saveSettings(dataDir(), settings);
    connection?.close();
    setStatus('');
    return true;
  } catch (error) {
    setStatus(error.message || '无法打开工作台。', true);
    showConnection();
    return false;
  } finally {
    busy = false;
    setStatus(message, isError);
  }
}

function checkedHandler(channel, fn) {
  ipcMain.handle(channel, (event, ...args) => {
    if (event.sender !== connection?.webContents || event.senderFrame !== event.sender.mainFrame ||
        event.senderFrame?.url !== CONNECTION_URL) throw new Error('无效的设置窗口。');
    return fn(...args);
  });
}

function installMenu() {
  const menu = [];
  if (process.platform === 'darwin') menu.push({role: 'appMenu'});
  menu.push({label: '工作台', submenu: [
    {label: '回到产品总览', click: () => {
      if (!workspace) { showConnection(); return; }
      const home = connectedMode === 'sample' ? SAMPLE_ADDRESS : settings.address + '/';
      workspace.loadURL(home + '#overview').catch(() => { setStatus('工作台连接已中断。', true); showConnection(); });
      focus(workspace);
    }},
    {label: '连接设置…', accelerator: 'CmdOrCtrl+,', click: showConnection},
    {label: '创建桌面图标', click: async () => {
      try {
        await createShortcut(app, shell);
        await dialog.showMessageBox({message: '桌面图标已就绪。'});
      } catch (error) {
        await dialog.showMessageBox({type: 'info', message: error.code === 'EEXIST' ? '桌面已有同名图标。' : '无法创建桌面图标。', detail: error.code === 'EEXIST' ? '' : error.message});
      }
    }},
    {type: 'separator'}, {role: 'quit', label: '退出'},
  ]});
  menu.push({label: '编辑', submenu: [
    {role: 'undo', label: '撤销'}, {role: 'redo', label: '重做'}, {type: 'separator'},
    {role: 'cut', label: '剪切'}, {role: 'copy', label: '复制'}, {role: 'paste', label: '粘贴'}, {role: 'selectAll', label: '全选'},
  ]}, {label: '视图', submenu: [
    {role: 'reload', label: '刷新'}, {role: 'resetZoom', label: '实际大小'}, {role: 'zoomIn', label: '放大'},
    {role: 'zoomOut', label: '缩小'}, {role: 'togglefullscreen', label: '全屏'},
  ]}, {label: '窗口', submenu: [{role: 'minimize', label: '最小化'}, {role: 'close', label: '关闭窗口'}]});
  Menu.setApplicationMenu(Menu.buildFromTemplate(menu));
}

async function firstShortcut() {
  if (!app.isPackaged || process.platform === 'win32') return; // NSIS installs the Windows shortcut.
  const marker = path.join(dataDir(), 'desktop-icon-created');
  try {
    await fs.access(marker);
  } catch {
    try {
      await createShortcut(app, shell);
      await fs.writeFile(marker, '1', {mode: 0o600});
    } catch { /* The system may deny Desktop access. The application menu allows a manual retry. */ }
  }
}

async function start() {
  settings = await readSettings(dataDir());
  live = session.fromPartition('persist:homa-workspace');
  sample = session.fromPartition('persist:homa-sample');
  references = session.fromPartition('homa-reference');
  for (const ses of [live, sample, references]) {
    ses.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    ses.setPermissionCheckHandler(() => false);
    ses.on('will-download', (_event, item) => item.setSaveDialogOptions({title: '保存文件'}));
  }
  const assetRoot = app.isPackaged ? path.join(process.resourcesPath, 'workspace') : path.join(__dirname, '../dist');
  sample.protocol.handle('homa', req => sampleResource(assetRoot, req));
  installMenu();
  checkedHandler('connection:read', connectionState);
  checkedHandler('connection:connect', address => connect('server', address));
  checkedHandler('connection:sample', () => connect('sample'));
  checkedHandler('connection:resume', () => connect('resume'));
  const timer = setTimeout(showConnection, 850);
  try {
    await connect(settings.mode, settings.address, true);
  } finally {
    clearTimeout(timer);
  }
  await firstShortcut();
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => focus(connection || workspace));
  app.on('activate', () => {
    if (workspace || connection) focus(connection || workspace);
    else if (settings && !busy) void connect(settings.mode, settings.address, true);
  });
  app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit(); });
  app.whenReady().then(start).catch(() => {
    dialog.showErrorBox(NAME, '桌面应用初始化失败，请检查安装文件和本机用户数据目录。');
    app.quit();
  });
}
