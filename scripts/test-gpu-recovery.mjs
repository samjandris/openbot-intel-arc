// Run the reviewed ASAR code, including monitor, timers, file format, platform
// detection and both loop handlers. Only OS/Electron boundaries are synthetic.
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { runInNewContext } from 'node:vm';

const runtime = readFileSync(new URL('./graphics-runtime.mjs', import.meta.url), 'utf8')
  .replace(/^import .*;$/gm, '').replace('export function', 'function');
const now = 1_800_000_000_000;
const age = 3 * 86400000;
const record = { version: 2, chromium: '152', appVersion: '0.98.1', writtenAt: now };
const crash = '/fixture/gpu-crash.json';
const start = '/fixture/gpu-start.json';
const loop = '/fixture/gpu-restart-loop.json';
const limit = 'disable-gpu-process-crash-limit';
const unsafe = 'enable-unsafe-swiftshader';
const plain = value => JSON.parse(JSON.stringify(value));

function launch(source, {
  server = true, opt = '1', disable, owner = true, platform = 'linux', moved = false,
  records = {}, mtime = now, dump, ozone = '', env = {}, device = {}, version = '0.98.1',
  browser, ready = true,
} = {}) {
  let clock = now;
  const files = new Map(Object.entries(records).map(([name, data]) =>
    [name, { data: typeof data === 'string' ? data : JSON.stringify(data), mtimeMs: mtime }]));
  const writes = [];
  const switches = new Map([['ozone-platform', ozone], ['enable-features', 'Existing']]);
  const removed = [];
  const timers = new Map();
  const callbacks = [];
  const powerMonitor = new EventEmitter();
  const app = new EventEmitter();
  let disabled = 0;
  let quits = 0;
  Object.assign(app, {
    commandLine: {
      appendSwitch: (key, value = '') => switches.set(key, value),
      getSwitchValue: key => switches.get(key) ?? '',
      removeSwitch: key => { removed.push(key); switches.delete(key); },
      hasSwitch: key => switches.has(key),
    },
    getVersion: () => version, getPath: key => '/' + key,
    whenReady: () => ({ then: fn => { callbacks.push(fn); return Promise.resolve(); } }),
    quit: () => { quits++; app.emit('before-quit'); },
    disableHardwareAcceleration: () => disabled++,
    getGPUFeatureStatus: () => ({ gpu_compositing: 'enabled', webgl: 'enabled', ...browser?.features }),
    getGPUInfo: async () => ({}),
  });
  const context = {
    app, powerMonitor, join, dirname, Error,
    process: { platform, versions: { chrome: '152.1' }, getuid: () => device.uid ?? 1000,
      getgid: () => device.gid ?? 1000,
      env: { OPENBOT_SERVER_GPU: opt, OPENBOT_DISABLE_GPU: disable, OPENBOT_GPU_SELF_TEST: '1', ...env } },
    Date: { now: () => clock }, performance: { now: () => clock - now },
    setTimeout: (fn, ms) => { timers.set(fn, clock + ms); return fn; },
    clearTimeout: fn => timers.delete(fn),
    createOpenBotLogger: () => ({ warn() {}, error() {} }), toLogValue: String,
    // Effect primitives used by the real countCrashDumps in the imported chunk.
    runSync: value => value, try_: operation => ({ pipe: () => operation.try() }), orElseSucceed() {},
    readdirSync: path => path === '/crashDumps' && dump !== undefined
      ? [{ name: 'example.dmp', isDirectory: () => false, isFile: () => true }] : [],
    mkdirSync() {}, existsSync: name => files.has(name), rmSync: name => files.delete(name),
    statSync: name => name === '/crashDumps/example.dmp' ? { mtimeMs: dump } : files.get(name),
    readFileSync(name) {
      if (name === '/sys/class/drm/renderD128/device/vendor') return device.vendor ?? '0x8086';
      if (name === '/sys/class/drm/renderD128/device/device') return device.id ?? '0x56a5';
      if (!files.has(name)) throw Object.assign(new Error(name), { code: 'ENOENT' });
      return files.get(name).data;
    },
    writeFileSync(name, data) {
      writes.push(name);
      files.set(name, { data, mtimeMs: clock });
    },
    lstatSync(name) {
      if (device.missing || name !== '/dev/dri/renderD128') throw new Error('missing node');
      return { isCharacterDevice: () => !device.regular, rdev: device.rdev ?? 0xe280 };
    },
    constants: { R_OK: 4, W_OK: 2 },
    accessSync(name, flags) {
      if (device.denied || name !== '/dev/dri/renderD128' || flags !== 6) throw new Error('denied');
    },
    // Reporting has its own tests below. No real timer, device, network or profile.
    mkdtemp: () => new Promise(() => {}),
    ...browser?.mocks,
  };
  const options = { userDataPath: '/fixture', server, ownsInstance: owner, movedForSoftwareRendering: moved };
  const mode = runInNewContext(runtime + '\n' + source + '\nconfigureLinuxGpu(options)', { ...context, options });
  function onReady() { return Promise.all(callbacks.splice(0).map(callback => callback())); }
  if (ready) onReady();
  return {
    mode: plain(mode), disabled, switches, removed, writes, app, powerMonitor, onReady,
    get quits() { return quits; },
    read: name => files.has(name) ? JSON.parse(files.get(name).data) : undefined,
    advance(ms) {
      clock += ms;
      for (const [fn, due] of timers) if (due <= clock) { timers.delete(fn); fn(); }
    },
    exit(n, reason = 'crashed', exitCode = 1, type = 'GPU') {
      for (let i = 0; i < n; i++) app.emit('child-process-gone', {}, { type, reason, exitCode });
    },
  };
}

export async function testRecovery({ helpers, upstream, patched }) {
  const run = options => launch(helpers + '\n' + patched, options);
  function expect(options, reason, hardware = false) {
    const result = run(options);
    assert.deepEqual(result.mode, { reason, hardwareAcceleration: hardware }, JSON.stringify(options));
    assert.equal(result.disabled, hardware ? 0 : 1);
    return result;
  }
  // Compare against the actual original module, including writes and switches.
  for (const options of [
    { opt: '0' }, { opt: null, records: { [crash]: record, [start]: record } },
    { opt: 'true', records: { [loop]: record } }, { opt: '0', disable: '1' },
    { platform: 'darwin' }, { server: false }, { server: false, disable: '0', records: { [crash]: record } },
    { server: false, records: { [crash]: { ...record, platform: 'wayland' } } },
    { server: false, records: { [crash]: record }, env: { WAYLAND_DISPLAY: 'wayland-0' } },
  ]) {
    function trace(state) {
      state.exit(6);
      state.advance(30000);
      state.exit(4);
      return [state.mode, state.disabled, [...state.switches], state.removed, state.writes,
        state.read(crash), state.read(start), state.read(loop), state.quits];
    }
    assert.deepEqual(trace(run(options)), trace(launch(helpers + '\n' + upstream, options)));
  }
  const arc = expect({}, 'default', true);
  assert.equal(arc.switches.get('use-angle'), 'vulkan');
  assert.equal(arc.switches.get('use-vulkan'), 'native');
  assert.equal(arc.switches.get('enable-features'), 'Existing,Vulkan');
  for (const flag of [unsafe, 'disable-gpu-compositing', 'no-sandbox', 'disable-gpu-sandbox', 'ignore-gpu-blocklist']) {
    assert.ok(!arc.switches.has(flag));
  }
  for (const device of [{ missing: true }, { regular: true }, { denied: true }, { rdev: 0xe281 },
    { vendor: '0x1002' }, { id: '0x56a6' }, { uid: 0 }, { gid: 0 }]) {
    const mismatch = expect({ device }, 'render-device-mismatch');
    assert.ok(!mismatch.switches.has('use-vulkan'));
    assert.deepEqual(mismatch.writes, []);
  }
  console.log('PASS: original server, desktop and non-Linux parity, opt-in Vulkan and DRM/identity rejection.');

  for (const path of [crash, start]) {
    const active = path === crash ? 'gpu-process-crash' : 'unfinished-start';
    const current = { ...record, retried: true };
    for (const change of [{}, { writtenAt: now - age + 1 }, { writtenAt: now + age - 1 },
      { writtenAt: null }, { appVersion: '' }, { appVersion: undefined, writtenAt: undefined }]) {
      expect({ records: { [path]: { ...current, ...change } }, disable: '0' }, active);
    }
    for (const change of [{ chromium: '151' }, { appVersion: '0.97.0' }, { version: 1 },
      { chromium: 152 }, { writtenAt: now - age }]) {
      expect({ records: { [path]: { ...current, ...change } } }, 'default', true);
    }
    expect({ records: { [path]: '{bad json' } }, 'default', true);
    expect({ records: { [path]: current }, mtime: now - age }, 'default', true);
    expect({ records: { [path]: { ...current, writtenAt: now + age } }, mtime: now + age }, 'default', true);
    expect({ records: { [path]: { ...current, writtenAt: now + age } } }, active); // clamped to mtime
  }
  const oldLoop = { ...record, appVersion: '0.90.0', writtenAt: now - age };
  for (const opt of ['0', '1']) {
    const blocked = expect({ opt, disable: '0', records: { [loop]: oldLoop, [crash]: record } }, 'server-gpu-restart-loop');
    assert.ok(!blocked.switches.has(unsafe));
    assert.deepEqual(blocked.writes, []);
    const off = expect({ opt, disable: '1', records: { [loop]: record } }, 'environment-off');
    assert.ok(!off.switches.has(unsafe));
  }
  expect({ records: { [loop]: { ...record, chromium: '151' } } }, 'default', true);
  expect({ records: { [start]: record }, dump: now }, 'unfinished-start');
  const retry = expect({ records: { [start]: record }, dump: now - 1 }, 'unfinished-start-retry', true);
  assert.deepEqual(retry.read(start), { ...record, retried: true });
  expect({ records: { [start]: retry.read(start) } }, 'unfinished-start');
  console.log('PASS: version/Chromium, 3-day boundary and mtime clamp, crash dumps, retry and restart-loop precedence.');

  const wayland = { ...record, platform: 'wayland' };
  expect({ records: { [crash]: wayland }, moved: true, disable: '0' }, 'gpu-process-crash');
  for (const [ozone, env, x11] of [
    ['', {}, true], ['', { WAYLAND_SOCKET: '4' }, false], ['', { WAYLAND_DISPLAY: 'wayland-0' }, false],
    ['', { XDG_SESSION_TYPE: 'X11', WAYLAND_DISPLAY: 'wayland-0' }, true],
    [' X11 ', { XDG_SESSION_TYPE: 'wayland' }, true], [' Wayland ', { XDG_SESSION_TYPE: 'x11' }, false],
  ]) {
    expect({ server: false, ozone, env, records: { [crash]: wayland } },
      x11 ? 'wayland-gpu-process-crash' : 'gpu-process-crash', x11);
  }
  const legacy = expect({ server: false, moved: true, records: { [crash]: record } }, 'wayland-gpu-process-crash', true);
  legacy.advance(30000);
  assert.deepEqual(legacy.read(crash), wayland);
  expect({ server: false, records: { [crash]: { ...wayland, writtenAt: now - 1 },
    [start]: { ...record, retried: true } } }, 'unfinished-start');
  console.log('PASS: packaged X11/Ozone resolution, desktop Wayland attribution and server crash fallback.');

  assert.deepEqual(arc.read(start), record);
  assert.ok(arc.switches.has(limit));
  arc.exit(10, 'clean-exit');
  arc.exit(10, 'abnormal-exit', 8704);
  arc.exit(10, 'crashed', 1, 'Utility');
  arc.exit(2);
  for (const reason of ['oom', 'launch-failed', 'abnormal-exit']) arc.exit(1, reason);
  assert.deepEqual(arc.writes, [start]);
  assert.equal(arc.quits, 0);
  arc.advance(1);
  arc.exit(1);
  const persisted = { ...record, platform: 'x11', writtenAt: now + 1 };
  assert.deepEqual(arc.read(crash), persisted);
  assert.deepEqual(arc.removed, [limit]);
  arc.advance(29998);
  assert.ok(arc.read(start));
  arc.advance(1);
  assert.equal(arc.read(start), undefined);
  assert.deepEqual(arc.read(crash), persisted);
  arc.exit(3);
  assert.deepEqual(arc.writes, [start, crash]);
  assert.deepEqual(arc.removed, [limit]);
  assert.equal(arc.quits, 0);
  arc.exit(3);
  assert.equal(arc.quits, 1);
  assert.deepEqual(arc.writes, [start, crash]);
  expect({ records: { [crash]: persisted } }, 'gpu-process-crash');

  for (const [ms, persist] of [[599999, true], [600000, false]]) {
    const state = run();
    state.exit(5);
    state.advance(ms);
    state.exit(1);
    assert.equal(Boolean(state.read(crash)), persist);
  }
  for (const [ms, quit] of [[59999, 1], [60000, 0]]) {
    for (const opt of ['0', '1']) {
      const state = run({ opt });
      state.exit(9, 'killed');
      state.advance(ms);
      state.exit(1, 'killed');
      assert.equal(state.quits, quit);
      assert.equal(state.read(crash), undefined);
      if (opt === '0' && quit) assert.deepEqual(state.read(loop), { ...record, writtenAt: now + ms });
      else assert.equal(state.read(loop), undefined);
    }
  }
  const mixed = run();
  mixed.exit(9, 'killed');
  mixed.exit(1, 'oom');
  assert.equal(mixed.quits, 1);
  assert.deepEqual(mixed.writes, [start, crash]);
  assert.equal(mixed.read(start), undefined);
  const fallback = run({ records: { [crash]: record } });
  fallback.exit(10);
  assert.equal(fallback.quits, 1);
  assert.deepEqual(fallback.writes, []);
  console.log('PASS: ignored exits, 6 crashes in 600s persist once, 10 unexpected exits in 60s quit, mixed and stock loops.');

  const stale = run({ records: { [crash]: { ...record, appVersion: '0.97.0' } } });
  stale.advance(30000);
  assert.equal(stale.read(crash), undefined);
  for (const opt of ['0', '1']) {
    const secondary = run({ owner: false, opt });
    secondary.exit(12);
    assert.deepEqual(secondary.writes, []);
    assert.equal(secondary.quits, 0);
  }
  for (const ready of [false, true]) {
    const stopped = run({ ready });
    stopped.app.emit('before-quit');
    stopped.onReady();
    stopped.exit(10);
    stopped.advance(30000);
    assert.equal(stopped.read(start), undefined);
    assert.deepEqual(stopped.writes, [start]);
    assert.equal(stopped.quits, 0);
  }
  const shutdown = run();
  shutdown.powerMonitor.emit('shutdown');
  shutdown.exit(10);
  shutdown.advance(30000);
  assert.deepEqual(shutdown.read(start), record);
  assert.equal(shutdown.quits, 0);
  console.log('PASS: owner-only monitoring, 30s confirmation, stale cleanup, before-quit and shutdown.');
  await testBrowserReport(run);
}

// Drive the installed fixture's decision logic with synthetic Electron responses.
// This checks the acceptance criteria, never claims that a GPU or sandbox ran.
async function testBrowserReport(run) {
  async function report({ prefs, flag, device, features, renderer = 'ANGLE Intel Arc A380',
    pixel = [0, 255, 0, 255], frames = true, input = 'a380-check', path = '/second' } = {}) {
    let result;
    let attached = false;
    let viewPreferences;
    const contents = new EventEmitter();
    const debug = new EventEmitter();
    Object.assign(debug, {
      attach() { attached = true; }, isAttached: () => attached, detach() { attached = false; },
      async sendCommand(method, params) {
        if (method === 'Page.startScreencast' && frames) {
          debug.emit('message', {}, 'Page.screencastFrame', { data: 'a'.repeat(128), sessionId: 1 });
        }
        if (method === 'Input.dispatchMouseEvent' && params.x === 280 && params.type === 'mouseReleased') {
          contents.emit('did-finish-load');
        }
      },
    });
    Object.assign(contents, {
      debugger: debug, close() {}, isDestroyed: () => false,
      loadURL: async url => assert.equal(url, 'http://127.0.0.1:1234/first'),
      getURL: () => 'http://127.0.0.1:1234' + path + '?value=a380-check',
      executeJavaScript: async script => script === 'window.testRenderer' ? renderer :
        script === 'window.testFrames' ? 12 : input,
      capturePage: async () => ({
        toBitmap: () => ({ subarray: () => pixel }), getSize: () => ({ width: 640, height: 480 }), toPNG: () => [],
      }),
      getLastWebPreferences: () => ({ ...viewPreferences, ...prefs }),
    });
    const mocks = {
      mkdtemp: async () => '/tmp/fixture', delay: async () => {}, URL,
      writeFile: async (file, data, options) => {
        assert.equal(options.mode, 0o600);
        if (file === '/tmp/fixture/report.json') result = JSON.parse(data);
      },
      createServer: () => ({
        unref() {}, once() {}, closeAllConnections() {}, close: done => done(), address: () => ({ port: 1234 }),
        listen(port, host, done) { assert.equal(host, '127.0.0.1'); assert.equal(port, 0); done(); },
      }),
      BrowserWindow: class {
        contentView = { addChildView() {} };
        showInactive() {} isDestroyed() { return false; } destroy() {}
      },
      WebContentsView: class {
        constructor(options) { viewPreferences = options.webPreferences; }
        webContents = contents;
        setBounds() {}
      },
    };
    const state = run({ ready: false, device, browser: { mocks, features } });
    if (flag) state.switches.set(flag, '');
    await state.onReady();
    assert.equal(attached, false);
    return result;
  }
  assert.equal((await report()).status, 'pass');
  assert.equal((await report({ device: { missing: true } })).status, 'software-fallback');
  for (const options of [
    { prefs: { sandbox: false } }, { prefs: { contextIsolation: false } }, { prefs: { nodeIntegration: true } },
    { prefs: { webSecurity: false } }, { flag: 'no-sandbox' }, { flag: 'disable-gpu-sandbox' },
    { renderer: 'Intel Arc A380 SwiftShader' }, { renderer: 'Intel UHD' }, { features: { webgl: 'disabled' } },
    { features: { gpu_compositing: 'disabled' } }, { pixel: [] }, { frames: false }, { input: '' }, { path: '/wrong' },
  ]) assert.equal((await report(options)).status, 'fail', JSON.stringify(options));
  console.log('PASS: synthetic browser report rejects sandbox, software renderer, compositing, WebGL, capture, input and navigation failures.');
}
