'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {
  APP_ARGS, appArgsFor, patchXhrAcceptEncoding, prepareDaemon, prepareWeb, credentials, gameConfig,
  deploymentEnv, write, exitCodeFor, stopChild, initializeAdmin, main
} = require('../mcsm/bootstrap.cjs');
const {managedService, normalizeServices, selectManagedInstances, formatStatus} = require('../mcsm/control.cjs');
const {EventEmitter} = require('node:events');
test('control reads current deployment values instead of stale container environment', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mcnet-env-'));
  const file = path.join(root, '.env');
  try {
    const originalTZ = process.env.TZ;
    process.env.TZ = 'Asia/Tokyo';
    fs.writeFileSync(file, 'TZ=\n');
    assert.equal(deploymentEnv(file).TZ, 'Asia/Tokyo');
    if (originalTZ === undefined) delete process.env.TZ; else process.env.TZ = originalTZ;
    fs.writeFileSync(file, '# comment\r\nWHITE_LIST=false\r\nRCON_PASSWORD=literal=$value\r\n');
    assert.equal(deploymentEnv(file).WHITE_LIST, 'false');
    assert.equal(deploymentEnv(file).RCON_PASSWORD, 'literal=$value');
    fs.writeFileSync(file, 'WHITE_LIST=true\n');
    assert.equal(deploymentEnv(file).WHITE_LIST, 'true');
  } finally { fs.rmSync(root, {recursive:true, force:true}); }
});
test('fresh panel creates four Java instances; upgrade preserves identities and data', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mcnet-test-'));
  try {
    const daemon = path.join(root,'daemon');
    const web = path.join(root,'web');
    const environment = { MCNET_DATA_PATH: '/srv/mcnet/data', ONLINE_MODE: 'true', RCON_PASSWORD: 'secret', VELOCITY_FORWARDING_SECRET: 'forward' };
    const config = prepareDaemon(daemon, environment);
    assert.ok(config.key.length >= 32);
    assert.equal(config.enableSoftShutdown, true);
    assert.equal(config.softShutdownSkipDocker, true);
    let files = fs.readdirSync(path.join(daemon,'InstanceConfig'));
    assert.equal(files.length,4);
    for (const file of files) {
      const c = JSON.parse(fs.readFileSync(path.join(daemon,'InstanceConfig',file)));
      assert.equal(c.type,'minecraft/java');
      assert.equal(c.eventTask.autoRestart,false);
      assert.equal(c.processType, 'docker');
      assert.equal(c.eventTask.autoStart, false);
      assert.equal(c.startCommand, '');
      assert.equal(c.stopCommand, '^C');
      assert.equal(c.docker.containerName, c.nickname);
      assert.ok(c.docker.extraVolumes.includes('/srv/mcnet/data/whitelist|/whitelist'));
      assert.equal(c.docker.workingDir, '');
    }
    const original = files[0];
    fs.renameSync(path.join(daemon,'InstanceConfig',original),path.join(daemon,'InstanceConfig','existing-id.json'));
    assert.equal(prepareDaemon(daemon, environment).key,config.key);
    assert.ok(fs.existsSync(path.join(daemon,'InstanceConfig','existing-id.json')));
    assert.equal(fs.readdirSync(path.join(daemon,'InstanceConfig')).length,4);
    process.env.MCSM_PUBLIC_URL='https://mcsm.example.com';
    prepareWeb(web,daemon);
    const file = path.join(web,'RemoteServiceConfig',fs.readdirSync(path.join(web,'RemoteServiceConfig'))[0]);
    const node = JSON.parse(fs.readFileSync(file));
    assert.equal(node.ip,'wss://mcsm.example.com');
    assert.equal(node.port,443);
    assert.equal(node.prefix,'/daemon/');
    assert.equal(node.apiKey,config.key);
    assert.deepEqual(node.remoteMappings,[]);
    delete process.env.MCSM_PUBLIC_URL;
    prepareWeb(web,daemon);
    assert.equal(JSON.parse(fs.readFileSync(file)).ip,node.ip);
  } finally {delete process.env.MCSM_PUBLIC_URL; fs.rmSync(root,{recursive:true,force:true});}
});

test('generated administrator passwords meet the panel policy', () => {
  for (let i=0;i<100;i++) {
    const p=credentials().password;
    assert.ok(p.length >= 9 && p.length <= 36);
    assert.match(p, /(?=.*[a-z])(?=.*[A-Z])(?=.*[0-9])/);
  }
});

test('migration preserves legacy instance IDs while replacing the ordinary-process adapter', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mcnet-migrate-'));
  const dir = path.join(root, 'InstanceConfig');
  fs.mkdirSync(dir);
  fs.writeFileSync(path.join(dir, 'legacy-id.json'), JSON.stringify({nickname:'mcnet-main',
    startCommand:'node /opt/mcnet/mcsm-container.cjs mcnet-main', processType:'general', note:'keep'}));
  try {
    prepareDaemon(root, {MCNET_DATA_PATH:'/srv/mcnet/data'});
    const c = JSON.parse(fs.readFileSync(path.join(dir,'legacy-id.json')));
    assert.equal(c.processType, 'docker');
    assert.equal(c.note, 'keep');
    assert.equal(fs.readdirSync(dir).length, 4);
  } finally {fs.rmSync(root,{recursive:true,force:true});}
});

test('native containers carry authentication, mounts, network aliases and player ports', () => {
  const env={MCNET_DATA_PATH:'/host_mnt/c/mcnet/data', IMAGE_PROXY:'local/proxy:fixed',
    PROXY_PORT:'25570', BEDROCK_PORT:'19135', ONLINE_MODE:'false', MAIN_XMX:'4G'};
  const proxy=gameConfig('proxy',env), main=gameConfig('main',env);
  assert.equal(proxy.docker.image,'local/proxy:fixed');
  assert.deepEqual(proxy.docker.ports,['25570:25565/tcp','19135:19132/udp']);
  assert.deepEqual(main.docker.ports,[]);
  assert.ok(main.docker.env.includes('XMX=4G'));
  assert.ok(main.docker.env.includes('ONLINE_MODE=false'));
  assert.ok(main.docker.env.includes('WHITE_LIST=false'));
  assert.ok(main.docker.extraVolumes.includes('/host_mnt/c/mcnet/data/main|/data'));
  assert.ok(main.docker.extraVolumes.includes('/host_mnt/c/mcnet/data/mirror/server|/mirror/server'));
  assert.ok(main.docker.extraVolumes.includes('/host_mnt/c/mcnet/data/mcsm/web/data/mcnet-mirror|/mcnet-mirror'));
  assert.ok(!gameConfig('mirror', env).docker.extraVolumes.some(v => v.endsWith('|/mcnet-mirror')));
  assert.deepEqual(main.docker.networkAliases,['main','mcnet-main']);
});

test('mirror API account uses existing node and instance IDs without changing administrators', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mcnet-mirror-'));
  try {
    const daemon = path.join(root, 'daemon'), web = path.join(root, 'web');
    prepareDaemon(daemon, {MCNET_DATA_PATH:'/srv/mcnet/data'});
    const instances = path.join(daemon, 'InstanceConfig');
    const mirror = fs.readdirSync(instances).find(f => JSON.parse(fs.readFileSync(path.join(instances,f))).nickname === 'mcnet-mirror');
    fs.renameSync(path.join(instances,mirror), path.join(instances,'old-mirror.json'));
    assert.equal(prepareWeb(web, daemon), false);
    const nodes = path.join(web, 'RemoteServiceConfig');
    fs.renameSync(path.join(nodes,fs.readdirSync(nodes)[0]), path.join(nodes,'existing-node.json'));
    const users = path.join(web, 'User');
    fs.mkdirSync(users);
    const admin = '{"userName":"owner","permission":10,"apiKey":"existing","open2FA":true}';
    fs.writeFileSync(path.join(users,'admin.json'), admin);
    assert.equal(prepareWeb(web, daemon), true);
    const file = path.join(web,'mcnet-mirror/connection.json');
    const connection = JSON.parse(fs.readFileSync(file));
    assert.equal(connection.uuid, 'old-mirror');
    assert.equal(connection.remote_uuid, 'existing-node');
    assert.equal(connection.url, 'http://mcnet-mcsm-web:23333');
    assert.equal(fs.statSync(file).mode & 0o777, 0o600);
    const accountFile = fs.readdirSync(users).find(f => f !== 'admin.json');
    const account = JSON.parse(fs.readFileSync(path.join(users,accountFile)));
    assert.equal(account.permission, 1);
    assert.deepEqual(account.instances,[{instanceUuid:'old-mirror',daemonId:'existing-node'}]);
    assert.equal(account.apiKey, connection.apikey);
    prepareWeb(web, daemon);
    assert.equal(JSON.parse(fs.readFileSync(file)).apikey, connection.apikey);
    assert.equal(fs.readFileSync(path.join(users,'admin.json'),'utf8'), admin);
    assert.equal(JSON.parse(fs.readFileSync(path.join(web,'SystemConfig/config.json'))).enableApiKey, true);
  } finally {fs.rmSync(root,{recursive:true,force:true});}
});

test('control strictly requires mcnet- prefix, docker processType and mcnet tag, and deduplicates services', () => {
  const mk = (nickname, id, status = 3, processType = 'docker', tag = ['mcnet']) => ({
    instanceUuid: id,
    status,
    config: { nickname, processType, tag },
    info: { cpuUsage: 1.5, memoryUsage: 256 }
  });
  const overview = [
    mk('main', 'custom-main', 0),
    mk('proxy', 'custom-proxy', 0),
    mk('mirror', 'custom-mirror', 0),
    mk('create', 'custom-create', 0),
    mk('mcnet-other', 'custom-mcnet-other', 0),
    mk('mcnet-main', 'custom-general-main', 0, 'general', ['mcnet']),
    mk('mcnet-main', 'custom-untagged-main', 0, 'docker', ['user-custom']),
    { instanceUuid: 'custom-notag-main', status: 0, config: { nickname: 'mcnet-main', processType: 'docker' }, info: { cpuUsage: 0, memoryUsage: 0 } },
    mk('mcnet-main', 'managed-main', 3),
    mk('mcnet-mirror', 'managed-mirror', 0),
    mk('mcnet-create', 'managed-create', 3),
    mk('mcnet-proxy', 'managed-proxy', 3),
  ];

  assert.equal(managedService(mk('main', 'custom-main')), null);
  assert.equal(managedService(mk('mcnet-other', 'custom-other')), null);
  assert.equal(managedService(mk('mcnet-main', 'custom-general', 0, 'general', ['mcnet'])), null);
  assert.equal(managedService(mk('mcnet-main', 'custom-untagged', 0, 'docker', [])), null);
  assert.equal(managedService(mk('mcnet-main', 'managed-main')), 'main');

  const all = selectManagedInstances(overview);
  assert.deepEqual(all.map(i => i.instanceUuid), [
    'managed-main', 'managed-mirror', 'managed-create', 'managed-proxy'
  ]);
  assert.deepEqual(
    formatStatus(selectManagedInstances(overview, ['main', 'proxy', 'main'])),
    [
      { service: 'main', id: 'managed-main', status: 3, processType: 'docker', cpu: 1.5, memory: 256 },
      { service: 'proxy', id: 'managed-proxy', status: 3, processType: 'docker', cpu: 1.5, memory: 256 },
    ]
  );
  assert.deepEqual(normalizeServices(['proxy', 'main', 'proxy']), ['proxy', 'main']);
  assert.deepEqual(normalizeServices([]), ['main', 'mirror', 'create', 'proxy']);
  assert.throws(() => normalizeServices(['main', 'unknown']), /Unknown game service/);

  // Only unprefixed or untagged custom instance present must not match as a managed instance
  assert.throws(
    () => selectManagedInstances([
      mk('main', 'custom-main'),
      mk('mcnet-main', 'custom-untagged', 0, 'docker', []),
      mk('mcnet-main', 'custom-general', 0, 'general', ['mcnet']),
    ], ['main']),
    /Managed instance is missing/
  );
});

test('bootstrap places --max-old-space-size before app.js and computes non-zero exit code on signal', () => {
  assert.deepEqual(APP_ARGS, ['--max-old-space-size=8192', 'app.js']);
  assert.ok(APP_ARGS.indexOf('--max-old-space-size=8192') < APP_ARGS.indexOf('app.js'));
  assert.equal(exitCodeFor(0, null), 0);
  assert.equal(exitCodeFor(2, null), 2);
  assert.equal(exitCodeFor(null, 'SIGTERM'), 128 + os.constants.signals.SIGTERM);
  assert.equal(exitCodeFor(null, 'SIGKILL'), 128 + os.constants.signals.SIGKILL);
  assert.equal(exitCodeFor(null, null), 1);
});

test('write creates 0600 temp file atomically and tightens existing permissive files', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mcnet-write-'));
  try {
    const file = path.join(root, 'secret.json');
    fs.writeFileSync(file, '{"old":true}', { mode: 0o644 });
    fs.chmodSync(file, 0o644);
    assert.equal(fs.statSync(file).mode & 0o777, 0o644);

    write(file, { secret: 'value' });
    assert.deepEqual(JSON.parse(fs.readFileSync(file, 'utf8')), { secret: 'value' });
    assert.equal(fs.statSync(file).mode & 0o777, 0o600);
    assert.deepEqual(fs.readdirSync(root), ['secret.json']);
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('initializeAdmin validates credentials before retry loop and passes AbortSignal timeout to fetch', async () => {
  const prevPassword = process.env.MCSM_ADMIN_PASSWORD;
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mcnet-admin-'));
  try {
    process.env.MCSM_ADMIN_PASSWORD = 'weak';
    let fetchCalls = 0;
    let sleepCalls = 0;
    await assert.rejects(
      () => initializeAdmin({
        fetchImpl: async () => { fetchCalls++; return { json: async () => ({}) }; },
        sleep: async () => { sleepCalls++; },
        maxAttempts: 5,
      }),
      /MCSM_ADMIN_PASSWORD/
    );
    assert.equal(fetchCalls, 0);
    assert.equal(sleepCalls, 0);

    process.env.MCSM_ADMIN_PASSWORD = 'ValidPassword123';
    const seenSignals = [];
    const credFile = path.join(root, 'mcnet-credentials.json');
    await initializeAdmin({
      credentialsFile: credFile,
      timeoutMs: 2500,
      fetchImpl: async (url, init) => {
        seenSignals.push(init && init.signal);
        if (url.endsWith('/status')) return { json: async () => ({ status: 200, data: { isInstall: false } }) };
        if (url.endsWith('/install')) return { json: async () => ({ status: 200 }) };
        throw new Error('unexpected url: ' + url);
      },
      sleep: async () => {},
    });
    assert.equal(seenSignals.length, 2);
    assert.ok(seenSignals.every(s => s instanceof AbortSignal));
    assert.equal(fs.statSync(credFile).mode & 0o777, 0o600);
  } finally {
    if (prevPassword === undefined) delete process.env.MCSM_ADMIN_PASSWORD;
    else process.env.MCSM_ADMIN_PASSWORD = prevPassword;
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('main stops child with SIGTERM on init failure, escalates reload SIGTERM to SIGKILL, and exits non-zero on signal', async () => {
  function makeMockChild({ ignoreSigterm = false } = {}) {
    const child = new EventEmitter();
    child.exitCode = null;
    child.signalCode = null;
    child.signals = [];
    child.kill = sig => {
      child.signals.push(sig);
      if (sig === 'SIGTERM' && ignoreSigterm) return true;
      child.signalCode = sig;
      setImmediate(() => child.emit('exit', null, sig));
      return true;
    };
    return child;
  }

  // 1. Initialization failure sends SIGTERM before rejecting
  const failChild = makeMockChild();
  const exitCodes = [];
  await assert.rejects(
    () => main({
      role: 'web',
      runPrepareWeb: () => true,
      launch: () => failChild,
      initAdmin: async () => { throw new Error('init boom'); },
      onProcessExit: code => exitCodes.push(code),
      registerSignals: false,
      reloadTimeoutMs: 50,
    }),
    /init boom/
  );
  assert.deepEqual(failChild.signals, ['SIGTERM']);
  assert.deepEqual(exitCodes, []);

  // 2. First reload escalates SIGTERM -> SIGKILL if child does not exit in time, then relaunches
  const stuckChild = makeMockChild({ ignoreSigterm: true });
  const freshChild = makeMockChild();
  let launches = 0;
  let webCalls = 0;
  const finalChild = await main({
    role: 'web',
    runPrepareWeb: () => (++webCalls > 1),
    launch: () => (++launches === 1 ? stuckChild : freshChild),
    initAdmin: async () => {},
    onProcessExit: code => exitCodes.push(code),
    registerSignals: false,
    reloadTimeoutMs: 30,
  });
  assert.equal(finalChild, freshChild);
  assert.deepEqual(stuckChild.signals, ['SIGTERM', 'SIGKILL']);

  // 3. Unexpected signal exit of active child calls onProcessExit with non-zero code
  freshChild.emit('exit', null, 'SIGTERM');
  assert.deepEqual(exitCodes, [128 + os.constants.signals.SIGTERM]);
});

test('prepareMirrorAccess prefers managed mcnet-mirror over unmanaged custom instances', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mcnet-mirror-prefix-'));
  try {
    const daemon = path.join(root, 'daemon'), web = path.join(root, 'web');
    const instances = path.join(daemon, 'InstanceConfig');
    fs.mkdirSync(instances, { recursive: true });
    // Create custom unmanaged instances named 'mirror' and 'mcnet-mirror' that sort earlier alphabetically
    fs.writeFileSync(path.join(instances, '000-custom-bare.json'), JSON.stringify({
      nickname: 'mirror', processType: 'general', tag: []
    }));
    fs.writeFileSync(path.join(instances, '001-custom-prefixed.json'), JSON.stringify({
      nickname: 'mcnet-mirror', processType: 'general', tag: []
    }));
    prepareDaemon(daemon, { MCNET_DATA_PATH: '/srv/mcnet/data' });
    const users = path.join(web, 'User');
    fs.mkdirSync(users, { recursive: true });
    fs.writeFileSync(path.join(users, 'admin.json'), '{"userName":"owner","permission":10}');
    assert.equal(prepareWeb(web, daemon), true);
    const connection = JSON.parse(fs.readFileSync(path.join(web, 'mcnet-mirror/connection.json'), 'utf8'));
    assert.notEqual(connection.uuid, '000-custom-bare');
    assert.notEqual(connection.uuid, '001-custom-prefixed');
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('appArgsFor preloads bootstrap only for web role and patchXhrAcceptEncoding handles polling XHR and gzip responses', async () => {
  const { Readable } = require('node:stream');
  const zlib = require('node:zlib');

  const webArgs = appArgsFor('web');
  assert.equal(webArgs[0], '--max-old-space-size=8192');
  assert.equal(webArgs[1], '--require');
  assert.ok(webArgs[2].endsWith(path.join('mcsm', 'bootstrap.cjs')));
  assert.equal(webArgs[3], 'app.js');
  assert.deepEqual(appArgsFor('daemon'), APP_ARGS);

  const seen = [];
  const fakeMod = {
    request(opts, cb) {
      seen.push(opts);
      if (typeof cb === 'function') {
        const gzipped = opts.path === '/gzip';
        const payload = gzipped ? zlib.gzipSync(Buffer.from('40{"sid":"ok"}')) : Buffer.from('40{"sid":"plain"}');
        const res = Readable.from([payload]);
        res.statusCode = 200;
        res.statusMessage = 'OK';
        res.httpVersion = '1.1';
        res.headers = gzipped ? { 'content-encoding': 'gzip', 'content-type': 'text/plain' } : { 'content-type': 'text/plain' };
        cb(res);
      }
      return {};
    }
  };

  patchXhrAcceptEncoding([fakeMod]);
  patchXhrAcceptEncoding([fakeMod]); // idempotent

  // 1. node-XMLHttpRequest without Accept-Encoding gets header added and gzip decoded
  const readStream = s => new Promise((resolve, reject) => {
    const chunks = [];
    s.on('data', c => chunks.push(c));
    s.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    s.on('error', reject);
  });

  let gzipRes;
  fakeMod.request({ path: '/gzip', headers: { 'User-Agent': 'node-XMLHttpRequest', Accept: '*/*' } }, r => { gzipRes = r; });
  assert.equal(seen[0].headers['Accept-Encoding'], 'gzip, deflate');
  assert.equal(gzipRes.headers['content-encoding'], undefined);
  assert.equal(gzipRes.statusCode, 200);
  assert.equal(await readStream(gzipRes), '40{"sid":"ok"}');

  // 2. Uncompressed response passes through untouched
  let plainRes;
  fakeMod.request({ path: '/plain', headers: { 'User-Agent': 'node-XMLHttpRequest' } }, r => { plainRes = r; });
  assert.equal(seen[1].headers['Accept-Encoding'], 'gzip, deflate');
  assert.equal(await readStream(plainRes), '40{"sid":"plain"}');

  // 3. Existing Accept-Encoding and non-XHR requests are left untouched
  fakeMod.request({ path: '/existing', headers: { 'User-Agent': 'node-XMLHttpRequest', 'accept-encoding': 'br' } });
  assert.equal(seen[2].headers['accept-encoding'], 'br');
  assert.equal(seen[2].headers['Accept-Encoding'], undefined);

  fakeMod.request({ path: '/other', headers: { 'User-Agent': 'mcnet-test' } });
  assert.equal(seen[3].headers['Accept-Encoding'], undefined);
});

