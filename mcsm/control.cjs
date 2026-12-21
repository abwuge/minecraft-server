'use strict';
const fs = require('node:fs');
const crypto = require('node:crypto');
const { gameConfig } = require('./bootstrap.cjs');
const roles = ['main', 'mirror', 'create', 'proxy'];
const PREFIX = 'mcnet-';

function managedService(instance) {
  const config = instance && instance.config;
  if (!config || config.processType !== 'docker') return null;
  if (!Array.isArray(config.tag) || !config.tag.includes('mcnet')) return null;
  const nickname = config.nickname;
  if (typeof nickname !== 'string' || !nickname.startsWith(PREFIX)) return null;
  const service = nickname.slice(PREFIX.length);
  return roles.includes(service) ? service : null;
}

function normalizeServices(requested) {
  const raw = requested && requested.length ? requested : roles;
  const unique = [...new Set(raw)];
  if (unique.some(s => !roles.includes(s))) throw new Error('Unknown game service');
  return unique;
}

function selectManagedInstances(overview, services = roles) {
  const requested = [...new Set(services)];
  const matched = overview.filter(i => {
    const service = managedService(i);
    return service !== null && requested.includes(service);
  });
  const unique = new Set(matched.map(managedService));
  if (matched.length !== requested.length || unique.size !== requested.length) {
    throw new Error('Managed instance is missing');
  }
  return matched;
}

function formatStatus(instances) {
  return instances.map(i => ({
    service: managedService(i),
    id: i.instanceUuid,
    status: i.status,
    processType: i.config.processType,
    cpu: i.info.cpuUsage,
    memory: i.info.memoryUsage
  }));
}

function main() {
  const { io } = require('/opt/mcsmanager/daemon/node_modules/socket.io-client');
  const socket = io('http://127.0.0.1:24444', {
    path: '/daemon/socket.io', transports: ['websocket'], reconnection: false, timeout: 10000
  });
  function request(event, data) {
    return new Promise((resolve, reject) => {
      const uuid = crypto.randomUUID();
      const timer = setTimeout(() => { socket.off(event, receive); reject(new Error(event + ' timeout')); }, 15000);
      function receive(packet) {
        if (packet.uuid !== uuid) return;
        clearTimeout(timer); socket.off(event, receive);
        packet.status === 200 ? resolve(packet.data) : reject(new Error(JSON.stringify(packet.data)));
      }
      socket.on(event, receive);
      socket.emit(event, { uuid, status: 200, event, data });
    });
  }
  socket.on('connect_error', error => { console.error(error.message); socket.close(); process.exitCode = 1; });
  socket.on('connect', async () => {
    try {
      const key = JSON.parse(fs.readFileSync('data/Config/global.json')).key;
      if (!await request('auth', key)) throw new Error('Daemon authentication failed');
      const command = process.argv[2];
      const services = normalizeServices(process.argv.slice(3));
      const instances = selectManagedInstances(await request('instance/overview', {}), services);
      if (command === 'status') {
        console.log(JSON.stringify(formatStatus(instances)));
      } else if (command === 'config') {
        console.log(JSON.stringify(Object.fromEntries(services.map(s => [s, gameConfig(s)]))));
      } else if (command === 'sync') {
        for (const i of instances) await request('instance/update', {
          instanceUuid: i.instanceUuid, config: gameConfig(managedService(i))
        });
      } else if (command === 'start') {
        for (const i of instances) if (i.status === 0)
          await request('instance/open', { instanceUuids: [i.instanceUuid] });
      } else throw new Error('Unknown control command');
      socket.close();
    } catch (error) { console.error(error.message); socket.close(); process.exitCode = 1; }
  });
}

module.exports = { roles, managedService, normalizeServices, selectManagedInstances, formatStatus };
if (require.main === module) main();
