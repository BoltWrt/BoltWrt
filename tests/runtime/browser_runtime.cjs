// Functional browser/RPC checks against a running disposable candidate VM.
// Credentials, screenshots and intercepted replies remain in private evidence.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const tls = require('node:tls');
const crypto = require('node:crypto');
const puppeteer = require('puppeteer-core');
const hash = bytes => crypto.createHash('sha256').update(bytes).digest('hex');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const base = 'https://127.0.0.1:8444';
const unable = /Unable to query service status|无法查询服务状态|無法查詢服務狀態/;
const stopped = /NOT RUNNING|未运行|未運行/;
const running = text => !unable.test(text) && !stopped.test(text) && /RUNNING|运行中|運行中/.test(text);
const forwardingError = /Dnsmasq Forwarded To Smartdns Failure|重定向.*SmartDNS.*失败/;

async function certificate(expected) {
  return new Promise((resolve, reject) => {
    // Inspect the local endpoint and require the exact leaf already captured
    // through the guest's authenticated SSH channel; no host trust is changed.
    const socket = tls.connect({host: '127.0.0.1', port: 8444, rejectUnauthorized: false}, () => {
      try {
        const raw = socket.getPeerCertificate(true).raw;
        assert.equal(hash(raw), expected, 'guest HTTPS certificate changed');
        const spki = new crypto.X509Certificate(raw).publicKey.export({type: 'spki', format: 'der'});
        resolve(crypto.createHash('sha256').update(spki).digest('base64'));
      } catch (error) { reject(error); }
      finally { socket.end(); }
    });
    socket.setTimeout(10000, () => socket.destroy(new Error('guest HTTPS inspection timed out')));
    socket.on('error', reject);
  });
}

function calls(request) {
  if (!request.postData) return [];
  let body;
  try { body = JSON.parse(request.postData); } catch { return []; }
  return (Array.isArray(body) ? body : [body]).filter(call => call && call.method === 'call' && Array.isArray(call.params));
}
function target(call, kind) {
  return kind === 'service'
    ? call.params[1] === 'service' && call.params[2] === 'list' && call.params[3]?.name === 'smartdns'
    : call.params[1] === 'uci' && call.params[2] === 'get' && call.params[3]?.config === 'dhcp';
}

// Run in the real page. Delay entry into the real DHCP loader, so service RPC
// responses can complete even when LuCI would normally batch both requests.
// No DHCP value is replaced: releasing the gate calls the original loader.
async function installDhcpGate() {
  const uci = await L.require('uci');
  if (window.__bwaDhcpGate) throw new Error('DHCP delay gate already installed');
  const original = uci.load;
  let release;
  const wait = new Promise(resolve => { release = resolve; });
  const state = {armed_at_ms: Date.now(), released_at_ms: null, pending: 0, events: []};
  const wrapped = function(...configs) {
    if (!configs.includes('dhcp')) return original.apply(this, configs);
    const event = {triggered_at_ms: Date.now(), dispatched_at_ms: null, completed_at_ms: null};
    state.events.push(event); state.pending++;
    return wait.then(() => {
      event.dispatched_at_ms = Date.now();
      return original.apply(this, configs);
    }).then(value => {
      event.completed_at_ms = Date.now();
      event.servers = uci.get_first('dhcp', 'dnsmasq', 'server');
      state.pending--; return value;
    }, error => {
      event.completed_at_ms = Date.now(); event.error = String(error);
      state.pending--; throw error;
    });
  };
  state.snapshot = () => ({armed_at_ms: state.armed_at_ms, released_at_ms: state.released_at_ms,
    pending: state.pending, loader_restored: uci.load === original,
    events: state.events.map(event => ({...event}))});
  state.restore = () => {
    if (uci.load === wrapped) uci.load = original;
    if (state.released_at_ms === null) { state.released_at_ms = Date.now(); release(); }
    return state.snapshot();
  };
  uci.load = wrapped;
  window.__bwaDhcpGate = state;
  document.querySelector('#service_status').innerText = 'AWAITING_CURRENT_DHCP_SNAPSHOT';
  return state.snapshot();
}

async function main() {
  const [input, output] = process.argv.slice(2);
  assert(input && output, 'provide browser-input.json and a new private output directory');
  assert.notEqual(process.getuid?.(), 0, 'run Chromium as a non-root task user');
  process.umask(0o077);
  await fs.mkdir(output, {mode: 0o700});
  const inputBytes = await fs.readFile(input);
  const config = JSON.parse(inputBytes);
  const credentials = JSON.parse(await fs.readFile(path.join(config.case, 'credentials.json')));
  const result = {status: 'running', input_sha256: hash(inputBytes), certificate_sha256: config.certificate_sha256,
    runner_sha256: hash(await fs.readFile(__filename)), node: process.version,
    puppeteer: require('puppeteer-core/package.json').version,
    scope: 'actual SmartDNS page, RPC response failures/delay, actual service changes and DNS queries',
    checks: [], rpc: [], page_errors: [], interception_errors: []};
  let phase = 'certificate';
  let browser, profile, client, page;
  let failure = null;
  let serviceReplies = 0;
  const deliveredServices = [];
  const backupReplies = [];
  const save = () => fs.writeFile(path.join(output, 'result.json'), JSON.stringify(result, null, 2) + '\n');
  const statusText = () => page.$eval('#service_status', element => element.innerText.trim());
  const check = async (name, details = {}) => {
    result.checks.push({name, status: 'passed', ...details}); await save();
    console.log('browser: ' + name + ' passed');
  };
  async function statusWhen(predicate, timeout = 60000) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      const text = await statusText();
      if (predicate(text)) return text;
      await sleep(100);
    }
    throw new Error('SmartDNS status did not reach expected state: ' + await statusText());
  }
  async function exec(file, args) {
    const value = await page.evaluate(async (file, args) => {
      const module = await L.require('fs');
      const reply = await module.exec(file, args);
      return {code: reply.code, stdout: reply.stdout, stderr: reply.stderr};
    }, file, args);
    assert.equal(value.code, 0, 'actual guest command failed: ' + file);
    return value;
  }
  try {
    const spki = await certificate(config.certificate_sha256);
    profile = await fs.mkdtemp(path.join(os.tmpdir(), 'bwa-browser-'));
    browser = await puppeteer.launch({executablePath: process.env.CHROMIUM || '/usr/bin/chromium',
      headless: true, userDataDir: profile, acceptInsecureCerts: false,
      args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-background-networking', '--no-first-run',
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
        '--ignore-certificate-errors-spki-list=' + spki]});
    result.chromium = await browser.version();
    page = await browser.newPage();
    page.setDefaultTimeout(60000);
    page.on('pageerror', error => result.page_errors.push({phase, error: String(error)}));
    page.on('requestfinished', async request => {
      const service = calls({postData: request.postData()}).filter(call => target(call, 'service'));
      if (!service.length) return;
      try {
        const response = request.response();
        assert(response && response.status() === 200);
        const body = await response.json();
        const ids = new Set(service.map(call => call.id));
        const replies = (Array.isArray(body) ? body : [body]).filter(reply => ids.has(reply.id));
        assert.equal(replies.length, ids.size, 'finished response omitted a requested service reply');
        deliveredServices.push({phase, at_ms: Date.now(), ids: [...ids], replies});
      } catch (error) { result.interception_errors.push({phase, error: String(error)}); }
    });
    page.on('response', async response => {
      if (response.url() === base + '/cgi-bin/luci/admin/services/passwall2/restore_backup') {
        try { backupReplies.push({status: response.status(), result: await response.json()}); }
        catch (error) { result.interception_errors.push({phase, error: String(error)}); }
      }
      if (response.url().startsWith(base + '/luci-static/resources/view/smartdns/smartdns.js')) {
        try {
          assert.equal(response.status(), 200);
          const bytes = await response.buffer();
          result.served_smartdns_js_sha256 = hash(bytes);
          assert.equal(hash(bytes), config.served_js_sha256, 'served SmartDNS JavaScript differs from the guest file');
        } catch (error) { result.interception_errors.push({phase, error: String(error)}); }
      }
    });
    client = await page.createCDPSession();
    // Errors are inserted into the individual JSON-RPC reply after the real
    // server answered. Other replies in a batch stay intact. This distinguishes
    // a failed service lookup from a failed DHCP UCI lookup.
    client.on('Fetch.requestPaused', async event => {
      try {
        const rpc = calls(event.request);
        const service = rpc.filter(call => target(call, 'service'));
        const dhcp = rpc.filter(call => target(call, 'dhcp'));
        let observation;
        if (rpc.length && (service.length || dhcp.length)) {
          observation = {phase, service: service.length, dhcp: dhcp.length,
            service_ids: service.map(call => call.id), injected_error: failure,
            at_ms: Date.now(), continued_at_ms: null};
          result.rpc.push(observation);
        }
        const selected = failure && rpc.filter(call => target(call, failure));
        if (selected && selected.length && event.responseStatusCode === 200) {
          const encoded = await client.send('Fetch.getResponseBody', {requestId: event.requestId});
          const raw = Buffer.from(encoded.body, encoded.base64Encoded ? 'base64' : 'utf8');
          const body = JSON.parse(raw.toString());
          const ids = new Set(selected.map(call => call.id));
          let changed = 0;
          const rewrite = reply => {
            if (!ids.has(reply.id)) return reply;
            changed++;
            return {jsonrpc: '2.0', id: reply.id, error: {code: -32000, message: 'Controlled ' + failure + ' lookup failure'}};
          };
          const modified = Array.isArray(body) ? body.map(rewrite) : rewrite(body);
          assert.equal(changed, ids.size, 'could not isolate the intended RPC reply');
          await client.send('Fetch.fulfillRequest', {requestId: event.requestId, responseCode: 200,
            responseHeaders: [{name: 'Content-Type', value: 'application/json'}],
            body: Buffer.from(JSON.stringify(modified)).toString('base64')});
        } else {
          await client.send('Fetch.continueRequest', {requestId: event.requestId});
        }
        if (observation) observation.continued_at_ms = Date.now();
        if (service.length) serviceReplies++;
      } catch (error) {
        result.interception_errors.push({phase, error: String(error)});
        await client.send('Fetch.continueRequest', {requestId: event.requestId}).catch(() => {});
      }
    });
    await client.send('Fetch.enable', {patterns: [{urlPattern: base + '/*', requestStage: 'Response'}]});
    phase = 'login';
    await page.goto(base + '/cgi-bin/luci/', {waitUntil: 'domcontentloaded'});
    await page.waitForSelector('[name="luci_password"]');
    await page.$eval('[name="luci_username"]', (element, value) => { element.value = value; }, credentials.username);
    await page.type('[name="luci_password"]', credentials.password);
    await Promise.all([page.waitForNavigation({waitUntil: 'domcontentloaded'}), page.click('input[type="submit"],button[type="submit"]')]);
    assert.equal(await page.$('[name="luci_password"]'), null, 'actual browser root login failed');
    phase = 'backup-browser-export-upload';
    await page.goto(base + '/cgi-bin/luci/admin/services/passwall2/settings', {waitUntil: 'domcontentloaded'});
    await page.waitForSelector('#upload-btn');
    const downloadPath = path.join(output, 'downloads');
    await fs.mkdir(downloadPath, {mode: 0o700});
    await client.send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath});
    const dialogs = [];
    page.on('dialog', async dialog => { dialogs.push({phase, message: dialog.message()}); await dialog.dismiss(); });
    await page.click('[onclick="dl_backup()"]');
    const downloadDeadline = Date.now() + 60000;
    let downloaded;
    while (Date.now() < downloadDeadline) {
      const names = (await fs.readdir(downloadPath)).filter(name => name.endsWith('.tar.gz'));
      if (names.length === 1) { downloaded = path.join(downloadPath, names[0]); break; }
      await sleep(100);
    }
    assert(downloaded && dialogs.length === 0, 'actual backup download button did not produce a file');
    const downloadBytes = await fs.readFile(downloaded);
    assert(downloadBytes[0] === 0x1f && downloadBytes[1] === 0x8b, 'downloaded backup is not gzip');
    result.backup_download = {path: downloaded, bytes: downloadBytes.length, sha256: hash(downloadBytes)};
    await page.click('[onclick="show_upload_win()"]');
    const fileInput = await page.$('#ulfile');
    await fileInput.uploadFile(config.backup_upload_fixture);
    await Promise.all([page.waitForNavigation({waitUntil: 'domcontentloaded'}), page.click('#upload-btn')]);
    const uploaded = await fs.readFile(config.backup_upload_fixture);
    const repliesDeadline = Date.now() + 10000;
    while (backupReplies.length < Math.ceil(uploaded.length / 65536) && Date.now() < repliesDeadline) await sleep(50);
    assert.equal(backupReplies.length, Math.ceil(uploaded.length / 65536), 'real frontend did not use 64 KiB upload requests');
    let uploadId;
    for (const [index, reply] of backupReplies.entries()) {
      assert.equal(reply.status, 200); assert.equal(reply.result.status, 'success');
      assert.match(reply.result.upload_id, /^[a-f0-9]{32}$/);
      if (uploadId) assert.equal(reply.result.upload_id, uploadId);
      uploadId = reply.result.upload_id;
      const final = index + 1 === backupReplies.length;
      assert.equal(reply.result.complete, final);
      if (!final) assert.equal(reply.result.next_chunk, index + 1);
      else assert.equal(reply.result.resume_client, false, 'frontend restore revived a manually stopped client');
    }
    assert.equal(dialogs.length, 0, 'actual backup frontend reported an error');
    result.backup_upload = {bytes: uploaded.length, sha256: hash(uploaded), replies: backupReplies};
    await check('actual-backup-browser-download-and-64k-multipart-restore');
    phase = 'smartdns-running';
    const response = await page.goto(base + '/cgi-bin/luci/admin/services/smartdns', {waitUntil: 'domcontentloaded'});
    assert.equal(response.status(), 200);
    await page.waitForSelector('#service_status');
    await statusWhen(text => running(text) && !forwardingError.test(text));
    await exec('/usr/bin/lua', ['/tmp/advanced-state.lua', 'dns', '6053']);
    await exec('/usr/bin/lua', ['/tmp/advanced-state.lua', 'dns', '53']);
    await page.screenshot({path: path.join(output, 'smartdns-running.png'), fullPage: true});
    await check('smartdns-real-running-forwarding-and-dns');
    for (const kind of ['service', 'dhcp']) {
      phase = kind + '-rpc-error'; failure = kind;
      const text = await statusWhen(text => unable.test(text));
      assert(!stopped.test(text), 'query failure was presented as stopped service');
      await check(kind + '-query-failure-distinct-from-stopped', {text});
      failure = null; phase = kind + '-rpc-recovery';
      await statusWhen(text => running(text) && !forwardingError.test(text));
      await check(kind + '-query-polling-recovers');
    }
    phase = 'dhcp-current-snapshot-delay';
    const original = await exec('/sbin/uci', ['-q', 'get', 'dhcp.@dnsmasq[0].server']);
    assert(original.stdout.includes('127.0.0.1#6053'), 'real dnsmasq is not forwarding to SmartDNS');
    // Finish the previous polling round before arming the next one. Blocking
    // the real loader keeps DHCP out of the service request's HTTP batch.
    await page.waitForNetworkIdle({idleTime: 300, timeout: 30000});
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const beforeReplies = serviceReplies;
    const beforeDelivered = deliveredServices.length;
    await page.evaluate(installDhcpGate);
    await exec('/sbin/uci', ['set', 'dhcp.@dnsmasq[0].server=127.0.0.1#20153']);
    await exec('/sbin/uci', ['commit', 'dhcp']);
    const deadline = Date.now() + 30000;
    let heldState, delivered, continued;
    while (Date.now() < deadline) {
      heldState = await page.evaluate(() => window.__bwaDhcpGate.snapshot());
      const triggered = heldState.events[0]?.triggered_at_ms;
      delivered = deliveredServices.slice(beforeDelivered).find(item => triggered && item.phase === phase && item.at_ms >= triggered
        && item.replies.every(reply => !reply.error && reply.result?.[0] === 0
          && reply.result[1]?.smartdns?.instances?.smartdns?.running === true));
      continued = delivered && result.rpc.find(item => item.phase === phase && item.continued_at_ms !== null
        && item.service_ids.some(id => delivered.ids.includes(id)) && item.dhcp === 0);
      if (heldState.pending > 0 && serviceReplies > beforeReplies && delivered && continued) break;
      await sleep(50);
    }
    assert(heldState.pending > 0 && delivered && continued,
      'real service response did not finish independently while the DHCP loader was pending');
    assert(heldState.events.every(event => event.dispatched_at_ms === null && event.completed_at_ms === null));
    assert(!result.rpc.some(item => item.at_ms >= heldState.armed_at_ms && item.dhcp > 0),
      'DHCP request entered the service HTTP batch before the delay was released');
    // requestfinished and parsed real service data establish delivery. Give
    // its promise callbacks and paint a chance to reveal an early render.
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await sleep(700);
    assert.equal(await statusText(), 'AWAITING_CURRENT_DHCP_SNAPSHOT', 'page rendered before the current DHCP snapshot finished');
    result.dhcp_delay = {held: heldState, delivered_service: delivered, continued_service_rpc: continued};
    await page.evaluate(() => window.__bwaDhcpGate.restore());
    await statusWhen(text => running(text) && forwardingError.test(text));
    await page.waitForFunction(() => window.__bwaDhcpGate.pending === 0, {timeout: 30000});
    result.dhcp_delay.completed = await page.evaluate(() => window.__bwaDhcpGate.snapshot());
    const completed = result.dhcp_delay.completed;
    assert.equal(completed.loader_restored, true, 'original DHCP loader was not restored');
    assert(completed.events.every(event => event.dispatched_at_ms >= completed.released_at_ms
      && event.completed_at_ms >= event.dispatched_at_ms && !event.error));
    assert(completed.events.some(event => (Array.isArray(event.servers) ? event.servers : [event.servers]).includes('127.0.0.1#20153')),
      'released native DHCP load did not return the current real UCI state');
    // Preserve the original list, including user-owned domain upstreams.
    await exec('/sbin/uci', ['delete', 'dhcp.@dnsmasq[0].server']);
    for (const value of original.stdout.trim().split(/\s+/)) await exec('/sbin/uci', ['add_list', 'dhcp.@dnsmasq[0].server=' + value]);
    await exec('/sbin/uci', ['commit', 'dhcp']);
    await exec('/etc/init.d/dnsmasq', ['reload']);
    await statusWhen(text => running(text) && !forwardingError.test(text));
    await exec('/usr/bin/lua', ['/tmp/advanced-state.lua', 'dns', '53']);
    await check('awaited-current-dhcp-snapshot-and-recovered-real-forwarding');
    phase = 'actual-service-stop';
    await exec('/etc/init.d/smartdns', ['stop']);
    await statusWhen(text => stopped.test(text) && !unable.test(text));
    await check('actual-smartdns-stop-is-not-query-failure');
    phase = 'actual-service-start';
    await exec('/etc/init.d/smartdns', ['start']);
    await statusWhen(text => running(text) && !forwardingError.test(text));
    await exec('/usr/bin/lua', ['/tmp/advanced-state.lua', 'dns', '6053']);
    await exec('/usr/bin/lua', ['/tmp/advanced-state.lua', 'dns', '53']);
    await check('actual-smartdns-restart-and-dns');
    phase = 'passwall-and-dnsmasq-coordination';
    await exec('/etc/init.d/passwall2', ['start']);
    await exec('/usr/bin/lua', ['/tmp/advanced-state.lua', 'dns', '53']);
    await exec('/etc/init.d/dnsmasq', ['reload']);
    await statusWhen(text => running(text) && !forwardingError.test(text));
    await exec('/etc/init.d/passwall2', ['stop']);
    await statusWhen(text => running(text) && !forwardingError.test(text));
    const finalServers = await exec('/sbin/uci', ['-q', 'get', 'dhcp.@dnsmasq[0].server']);
    assert(finalServers.stdout.includes('127.0.0.1#6053'));
    await exec('/usr/bin/lua', ['/tmp/advanced-state.lua', 'dns', '53']);
    await check('actual-passwall-start-stop-dnsmasq-reload-coordination', {dnsmasq_servers: finalServers.stdout.trim()});
    assert.equal(result.served_smartdns_js_sha256, config.served_js_sha256, 'installed JS was not served to the browser');
    assert.equal(result.page_errors.length, 0, 'uncaught page JavaScript errors');
    assert.equal(result.interception_errors.length, 0, 'browser interception or served asset check failed');
    result.status = 'passed';
  } catch (error) {
    result.status = 'failed'; result.phase = phase; result.error = String(error);
    process.exitCode = 1;
    if (page) await page.screenshot({path: path.join(output, 'first-failure.png'), fullPage: true}).catch(() => {});
    console.error('SmartDNS browser failed at ' + phase + ': ' + error.name);
  } finally {
    failure = null;
    if (page) {
      try {
        result.dhcp_delay_cleanup = await page.evaluate(() => {
          if (!window.__bwaDhcpGate) return null;
          const state = window.__bwaDhcpGate.restore(); delete window.__bwaDhcpGate; return state;
        });
        if (result.dhcp_delay_cleanup) assert.equal(result.dhcp_delay_cleanup.loader_restored, true);
      } catch (error) {
        result.status = 'failed'; result.cleanup_error = String(error); process.exitCode = 1;
      }
    }
    if (client) await client.send('Fetch.disable').catch(() => {});
    if (browser) await browser.close();
    if (profile) await fs.rm(profile, {recursive: true, force: true});
    await save();
  }
}
main().catch(error => { console.error('Browser setup failed: ' + error.name); process.exitCode = 1; });
