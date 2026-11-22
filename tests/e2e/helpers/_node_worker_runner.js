'use strict';

const http = require('node:http');
const path = require('node:path');
const readline = require('node:readline');

const config = JSON.parse(process.argv[2]);
const ROOT = config.root;
const APP = config.app;
const PORT = config.port;
const TOKEN = config.token;
const POLL_MS = config.pollMs || 40;
const HOST_MODE = config.hostMode || 'echo';
const RULES = config.rules || {};

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

function makeHttpTransport(port) {
  return function transport(route, tok, body) {
    return new Promise((resolve, reject) => {
      const payload = body === undefined ? null : JSON.stringify(body);
      const headers = {
        Authorization: 'Bearer ' + tok,
        Host: '127.0.0.1:' + port,
        Origin: 'file://',
      };
      if (payload !== null) {
        headers['Content-Type'] = 'application/json';
        headers['Content-Length'] = Buffer.byteLength(payload, 'utf8');
      }
      const req = http.request(
        {
          hostname: '127.0.0.1',
          port,
          path: route,
          method: body === undefined ? 'GET' : 'POST',
          headers,
          timeout: 5000,
        },
        (res) => {
          const chunks = [];
          res.on('data', (c) => chunks.push(c));
          res.on('end', () => {
            const text = Buffer.concat(chunks).toString('utf8');
            if (res.statusCode < 200 || res.statusCode >= 300) {
              const err = new Error('Bridge HTTP error ' + res.statusCode);
              err.status = res.statusCode;
              reject(err);
              return;
            }
            try {
              resolve(JSON.parse(text));
            } catch (_) {
              reject(new Error('Invalid bridge JSON'));
            }
          });
        }
      );
      req.on('error', () => reject(new Error('Bridge unavailable')));
      req.on('timeout', () => {
        req.destroy();
        reject(new Error('Bridge timeout'));
      });
      if (payload !== null) req.write(payload);
      req.end();
    });
  };
}

async function defaultDispatch(operation, args, job) {
  const rule = RULES[operation];
  if (rule) {
    if (rule.delayMs) {
      await new Promise((r) => setTimeout(r, rule.delayMs));
    }
    if (rule.throwMessage) {
      throw new Error(rule.throwMessage);
    }
    if (rule.result) {
      return rule.result;
    }
  }
  return { success: true, app: APP, operation, args, id: job ? job.id : undefined };
}

let stopFn = null;
const timers = new Set();

function scheduleFast(fn, ms) {
  const id = setTimeout(() => {
    timers.delete(id);
    fn();
  }, Math.min(ms, POLL_MS));
  timers.add(id);
  return id;
}

function cancelFast(id) {
  timers.delete(id);
  clearTimeout(id);
}

async function main() {
  if (APP === 'aftereffects') {
    const { createClient } = require(path.join(ROOT, 'aftereffects/cep/client.js'));
    const transport = makeHttpTransport(PORT);
    const client = createClient({
      transport,
      schedule: scheduleFast,
      cancel: cancelFast,
      status: (msg, running, busy) => {
        if (msg) emit({ event: 'status', message: msg, running, busy });
      },
      dispatch: async (job) => {
        emit({ event: 'dispatched', id: job.id, operation: job.operation, args: job.args });
        return defaultDispatch(job.operation, job.args, job);
      },
    });
    stopFn = async () => {
      client.disconnect();
      for (const id of timers) clearTimeout(id);
      timers.clear();
    };
    emit({ event: 'ready', app: APP });
    await client.connect(TOKEN);
  } else if (APP === 'premiere') {
    const { BridgeLoop } = require(path.join(ROOT, 'premiere/uxp-plugin/client.js'));
    const loop = new BridgeLoop({
      fetch: globalThis.fetch,
      status: (msg) => {
        if (msg) emit({ event: 'status', message: msg });
      },
      dispatch: async (operation, args) => {
        emit({ event: 'dispatched', operation, args });
        return defaultDispatch(operation, args, null);
      },
    });
    loop.base = 'http://127.0.0.1:' + PORT;
    loop.configure(TOKEN);
    const runPromise = loop.start();
    stopFn = async () => {
      loop.stop();
      await Promise.race([runPromise, new Promise((r) => setTimeout(r, 800))]);
    };
    emit({ event: 'ready', app: APP });
  } else if (APP === 'photoshop') {
    const { createClient } = require(path.join(ROOT, 'photoshop/uxp-plugin/client.js'));
    const transport = makeHttpTransport(PORT);
    const client = createClient({
      transport,
      schedule: scheduleFast,
      cancel: cancelFast,
      status: (msg, running, busy) => {
        if (msg) emit({ event: 'status', message: msg, running, busy });
      },
      dispatch: async (job) => {
        emit({ event: 'dispatched', id: job.id, operation: job.operation, args: job.args });
        return defaultDispatch(job.operation, job.args, job);
      },
    });
    stopFn = async () => {
      client.disconnect();
      for (const id of timers) clearTimeout(id);
      timers.clear();
    };
    emit({ event: 'ready', app: APP });
    await client.connect(TOKEN);
  } else {
    throw new Error('Unsupported app: ' + APP);
  }
}

let stopping = false;
async function shutdown() {
  if (stopping) return;
  stopping = true;
  try {
    if (stopFn) await stopFn();
  } catch (err) {
    emit({ event: 'error', message: String(err && err.message ? err.message : err) });
  }
  emit({ event: 'stopped' });
  process.exit(0);
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  try {
    const msg = JSON.parse(line);
    if (msg && msg.cmd === 'stop') shutdown();
  } catch (_) {}
});
rl.on('close', () => shutdown());

main().catch((err) => {
  emit({ event: 'error', message: String(err && err.stack ? err.stack : err) });
  process.exit(1);
});
