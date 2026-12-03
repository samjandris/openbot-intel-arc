import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const policy = JSON.parse(readFileSync(process.argv[2], 'utf8'));
const modern = Boolean(policy.readLinuxGpuMode);
function mode({ optIn, disabled, crash, unfinished, mismatch, server = true, platform = 'linux' } = {}) {
  let disabledCalls = 0;
  const switches = [];
  const runtimeCalls = [];
  const context = {
    process: { platform, env: { OPENBOT_SERVER_GPU: optIn, OPENBOT_DISABLE_GPU: disabled }, versions: { chrome: '152.1' } },
    app: { disableHardwareAcceleration: () => disabledCalls++, commandLine: { appendSwitch: name => switches.push(name) } },
    join: (...parts) => parts.join('/'), GPU_START_FILE: 'gpu-start.json', GPU_CRASH_FILE: 'gpu-crash.json',
    chromiumMajorVersion: () => '152',
    quitOnGpuRestartLoop: () => {},
    readGpuFailure: path => path.endsWith('gpu-crash.json') ? crash : unfinished,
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
  const result = runInNewContext(source + '\nconfigureLinuxGpu({ userDataPath:"/fixture", ownsInstance:false, server:' + server + ' })', context);
  return { ...JSON.parse(JSON.stringify(result)), disabledCalls, switches, runtimeCalls };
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
console.log('PASS: packaged GPU policy preserves opt-out, crash/unfinished-start fallback and upstream behavior without opt-in.');
