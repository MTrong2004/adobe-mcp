'use strict';
const ppro = require('premierepro');
const fs = require('fs');
const {createDispatcher} = require('./dispatcher.js');
const {BridgeLoop} = require('./client.js');

// Official UXP FSAPI uses fs.lstat(path) returning a Promise (no Node promises namespace).
function toFileUrl(p) {
  const s = String(p).replace(/\\/g, '/');
  return /^[A-Za-z]:\//.test(s) ? 'file:///' + encodeURI(s).replace(/#/g, '%23').replace(/\?/g, '%3F') : null;
}

const isEnoent = err => !!(err && (err.code === 'ENOENT' || /ENOENT/i.test(String(err.message || ''))));
const isPerm = err => !!(err && (err.code === 'EACCES' || err.code === 'EPERM'));

async function lstatWithFallback(p) {
  try {
    return await fs.lstat(p);
  } catch (err) {
    if (isEnoent(err)) return null;
    if (isPerm(err)) throw err;
    const url = toFileUrl(p);
    if (url && url !== p) {
      try {
        return await fs.lstat(url);
      } catch (err2) {
        if (isEnoent(err2)) return null;
        throw err2;
      }
    }
    throw err;
  }
}

const io = {
  async stat(p) {
    const info = await lstatWithFallback(p);
    if (!info) return null;
    const isFile = typeof info.isFile === 'function' ? !!info.isFile() : true;
    const isDirectory = typeof info.isDirectory === 'function' ? !!info.isDirectory() : false;
    const isSymbolicLink = typeof info.isSymbolicLink === 'function' ? !!info.isSymbolicLink() : false;
    return {
      size: isFile ? info.size : 0,
      isFile,
      isDirectory,
      isSymbolicLink,
    };
  },
  async realpath(p) {
    if (typeof fs.realpath !== 'function') return p;
    try {
      return await fs.realpath(p);
    } catch (_) {
      return p;
    }
  },
};

const status = document.getElementById('status');
const token = document.getElementById('token');
const connectBtn = document.getElementById('connect');
const disconnectBtn = document.getElementById('disconnect');
let connecting = false;
let destroyed = false;
let connectEpoch = 0;

function syncUi(running) {
  connectBtn.disabled = running || connecting;
  token.disabled = running || connecting;
  disconnectBtn.disabled = !running;
}

const loop = new BridgeLoop({
  fetch: (...args) => fetch(...args),
  dispatch: createDispatcher(ppro, io, require('uxp').host),
  status: (text, state) => {
    status.textContent = text;
    if (state) syncUi(!!state.running);
  },
});

syncUi(false);

connectBtn.addEventListener('click', async () => {
  if (destroyed || connecting || loop.running) return;
  const epoch = ++connectEpoch;
  connecting = true;
  syncUi(false);
  try {
    loop.configure(token.value);
    await loop.connect();
    if (destroyed || epoch !== connectEpoch) return;
    token.value = '';
    connecting = false;
    syncUi(true);
    void loop.start();
  } catch (err) {
    if (destroyed || epoch !== connectEpoch) return;
    connecting = false;
    syncUi(loop.running);
    status.textContent = err && err.message ? err.message : 'Không thể kết nối.';
  }
});

disconnectBtn.addEventListener('click', () => {
  connectEpoch++;
  connecting = false;
  loop.stop();
  syncUi(false);
  status.textContent = 'Đã dừng nhận. Chờ thao tác đang chạy hoàn tất trước khi đóng bảng.';
});

function teardown() {
  destroyed = true;
  connectEpoch++;
  connecting = false;
  loop.stop();
  token.value = '';
  syncUi(false);
}

require('uxp').entrypoints.setup({
  plugin: {destroy: teardown},
  panels: {
    premiereMcp: {
      show() {},
      hide() { /* Keep receipt and serial operation alive while panel hides. */ },
      destroy: teardown,
    },
  },
});
