// The meeting nub starts a drag on every mouse down via electron-click-drag-plugin.
// That addon calls XQueryPointer. On Wayland the native handle is not an X
// window, Xlib's default error handler calls exit(), and Granola dies mid-call,
// taking the unsaved transcript with it. A click is a mouse down, so both
// click and drag hit this path.
//
// Loaded at startup from dist-electron/main/index.js and re-exported by our
// electron-click-drag-plugin/index.js shim. Never block the main thread on a
// Hyprland round-trip: Hyprland can be waiting to write a Wayland event back
// to this process, and a synchronous hyprctl deadlocks it.

'use strict';

const { spawn } = require('child_process');
const fs = require('fs');
const net = require('net');
const { app, BrowserWindow, ipcMain, screen } = require('electron');

const BTN_LEFT = 0x110;
const EV_KEY = 1;
const INPUT_EVENT_SIZE = 24;
const evdevBuf = Buffer.alloc(INPUT_EVENT_SIZE * 64);

let session = null;
let timer = null;
let inputFds = [];

function hyprSocketPath() {
  const sig = process.env.HYPRLAND_INSTANCE_SIGNATURE;
  const runtime = process.env.XDG_RUNTIME_DIR;
  if (!sig || !runtime) return null;
  const sockPath = `${runtime}/hypr/${sig}/.socket.sock`;
  return fs.existsSync(sockPath) ? sockPath : null;
}

function hyprRequest(command) {
  const sockPath = hyprSocketPath();
  if (!sockPath) return Promise.reject(new Error('no hyprland socket'));
  return new Promise((resolve, reject) => {
    const sock = net.createConnection(sockPath);
    sock.setEncoding('utf8');
    let buf = '';
    const timerId = setTimeout(() => {
      sock.destroy();
      reject(new Error(`hyprland timed out: ${command.slice(0, 80)}`));
    }, 400);
    sock.on('connect', () => sock.end(command));
    sock.on('data', (chunk) => {
      buf += chunk;
    });
    sock.on('end', () => {
      clearTimeout(timerId);
      resolve(buf);
    });
    sock.on('error', (err) => {
      clearTimeout(timerId);
      reject(err);
    });
  });
}

function parsePair(text) {
  const match = String(text).match(/(-?\d+)\s*,\s*(-?\d+)/);
  if (!match) return null;
  return { x: Number(match[1]), y: Number(match[2]) };
}

function pointOf(value) {
  if (Array.isArray(value) && value.length >= 2) return { x: Number(value[0]), y: Number(value[1]) };
  if (value && typeof value.x === 'number' && typeof value.y === 'number') return { x: value.x, y: value.y };
  return null;
}

function electronCursor() {
  try {
    const point = screen.getCursorScreenPoint();
    if (!point || (point.x === 0 && point.y === 0)) return null;
    return point;
  } catch {
    return null;
  }
}

function nubWindow() {
  return BrowserWindow.getAllWindows().find((win) => !win.isDestroyed() && win.getTitle() === 'Nub') || null;
}

function validAddress(address) {
  return typeof address === 'string' && /^0x[0-9a-fA-F]+$/.test(address);
}

async function findHyprNub() {
  const clients = JSON.parse(await hyprRequest('j/clients'));
  const pid = process.pid;
  return clients.find((client) => client && client.pid === pid && client.title === 'Nub' && validAddress(client.address)) || null;
}

function stopInputWatch() {
  for (const fd of inputFds) {
    try {
      fs.closeSync(fd);
    } catch {
      // already closed
    }
  }
  inputFds = [];
}

function openButtonWatch() {
  stopInputWatch();
  let dir;
  try {
    dir = fs.readdirSync('/dev/input');
  } catch {
    return;
  }
  for (const name of dir) {
    if (!/^event\d+$/.test(name)) continue;
    try {
      inputFds.push(fs.openSync(`/dev/input/${name}`, fs.constants.O_RDONLY | fs.constants.O_NONBLOCK));
    } catch {
      // Some event nodes are root-only. The ones we can read are enough.
    }
  }
}

function buttonReleased() {
  let released = false;
  for (const fd of inputFds) {
    while (true) {
      let n = 0;
      try {
        n = fs.readSync(fd, evdevBuf, 0, evdevBuf.length, null);
      } catch (err) {
        if (err.code === 'EAGAIN' || err.code === 'EWOULDBLOCK') break;
        break;
      }
      if (n <= 0) break;
      for (let offset = 0; offset + INPUT_EVENT_SIZE <= n; offset += INPUT_EVENT_SIZE) {
        const type = evdevBuf.readUInt16LE(offset + 16);
        const code = evdevBuf.readUInt16LE(offset + 18);
        const value = evdevBuf.readInt32LE(offset + 20);
        if (type === EV_KEY && code === BTN_LEFT && value === 0) {
          released = true;
        }
      }
      if (n < evdevBuf.length) break;
    }
  }
  return released;
}

function rememberInElectron(win) {
  if (!session || session.x == null || !win || win.isDestroyed()) return;
  const bounds = win.getBounds();
  try {
    win.setBounds({ x: session.x, y: session.y, width: bounds.width, height: bounds.height });
  } catch {
    // Wayland ignores programmatic moves. The compositor position is already updated.
  }
}

function finishDrag(notifyRenderer = false) {
  const win = session && session.win;
  if (timer) clearInterval(timer);
  timer = null;
  stopInputWatch();
  rememberInElectron(win);
  session = null;
  if (notifyRenderer && win && !win.isDestroyed()) {
    try {
      win.webContents.send('nub:drag-ended');
    } catch {
      // window closed while notifying renderer
    }
  }
}

async function moveHypr(address, x, y) {
  const reply = await hyprRequest(
    `dispatch hl.dsp.window.move({ x = ${x}, y = ${y}, window = "address:${address}" })`,
  );
  if (!reply.startsWith('ok')) throw new Error(reply.trim() || 'hyprland move failed');
}

async function prepareHyprWindow(client) {
  const at = pointOf(client.at);
  const size = pointOf(client.size);
  if (!at) throw new Error('nub has no hyprland position');
  if (client.floating === false && size) {
    await hyprRequest(`dispatch hl.dsp.window.float({ window = "address:${client.address}", action = "on" })`);
    await hyprRequest(
      `dispatch hl.dsp.window.resize({ x = ${Math.round(size.x)}, y = ${Math.round(size.y)}, window = "address:${client.address}" })`,
    );
  }
  return at;
}

async function tick() {
  const current = session;
  if (!current) return;
  if (!current.win || current.win.isDestroyed()) {
    finishDrag(false);
    return;
  }
  if (current.busy) return;
  if (buttonReleased()) {
    finishDrag(true);
    return;
  }
  current.busy = true;
  try {
    if (current.mode === 'hypr') {
      const cursor = parsePair(await hyprRequest('cursorpos'));
      if (!session || session !== current || !cursor) return;
      const x = Math.round(cursor.x - current.dx);
      const y = Math.round(cursor.y - current.dy);
      if (x !== current.x || y !== current.y) {
        await moveHypr(current.address, x, y);
        if (session === current) {
          current.x = x;
          current.y = y;
        }
      }
      return;
    }
    const cursor = electronCursor();
    if (!session || session !== current || !cursor || current.win.isDestroyed()) return;
    const x = Math.round(cursor.x - current.dx);
    const y = Math.round(cursor.y - current.dy);
    if (x === current.x && y === current.y) return;
    if (current.mode === 'sway') {
      const child = spawn('swaymsg', ['--', '[title="^Nub$"]', 'move', 'position', String(x), String(y)], {
        stdio: 'ignore',
      });
      child.on('error', () => {});
      child.unref();
    } else {
      const bounds = current.win.getBounds();
      current.win.setBounds({ x, y, width: bounds.width, height: bounds.height });
    }
    current.x = x;
    current.y = y;
  } catch (err) {
    if (session === current && !current.warned) {
      current.warned = true;
      console.error('nub drag failed', err);
    }
  } finally {
    if (session === current) current.busy = false;
  }
}

async function beginNubDrag() {
  const win = nubWindow();
  if (!win) return;
  finishDrag(false);
  const next = { win, busy: false, warned: false, x: null, y: null };
  session = next;
  // Open evdev before awaiting Hyprland IPC so a quick click release during
  // setup is not missed.
  openButtonWatch();
  try {
    if (hyprSocketPath()) {
      const client = await findHyprNub();
      if (!session || session !== next) return;
      if (!client) throw new Error('nub window is not in hyprland');
      const at = await prepareHyprWindow(client);
      const cursor = parsePair(await hyprRequest('cursorpos'));
      if (!session || session !== next) return;
      if (!cursor) {
        finishDrag(false);
        return;
      }
      next.mode = 'hypr';
      next.address = client.address;
      next.dx = cursor.x - at.x;
      next.dy = cursor.y - at.y;
      next.x = Math.round(at.x);
      next.y = Math.round(at.y);
    } else {
      const cursor = electronCursor();
      const bounds = win.getBounds();
      if (!cursor) {
        finishDrag(false);
        return;
      }
      next.mode = process.env.SWAYSOCK ? 'sway' : 'bounds';
      next.dx = cursor.x - bounds.x;
      next.dy = cursor.y - bounds.y;
      next.x = bounds.x;
      next.y = bounds.y;
    }
  } catch (err) {
    console.error('nub drag failed', err);
    if (session === next) finishDrag(false);
    return;
  }
  if (session !== next) return;
  if (buttonReleased()) {
    finishDrag(true);
    return;
  }
  timer = setInterval(() => {
    tick();
  }, 20);
}

if (!ipcMain.on.__granolaNubDrag) {
  const originalIpcOn = ipcMain.on;
  const wrappedIpcOn = function (channel, listener) {
    if (process.platform === 'linux' && channel === 'nub:end-drag') {
      return originalIpcOn.call(ipcMain, channel, (event, ...args) => {
        finishDrag(false);
        return listener(event, ...args);
      });
    }
    return originalIpcOn.call(ipcMain, channel, listener);
  };
  wrappedIpcOn.__granolaNubDrag = true;
  ipcMain.on = wrappedIpcOn;
  app.on('will-quit', () => finishDrag(false));
}

module.exports = {
  startDrag: beginNubDrag,
  finishDrag,
  default: { startDrag: beginNubDrag },
};
