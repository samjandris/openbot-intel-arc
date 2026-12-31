import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const policy = JSON.parse(readFileSync(process.argv[2], 'utf8'));
if (policy.patched) {
  const { testRecovery } = await import('./test-gpu-recovery.mjs');
  await testRecovery(policy);
} else {
  testLegacyPolicy();
}

function testLegacyPolicy() {
  const modern = Boolean(policy.readLinuxGpuMode);
  const refactored = Boolean(policy.monitorGpu);
  const restartAware = policy.resolveLinuxGpuMode.includes('server-gpu-restart-loop');
  const waylandAware = policy.resolveLinuxGpuMode.includes("wayland-gpu-process-crash");
  function mode({ window = "x11", movedForSoftwareRendering = false, optIn, disabled, crash, unfinished, restartLoop, mismatch, server = true, platform = 'linux', ownsInstance = false, crashEvent = false } = {}) {
    let disabledCalls = 0;
    const switches = [];
    const runtimeCalls = [];
    const writes = [];
    const handlers = new Map();
    let loopGuard = 0;
    const context = {
      process: { platform, env: { OPENBOT_SERVER_GPU: optIn, OPENBOT_DISABLE_GPU: disabled }, versions: { chrome: '152.1' } },
      app: { disableHardwareAcceleration: () => disabledCalls++, commandLine: { appendSwitch: name => switches.push(name) },
        whenReady: () => ({ then: () => {} }), once: () => {}, on: (name, handler) => handlers.set(name, handler) },
      join: (...parts) => parts.join('/'), GPU_START_FILE: 'gpu-start.json', GPU_CRASH_FILE: 'gpu-crash.json', GPU_RESTART_LOOP_FILE: 'gpu-restart-loop.json',
      chromiumMajorVersion: () => '152', windowPlatform: () => window,
      quitOnGpuRestartLoop: () => loopGuard++,
      STARTUP_GRACE_MS: 30000, logger$7: { warn: () => {} }, logger$8: { warn: () => {} },
      writeGpuFailure: (...args) => writes.push(args), removeFile: () => {},
      isGpuFailure: details => details.type === 'GPU' && details.reason === 'crashed',
      readGpuFailure: path => path.endsWith('gpu-crash.json') ? crash : path.endsWith('gpu-restart-loop.json') ? restartLoop : unfinished,
      readUnfinishedStart: () => unfinished,
      configureOpenBotServerGraphics: (_app, options, result) => {
        if (!options.server || optIn !== '1') return;
        runtimeCalls.push(result.reason);
        if (mismatch && result.hardwareAcceleration) {
          result.hardwareAcceleration = false;
          result.reason = 'render-device-mismatch';
        }
      },
    };
    const source = Object.values(policy).join('\n');
    const result = runInNewContext(source + '\nconfigureLinuxGpu({ userDataPath:"/fixture", ownsInstance:' + ownsInstance + ', server:' + server + ', movedForSoftwareRendering:' + movedForSoftwareRendering + ' })', context);
    if (crashEvent) handlers.get('child-process-gone')?.({}, { type: 'GPU', reason: 'crashed', exitCode: 1 });
    return { ...JSON.parse(JSON.stringify(result)), disabledCalls, switches, runtimeCalls, writes, loopGuard };
  }
  const check = (options, hardwareAcceleration, reason, disabledCalls) => {
    const actual = mode(options);
    assert.deepEqual({ hardwareAcceleration: actual.hardwareAcceleration, reason: actual.reason, disabledCalls: actual.disabledCalls },
      { hardwareAcceleration, reason, disabledCalls });
    return actual;
  };

  check({}, modern, 'server', modern ? 0 : 1);
  check({ optIn: '0', disabled: '0' }, modern, 'server', modern ? 0 : 1);
  const optedIn = check({ optIn: '1' }, true, 'default', 0);
  assert.deepEqual(optedIn.runtimeCalls, ['default']);
  assert.ok(!optedIn.switches.includes('disable-gpu-compositing'));
  assert.ok(!optedIn.switches.includes('enable-unsafe-swiftshader'));
  check({ optIn: '1', disabled: '1' }, false, 'environment-off', 1);
  check({ optIn: '1', crash: { chromium: '152' } }, false, 'gpu-process-crash', 1);
  check({ optIn: '1', unfinished: { chromium: '152', crashed: true } }, false, 'unfinished-start', 1);
  check({ optIn: '1', mismatch: true }, false, 'render-device-mismatch', 1);
  assert.equal(mode({ optIn: '1', crash: { chromium: '151' } }).hardwareAcceleration, true);
  assert.equal(mode({ server: false }).hardwareAcceleration, true);
  assert.equal(mode({ platform: 'darwin' }).reason, 'not-linux');
  if (modern) {
    assert.ok(mode().switches.includes('disable-gpu-compositing'));
    if (policy.startGpuProcessOnSwiftShader) {
      assert.ok(mode().switches.includes('use-angle'));
      assert.ok(mode().switches.includes('disable-gpu-process-crash-limit'));
      assert.ok(mode({ optIn: '1', crash: { chromium: '152' } }).switches.includes('disable-gpu-process-crash-limit'));
    }
    check({ optIn: '1', disabled: '0', crash: { chromium: '152' } }, false, 'gpu-process-crash', 1);
    check({ optIn: '1', unfinished: { chromium: '152', crashed: false } }, true, 'unfinished-start-retry', 0);
    check({ optIn: '1', unfinished: { chromium: '152', retried: true } }, false, 'unfinished-start', 1);
  }
  if (restartAware) {
    check({ restartLoop: { chromium: '152' } }, false, 'server-gpu-restart-loop', 1);
    const loop = check({ optIn: '1', disabled: '0', restartLoop: { chromium: '152' } }, false, 'server-gpu-restart-loop', 1);
    assert.ok(!loop.switches.includes('enable-unsafe-swiftshader'));
    check({ optIn: '1', restartLoop: { chromium: '151' } }, true, 'default', 0);
    check({ server: false, restartLoop: { chromium: '152' } }, true, 'default', 0);
  }
  if (refactored) {
    // Test the actual packaged monitor entry point: owner-only writes and existing crash-loop fallback.
    const owner = mode({ optIn: '1', ownsInstance: true, crashEvent: true });
    assert.deepEqual(JSON.parse(JSON.stringify(owner.writes)), waylandAware ? [
      ['/fixture/gpu-start.json', '152', { retried: false }],
      ['/fixture/gpu-crash.json', '152', { platform: 'x11' }]
    ] : [
      ['/fixture/gpu-start.json', '152', false],
      ['/fixture/gpu-crash.json', '152']
    ]);
    assert.deepEqual(JSON.parse(JSON.stringify(mode({ optIn: '1', ownsInstance: true, unfinished: { chromium: '152', crashed: false } }).writes)),
      [['/fixture/gpu-start.json', '152', waylandAware ? { retried: true } : true]]);
    assert.deepEqual(mode({ optIn: '1', ownsInstance: false, crashEvent: true }).writes, []);
    const fallback = mode({ optIn: '1', ownsInstance: true, crash: { chromium: '152' } });
    assert.equal(fallback.loopGuard, 1);
    assert.deepEqual(fallback.writes, []);
    assert.deepEqual(mode({ optIn: '1', ownsInstance: true, mismatch: true }).writes, []);
    assert.equal(mode({ ownsInstance: true }).loopGuard, 1);
  }
  if (waylandAware) {
    const previous = { chromium: '152', platform: 'wayland', writtenAt: 100 };
    check({ optIn: '1', crash: previous }, false, 'gpu-process-crash', 1);
    check({ optIn: '1', disabled: '0', crash: previous, movedForSoftwareRendering: true }, false, 'gpu-process-crash', 1);
    check({ optIn: '0', crash: previous }, true, 'server', 0);
    check({ server: false, crash: previous, window: 'wayland' }, false, 'gpu-process-crash', 1);
    check({ server: false, crash: previous, window: 'x11' }, true, 'wayland-gpu-process-crash', 0);
    check({ server: false, crash: previous, window: 'x11', unfinished: { chromium: '152', writtenAt: 101, retried: true } }, false, 'unfinished-start', 1);
    check({ server: false, crash: { chromium: '152', platform: 'x11' }, window: 'x11' }, false, 'gpu-process-crash', 1);
  }
  console.log('PASS: packaged GPU policy preserves opt-out, crash/unfinished-start fallback and upstream behavior without opt-in.');
}
