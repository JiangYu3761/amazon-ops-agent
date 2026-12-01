/* Exercise real Electron windows. All page responses and user data stay on this test machine. */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const {setTimeout: delay} = require('node:timers/promises');
const {_electron} = require('playwright-core');
const {saveSettings, sampleResource} = require('../workspace.cjs');

async function run() {
  const root = path.resolve(__dirname, '..');
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'homa-window-test-'));
  let backend = false, data, application, cookieSent = false;
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost');
    if (req.headers.cookie?.includes('homa_test=present')) cookieSent = true;
    if (url.pathname === '/api/system/version' || url.pathname === '/api/workspace') {
      res.writeHead(backend ? 200 : 503, {'Content-Type': 'application/json'});
      res.end(JSON.stringify(url.pathname.endsWith('/version') ? {repository:'JiangYu3761/amazon-ops-agent'} : data));
    } else if (url.pathname === '/reference') {
      res.setHeader('Content-Type', 'text/html');
      res.end('<h1>Local attachment</h1>');
    } else {
      const page = await sampleResource(path.resolve(root, '../dist'), {method: req.method, url: 'homa://sample' + url.pathname});
      const headers = Object.fromEntries(page.headers);
      if (url.pathname === '/') headers['Set-Cookie'] = 'homa_test=present; Path=/; Max-Age=600; HttpOnly';
      res.writeHead(page.status, headers);
      res.end(Buffer.from(await page.arrayBuffer()));
    }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = 'http://127.0.0.1:' + server.address().port;

  async function launch() {
    const args = ['--user-data-dir=' + profile];
    if (!process.env.HOMA_TEST_BINARY) args.push(root);
    if (process.env.HOMA_TEST_NO_SANDBOX === '1') args.unshift('--no-sandbox');
    return _electron.launch({executablePath: process.env.HOMA_TEST_BINARY || require('electron'), args, timeout: 35000});
  }

  async function windowAt(fragment) {
    const until = Date.now() + 15000;
    while (Date.now() < until) {
      const page = application.windows().find(window => window.url().includes(fragment));
      if (page) return page;
      await delay(100);
    }
    throw new Error('Missing window ' + fragment + ': ' + application.windows().map(w => w.url()).join(', '));
  }

  try {
    await saveSettings(profile, {address, mode:'server'});
    application = await launch();
    const settings = await windowAt('/connection/index.html');
    await settings.locator('#sample').click();
    const sample = await windowAt('homa://sample/');
    const navigation = sample.locator('#navigation [data-view]');
    await navigation.first().waitFor();
    const views = await navigation.evaluateAll(links => links.map(link => link.dataset.view));
    for (const view of ['salesmonitor','ads','inventory','workflow','process','ranking','agent']) assert.ok(views.includes(view));
    for (const view of views) {
      await sample.locator('#navigation [data-view="' + view + '"]').click();
      await sample.locator('#navigation .active[data-view="' + view + '"]').waitFor();
    }
    assert.equal(await sample.evaluate(() => typeof window.homaConnection), 'undefined');
    assert.equal(await sample.evaluate(() => typeof window.require), 'undefined');
    data = await sample.evaluate(() => ws);
    await sample.locator('#navigation [data-view="deliverables"]').click();
    const csvPath = path.join(profile, 'export.csv');
    await application.evaluate(({session}, target) => {
      session.fromPartition('persist:homa-sample').once('will-download', (_event, item) => item.setSavePath(target));
    }, csvPath);
    await sample.locator('[data-action="export-deliverables"]').click();
    let csv = '';
    for (let i = 0; i < 50 && !csv; i++) {
      await delay(100);
      csv = await fs.readFile(csvPath, 'utf8').catch(() => '');
    }
    assert.match(csv, /文件|分类/);
    const sampleWindows = application.windows().length;
    await sample.evaluate(url => window.open(url + '/reference', '_blank', 'noopener'), address);
    const reference = await windowAt('/reference');
    assert.equal(await reference.locator('h1').innerText(), 'Local attachment');
    assert.equal(await reference.evaluate(() => typeof window.homaConnection), 'undefined');
    await reference.close();
    await sample.evaluate(() => window.open('file:///forbidden.txt', '_blank'));
    await delay(200);
    assert.equal(application.windows().length, sampleWindows);
    backend = true;
    await application.evaluate(({Menu}) => {
      const workbench = Menu.getApplicationMenu().items.find(item => item.label === '工作台');
      workbench.submenu.items.find(item => item.label === '连接设置…').click();
    });
    const connect = await windowAt('/connection/index.html');
    await connect.locator('#address').fill(address);
    await connect.locator('#connect').click();
    const live = await windowAt(address + '/');
    await live.locator('#navigation [data-view="salesmonitor"]').waitFor();
    assert.equal(await live.evaluate(() => mode), 'server');
    assert.equal(await live.evaluate(() => typeof window.homaConnection), 'undefined');
    await application.close();
    application = null;
    cookieSent = false;
    application = await launch();
    const restored = await windowAt(address + '/');
    await restored.locator('#navigation [data-view="overview"]').waitFor();
    assert.ok(cookieSent, 'expected the saved session on relaunch');
    assert.equal(await restored.evaluate(() => mode), 'server');
    console.log('Desktop smoke passed: %d modules, in-app documents, offline recovery, server access and persisted login.', views.length);
  } finally {
    if (application) await application.close();
    await new Promise(resolve => server.close(resolve));
    await fs.rm(profile, {recursive:true, force:true, maxRetries:5, retryDelay:200});
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
