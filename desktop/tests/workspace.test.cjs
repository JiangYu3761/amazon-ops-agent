const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {DEFAULT_ADDRESS, serverAddress, allowedPage, readSettings, saveSettings, verifyServer, sampleResource} = require('../workspace.cjs');

test('only explicit Web service origins are saved; sample and local files cannot be remote connections', () => {
  assert.equal(serverAddress('https://Team.Example.com:8443/'), 'https://team.example.com:8443');
  assert.equal(serverAddress(DEFAULT_ADDRESS), DEFAULT_ADDRESS);
  for (const address of ['file:///etc/passwd', 'homa://sample', 'https://u:p@example.com/', 'https://example.com/?token=x', 'https://ops.example/app', 'localhost:8080']) {
    assert.throws(() => serverAddress(address));
  }
  assert.equal(allowedPage('homa://sample/doc', true), true);
  assert.equal(allowedPage('homa://sample/doc'), false);
  for (const url of ['file:///x', 'mailto:foo@local', 'javascript:alert(1)', 'homa://settings/', 'https://u:p@example.com/']) {
    assert.equal(allowedPage(url, true), false);
  }
});

test('retains an explicit sample selection and discards stale local paths for a team deployment', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'homa-desktop-'));
  t.after(() => fs.rm(dir, {recursive: true, force: true}));
  assert.deepEqual(await readSettings(dir), {address: DEFAULT_ADDRESS, mode: 'server', localProject: null});
  await saveSettings(dir, {address: 'https://team.example', mode: 'sample', localProject: dir});
  assert.deepEqual(await readSettings(dir), {address: 'https://team.example', mode: 'sample', localProject: null});
  await fs.writeFile(path.join(dir, 'workspace.json'), '{');
  assert.equal((await readSettings(dir)).address, DEFAULT_ADDRESS);
});

test('distinguishes an installed HOMA API, an interactive login, and an unrelated local page', async () => {
  await verifyServer(async url => {
    assert.equal(url, DEFAULT_ADDRESS + '/api/system/version');
    return Response.json({repository: 'JiangYu3761/amazon-ops-agent'});
  }, DEFAULT_ADDRESS);
  await verifyServer(async () => new Response(null, {status: 401}), 'https://team.example');
  await assert.rejects(verifyServer(async () => new Response(null, {status: 403}), DEFAULT_ADDRESS, false));
  await assert.rejects(verifyServer(async () => Response.json({repository: 'other'}), DEFAULT_ADDRESS));
  await assert.rejects(verifyServer(async () => new Response('<html>'), DEFAULT_ADDRESS));
});

test('sample serves packaged UI files and explicitly returns 404 for team data and paths outside its root', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'homa-sample-'));
  t.after(() => fs.rm(dir, {recursive: true, force: true}));
  await fs.writeFile(path.join(dir, 'index.html'), 'home');
  const get = (url, method = 'GET') => sampleResource(dir, {url, method});
  assert.equal(await (await get('homa://sample/')).text(), 'home');
  assert.equal(await (await get('homa://sample/index.html', 'HEAD')).text(), '');
  for (const u of ['homa://sample/api/workspace', 'homa://sample/%2e%2e%2foutside.html', 'homa://other/index.html', 'homa://sample/missing.js']) {
    assert.equal((await get(u)).status, 404);
  }
});
