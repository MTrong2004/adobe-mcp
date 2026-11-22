'use strict';

const { createDispatcher } = require('./dispatcher.js');
const { createClient } = require('./client.js');

function initPanel({ entrypoints, document, dispatch, clientFactory = createClient }) {
  const tokenInput = document.getElementById('token');
  const connectButton = document.getElementById('connect');
  const disconnectButton = document.getElementById('disconnect');
  const statusText = document.getElementById('status');

  const client = clientFactory({
    dispatch,
    status(message, running, busy) {
      if (message !== null && statusText.textContent !== message) statusText.textContent = message;
      connectButton.disabled = running || busy;
      disconnectButton.disabled = !running;
      tokenInput.disabled = running || busy;
    }
  });

  connectButton.addEventListener('click', async () => {
    const secret = tokenInput.value;
    if (!secret || /[\s\x00-\x1f\x7f]/.test(secret)) {
      tokenInput.setAttribute('aria-invalid', 'true');
      statusText.textContent = 'Nhập token không chứa khoảng trắng từ bridge Python.';
      tokenInput.focus();
      return;
    }
    tokenInput.removeAttribute('aria-invalid');
    const connected = await client.connect(secret);
    if (connected) {
      tokenInput.value = '';
    }
  });

  tokenInput.addEventListener('input', () => tokenInput.removeAttribute('aria-invalid'));

  function disconnect() {
    tokenInput.value = '';
    client.disconnect();
  }

  disconnectButton.addEventListener('click', disconnect);

  entrypoints.setup({
    plugin: { destroy: disconnect },
    panels: {
      bridgePanel: {
        // Keep connection and pending receipts alive while panel is hidden.
        hide() {},
        destroy: disconnect
      }
    }
  });

  return { client, disconnect };
}

if (typeof document !== 'undefined') {
  const { entrypoints } = require('uxp');
  initPanel({
    entrypoints,
    document,
    dispatch: createDispatcher(require('photoshop'))
  });
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { initPanel };
}
