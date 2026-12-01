const {execFile} = require('node:child_process');
const fs = require('node:fs/promises');
const path = require('node:path');
const {promisify} = require('node:util');

async function resumeProject(directory) {
  try {
    await Promise.all(['docker-compose.yml', 'backend/app/main.py', 'frontend/index.html']
      .map(name => fs.access(path.join(directory, name))));
  } catch {
    throw new Error('请选择已部署 HOMA 的项目根目录，其中应有 docker-compose.yml。');
  }
  let binary = 'docker';
  const candidates = process.platform === 'darwin'
    ? ['/usr/local/bin/docker', '/opt/homebrew/bin/docker', '/Applications/Docker.app/Contents/Resources/bin/docker']
    : process.platform === 'win32'
      ? [path.join(process.env.ProgramFiles || 'C:\\Program Files', 'Docker/Docker/resources/bin/docker.exe')] : [];
  for (const candidate of candidates) {
    try { await fs.access(candidate); binary = candidate; break; } catch { /* Try PATH next. */ }
  }
  try {
    // Only resume containers of this existing deployment. Never build, migrate, or replace a volume on launch.
    await promisify(execFile)(binary, ['compose', 'start'], {
      cwd: directory, windowsHide: true, timeout: 45000, env: {...process.env, PWD: directory},
    });
  } catch {
    throw new Error('本机服务未能启动。请确认 Docker 正在运行，并且该目录已部署过工作台。');
  }
}

module.exports = {resumeProject};
