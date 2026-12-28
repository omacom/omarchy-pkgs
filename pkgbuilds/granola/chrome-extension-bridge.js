'use strict';

// Chrome Native Messaging stdio <-> Granola Unix domain socket bridge.
// Runs under `ELECTRON_RUN_AS_NODE=1 /usr/lib/granola/granola` with zero
// external runtime dependencies.

const crypto = require('crypto');
const fs = require('fs');
const net = require('net');
const os = require('os');
const path = require('path');

const MAX_BROWSER_TO_HOST_BYTES = 64 * 1024 * 1024;
const MAX_HOST_TO_BROWSER_BYTES = 1024 * 1024;
const MAX_SOCKET_BUFFER_BYTES = 4 * 1024 * 1024;
const MAX_PENDING_MESSAGES = 128;
const INITIAL_RETRY_MS = 50;
const MAX_RETRY_MS = 1000;

function defaultSocketPaths() {
  const hash = crypto.createHash('sha256').update(os.homedir()).digest('hex').slice(0, 12);
  return [
    `/tmp/granola-chrome-extension-${hash}.sock`,
    `/tmp/granola-meet-consent-${hash}.sock`,
    '/tmp/granola-meet-consent.sock',
  ];
}

const SOCKET_PATHS = process.env.GRANOLA_EXTENSION_SOCKETS
  ? process.env.GRANOLA_EXTENSION_SOCKETS.split(path.delimiter).filter(Boolean)
  : defaultSocketPaths();

let stdinBuf = Buffer.alloc(0);
let sockBuf = Buffer.alloc(0);
let activeSocket = null;
let reconnectTimer = null;
let retryDelay = INITIAL_RETRY_MS;
let stdinEnded = false;
let shuttingDown = false;
const pendingQueue = [];

function shutdown(code) {
  if (shuttingDown) return;
  shuttingDown = true;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (activeSocket) {
    try {
      activeSocket.destroy();
    } catch {
      // ignore teardown errors
    }
    activeSocket = null;
  }
  process.exit(code);
}

function writeNativeMessage(line) {
  const payload = Buffer.from(line, 'utf8');
  if (payload.length === 0 || payload.length > MAX_HOST_TO_BROWSER_BYTES) return;
  const header = Buffer.allocUnsafe(4);
  header.writeUInt32LE(payload.length, 0);
  process.stdout.write(Buffer.concat([header, payload]));
}

function enqueueOrSend(line) {
  if (activeSocket && !activeSocket.destroyed && activeSocket.writable) {
    activeSocket.write(line + '\n');
    return;
  }
  if (pendingQueue.length >= MAX_PENDING_MESSAGES) {
    pendingQueue.shift();
  }
  pendingQueue.push(line);
}

function flushPending(sock) {
  while (pendingQueue.length > 0 && sock === activeSocket && !sock.destroyed && sock.writable) {
    sock.write(pendingQueue.shift() + '\n');
  }
}

function scheduleReconnect() {
  if (shuttingDown || stdinEnded || reconnectTimer || SOCKET_PATHS.length === 0) return;
  const delay = retryDelay;
  retryDelay = Math.min(retryDelay * 2, MAX_RETRY_MS);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectCandidate(0);
  }, delay);
}

function isOwnedSocket(sockPath) {
  try {
    const st = fs.lstatSync(sockPath);
    return st.isSocket() && (typeof process.getuid !== 'function' || st.uid === process.getuid());
  } catch {
    return false;
  }
}

function connectCandidate(index) {
  if (shuttingDown || stdinEnded) return;
  if (index >= SOCKET_PATHS.length) {
    scheduleReconnect();
    return;
  }

  const sockPath = SOCKET_PATHS[index];
  if (!isOwnedSocket(sockPath)) {
    connectCandidate(index + 1);
    return;
  }

  const sock = net.createConnection(sockPath);
  let connected = false;
  let closed = false;

  sock.on('connect', () => {
    if (shuttingDown || stdinEnded) {
      sock.destroy();
      return;
    }
    connected = true;
    activeSocket = sock;
    sockBuf = Buffer.alloc(0);
    retryDelay = INITIAL_RETRY_MS;
    flushPending(sock);
  });

  sock.on('data', (chunk) => {
    if (sock !== activeSocket) return;
    sockBuf = sockBuf.length === 0 ? chunk : Buffer.concat([sockBuf, chunk]);
    if (sockBuf.length > MAX_SOCKET_BUFFER_BYTES) {
      sockBuf = Buffer.alloc(0);
      sock.destroy();
      return;
    }
    let nl;
    while ((nl = sockBuf.indexOf(0x0a)) !== -1) {
      const line = sockBuf.subarray(0, nl).toString('utf8').replace(/\r$/, '').trim();
      sockBuf = sockBuf.subarray(nl + 1);
      if (line.length > 0) {
        writeNativeMessage(line);
      }
    }
  });

  sock.on('error', () => {
    sockBuf = Buffer.alloc(0);
    if (activeSocket === sock) activeSocket = null;
  });

  sock.on('close', () => {
    if (closed) return;
    closed = true;
    sockBuf = Buffer.alloc(0);
    if (activeSocket === sock) activeSocket = null;
    if (shuttingDown || stdinEnded) return;
    if (!connected) {
      connectCandidate(index + 1);
    } else {
      scheduleReconnect();
    }
  });
}

process.stdin.on('data', (chunk) => {
  stdinBuf = stdinBuf.length === 0 ? chunk : Buffer.concat([stdinBuf, chunk]);
  while (stdinBuf.length >= 4) {
    const msgLen = stdinBuf.readUInt32LE(0);
    if (msgLen === 0 || msgLen > MAX_BROWSER_TO_HOST_BYTES) {
      shutdown(1);
      return;
    }
    if (stdinBuf.length < 4 + msgLen) break;
    const raw = stdinBuf.subarray(4, 4 + msgLen).toString('utf8');
    stdinBuf = stdinBuf.subarray(4 + msgLen);
    let line;
    try {
      line = JSON.stringify(JSON.parse(raw));
    } catch {
      continue;
    }
    enqueueOrSend(line);
  }
});

process.stdin.on('end', () => {
  stdinEnded = true;
  shutdown(0);
});

process.stdin.on('error', () => {
  stdinEnded = true;
  shutdown(0);
});

process.stdout.on('error', () => {
  shutdown(0);
});

process.on('SIGTERM', () => shutdown(0));
process.on('SIGINT', () => shutdown(0));

connectCandidate(0);
