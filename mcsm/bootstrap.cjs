// 在面板进程启动前准备节点和实例；现有管理员及其它实例保留。
'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const crypto = require('node:crypto');
const http = require('node:http');
const https = require('node:https');
const zlib = require('node:zlib');
const { spawn } = require('node:child_process');

const roles = ['main', 'mirror', 'create', 'proxy'];
const APP_ARGS = ['--max-old-space-size=8192', 'app.js'];

function appArgsFor(role) {
  return role === 'web'
    ? ['--max-old-space-size=8192', '--require', __filename, 'app.js']
    : [...APP_ARGS];
}

// COMPAT: MCSManager 面板端内置的 socket.io-client / xmlhttprequest-ssl 发起 Engine.IO
// polling 请求时不带 Accept-Encoding 头；经 Tencent EdgeOne 等 CDN 回源公网 443 时，
// 无压缩头的 polling 响应会被 CDN 吞掉 40 握手确认包，导致节点 6 秒认证超时离线。
// 当上游面板改用纯 websocket 或为 polling 请求补齐 Accept-Encoding 后可移除此兼容层。
function patchXhrAcceptEncoding(modules = [http, https]) {
  for (const mod of modules) {
    if (!mod || typeof mod.request !== 'function' || mod.request.__mcnetXhrPatched) continue;
    const origRequest = mod.request;
    const wrapped = function patchedRequest(opts, cb, ...rest) {
      if (opts && typeof opts === 'object' && !(opts instanceof URL) && opts.headers && typeof opts.headers === 'object') {
        const keys = Object.keys(opts.headers);
        const uaKey = keys.find(k => k.toLowerCase() === 'user-agent');
        const aeKey = keys.find(k => k.toLowerCase() === 'accept-encoding');
        if (uaKey && opts.headers[uaKey] === 'node-XMLHttpRequest' && !aeKey) {
          opts = { ...opts, headers: { ...opts.headers, 'Accept-Encoding': 'gzip, deflate' } };
          if (typeof cb === 'function') {
            const origCb = cb;
            cb = function patchedResponse(res) {
              const enc = String((res.headers && res.headers['content-encoding']) || '').trim().toLowerCase();
              if (enc === 'gzip' || enc === 'deflate' || enc === 'br') {
                const decompressor = enc === 'br' ? zlib.createBrotliDecompress() : zlib.createUnzip();
                res.on('error', err => decompressor.destroy(err));
                const stream = res.pipe(decompressor);
                stream.statusCode = res.statusCode;
                stream.statusMessage = res.statusMessage;
                stream.httpVersion = res.httpVersion;
                stream.headers = { ...res.headers };
                delete stream.headers['content-encoding'];
                return origCb.call(this, stream);
              }
              return origCb.call(this, res);
            };
          }
        }
      }
      return origRequest.call(this, opts, cb, ...rest);
    };
    wrapped.__mcnetXhrPatched = true;
    mod.request = wrapped;
  }
}
const identifier = name => crypto.createHash('md5').update('mcnet:' + name).digest('hex');
function read(file, fallback = {}) {
  return fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')) : fallback;
}
function write(file, value) {
  const dir = path.dirname(file);
  fs.mkdirSync(dir, { recursive: true });
  const temp = path.join(dir, `.${path.basename(file)}.${process.pid}.${crypto.randomBytes(6).toString('hex')}.tmp`);
  const data = JSON.stringify(value, null, 2);
  let fd;
  try {
    fd = fs.openSync(temp, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL, 0o600);
    fs.writeFileSync(fd, data, 'utf8');
    fs.fchmodSync(fd, 0o600);
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    fs.renameSync(temp, file);
    fs.chmodSync(file, 0o600);
  } catch (error) {
    if (fd !== undefined) {
      try { fs.closeSync(fd); } catch {}
    }
    try { fs.rmSync(temp, { force: true }); } catch {}
    throw error;
  }
}

function deploymentEnv(file = '/mcnet-env') {
  const env = { ...process.env };
  if (fs.existsSync(file)) {
    for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
      if (!line.trim() || line.trimStart().startsWith('#')) continue;
      const separator = line.indexOf('=');
      if (separator > 0) {
        const key = line.slice(0, separator).trim(), value = line.slice(separator + 1);
        // 空 TZ 表示自动继承，保留安装器已经识别的宿主机时区。
        if (key !== 'TZ' || value) env[key] = value;
      }
    }
  }
  return env;
}

function gameConfig(service, env = deploymentEnv()) {
  const name = 'mcnet-' + service;
  const data = env.MCNET_DATA_PATH;
  if (!data) throw new Error('MCNET_DATA_PATH is required');
  const image = env['IMAGE_' + service.toUpperCase()] ||
    `ghcr.io/${env.GHCR_OWNER || 'abwuge'}/mc-${service}:${env.IMAGE_TAG || 'latest'}`;
  const common = ['VELOCITY_FORWARDING_SECRET', 'RCON_PASSWORD', 'ONLINE_MODE', 'WHITE_LIST'];
  const environment = common.map(key => `${key}=${env[key] || (key === 'ONLINE_MODE' ? 'true' : key === 'WHITE_LIST' ? (env.ONLINE_MODE || 'true') : '')}`);
  const proxy = service === 'proxy';
  const heap = { main: ['2G', '6G'], mirror: ['1G', '3G'], create: ['1G', '3G'], proxy: ['512M', '1G'] }[service];
  const key = service.toUpperCase();
  environment.push(`XMS=${env[key + '_XMS'] || heap[0]}`, `XMX=${env[key + '_XMX'] || heap[1]}`);
  environment.push('TZ=' + (env.TZ || 'Etc/UTC'));
  if (proxy) environment.push('MOTD_PROXY=' + (env.MOTD_PROXY || '<green>生电群组服</green>'));
  else environment.push('SERVER_NAME=' + service, 'MOTD_SERVER=' + service);
  return {
    nickname: name, type: 'minecraft/java', processType: 'docker',
    cwd: '/mcnet-data/' + service, startCommand: '', stopCommand: '^C', stopTimeout: 70,
    terminalOption: { haveColor: true, pty: true, ptyWindowCol: 164, ptyWindowRow: 40 },
    eventTask: { autoStart: false, autoRestart: false, autoRestartMaxTimes: -1, ignore: false },
    actionCommandList: [], pingConfig: { ip: name, port: 25565, type: 1 }, tag: ['mcnet'],
    docker: { image, containerName: name, env: environment,
      networkMode: env.MCNET_NETWORK || 'mcnet', networkAliases: [service, name],
      ports: proxy ? [`${env.PROXY_PORT || 25565}:25565/tcp`, `${env.BEDROCK_PORT || 19132}:19132/udp`] : [],
      extraVolumes: [`${data}/${service}|/data`, `${data}/whitelist|/whitelist`,
        ...(service === 'main' ? [`${data}/mirror/server|/mirror/server`,
          `${data}/mcsm/web/data/mcnet-mirror|/mcnet-mirror`] : []),
        `${data}/timezone|/etc/localtime`, `${data}/timezone|/usr/share/zoneinfo/${env.TZ || 'Etc/UTC'}`],
      workingDir: '', changeWorkdir: false, memory: 0, maxSpace: 0 }
  };
}

function prepareDaemon(root = 'data', env = deploymentEnv()) {
  const file = path.join(root, 'Config/global.json');
  const config = read(file);
  config.key ||= crypto.randomBytes(32).toString('hex');
  config.port = 24444;
  config.prefix = '/daemon/';
  config.enableSoftShutdown = true;
  config.softShutdownSkipDocker = true;
  write(file, config);
  const dir = path.join(root, 'InstanceConfig');
  fs.mkdirSync(dir, { recursive: true });
  for (const service of roles) {
    const name = 'mcnet-' + service;
    const existing = fs.readdirSync(dir).filter(f => f.endsWith('.json')).find(f => {
      const c = read(path.join(dir, f));
      return c.nickname === name && (/(?:mcnet|mcsm)-container\.cjs/.test(c.startCommand || '') ||
        (c.processType === 'docker' && c.tag?.includes('mcnet')));
    });
    const target = path.join(dir, existing || identifier(service) + '.json');
    const instance = read(target);
    Object.assign(instance, gameConfig(service, env));
    write(target, instance);
  }
  console.log('[mcnet] 已配置四个 Minecraft Java 版实例');
  return config;
}

function prepareWeb(root = 'data', daemonRoot = '/mcnet-daemon-data') {
  const daemon = read(path.join(daemonRoot, 'Config/global.json'));
  if (!daemon.key) throw new Error('Daemon key is not ready');
  const dir = path.join(root, 'RemoteServiceConfig');
  fs.mkdirSync(dir, { recursive: true });
  const existing = fs.readdirSync(dir).filter(f => f.endsWith('.json'))
    .find(f => read(path.join(dir, f)).remarks === 'mcnet');
  const target = path.join(dir, existing || identifier('daemon') + '.json');
  const config = read(target);
  if (process.env.MCSM_PUBLIC_URL) {
    const url = new URL(process.env.MCSM_PUBLIC_URL);
    if (!['http:', 'https:'].includes(url.protocol)) throw new Error('MCSM_PUBLIC_URL must be HTTP(S)');
    config.ip = (url.protocol === 'https:' ? 'wss://' : 'ws://') + url.hostname;
    config.port = Number(url.port || (url.protocol === 'https:' ? 443 : 80));
  } else if (process.env.MCSM_NODE_ADDRESS) {
    config.ip = 'ws://' + process.env.MCSM_NODE_ADDRESS;
    config.port = 80;
  } else if (!config.ip) {
    config.ip = 'host.docker.internal';
    config.port = 80;
  }
  Object.assign(config, { remarks: 'mcnet', prefix: '/daemon/', apiKey: daemon.key,
    remoteMappings: [] });
  write(target, config);
  console.log('[mcnet] 节点地址: ' + config.ip + ':' + config.port + '/daemon/');
  return prepareMirrorAccess(root, daemonRoot, path.basename(target, '.json'));
}

function prepareMirrorAccess(root, daemonRoot, daemonId) {
  const users = path.join(root, 'User');
  // 首次安装必须先初始化管理员，否则专用账号会关闭面板的安装入口。
  if (!fs.existsSync(users) || !fs.readdirSync(users).some(f => f.endsWith('.json'))) return false;
  const instances = path.join(daemonRoot, 'InstanceConfig');
  const instanceFiles = fs.readdirSync(instances).filter(f => f.endsWith('.json'));
  const mirror = instanceFiles.find(f => {
    const c = read(path.join(instances, f));
    return c.nickname === 'mcnet-mirror' && c.processType === 'docker' && c.tag?.includes('mcnet');
  }) || instanceFiles.find(f => read(path.join(instances, f)).nickname === 'mcnet-mirror');
  if (!mirror) throw new Error('Mirror instance is not ready');
  const uuid = path.basename(mirror, '.json');
  const accountId = identifier('mirror-api');
  const accountFile = path.join(users, accountId + '.json');
  const account = read(accountFile);
  if (account.userName && account.userName !== 'mcnet-mirror-api') throw new Error('Mirror API account ID conflict');
  account.apiKey ||= crypto.randomBytes(32).toString('hex');
  Object.assign(account, { uuid: accountId, userName: 'mcnet-mirror-api', permission: 1,
    instances: [{ instanceUuid: uuid, daemonId }], isInit: true });
  write(accountFile, account);
  const settingsFile = path.join(root, 'SystemConfig/config.json');
  const settings = read(settingsFile);
  settings.enableApiKey = true;
  write(settingsFile, settings);
  write(path.join(root, 'mcnet-mirror/connection.json'), {
    enable: true, url: 'http://mcnet-mcsm-web:23333', uuid, remote_uuid: daemonId, apikey: account.apiKey
  });
  return true;
}

function credentials() {
  const value = { username: process.env.MCSM_ADMIN_USER || 'admin',
    password: process.env.MCSM_ADMIN_PASSWORD || 'Aa1' + crypto.randomBytes(18).toString('base64url') };
  if (value.password.length < 9 || value.password.length > 36 ||
      !/(?=.*[a-z])(?=.*[A-Z])(?=.*[0-9])/.test(value.password)) {
    throw new Error('MCSM_ADMIN_PASSWORD 应为 9–36 位，并包含大小写字母和数字');
  }
  return value;
}

function exitCodeFor(code, signal) {
  if (typeof code === 'number') return code;
  if (signal && os.constants.signals && typeof os.constants.signals[signal] === 'number') {
    return 128 + os.constants.signals[signal];
  }
  return 1;
}

function stopChild(child, timeoutMs = 15000) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return Promise.resolve();
  return new Promise(resolve => {
    let settled = false;
    let hardTimer;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (hardTimer) clearTimeout(hardTimer);
      resolve();
    };
    const timer = setTimeout(() => {
      try { child.kill('SIGKILL'); } catch {}
      hardTimer = setTimeout(finish, Math.min(2000, Math.max(50, timeoutMs)));
      hardTimer.unref?.();
    }, timeoutMs);
    timer.unref?.();
    child.once('exit', finish);
    try { child.kill('SIGTERM'); } catch { finish(); }
  });
}

async function initializeAdmin(options = {}) {
  const {
    baseUrl = 'http://127.0.0.1:23333/api/auth/',
    fetchImpl = fetch,
    timeoutMs = 5000,
    maxAttempts = 60,
    retryDelayMs = 1000,
    credentialsFile = 'data/mcnet-credentials.json',
    sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
  } = options;
  const admin = credentials();
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    try {
      const status = await (await fetchImpl(baseUrl + 'status', {
        signal: AbortSignal.timeout(timeoutMs)
      })).json();
      if (status.status !== 200) throw new Error('Panel is not ready');
      if (status.data.isInstall) return;
      const result = await (await fetchImpl(baseUrl + 'install', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        body: JSON.stringify(admin),
        signal: AbortSignal.timeout(timeoutMs)
      })).json();
      if (result.status !== 200) throw new Error('Administrator initialization failed');
      write(credentialsFile, admin);
      console.log('[mcnet] 管理员已初始化；凭据保存在 data/mcsm/web/data/mcnet-credentials.json');
      return;
    } catch (error) {
      if (attempt === maxAttempts - 1) throw error;
      await sleep(retryDelayMs);
    }
  }
}

async function main(options = {}) {
  const {
    role = process.argv[2],
    launch = () => spawn(process.execPath, appArgsFor(role), {
      stdio: 'inherit',
      env: role === 'web' ? { ...process.env, MCNET_XHR_ACCEPT_ENCODING: '1' } : process.env,
    }),
    initAdmin = initializeAdmin,
    runPrepareDaemon = prepareDaemon,
    runPrepareWeb = prepareWeb,
    reloadTimeoutMs = 15000,
    onProcessExit = code => process.exit(code),
    registerSignals = true,
  } = options;
  let mirrorReady = true;
  if (role === 'daemon') runPrepareDaemon();
  else if (role === 'web') mirrorReady = runPrepareWeb();
  else throw new Error('Expected web or daemon');
  let child = launch();
  let reloading = false;
  if (registerSignals) {
    for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => child.kill(signal));
  }
  const onExit = (code, signal) => { if (!reloading) onProcessExit(exitCodeFor(code, signal)); };
  child.on('exit', onExit);
  if (role === 'web') {
    try {
      await initAdmin();
      if (!mirrorReady) {
        reloading = true;
        await stopChild(child, reloadTimeoutMs);
        if (!runPrepareWeb()) throw new Error('Mirror API account initialization failed');
        reloading = false;
        child = launch();
        child.on('exit', onExit);
      }
    } catch (error) {
      reloading = true;
      await stopChild(child, reloadTimeoutMs);
      throw error;
    }
  }
  return child;
}
module.exports = {
  APP_ARGS, appArgsFor, patchXhrAcceptEncoding, prepareDaemon, prepareWeb, prepareMirrorAccess,
  identifier, credentials, gameConfig, deploymentEnv, write, exitCodeFor, stopChild, initializeAdmin, main
};
if (require.main === module) {
  main().catch(error => { console.error(error.message); process.exit(1); });
} else if (process.env.MCNET_XHR_ACCEPT_ENCODING === '1') {
  patchXhrAcceptEncoding();
}
