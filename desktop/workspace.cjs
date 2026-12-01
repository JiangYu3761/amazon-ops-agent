const fs = require('node:fs/promises');
const path = require('node:path');

const DEFAULT_ADDRESS = 'http://localhost:8080';
const SAMPLE_ADDRESS = 'homa://sample/';
const REPOSITORY = 'JiangYu3761/amazon-ops-agent';

function serverAddress(value) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw new Error('请输入完整的工作台地址，例如 https://ops.example.com。');
  }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password ||
      url.pathname !== '/' || url.search || url.hash) {
    throw new Error('请输入以 http 或 https 开头的工作台根地址。账号密码请在工作台内登录。');
  }
  return url.origin;
}

function allowedPage(value, allowSample = false) {
  try {
    const url = new URL(value);
    if (url.username || url.password) return false;
    return ['http:', 'https:'].includes(url.protocol) ||
      (allowSample && url.protocol === 'homa:' && url.host === 'sample');
  } catch {
    return false;
  }
}

async function readSettings(directory) {
  try {
    const data = JSON.parse(await fs.readFile(path.join(directory, 'workspace.json'), 'utf8'));
    const address = serverAddress(data.address);
    return {
      address,
      mode: data.mode === 'sample' ? 'sample' : 'server',
      localProject: address === DEFAULT_ADDRESS && typeof data.localProject === 'string' &&
        path.isAbsolute(data.localProject) ? data.localProject : null,
    };
  } catch {
    return {address: DEFAULT_ADDRESS, mode: 'server', localProject: null};
  }
}

async function saveSettings(directory, settings) {
  await fs.mkdir(directory, {recursive: true});
  const destination = path.join(directory, 'workspace.json');
  const tmp = destination + '.tmp';
  await fs.writeFile(tmp, JSON.stringify(settings), {mode: 0o600});
  await fs.rename(tmp, destination);
}

async function verifyServer(fetchUrl, address, allowGateway = true) {
  let result;
  try {
    result = await fetchUrl(address + '/api/system/version', {
      cache: 'no-store', redirect: 'manual', signal: AbortSignal.timeout(4500),
    });
  } catch {
    throw new Error('连接失败。请检查工作台地址、网络和部署服务。');
  }
  // An authenticated team gateway can require interactive sign-in inside the app.
  if (allowGateway && ([401, 403].includes(result.status) || [301, 302, 303, 307, 308].includes(result.status))) return;
  if (!result.ok || !(result.headers.get('content-type') || '').includes('application/json')) {
    throw new Error('此地址没有返回 HOMA 服务信息，请检查工作台是否已启动。');
  }
  const version = await result.json().catch(() => null);
  if (version?.repository !== REPOSITORY) throw new Error('此地址没有可识别的 HOMA 运营工作台。');
}

const mime = {'.html':'text/html', '.js':'text/javascript', '.css':'text/css', '.json':'application/json',
  '.md':'text/plain', '.csv':'text/csv', '.png':'image/png', '.svg':'image/svg+xml', '.woff2':'font/woff2'};

async function sampleResource(root, request) {
  const url = new URL(request.url);
  if (url.host !== 'sample' || !['GET', 'HEAD'].includes(request.method)) return new Response(null, {status: 404});
  let pathname;
  try {
    pathname = decodeURIComponent(url.pathname);
  } catch {
    return new Response(null, {status: 400});
  }
  if (pathname === '/api' || pathname.startsWith('/api/')) {
    return Response.json({detail: '示例空间'}, {status: 404});
  }
  if (pathname.includes('\\') || pathname.includes('\0') || pathname.split('/').includes('..')) {
    return new Response(null, {status: 404});
  }
  const file = path.resolve(root, '.' + (pathname === '/' ? '/index.html' : pathname));
  const relative = path.relative(root, file);
  const type = mime[path.extname(file)];
  if (!type || relative.startsWith('..' + path.sep) || path.isAbsolute(relative)) return new Response(null, {status: 404});
  try {
    const body = await fs.readFile(file);
    return new Response(request.method === 'HEAD' ? null : body, {
      headers: {'Content-Type': type + (type.startsWith('text/') ? '; charset=utf-8' : '')},
    });
  } catch {
    return new Response(null, {status: 404});
  }
}

module.exports = {DEFAULT_ADDRESS, SAMPLE_ADDRESS, allowedPage, serverAddress, readSettings, saveSettings, verifyServer, sampleResource};
