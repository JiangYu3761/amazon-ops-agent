const fs = require('node:fs/promises');
const path = require('node:path');
const {constants} = require('node:fs');

async function createShortcut(app, shell) {
  const name = 'HOMA 运营工作台';
  const desktop = app.getPath('desktop');
  const exe = app.getPath('exe');
  if (!app.isPackaged) throw new Error('请使用已安装的桌面版本创建图标。');
  if (process.platform === 'win32') {
    const link = path.join(desktop, name + '.lnk');
    try {
      const existing = await fs.lstat(link);
      if (existing && shell.readShortcutLink(link).target.toLowerCase() === exe.toLowerCase()) return;
      throw new Error('桌面已有同名文件，请先为它更名。');
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    if (!shell.writeShortcutLink(link, 'create', {target: exe, icon: exe, iconIndex: 0, appUserModelId: 'com.homa.ops.workbench'})) {
      throw new Error('无法在桌面创建快捷方式。');
    }
    return;
  }
  if (process.platform === 'darwin') {
    const bundle = path.resolve(path.dirname(exe), '../..');
    if (bundle.startsWith('/Volumes/') || bundle.includes('/AppTranslocation/')) {
      throw new Error('请先将应用拖入「应用程序」，再从那里启动。');
    }
    await fs.symlink(bundle, path.join(desktop, name + '.app'));
  } else {
    const source = '/usr/share/applications/homa-workbench.desktop';
    const target = path.join(desktop, name + '.desktop');
    await fs.copyFile(source, target, constants.COPYFILE_EXCL);
    await fs.chmod(target, 0o755);
  }
}

module.exports = {createShortcut};
