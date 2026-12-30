// The meeting nub starts a drag on every mouse down via electron-click-drag-plugin.
// That addon calls XQueryPointer. On Wayland the native handle is not an X
// window, Xlib's default error handler calls exit(), and Granola dies mid-call,
// taking the unsaved transcript with it. A click is a mouse down, so both
// click and drag hit this path.
//
// Loaded at startup from dist-electron/main/index.js and re-exported by our
// electron-click-drag-plugin/index.js shim. Never block the main thread on a
// compositor round-trip: the compositor can be waiting to write a Wayland event
// back to this process, and a synchronous IPC call deadlocks it.

'use strict';

const { spawn } = require('child_process');
const fs = require('fs');
const net = require('net');
const { app, BrowserWindow, ipcMain, screen } = require('electron');

const BTN_LEFT = 0x110;
const EV_KEY = 1;
const INPUT_EVENT_SIZE = 24;
const DRAG_THRESHOLD_SQ = 9; // Matches Granola renderer's 3px click-vs-drag threshold.
const STALE_POINTER_MS = 120;
const RELEASE_GRACE_MS = 50;
const SWAY_IPC_MAGIC = Buffer.from('i3-ipc', 'ascii');
const SWAY_RUN_COMMAND = 0;
const SWAY_GET_TREE = 4;
const evdevBuf = Buffer.alloc(INPUT_EVENT_SIZE * 64);

let session = null;
let timer = null;
let graceTimer = null;
let gracePendingWin = null;
let inputFds = [];
let nubEndDragListener = null;
let hyprDispatchCache = { sockPath: null, style: null };
const winStateMap = new WeakMap();

function hyprSocketPath() {
  const sig = process.env.HYPRLAND_INSTANCE_SIGNATURE;
  const runtime = process.env.XDG_RUNTIME_DIR;
  if (!sig || !runtime) return null;
  const sockPath = `${runtime}/hypr/${sig}/.socket.sock`;
  return fs.existsSync(sockPath) ? sockPath : null;
}

function swaySocketPath() {
  const sockPath = process.env.SWAYSOCK;
  if (!sockPath) return null;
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

async function hyprDispatch(luaCmd, classicCmd) {
  const sockPath = hyprSocketPath();
  if (hyprDispatchCache.sockPath !== sockPath) {
    hyprDispatchCache = { sockPath, style: null };
  }
  if (hyprDispatchCache.style === 'classic') {
    const reply = await hyprRequest(classicCmd);
    if (!reply.startsWith('ok')) throw new Error(reply.trim() || 'hyprland dispatch failed');
    return;
  }
  const reply = await hyprRequest(luaCmd);
  if (reply.startsWith('ok')) {
    hyprDispatchCache.style = 'lua';
    return;
  }
  if (hyprDispatchCache.style === 'lua') {
    throw new Error(reply.trim() || 'hyprland dispatch failed');
  }
  const fallbackReply = await hyprRequest(classicCmd);
  if (fallbackReply.startsWith('ok')) {
    hyprDispatchCache.style = 'classic';
    return;
  }
  throw new Error(fallbackReply.trim() || reply.trim() || 'hyprland dispatch failed');
}

function swayIpc(type, payload = '') {
  const sockPath = swaySocketPath();
  if (!sockPath) return Promise.reject(new Error('no sway socket'));
  return new Promise((resolve, reject) => {
    const body = Buffer.from(payload, 'utf8');
    const header = Buffer.alloc(14);
    SWAY_IPC_MAGIC.copy(header, 0);
    header.writeUInt32LE(body.length, 6);
    header.writeUInt32LE(type, 10);

    const sock = net.createConnection(sockPath);
    let buf = Buffer.alloc(0);
    let settled = false;
    const done = (err, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timerId);
      sock.destroy();
      if (err) reject(err);
      else resolve(value);
    };
    const timerId = setTimeout(() => {
      done(new Error(`sway ipc timed out (type=${type})`));
    }, 400);

    sock.on('connect', () => {
      sock.write(Buffer.concat([header, body]));
    });
    sock.on('data', (chunk) => {
      buf = buf.length === 0 ? chunk : Buffer.concat([buf, chunk]);
      if (buf.length < 14) return;
      if (!buf.subarray(0, 6).equals(SWAY_IPC_MAGIC)) {
        done(new Error('invalid sway ipc reply'));
        return;
      }
      const len = buf.readUInt32LE(6);
      if (buf.length < 14 + len) return;
      try {
        done(null, JSON.parse(buf.subarray(14, 14 + len).toString('utf8')));
      } catch (err) {
        done(err);
      }
    });
    sock.on('error', (err) => done(err));
    sock.on('end', () => done(new Error('sway ipc closed early')));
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

function walkSwayTree(node, inFloating) {
  if (!node || typeof node !== 'object') return null;
  const floatingHere = inFloating || node.type === 'floating_con';
  if (node.pid === process.pid && node.name === 'Nub' && Number.isInteger(node.id)) {
    const rect = node.rect && Number.isFinite(node.rect.x) && Number.isFinite(node.rect.y)
      ? {
          x: Math.round(node.rect.x),
          y: Math.round(node.rect.y),
          width: Math.round(node.rect.width || 0),
          height: Math.round(node.rect.height || 0),
        }
      : null;
    return { id: node.id, floating: floatingHere, rect };
  }
  if (Array.isArray(node.floating_nodes)) {
    for (const child of node.floating_nodes) {
      const hit = walkSwayTree(child, true);
      if (hit) return hit;
    }
  }
  if (Array.isArray(node.nodes)) {
    for (const child of node.nodes) {
      const hit = walkSwayTree(child, inFloating);
      if (hit) return hit;
    }
  }
  return null;
}

async function findSwayNub() {
  const tree = await swayIpc(SWAY_GET_TREE);
  return walkSwayTree(tree, false);
}

function keyCapHasBtnLeft(capText) {
  const words = String(capText).trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return false;
  const wordBits = process.arch.includes('64') ? 64 : 32;
  const wordFromRight = Math.floor(BTN_LEFT / wordBits);
  const bitInWord = BigInt(BTN_LEFT % wordBits);
  const idx = words.length - 1 - wordFromRight;
  if (idx < 0) return false;
  try {
    return (BigInt(`0x${words[idx]}`) & (1n << bitInWord)) !== 0n;
  } catch {
    return false;
  }
}

function isPointerEventNode(name) {
  const capPath = `/sys/class/input/${name}/device/capabilities/key`;
  try {
    return keyCapHasBtnLeft(fs.readFileSync(capPath, 'utf8'));
  } catch {
    // If sysfs is unavailable (e.g. restricted container), don't assume anything.
    return !fs.existsSync('/sys/class/input');
  }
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

function hasPointerEvdev() {
  return inputFds.length > 0;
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
    if (!isPointerEventNode(name)) continue;
    try {
      inputFds.push(fs.openSync(`/dev/input/${name}`, fs.constants.O_RDONLY | fs.constants.O_NONBLOCK));
    } catch {
      // Stock Omarchy drops input-group membership; before-mouse-event hooks
      // and pointer-liveness checks handle release when evdev is unreadable.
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

function clearGraceTimer() {
  if (graceTimer) clearTimeout(graceTimer);
  graceTimer = null;
  gracePendingWin = null;
}

function notifyDragEnded(win) {
  if (!win || win.isDestroyed()) return;
  try {
    win.webContents.send('nub:drag-ended');
  } catch {
    // window closed while notifying renderer
  }
  if (typeof nubEndDragListener === 'function') {
    try {
      nubEndDragListener({ sender: win.webContents });
    } catch (err) {
      console.error('nub end-drag notify failed', err);
    }
  }
}

function trackWindowPosition(win, x, y) {
  if (!win || win.isDestroyed() || !Number.isFinite(x) || !Number.isFinite(y)) return;
  const state = ensureWindowHooks(win);
  state.trackedPos = { x: Math.round(x), y: Math.round(y) };
  if (typeof win.getBounds === 'function' && !win.getBounds.__granolaWaylandBounds) {
    const origGetBounds = win.getBounds.bind(win);
    const wrappedGetBounds = function () {
      const b = origGetBounds();
      const saved = state.trackedPos;
      // On native Wayland, Electron's getBounds() always reports origin (0, 0)
      // even after setBounds(). Report the compositor-tracked origin so Granola's
      // xKe() persists the real display, edge, and bounds.
      if (saved && b && b.x === 0 && b.y === 0) {
        return { x: saved.x, y: saved.y, width: b.width, height: b.height };
      }
      return b;
    };
    wrappedGetBounds.__granolaWaylandBounds = true;
    win.getBounds = wrappedGetBounds;
  }
}

function rememberInElectron(win) {
  if (!session || session.x == null || session.y == null || !win || win.isDestroyed()) return;
  if (session.mode !== 'bounds') {
    trackWindowPosition(win, session.x, session.y);
  }
  const bounds = win.getBounds();
  try {
    win.setBounds({ x: session.x, y: session.y, width: bounds.width, height: bounds.height });
  } catch {
    // Wayland ignores programmatic moves. The compositor position is already updated.
  }
}

function finishDrag(notifyRenderer = false) {
  clearGraceTimer();
  const win = session && session.win;
  if (timer) clearInterval(timer);
  timer = null;
  stopInputWatch();
  rememberInElectron(win);
  session = null;
  if (notifyRenderer && win && !win.isDestroyed()) {
    notifyDragEnded(win);
  }
}

// Stop movement immediately when before-mouse-event sees mouseUp, but give the
// renderer a brief grace window to deliver its normal nub:end-drag IPC first so
// DOM onMouseUp can still distinguish click vs drag cleanly.
function stopDragWithGrace(win) {
  const activeWin = (session && session.win) || win;
  finishDrag(false);
  if (!activeWin || activeWin.isDestroyed()) return;
  gracePendingWin = activeWin;
  graceTimer = setTimeout(() => {
    const target = gracePendingWin;
    graceTimer = null;
    gracePendingWin = null;
    notifyDragEnded(target);
  }, RELEASE_GRACE_MS);
}

function ensureWindowHooks(win) {
  let state = winStateMap.get(win);
  if (state) return state;
  state = {
    mouseDown: false,
    sawMouseEvents: false,
    lastPointerAt: 0,
    downPos: null,
    movePos: null,
    trackedPos: null,
  };
  winStateMap.set(win, state);

  if (win.webContents && typeof win.webContents.on === 'function') {
    win.webContents.on('before-mouse-event', (_event, mouse) => {
      if (!mouse || typeof mouse.type !== 'string') return;
      state.sawMouseEvents = true;
      const now = Date.now();

      if (mouse.type === 'mouseDown') {
        if (!mouse.button || mouse.button === 'left') {
          state.mouseDown = true;
          state.lastPointerAt = now;
          if (Number.isFinite(mouse.x) && Number.isFinite(mouse.y)) {
            state.downPos = { x: mouse.x, y: mouse.y };
            state.movePos = { x: mouse.x, y: mouse.y };
          }
        }
        return;
      }

      if (mouse.type === 'mouseUp') {
        if (!mouse.button || mouse.button === 'left') {
          state.mouseDown = false;
          if (session && session.win === win) {
            stopDragWithGrace(win);
          }
        }
        return;
      }

      if (mouse.type === 'mouseMove') {
        if (mouse.button === 'none') {
          state.mouseDown = false;
          if (session && session.win === win) {
            finishDrag(true);
          }
          return;
        }
        state.mouseDown = true;
        state.lastPointerAt = now;
        if (Number.isFinite(mouse.x) && Number.isFinite(mouse.y)) {
          state.movePos = { x: mouse.x, y: mouse.y };
        }
        if (session && session.win === win) {
          session.staleSince = 0;
          if (session.mode === 'sway-cursor') {
            handleSwayCursorMove(session, mouse.x, mouse.y);
          }
        }
        return;
      }

      if (mouse.type === 'mouseLeave') {
        if (session && session.win === win) {
          // On Wayland an implicit grab holds pointer focus while the button is
          // pressed, so mouseLeave means release outside or compositor grab.
          if (session.mode !== 'bounds' || !hasPointerEvdev()) {
            state.mouseDown = false;
            finishDrag(true);
          }
        }
      }
    });
  }

  if (typeof win.on === 'function') {
    const endOnWindowEvent = () => {
      state.mouseDown = false;
      if (session && session.win === win) {
        finishDrag(true);
      }
    };
    win.on('blur', endOnWindowEvent);
    win.on('hide', endOnWindowEvent);
    win.on('closed', () => {
      state.mouseDown = false;
      if (session && session.win === win) {
        finishDrag(false);
      } else if (gracePendingWin === win) {
        clearGraceTimer();
      }
    });
  }

  return state;
}

async function moveHypr(address, x, y) {
  await hyprDispatch(
    `dispatch hl.dsp.window.move({ x = ${x}, y = ${y}, window = "address:${address}" })`,
    `dispatch movewindowpixel exact ${x} ${y},address:${address}`,
  );
}

async function prepareHyprWindow(current) {
  if (current.prepared) return;
  if (current.needsFloat) {
    await hyprDispatch(
      `dispatch hl.dsp.window.float({ window = "address:${current.address}", action = "on" })`,
      `dispatch togglefloating address:${current.address}`,
    );
    if (current.size) {
      const w = Math.round(current.size.x);
      const h = Math.round(current.size.y);
      await hyprDispatch(
        `dispatch hl.dsp.window.resize({ x = ${w}, y = ${h}, window = "address:${current.address}" })`,
        `dispatch resizewindowpixel exact ${w} ${h},address:${current.address}`,
      );
    }
  }
  current.prepared = true;
}

async function sendSwayCommand(command) {
  if (swaySocketPath()) {
    const reply = await swayIpc(SWAY_RUN_COMMAND, command);
    const failed = Array.isArray(reply) && reply.find((entry) => entry && entry.success === false);
    if (failed) throw new Error(failed.error || 'sway command failed');
    return;
  }
  const child = spawn('swaymsg', ['--', command], { stdio: 'ignore' });
  child.on('error', () => {});
  child.unref();
}

async function handleSwayCursorMove(current, mx, my) {
  if (!session || session !== current || !Number.isFinite(mx) || !Number.isFinite(my)) return;
  if (!current.win || current.win.isDestroyed()) {
    finishDrag(false);
    return;
  }
  if (!current.grabPos) {
    current.grabPos = { x: mx, y: my };
    return;
  }
  if (!current.moved) {
    const mdx = mx - current.grabPos.x;
    const mdy = my - current.grabPos.y;
    if (mdx * mdx + mdy * mdy <= DRAG_THRESHOLD_SQ) return;
  } else {
    // Ignore the synthetic pointer event emitted right after Sway centers the
    // window under the cursor.
    const cx = current.winWidth / 2;
    const cy = current.winHeight / 2;
    if (Math.abs(mx - cx) <= 2 && Math.abs(my - cy) <= 2) return;
  }

  const now = Date.now();
  if (current.busy || now - current.lastMoveAt < 16) return;
  if (buttonReleased()) {
    finishDrag(true);
    return;
  }
  current.busy = true;
  current.lastMoveAt = now;
  try {
    const selector = current.conId != null ? `[con_id=${current.conId}]` : `[pid=${process.pid} title="^Nub$"]`;
    const cmd = current.prepared
      ? `${selector} move position cursor`
      : `${selector} floating enable, move position cursor`;
    await sendSwayCommand(cmd);
    if (session !== current) return;
    current.prepared = true;
    current.moved = true;
    const updated = await findSwayNub().catch(() => null);
    if (session === current && updated && updated.rect) {
      current.x = updated.rect.x;
      current.y = updated.rect.y;
      if (updated.rect.width > 0) current.winWidth = updated.rect.width;
      if (updated.rect.height > 0) current.winHeight = updated.rect.height;
      trackWindowPosition(current.win, current.x, current.y);
    }
  } catch (err) {
    if (session === current && !current.warned) {
      current.warned = true;
      console.error('nub drag failed', err);
    }
  } finally {
    if (session === current) current.busy = false;
  }
}

function isReleaseDetected(current) {
  if (buttonReleased()) return true;
  const state = winStateMap.get(current.win);
  return Boolean(state && state.sawMouseEvents && !state.mouseDown);
}

async function tick() {
  const current = session;
  if (!current) return;
  if (!current.win || current.win.isDestroyed()) {
    finishDrag(false);
    return;
  }
  if (current.busy) return;
  if (isReleaseDetected(current)) {
    finishDrag(true);
    return;
  }
  if (current.mode === 'sway-cursor') return;

  current.busy = true;
  try {
    if (current.mode === 'hypr') {
      const cursor = parsePair(await hyprRequest('cursorpos'));
      if (!session || session !== current || !cursor) return;
      if (isReleaseDetected(current)) {
        finishDrag(true);
        return;
      }

      const now = Date.now();
      const cursorMoved = cursor.x !== current.lastCursorX || cursor.y !== current.lastCursorY;
      const state = winStateMap.get(current.win);
      if (!hasPointerEvdev() && state && state.sawMouseEvents && cursorMoved) {
        if (state.lastPointerAt < current.lastCursorPollAt) {
          if (!current.staleSince) {
            current.staleSince = now;
          } else if (now - current.staleSince >= STALE_POINTER_MS) {
            state.mouseDown = false;
            finishDrag(true);
            return;
          }
        } else {
          current.staleSince = 0;
        }
      }
      current.lastCursorX = cursor.x;
      current.lastCursorY = cursor.y;
      current.lastCursorPollAt = now;

      if (!current.moved) {
        const mdx = cursor.x - current.startCursorX;
        const mdy = cursor.y - current.startCursorY;
        if (mdx * mdx + mdy * mdy <= DRAG_THRESHOLD_SQ) return;
        await prepareHyprWindow(current);
        if (!session || session !== current || isReleaseDetected(current)) {
          if (session === current) finishDrag(true);
          return;
        }
        current.moved = true;
      }

      const x = Math.round(cursor.x - current.dx);
      const y = Math.round(cursor.y - current.dy);
      if (x !== current.x || y !== current.y) {
        await moveHypr(current.address, x, y);
        if (session === current) {
          current.x = x;
          current.y = y;
          trackWindowPosition(current.win, x, y);
        }
      }
      return;
    }

    const cursor = electronCursor();
    if (!session || session !== current || !cursor || current.win.isDestroyed()) return;
    if (!current.moved) {
      const mdx = cursor.x - current.startCursorX;
      const mdy = cursor.y - current.startCursorY;
      if (mdx * mdx + mdy * mdy <= DRAG_THRESHOLD_SQ) return;
      current.moved = true;
    }
    const x = Math.round(cursor.x - current.dx);
    const y = Math.round(cursor.y - current.dy);
    if (x === current.x && y === current.y) return;
    if (current.mode === 'sway-abs') {
      const selector = current.conId != null ? `[con_id=${current.conId}]` : `[pid=${process.pid} title="^Nub$"]`;
      const cmd = current.prepared
        ? `${selector} move position ${x} ${y}`
        : `${selector} floating enable, move position ${x} ${y}`;
      await sendSwayCommand(cmd);
      if (session === current) {
        current.prepared = true;
        current.x = x;
        current.y = y;
        trackWindowPosition(current.win, x, y);
      }
    } else {
      const bounds = current.win.getBounds();
      current.win.setBounds({ x, y, width: bounds.width, height: bounds.height });
      current.x = x;
      current.y = y;
    }
  } catch (err) {
    if (session === current && !current.warned) {
      current.warned = true;
      console.error('nub drag failed', err);
    }
  } finally {
    if (session === current) current.busy = false;
  }
}

async function beginNubDrag(explicitWin) {
  const win = explicitWin && !explicitWin.isDestroyed() ? explicitWin : nubWindow();
  if (!win) return;
  const state = ensureWindowHooks(win);
  finishDrag(false);
  if (state.sawMouseEvents && !state.mouseDown) return;

  const now = Date.now();
  const next = {
    win,
    busy: false,
    warned: false,
    moved: false,
    prepared: true,
    needsFloat: false,
    staleSince: 0,
    lastCursorPollAt: now,
    lastMoveAt: 0,
    x: null,
    y: null,
  };
  session = next;
  // Open evdev before awaiting compositor IPC so a quick click release during
  // setup is not missed when input-group access is present.
  openButtonWatch();
  try {
    if (hyprSocketPath()) {
      const client = await findHyprNub();
      if (!session || session !== next) return;
      if (!client) throw new Error('nub window is not in hyprland');
      const at = pointOf(client.at);
      if (!at) throw new Error('nub has no hyprland position');
      const cursor = parsePair(await hyprRequest('cursorpos'));
      if (!session || session !== next) return;
      if (!cursor) {
        finishDrag(false);
        return;
      }
      next.mode = 'hypr';
      next.address = client.address;
      next.needsFloat = client.floating === false;
      next.prepared = !next.needsFloat;
      next.size = pointOf(client.size);
      next.startCursorX = cursor.x;
      next.startCursorY = cursor.y;
      next.lastCursorX = cursor.x;
      next.lastCursorY = cursor.y;
      next.dx = cursor.x - at.x;
      next.dy = cursor.y - at.y;
      next.x = Math.round(at.x);
      next.y = Math.round(at.y);
      trackWindowPosition(win, next.x, next.y);
    } else if (swaySocketPath()) {
      const swayWin = await findSwayNub().catch(() => null);
      if (!session || session !== next) return;
      const cursor = electronCursor();
      const bounds = win.getBounds();
      const rect = (swayWin && swayWin.rect) || bounds;
      next.conId = swayWin ? swayWin.id : null;
      next.prepared = swayWin ? swayWin.floating : true;
      next.x = rect.x;
      next.y = rect.y;
      next.winWidth = rect.width || bounds.width || 34;
      next.winHeight = rect.height || bounds.height || 80;
      if (swayWin && swayWin.rect) {
        trackWindowPosition(win, swayWin.rect.x, swayWin.rect.y);
      }
      if (cursor) {
        next.mode = 'sway-abs';
        next.startCursorX = cursor.x;
        next.startCursorY = cursor.y;
        next.dx = cursor.x - rect.x;
        next.dy = cursor.y - rect.y;
      } else {
        next.mode = 'sway-cursor';
        next.grabPos = state.downPos || state.movePos || null;
      }
    } else {
      const cursor = electronCursor();
      const bounds = win.getBounds();
      if (!cursor) {
        finishDrag(false);
        return;
      }
      next.mode = 'bounds';
      next.startCursorX = cursor.x;
      next.startCursorY = cursor.y;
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
  if (isReleaseDetected(next)) {
    finishDrag(true);
    return;
  }
  if (next.mode === 'sway-cursor' && state.movePos && next.grabPos) {
    handleSwayCursorMove(next, state.movePos.x, state.movePos.y);
  }
  if (next.mode !== 'sway-cursor' || hasPointerEvdev()) {
    timer = setInterval(() => {
      tick();
    }, 20);
  }
}

if (!ipcMain.on.__granolaNubDrag) {
  const originalIpcOn = ipcMain.on;
  const wrappedIpcOn = function (channel, listener) {
    if (process.platform === 'linux' && channel === 'nub:start-drag') {
      return originalIpcOn.call(ipcMain, channel, (event) => {
        const win = nubWindow();
        if (!win || win.isDestroyed() || event.sender !== win.webContents) return;
        const state = ensureWindowHooks(win);
        if (state.sawMouseEvents && !state.mouseDown) return;
        beginNubDrag(win);
      });
    }
    if (process.platform === 'linux' && channel === 'nub:end-drag') {
      nubEndDragListener = listener;
      return originalIpcOn.call(ipcMain, channel, (event, ...args) => {
        clearGraceTimer();
        const win = nubWindow();
        if (win) {
          const state = ensureWindowHooks(win);
          state.mouseDown = false;
        }
        finishDrag(false);
        return listener(event, ...args);
      });
    }
    return originalIpcOn.call(ipcMain, channel, listener);
  };
  wrappedIpcOn.__granolaNubDrag = true;
  ipcMain.on = wrappedIpcOn;
  app.on('browser-window-created', (_event, win) => {
    try {
      if (!win.isDestroyed() && win.getTitle() === 'Nub') {
        ensureWindowHooks(win);
      }
    } catch {
      // ignore destroyed or inaccessible windows
    }
  });
  app.on('will-quit', () => finishDrag(false));
}

module.exports = {
  startDrag: beginNubDrag,
  finishDrag,
  default: { startDrag: beginNubDrag },
};
