#!/usr/bin/env python3
"""Patch the released Linux ASAR. Keep the binary, fuses and all other files intact."""
import hashlib
import json
import os
import re
import shutil
import struct
import sys
from pathlib import Path

import gpu_recovery

EXPECTED_RESOLVER = '''function resolveLinuxGpuMode(input) {
  if (input.platform !== "linux") return { hardwareAcceleration: true, reason: "not-linux" };
  if (input.server) return { hardwareAcceleration: false, reason: "server" };
  if (input.disableGpu === "1") return { hardwareAcceleration: false, reason: "environment-off" };
  if (input.disableGpu === "0") return { hardwareAcceleration: true, reason: "environment-on" };
  if (input.crash?.chromium === input.chromiumMajor)
    return { hardwareAcceleration: false, reason: "gpu-process-crash" };
  if (input.unfinishedStart?.chromium === input.chromiumMajor)
    return { hardwareAcceleration: false, reason: "unfinished-start" };
  return { hardwareAcceleration: true, reason: "default" };
}'''


EXPECTED_SERVER_RESOLVER = '''function resolveLinuxGpuMode(input) {
	if (input.platform !== "linux") return {
		hardwareAcceleration: true,
		reason: "not-linux"
	};
	if (input.disableGpu === "1") return {
		hardwareAcceleration: false,
		reason: "environment-off"
	};
	if (!input.server && input.disableGpu === "0") return {
		hardwareAcceleration: true,
		reason: "environment-on"
	};
	if (input.crash?.chromium === input.chromiumMajor) return {
		hardwareAcceleration: false,
		reason: "gpu-process-crash"
	};
	if (input.server) return {
		hardwareAcceleration: true,
		reason: "server"
	};
	if (input.unfinishedStart?.chromium === input.chromiumMajor) {
		if (input.unfinishedStart.crashed || input.unfinishedStart.retried) return {
			hardwareAcceleration: false,
			reason: "unfinished-start"
		};
		return {
			hardwareAcceleration: true,
			reason: "unfinished-start-retry"
		};
	}
	return {
		hardwareAcceleration: true,
		reason: "default"
	};
}'''

# OpenBot 0.94.0 extracted from the official amd64 image; review the entire policy
# together, including GPU restart fallback and owner-only startup/crash monitoring.
EXPECTED_REFACTORED_POLICY = {
    "resolveLinuxGpuMode": '''function resolveLinuxGpuMode(input) {
	const { platform, server, disableGpu, chromiumMajor, crash, unfinishedStart } = input;
	if (platform !== "linux") return gpuMode("not-linux");
	switch (disableGpu) {
		case "1": return gpuMode("environment-off");
		case "0": if (!server) return gpuMode("environment-on");
	}
	if (crash?.chromium === chromiumMajor) return gpuMode("gpu-process-crash");
	if (server) return gpuMode("server");
	if (unfinishedStart?.chromium !== chromiumMajor) return gpuMode("default");
	return gpuMode(unfinishedStart.crashed || unfinishedStart.retried ? "unfinished-start" : "unfinished-start-retry");
}''',
    "gpuMode": '''function gpuMode(reason) {
	return {
		reason,
		hardwareAcceleration: accelerationByReason[reason]
	};
}''',
    "configureLinuxGpu": '''function configureLinuxGpu({ userDataPath, server, ownsInstance, startConfirmMs }) {
	const mode = readLinuxGpuMode(userDataPath, server);
	if (process.platform !== "linux") return mode;
	if (runsWebGlOnCpu(mode, server)) app.commandLine.appendSwitch("enable-unsafe-swiftshader");
	if (mode.reason === "server") startGpuProcessOnSwiftShader(ownsInstance);
	if (!mode.hardwareAcceleration) {
		app.disableHardwareAcceleration();
		app.commandLine.appendSwitch("disable-gpu-process-crash-limit");
		if (ownsInstance) {
			quitOnGpuRestartLoop();
			if (mode.reason === "gpu-process-crash" || mode.reason === "unfinished-start") {
				const marker = join(userDataPath, mode.reason === "unfinished-start" ? GPU_START_FILE : GPU_CRASH_FILE);
				const override = server ? "" : " or set OPENBOT_DISABLE_GPU=0";
				logger$7.warn(`Using software rendering (${mode.reason}). Remove ${marker}${override} to retry hardware acceleration.`);
			}
		}
	} else if (ownsInstance) monitorGpu(userDataPath, mode, startConfirmMs ?? STARTUP_GRACE_MS);
	return mode;
}''',
    "readLinuxGpuMode": '''function readLinuxGpuMode(userDataPath, server) {
	const linux = process.platform === "linux";
	return resolveLinuxGpuMode({
		platform: process.platform,
		server,
		disableGpu: process.env.OPENBOT_DISABLE_GPU,
		chromiumMajor: chromiumMajorVersion(),
		crash: linux ? readGpuFailure(join(userDataPath, GPU_CRASH_FILE)) : void 0,
		unfinishedStart: linux ? readUnfinishedStart(join(userDataPath, GPU_START_FILE)) : void 0
	});
}''',
    "monitorGpu": '''function monitorGpu(userDataPath, mode, confirmAfterMs) {
	const chromiumMajor = chromiumMajorVersion();
	const crashPath = join(userDataPath, GPU_CRASH_FILE);
	if (mode.reason === "unfinished-start-retry") logger$7.warn("The previous start stopped before it was confirmed, with no crash dump. The GPU gets one more start.");
	if (mode.reason !== "server") {
		const startPath = join(userDataPath, GPU_START_FILE);
		writeGpuFailure(startPath, chromiumMajor, mode.reason === "unfinished-start-retry");
		const confirmStart = () => removeFile(startPath);
		app.whenReady().then(() => setTimeout(confirmStart, confirmAfterMs));
		app.once("before-quit", confirmStart);
	}
	let stopping = false;
	const stop = () => {
		stopping = true;
	};
	app.once("before-quit", stop);
	app.whenReady().then(() => powerMonitor.on("shutdown", stop));
	app.on("child-process-gone", (_, details) => {
		if (stopping || !isGpuFailure(details)) return;
		logger$7.warn(`GPU failure: ${details.reason} (exit code ${details.exitCode}).`);
		writeGpuFailure(crashPath, chromiumMajor);
	});
}''',
    "runsWebGlOnCpu": '''function runsWebGlOnCpu(mode, server) {
	return server ? mode.reason === "server" : mode.reason !== "environment-off";
}''',
    "startGpuProcessOnSwiftShader": '''function startGpuProcessOnSwiftShader(ownsInstance) {
	app.commandLine.appendSwitch("disable-gpu-compositing");
	app.commandLine.appendSwitch("use-gl", "angle");
	app.commandLine.appendSwitch("use-angle", "swiftshader-webgl");
	app.commandLine.appendSwitch("disable-gpu-process-crash-limit");
	if (ownsInstance) quitOnGpuRestartLoop();
}''',
    "accelerationByReason": '''var accelerationByReason = {
	default: true,
	server: true,
	"not-linux": true,
	"environment-on": true,
	"environment-off": false,
	"unfinished-start": false,
	"unfinished-start-retry": true,
	"gpu-process-crash": false
};''',
}

# Official 0.95.0 amd64 ASAR: new server restart-loop marker and fallback.
EXPECTED_RESTART_LOOP_POLICY = {
    'resolveLinuxGpuMode': '''function resolveLinuxGpuMode(input) {
	const { platform, server, disableGpu, chromiumMajor, crash, unfinishedStart, restartLoop } = input;
	if (platform !== "linux") return gpuMode("not-linux");
	switch (disableGpu) {
		case "1": return gpuMode("environment-off");
		case "0": if (!server) return gpuMode("environment-on");
	}
	if (server) return gpuMode(restartLoop?.chromium === chromiumMajor ? "server-gpu-restart-loop" : "server");
	if (crash?.chromium === chromiumMajor) return gpuMode("gpu-process-crash");
	if (unfinishedStart?.chromium !== chromiumMajor) return gpuMode("default");
	return gpuMode(unfinishedStart.crashed || unfinishedStart.retried ? "unfinished-start" : "unfinished-start-retry");
}''',
    'gpuMode': '''function gpuMode(reason) {
	return {
		reason,
		hardwareAcceleration: accelerationByReason[reason]
	};
}''',
    'configureLinuxGpu': '''function configureLinuxGpu({ userDataPath, server, ownsInstance, startConfirmMs }) {
	const mode = readLinuxGpuMode(userDataPath, server);
	if (process.platform !== "linux") return mode;
	if (mode.reason !== "environment-off" && mode.reason !== "server-gpu-restart-loop") app.commandLine.appendSwitch("enable-unsafe-swiftshader");
	if (mode.reason === "server") {
		startGpuProcessOnSwiftShader(ownsInstance, join(userDataPath, GPU_RESTART_LOOP_FILE));
		return mode;
	}
	if (!mode.hardwareAcceleration) {
		app.disableHardwareAcceleration();
		app.commandLine.appendSwitch("disable-gpu-process-crash-limit");
		if (ownsInstance) {
			quitOnGpuRestartLoop();
			if (mode.reason === "gpu-process-crash" || mode.reason === "unfinished-start") {
				const marker = join(userDataPath, mode.reason === "unfinished-start" ? GPU_START_FILE : GPU_CRASH_FILE);
				logger$7.warn(`Using software rendering (${mode.reason}). Remove ${marker} or set OPENBOT_DISABLE_GPU=0 to retry hardware acceleration.`);
			}
			if (mode.reason === "server-gpu-restart-loop") logger$7.warn(`WebGL is off because the GPU process stopped in a loop. Remove ${join(userDataPath, GPU_RESTART_LOOP_FILE)} to try it again.`);
		}
	} else if (ownsInstance) monitorGpu(userDataPath, mode, startConfirmMs ?? STARTUP_GRACE_MS);
	return mode;
}''',
    'readLinuxGpuMode': '''function readLinuxGpuMode(userDataPath, server) {
	const linux = process.platform === "linux" && !server;
	return resolveLinuxGpuMode({
		platform: process.platform,
		server,
		disableGpu: process.env.OPENBOT_DISABLE_GPU,
		chromiumMajor: chromiumMajorVersion(),
		crash: linux ? readGpuFailure(join(userDataPath, GPU_CRASH_FILE)) : void 0,
		unfinishedStart: linux ? readUnfinishedStart(join(userDataPath, GPU_START_FILE)) : void 0,
		restartLoop: process.platform === "linux" && server ? readGpuFailure(join(userDataPath, GPU_RESTART_LOOP_FILE)) : void 0
	});
}''',
    'monitorGpu': '''function monitorGpu(userDataPath, mode, confirmAfterMs) {
	const chromiumMajor = chromiumMajorVersion();
	const crashPath = join(userDataPath, GPU_CRASH_FILE);
	if (mode.reason === "unfinished-start-retry") logger$7.warn("The previous start stopped before it was confirmed, with no crash dump. The GPU gets one more start.");
	const startPath = join(userDataPath, GPU_START_FILE);
	writeGpuFailure(startPath, chromiumMajor, mode.reason === "unfinished-start-retry");
	const confirmStart = () => removeFile(startPath);
	app.whenReady().then(() => setTimeout(confirmStart, confirmAfterMs));
	app.once("before-quit", confirmStart);
	let stopping = false;
	const stop = () => {
		stopping = true;
	};
	app.once("before-quit", stop);
	app.whenReady().then(() => powerMonitor.on("shutdown", stop));
	app.on("child-process-gone", (_, details) => {
		if (stopping || !isGpuFailure(details)) return;
		logger$7.warn(`GPU failure: ${details.reason} (exit code ${details.exitCode}).`);
		writeGpuFailure(crashPath, chromiumMajor);
	});
}''',
    'startGpuProcessOnSwiftShader': '''function startGpuProcessOnSwiftShader(ownsInstance, restartLoopPath) {
	app.commandLine.appendSwitch("disable-gpu-compositing");
	app.commandLine.appendSwitch("use-gl", "angle");
	app.commandLine.appendSwitch("use-angle", "swiftshader-webgl");
	app.commandLine.appendSwitch("disable-gpu-process-crash-limit");
	if (ownsInstance) quitOnGpuRestartLoop(() => writeGpuFailure(restartLoopPath, chromiumMajorVersion()));
}''',
    'quitOnGpuRestartLoop': '''function quitOnGpuRestartLoop(recordLoop) {
	const exits = [];
	let quitting = false;
	app.once("before-quit", () => {
		quitting = true;
	});
	app.on("child-process-gone", (_event, details) => {
		if (quitting || details.type !== "GPU" || details.reason === "clean-exit") return;
		if (details.reason === "abnormal-exit" && details.exitCode === GPU_EXIT_ON_CONTEXT_LOST) return;
		const now = performance.now();
		while (exits.length > 0 && now - (exits[0] ?? now) >= GPU_RESTART_LOOP_WINDOW_MS) exits.shift();
		exits.push(now);
		if (exits.length < GPU_RESTART_LOOP_LIMIT) {
			logger$7.warn(`The GPU process stopped (${details.reason}, exit code ${details.exitCode}). It starts again.`);
			return;
		}
		quitting = true;
		logger$7.error(`The GPU process stopped ${GPU_RESTART_LOOP_LIMIT} times in ${GPU_RESTART_LOOP_WINDOW_MS / 1e3} s, so OpenBot quits.`);
		recordLoop?.();
		app.quit();
	});
}''',
    'accelerationByReason': '''var accelerationByReason = {
	default: true,
	server: true,
	"not-linux": true,
	"environment-on": true,
	"environment-off": false,
	"unfinished-start": false,
	"unfinished-start-retry": true,
	"gpu-process-crash": false,
	"server-gpu-restart-loop": false
};''',
}

# Official 0.96.4 amd64 ASAR; separate desktop Wayland recovery policy.
EXPECTED_WAYLAND_POLICY = {'resolveLinuxGpuMode': 'function resolveLinuxGpuMode(input) {\n'
                        '\tconst { platform, server, disableGpu, chromiumMajor, unfinishedStart, restartLoop } = '
                        'input;\n'
                        '\tif (platform !== "linux") return gpuMode("not-linux");\n'
                        '\tswitch (disableGpu) {\n'
                        '\t\tcase "1": return gpuMode("environment-off");\n'
                        '\t\tcase "0": if (!server) return gpuMode("environment-on");\n'
                        '\t}\n'
                        '\tif (server) return gpuMode(restartLoop?.chromium === chromiumMajor ? '
                        '"server-gpu-restart-loop" : "server");\n'
                        '\tconst crash = input.crash?.chromium === chromiumMajor ? input.crash : void 0;\n'
                        '\tconst crashPlatform = crash?.platform ?? (input.movedForSoftwareRendering ? "wayland" : '
                        '"x11");\n'
                        '\tif (crash && (input.windowPlatform === "wayland" || crashPlatform === "x11")) return '
                        'gpuMode("gpu-process-crash");\n'
                        '\tif (crash && (unfinishedStart?.chromium !== chromiumMajor || unfinishedStart.writtenAt <= '
                        'crash.writtenAt)) return gpuMode("wayland-gpu-process-crash");\n'
                        '\tif (unfinishedStart?.chromium !== chromiumMajor) return gpuMode("default");\n'
                        '\treturn gpuMode(unfinishedStart.crashed || unfinishedStart.retried ? "unfinished-start" : '
                        '"unfinished-start-retry");\n'
                        '}',
 'gpuMode': 'function gpuMode(reason) {\n'
            '\treturn {\n'
            '\t\treason,\n'
            '\t\thardwareAcceleration: accelerationByReason[reason]\n'
            '\t};\n'
            '}',
 'configureLinuxGpu': 'function configureLinuxGpu({ userDataPath, server, ownsInstance, movedForSoftwareRendering }) '
                      '{\n'
                      '\tconst mode = readLinuxGpuMode(userDataPath, server, movedForSoftwareRendering);\n'
                      '\tif (process.platform !== "linux") return mode;\n'
                      '\tif (mode.reason !== "environment-off" && mode.reason !== "server-gpu-restart-loop") '
                      'app.commandLine.appendSwitch("enable-unsafe-swiftshader");\n'
                      '\tif (mode.reason === "server") {\n'
                      '\t\tstartGpuProcessOnSwiftShader(ownsInstance, join(userDataPath, GPU_RESTART_LOOP_FILE));\n'
                      '\t\treturn mode;\n'
                      '\t}\n'
                      '\tif (!mode.hardwareAcceleration) {\n'
                      '\t\tapp.disableHardwareAcceleration();\n'
                      '\t\tapp.commandLine.appendSwitch("disable-gpu-process-crash-limit");\n'
                      '\t\tif (ownsInstance) {\n'
                      '\t\t\tquitOnGpuRestartLoop();\n'
                      '\t\t\tif (mode.reason === "gpu-process-crash" || mode.reason === "unfinished-start") {\n'
                      '\t\t\t\tconst marker = join(userDataPath, mode.reason === "unfinished-start" ? GPU_START_FILE : '
                      'GPU_CRASH_FILE);\n'
                      '\t\t\t\tlogger$7.warn(`Using software rendering (${mode.reason}). Remove ${marker} or set '
                      'OPENBOT_DISABLE_GPU=0 to retry hardware acceleration.`);\n'
                      '\t\t\t}\n'
                      '\t\t\tif (mode.reason === "server-gpu-restart-loop") logger$7.warn(`WebGL is off because the '
                      'GPU process stopped in a loop. Remove ${join(userDataPath, GPU_RESTART_LOOP_FILE)} to try it '
                      'again.`);\n'
                      '\t\t}\n'
                      '\t} else if (ownsInstance) monitorGpu(userDataPath, mode, movedForSoftwareRendering);\n'
                      '\treturn mode;\n'
                      '}',
 'readLinuxGpuMode': 'function readLinuxGpuMode(userDataPath, server, movedForSoftwareRendering) {\n'
                     '\tconst linux = process.platform === "linux" && !server;\n'
                     '\treturn resolveLinuxGpuMode({\n'
                     '\t\tplatform: process.platform,\n'
                     '\t\tserver,\n'
                     '\t\tdisableGpu: process.env.OPENBOT_DISABLE_GPU,\n'
                     '\t\tchromiumMajor: chromiumMajorVersion(),\n'
                     '\t\twindowPlatform: windowPlatform(),\n'
                     '\t\tmovedForSoftwareRendering,\n'
                     '\t\tcrash: linux ? readGpuFailure(join(userDataPath, GPU_CRASH_FILE)) : void 0,\n'
                     '\t\tunfinishedStart: linux ? readUnfinishedStart(join(userDataPath, GPU_START_FILE)) : void 0,\n'
                     '\t\trestartLoop: process.platform === "linux" && server ? readGpuFailure(join(userDataPath, '
                     'GPU_RESTART_LOOP_FILE)) : void 0\n'
                     '\t});\n'
                     '}',
 'monitorGpu': 'function monitorGpu(userDataPath, mode, movedForSoftwareRendering) {\n'
               '\tconst chromiumMajor = chromiumMajorVersion();\n'
               '\tconst crashPath = join(userDataPath, GPU_CRASH_FILE);\n'
               '\tif (mode.reason === "unfinished-start-retry") logger$7.warn("The previous start stopped before it '
               'was confirmed, with no crash dump. The GPU gets one more start.");\n'
               '\tconst startPath = join(userDataPath, GPU_START_FILE);\n'
               '\twriteGpuFailure(startPath, chromiumMajor, { retried: mode.reason === "unfinished-start-retry" });\n'
               '\tconst confirmStart = () => removeFile(startPath);\n'
               '\tapp.whenReady().then(() => setTimeout(() => {\n'
               '\t\tconfirmStart();\n'
               '\t\tif (movedForSoftwareRendering) blameWaylandForOldCrash(crashPath, chromiumMajor);\n'
               '\t}, STARTUP_GRACE_MS));\n'
               '\tapp.once("before-quit", confirmStart);\n'
               '\tlet stopping = false;\n'
               '\tconst stop = () => {\n'
               '\t\tstopping = true;\n'
               '\t};\n'
               '\tapp.once("before-quit", stop);\n'
               '\tapp.whenReady().then(() => powerMonitor.on("shutdown", stop));\n'
               '\tapp.on("child-process-gone", (_, details) => {\n'
               '\t\tif (stopping || !isGpuFailure(details)) return;\n'
               '\t\tlogger$7.warn(`GPU failure: ${details.reason} (exit code ${details.exitCode}).`);\n'
               '\t\trecordGpuCrash(crashPath, chromiumMajor);\n'
               '\t});\n'
               '}',
 'startGpuProcessOnSwiftShader': 'function startGpuProcessOnSwiftShader(ownsInstance, restartLoopPath) {\n'
                                 '\tapp.commandLine.appendSwitch("disable-gpu-compositing");\n'
                                 '\tapp.commandLine.appendSwitch("use-gl", "angle");\n'
                                 '\tapp.commandLine.appendSwitch("use-angle", "swiftshader-webgl");\n'
                                 '\tapp.commandLine.appendSwitch("disable-gpu-process-crash-limit");\n'
                                 '\tif (ownsInstance) quitOnGpuRestartLoop(() => writeGpuFailure(restartLoopPath, '
                                 'chromiumMajorVersion()));\n'
                                 '}',
 'quitOnGpuRestartLoop': 'function quitOnGpuRestartLoop(recordLoop) {\n'
                         '\tconst exits = [];\n'
                         '\tlet quitting = false;\n'
                         '\tapp.once("before-quit", () => {\n'
                         '\t\tquitting = true;\n'
                         '\t});\n'
                         '\tapp.on("child-process-gone", (_event, details) => {\n'
                         '\t\tif (quitting || details.type !== "GPU" || details.reason === "clean-exit") return;\n'
                         '\t\tif (details.reason === "abnormal-exit" && details.exitCode === GPU_EXIT_ON_CONTEXT_LOST) '
                         'return;\n'
                         '\t\tconst now = performance.now();\n'
                         '\t\twhile (exits.length > 0 && now - (exits[0] ?? now) >= GPU_RESTART_LOOP_WINDOW_MS) '
                         'exits.shift();\n'
                         '\t\texits.push(now);\n'
                         '\t\tif (exits.length < GPU_RESTART_LOOP_LIMIT) {\n'
                         '\t\t\tlogger$7.warn(`The GPU process stopped (${details.reason}, exit code '
                         '${details.exitCode}). It starts again.`);\n'
                         '\t\t\treturn;\n'
                         '\t\t}\n'
                         '\t\tquitting = true;\n'
                         '\t\tlogger$7.error(`The GPU process stopped ${GPU_RESTART_LOOP_LIMIT} times in '
                         '${GPU_RESTART_LOOP_WINDOW_MS / 1e3} s, so OpenBot quits.`);\n'
                         '\t\trecordLoop?.();\n'
                         '\t\tapp.quit();\n'
                         '\t});\n'
                         '}',
 'accelerationByReason': 'var accelerationByReason = {\n'
                         '\tdefault: true,\n'
                         '\tserver: true,\n'
                         '\t"not-linux": true,\n'
                         '\t"environment-on": true,\n'
                         '\t"environment-off": false,\n'
                         '\t"unfinished-start": false,\n'
                         '\t"unfinished-start-retry": true,\n'
                         '\t"gpu-process-crash": false,\n'
                         '\t"wayland-gpu-process-crash": true,\n'
                         '\t"server-gpu-restart-loop": false\n'
                         '};',
 'windowPlatform': 'function windowPlatform() {\n\treturn usesX11Windows() ? "x11" : "wayland";\n}',
 'recordGpuCrash': 'function recordGpuCrash(crashPath, chromiumMajor) {\n'
                   '\tconst previous = readGpuFailure(crashPath);\n'
                   '\tif (previous?.chromium === chromiumMajor && previous.platform === "x11") return;\n'
                   '\twriteGpuFailure(crashPath, chromiumMajor, { platform: windowPlatform() });\n'
                   '}',
 'blameWaylandForOldCrash': 'function blameWaylandForOldCrash(crashPath, chromiumMajor) {\n'
                            '\tconst crash = readGpuFailure(crashPath);\n'
                            '\tif (crash?.chromium !== chromiumMajor || crash.platform !== void 0) return;\n'
                            '\twriteGpuFailure(crashPath, chromiumMajor, { platform: "wayland" });\n'
                            '}',
 'readGpuFailure': 'function readGpuFailure(path) {\n'
                   '\ttry {\n'
                   '\t\tconst value = JSON.parse(readFileSync(path, "utf8"));\n'
                   '\t\tif (isDynamicRecord$1(value) && value.version === GPU_RECORD_VERSION && '
                   'isString$1(value.chromium)) {\n'
                   '\t\t\tconst platform = value.platform === "wayland" || value.platform === "x11" ? value.platform : '
                   'void 0;\n'
                   '\t\t\treturn {\n'
                   '\t\t\t\tchromium: value.chromium,\n'
                   '\t\t\t\tretried: value.retried === true,\n'
                   '\t\t\t\tplatform,\n'
                   '\t\t\t\twrittenAt: statSync(path).mtimeMs\n'
                   '\t\t\t};\n'
                   '\t\t}\n'
                   '\t} catch (error) {\n'
                   '\t\tif (!(error instanceof SyntaxError) && !isMissingFileError(error)) logger$7.warn(`Cannot read '
                   'GPU record ${path}:`, toLogValue(error));\n'
                   '\t}\n'
                   '}',
 'readUnfinishedStart': 'function readUnfinishedStart(path) {\n'
                        '\tconst record = readGpuFailure(path);\n'
                        '\tif (!record) return void 0;\n'
                        '\tconst crashDumps = countCrashDumps(app.getPath("crashDumps"), record.writtenAt, '
                        'Number.POSITIVE_INFINITY);\n'
                        '\treturn {\n'
                        '\t\t...record,\n'
                        '\t\tcrashed: crashDumps > 0\n'
                        '\t};\n'
                        '}',
 'writeGpuFailure': 'function writeGpuFailure(path, chromiumMajor, { retried = false, platform } = {}) {\n'
                    '\tupdateRecord(path, "write", () => {\n'
                    '\t\tmkdirSync(dirname(path), {\n'
                    '\t\t\tmode: 448,\n'
                    '\t\t\trecursive: true\n'
                    '\t\t});\n'
                    '\t\twriteFileSync(path, JSON.stringify({\n'
                    '\t\t\tversion: GPU_RECORD_VERSION,\n'
                    '\t\t\tchromium: chromiumMajor,\n'
                    '\t\t\t...retried ? { retried } : {},\n'
                    '\t\t\t...platform ? { platform } : {}\n'
                    '\t\t}));\n'
                    '\t});\n'
                    '}',
 'usesX11Windows': 'function usesX11Windows() {\n'
                   '\treturn process.platform === "linux" && app.commandLine.getSwitchValue("ozone-platform") !== '
                   '"wayland";\n'
                   '}'}

MAIN_BUNDLE = "out/main/index.js"
SUPPORTED_ENTRY_POINTS = {"./out/main/index.js", "./out/main/start.js"}
SERVER_BRANCH = '''if (input.server) return {
		hardwareAcceleration: true,
		reason: "server"
	};'''


def function(text, name):
    found = re.findall(r"function " + name + r"\([^\n]*\) \{\n.*?\n\}", text, re.S)
    if len(found) != 1:
        raise ValueError(f"Expected one {name} function; upstream requires review")
    return found[0]


def patch_main(text, split_x11=None):
    resolver = function(text, "resolveLinuxGpuMode")
    normalized = lambda value: re.sub(r"\s+", "", value)
    if normalized(resolver) == normalized(EXPECTED_WAYLAND_POLICY["resolveLinuxGpuMode"]):
        return patch_wayland_policy(text, split_x11)
    if normalized(resolver) == normalized(EXPECTED_RESTART_LOOP_POLICY["resolveLinuxGpuMode"]):
        return patch_restart_loop_policy(text)
    if normalized(resolver) == normalized(EXPECTED_REFACTORED_POLICY["resolveLinuxGpuMode"]):
        return patch_refactored_policy(text)
    if normalized(resolver) == normalized(EXPECTED_SERVER_RESOLVER):
        return patch_server_policy(text, resolver)
    if normalized(resolver) != normalized(EXPECTED_RESOLVER):
        raise ValueError("GPU fallback policy changed; upstream requires review")
    configure = function(text, "configureLinuxGpu")
    required = [
        'server: options.server,',
        'if (mode.reason === "not-linux") return mode;',
        'app.disableHardwareAcceleration();',
        'writeGpuFailure(startPath, chromiumMajor);',
        'app.on("child-process-gone",',
        'writeGpuFailure(crashPath, chromiumMajor);',
    ]
    if any(configure.count(part) != 1 for part in required):
        raise ValueError("GPU configuration changed; upstream requires review")
    if "configureOpenBotServerGraphics" in text or "OPENBOT_SERVER_GPU" in configure:
        raise ValueError("Refusing an already patched application")
    updated = configure.replace(
        'server: options.server,',
        'server: options.server && process.env.OPENBOT_SERVER_GPU !== "1",',
    ).replace(
        'if (mode.reason === "not-linux") return mode;',
        'if (mode.reason === "not-linux") return mode;\n'
        '  configureOpenBotServerGraphics(app, options, mode);',
    )
    prefix = 'import { configureOpenBotServerGraphics } from "/usr/local/lib/openbot-graphics/runtime.mjs";\n'
    return prefix + text.replace(configure, updated, 1)

def patch_server_policy(text, resolver):
    configure = function(text, "configureLinuxGpu")
    read_mode = function(text, "readLinuxGpuMode")
    old_server_switch = 'if (mode.reason === "server") app.commandLine.appendSwitch("disable-gpu-compositing");'
    new_server_switch = 'if (mode.reason === "server") startGpuProcessOnSwiftShader(options.ownsInstance);'
    if configure.count(old_server_switch) + configure.count(new_server_switch) != 1:
        raise ValueError("Unexpected server GPU selection; upstream requires review")
    if new_server_switch in configure:
        software = function(text, "startGpuProcessOnSwiftShader")
        for part in (
            'app.commandLine.appendSwitch("disable-gpu-compositing");',
            'app.commandLine.appendSwitch("use-gl", "angle");',
            'app.commandLine.appendSwitch("use-angle", "swiftshader-webgl");',
            'app.commandLine.appendSwitch("disable-gpu-process-crash-limit");',
            'if (ownsInstance) quitOnGpuRestartLoop();',
        ):
            if software.count(part) != 1:
                raise ValueError("SwiftShader fallback changed; upstream requires review")
        for part in (
            'app.commandLine.appendSwitch("disable-gpu-process-crash-limit");',
            'if (options.ownsInstance) quitOnGpuRestartLoop();',
        ):
            if configure.count(part) != 1:
                raise ValueError("GPU restart-loop handling changed; upstream requires review")
    required = [
        'readLinuxGpuMode(options.userDataPath, options.server);',
        'if (mode.reason === "not-linux") return mode;',
        'if (runsWebGlOnCpu(mode, options.server)) app.commandLine.appendSwitch("enable-unsafe-swiftshader");',
        'app.disableHardwareAcceleration();',
        'writeGpuFailure(startPath, chromiumMajor, mode.reason === "unfinished-start-retry");',
        'app.on("child-process-gone",',
        'writeGpuFailure(crashPath, chromiumMajor);',
    ]
    if (any(configure.count(part) != 1 for part in required)
            or read_mode.count("server,") != 1
            or resolver.count(SERVER_BRANCH) != 1):
        raise ValueError("Server GPU configuration changed; upstream requires review")
    if "configureOpenBotServerGraphics" in text:
        raise ValueError("Refusing an already patched application")
    # Keep input.server true, so a desktop-only OPENBOT_DISABLE_GPU=0 override
    # cannot bypass a server crash record. Opt-in servers use the upstream
    # unfinished-start retry policy instead of the partial-acceleration branch.
    updated_resolver = resolver.replace(
        SERVER_BRANCH,
        SERVER_BRANCH.replace("if (input.server)", 'if (input.server && process.env.OPENBOT_SERVER_GPU !== "1")'),
        1,
    )
    marker = 'if (mode.reason === "not-linux") return mode;'
    updated_configure = configure.replace(
        marker, marker + "\n  configureOpenBotServerGraphics(app, options, mode);", 1
    )
    prefix = 'import { configureOpenBotServerGraphics } from "/usr/local/lib/openbot-graphics/runtime.mjs";\n'
    return prefix + text.replace(resolver, updated_resolver, 1).replace(configure, updated_configure, 1)


def extract_refactored_policy(text):
    result = {name: function(text, name) for name in EXPECTED_REFACTORED_POLICY
              if name != "accelerationByReason"}
    table = re.findall(r"(?m)^var accelerationByReason = \{\n.*?^\};", text, re.S | re.M)
    if len(table) != 1:
        raise ValueError("GPU reason map changed; upstream requires review")
    result["accelerationByReason"] = table[0]
    return result


def patch_refactored_policy(text):
    actual = extract_refactored_policy(text)
    normalize = lambda value: re.sub(r"\s+", "", value)
    if any(normalize(actual[name]) != normalize(expected)
           for name, expected in EXPECTED_REFACTORED_POLICY.items()):
        raise ValueError("Refactored GPU policy changed; upstream requires review")
    if "configureOpenBotServerGraphics" in text:
        raise ValueError("Refusing an already patched application")
    resolver = actual["resolveLinuxGpuMode"]
    configure = actual["configureLinuxGpu"]
    server_branch = 'if (server) return gpuMode("server");'
    marker = 'if (process.platform !== "linux") return mode;'
    # Keep the server input true so the desktop override cannot bypass crash records.
    # Only make the ordinary server SwiftShader branch conditional on explicit opt-in.
    resolver_patched = resolver.replace(
        server_branch,
        server_branch.replace("if (server)", 'if (server && process.env.OPENBOT_SERVER_GPU !== "1")'), 1)
    configure_patched = configure.replace(
        marker, marker + "\n  configureOpenBotServerGraphics(app, { userDataPath, server, ownsInstance, startConfirmMs }, mode);", 1)
    prefix = 'import { configureOpenBotServerGraphics } from "/usr/local/lib/openbot-graphics/runtime.mjs";\n'
    return prefix + text.replace(resolver, resolver_patched, 1).replace(configure, configure_patched, 1)


def extract_restart_loop_policy(text):
    result = {name: function(text, name) for name in EXPECTED_RESTART_LOOP_POLICY
              if name != "accelerationByReason"}
    table = re.findall(r"(?m)^var accelerationByReason = \{\n.*?^\};", text, re.S | re.M)
    if len(table) != 1:
        raise ValueError("GPU reason map changed; upstream requires review")
    result["accelerationByReason"] = table[0]
    return result


def patch_restart_loop_policy(text):
    actual = extract_restart_loop_policy(text)
    normalize = lambda value: re.sub(r"\s+", "", value)
    if any(normalize(actual[name]) != normalize(expected)
           for name, expected in EXPECTED_RESTART_LOOP_POLICY.items()):
        raise ValueError("Restart-loop GPU policy changed; upstream requires review")
    if "configureOpenBotServerGraphics" in text:
        raise ValueError("Refusing an already patched application")
    resolver = actual["resolveLinuxGpuMode"]
    read_mode = actual["readLinuxGpuMode"]
    configure = actual["configureLinuxGpu"]
    # Preserve the new server restart-loop marker and upstream software mode.
    # For opted-in servers only, consult the existing crash and startup guards.
    resolver_patched = resolver.replace(
        'if (server) return gpuMode(restartLoop?.chromium === chromiumMajor ? "server-gpu-restart-loop" : "server");',
        'if (server && restartLoop?.chromium === chromiumMajor) return gpuMode("server-gpu-restart-loop");\n'
        '  if (server && process.env.OPENBOT_SERVER_GPU !== "1") return gpuMode("server");', 1)
    read_patched = read_mode.replace('process.platform === "linux" && !server;',
        'process.platform === "linux" && (!server || process.env.OPENBOT_SERVER_GPU === "1");', 1)
    marker = 'if (process.platform !== "linux") return mode;'
    configure_patched = configure.replace(marker, marker + "\n  configureOpenBotServerGraphics(app, { userDataPath, server, ownsInstance, startConfirmMs }, mode);", 1)
    configure_patched = configure_patched.replace(
        'if (mode.reason !== "environment-off" && mode.reason !== "server-gpu-restart-loop")',
        'if (mode.reason !== "environment-off" && mode.reason !== "server-gpu-restart-loop" && !(server && process.env.OPENBOT_SERVER_GPU === "1" && mode.hardwareAcceleration))', 1)
    prefix = 'import { configureOpenBotServerGraphics } from "/usr/local/lib/openbot-graphics/runtime.mjs";\n'
    return prefix + text.replace(resolver, resolver_patched, 1).replace(read_mode, read_patched, 1).replace(configure, configure_patched, 1)


def extract_wayland_policy(text, split_x11=None):
    result = {name: function(text, name) for name in EXPECTED_WAYLAND_POLICY
              if name != "accelerationByReason" and not (split_x11 is not None and name == "usesX11Windows")}
    if split_x11 is not None:
        if re.search(r"(?m)^function usesX11Windows\(", text):
            raise ValueError("Unexpected duplicate X11 helper")
        result["usesX11Windows"] = split_x11
    table = re.findall(r"(?m)^var accelerationByReason = \{\n.*?^\};", text, re.S | re.M)
    if len(table) != 1:
        raise ValueError("GPU reason map changed; upstream requires review")
    result["accelerationByReason"] = table[0]
    return result


def patch_wayland_policy(text, split_x11=None):
    actual = extract_wayland_policy(text, split_x11)
    normalize = lambda value: re.sub(r"\s+", "", value)
    # 0.96.5's released bundle renumbers the logging binding from $7 to $8.
    # Accept only the two reviewed whole-policy variants; all other drift fails closed.
    def expected_variant(expected, logger):
        expected = expected.replace("logger$7", logger)
        if split_x11 is not None:
            # 0.96.7 imports these unchanged type guards from the pinned IPC chunk.
            expected = expected.replace("isDynamicRecord$1", "isDynamicRecord").replace("isString$1", "isString")
        return expected
    if not any(all(normalize(actual[name]) == normalize(expected_variant(expected, logger))
                   for name, expected in EXPECTED_WAYLAND_POLICY.items())
               for logger in (("logger$8",) if split_x11 is not None else ("logger$7", "logger$8"))):
        raise ValueError("Wayland GPU policy changed; upstream requires review")
    if "configureOpenBotServerGraphics" in text:
        raise ValueError("Refusing an already patched application")
    resolver = actual["resolveLinuxGpuMode"]
    read_mode = actual["readLinuxGpuMode"]
    configure = actual["configureLinuxGpu"]
    # Preserve the new server restart-loop marker and upstream software mode.
    # For opted-in servers only, consult the existing crash and startup guards.
    # The container uses X11 with no desktop Wayland-to-XWayland restart path:
    # any current server crash record stays fail-closed, regardless of platform.
    # Desktop Wayland recovery is kept unchanged.
    resolver_patched = resolver.replace(
        'if (server) return gpuMode(restartLoop?.chromium === chromiumMajor ? "server-gpu-restart-loop" : "server");',
        'if (server && restartLoop?.chromium === chromiumMajor) return gpuMode("server-gpu-restart-loop");\n'
        '  if (server && process.env.OPENBOT_SERVER_GPU !== "1") return gpuMode("server");\n'
        '  if (server && input.crash?.chromium === chromiumMajor) return gpuMode("gpu-process-crash");', 1)
    read_patched = read_mode.replace('process.platform === "linux" && !server;',
        'process.platform === "linux" && (!server || process.env.OPENBOT_SERVER_GPU === "1");', 1)
    marker = 'if (process.platform !== "linux") return mode;'
    configure_patched = configure.replace(marker, marker + "\n  configureOpenBotServerGraphics(app, { userDataPath, server, ownsInstance, movedForSoftwareRendering }, mode);", 1)
    configure_patched = configure_patched.replace(
        'if (mode.reason !== "environment-off" && mode.reason !== "server-gpu-restart-loop")',
        'if (mode.reason !== "environment-off" && mode.reason !== "server-gpu-restart-loop" && !(server && process.env.OPENBOT_SERVER_GPU === "1" && mode.hardwareAcceleration))', 1)
    prefix = 'import { configureOpenBotServerGraphics } from "/usr/local/lib/openbot-graphics/runtime.mjs";\n'
    return prefix + text.replace(resolver, resolver_patched, 1).replace(read_mode, read_patched, 1).replace(configure, configure_patched, 1)


def read_archive(path):
    stream = path.open("rb")
    first = stream.read(16)
    marker, header_size, payload_size, json_size = struct.unpack("<IIII", first)
    if marker != 4 or header_size != payload_size + 4 or not 0 < json_size < 64 * 1024 * 1024:
        raise ValueError("Unexpected ASAR format")
    header = json.loads(stream.read(json_size))
    return stream, header, 8 + header_size


def entry(header, name):
    current = header
    for part in name.split("/"):
        current = current["files"][part]
    if current.get("unpacked") or "link" in current:
        raise ValueError("Expected a packed regular application file")
    return current


def read_entry(stream, start, info):
    stream.seek(start + int(info["offset"]))
    data = stream.read(info["size"])
    if len(data) != info["size"]:
        raise ValueError("Incomplete ASAR file")
    integrity = info.get("integrity")
    if not integrity or integrity["algorithm"] != "SHA256" or hashlib.sha256(data).hexdigest() != integrity["hash"]:
        raise ValueError("Original application integrity check failed")
    size = integrity["blockSize"]
    if type(size) is not int or not 0 < size <= 16 * 1024 * 1024 or integrity["blocks"] != [
            hashlib.sha256(data[i:i + size]).hexdigest() for i in range(0, len(data), size)]:
        raise ValueError("ASAR integrity block check failed")
    return data


# Exact 0.96.7 released Linux bundle: bundling moved usesX11Windows and the
# type guards to imported chunks. Source functions are unchanged from 0.96.5.
# Refuse any drift in the main bundle or its reviewed imported dependencies.
SPLIT_WAYLAND_MAIN = "112dd72e7080ddb95403a55d4517faf9476c60d585e675720a66efdd23a6b4f9"
SPLIT_WAYLAND_CHUNKS = {
    "out/main/system-hour-cycle-D26CXRNG.js": "6a8ca41b9ac05f2bf5382d5d9769dc3e199eb1169f36dbec16e3dc5eab2b695d",
    "out/main/ipc-DBtLhJy-.js": "093ae0affbffcf89f7959035ec7d498a0629aaff484d7b322c1c238e74829856",
}


# 0.96.9 uses the same reviewed policy but moves the X11 helper to a
# different chunk. Pin the released amd64 main and both direct dependencies.
SPLIT_WAYLAND_0969_MAIN = "a828396b47a928792d310edf88f4ebe67b9784703bf180455183fe4018bca151"
SPLIT_WAYLAND_0969_CHUNKS = {
    "out/main/relayed-messaging-installs-CW__wFU3.js": "225c837b1fd0a57f29ad86f3f9aa3b352448c1dcde1c818bfe4004cd8c43e109",
    "out/main/ipc-CLJqQXrU.js": "64dac7fc2a8b91cb1d2c707755c3c5a24f063066c0d2f65df419b7b22e5329ba",
}


# Exact 0.97.0 Linux build: the same reviewed GPU policy and direct guards.
SPLIT_WAYLAND_0970_MAIN = "1da6eb949c652c99744c7a0d9844301a5c32c20a550090fcd8a88ee331c8c4a7"
SPLIT_WAYLAND_0970_CHUNKS = {
    "out/main/relayed-messaging-installs-B4GvTl3f.js": "df29d1d79dddcce82e837a1014e6ad2f2e97e0d375cdcf9b94aea4d2d995c37f",
    "out/main/ipc-CHFQQKJN.js": "8ebf4efb7f3250a75d931d5f9bed00dee6cc570d7c08b03c984e9ad62c2311e9",
}


def reviewed_split_x11(stream, header, start, original, version):
    releases = {
        "0.96.7": (SPLIT_WAYLAND_MAIN, SPLIT_WAYLAND_CHUNKS, "out/main/system-hour-cycle-D26CXRNG.js"),
        "0.96.9": (SPLIT_WAYLAND_0969_MAIN, SPLIT_WAYLAND_0969_CHUNKS, "out/main/relayed-messaging-installs-CW__wFU3.js"),
        "0.97.0": (SPLIT_WAYLAND_0970_MAIN, SPLIT_WAYLAND_0970_CHUNKS, "out/main/relayed-messaging-installs-B4GvTl3f.js"),
    }
    if version not in releases:
        return None
    main_digest, chunk_digests, helper = releases[version]
    if hashlib.sha256(original).hexdigest() != main_digest:
        return None
    chunks = {}
    for name, digest in chunk_digests.items():
        data = read_entry(stream, start, entry(header, name))
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Split Wayland dependency changed; upstream requires review")
        chunks[name] = data.decode()
    return function(chunks[helper], "usesX11Windows")


def main():
    inspect = sys.argv[1] == "--inspect"
    source = Path(sys.argv[2] if inspect else sys.argv[1])
    stream, header, start = read_archive(source)
    package = json.loads(read_entry(stream, start, entry(header, "package.json")))
    if package["name"] != "openbot" or package["main"] not in SUPPORTED_ENTRY_POINTS:
        raise ValueError("Unexpected application package")
    # The modern start.js is a bootstrap; the guarded policy lives in index.js.
    if package["main"] == "./out/main/start.js":
        bootstrap = read_entry(stream, start, entry(header, "out/main/start.js"))
        if bootstrap.count(b'await import("./index.js");') != 1:
            raise ValueError("Unexpected application bootstrap; upstream requires review")
    info = entry(header, MAIN_BUNDLE)
    original = read_entry(stream, start, info)
    version = package["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Expected a stable release version")
    recovery = None
    if tuple(map(int, version.split("."))) >= (0, 98, 0):
        if package["main"] != "./out/main/start.js":
            raise ValueError("Expected a reviewed application bootstrap")
        with source.open("rb") as archive:
            asar_digest = hashlib.file_digest(archive, "sha256").hexdigest()
        text = original.decode()
        module, helpers = gpu_recovery.review(version, asar_digest, text,
            lambda name: read_entry(stream, start, entry(header, name)), function)
        prefix = 'import { configureOpenBotServerGraphics } from "/usr/local/lib/openbot-graphics/runtime.mjs";\n'
        patched = (prefix + gpu_recovery.replace_once(text, module, gpu_recovery.patch(module))).encode()
        recovery = {"upstream": module, "helpers": helpers}
    else:
        split_x11 = reviewed_split_x11(stream, header, start, original, version)
        patched = patch_main(original.decode(), split_x11).encode()
    if inspect:
        stream.close()
        return
    output = Path(sys.argv[2])
    block_size = info["integrity"]["blockSize"]
    if not isinstance(block_size, int) or not 0 < block_size <= 16 * 1024 * 1024:
        raise ValueError("Unexpected ASAR integrity block size")
    info.update(size=len(patched), offset=str(source.stat().st_size - start), integrity={
        "algorithm": "SHA256", "hash": hashlib.sha256(patched).hexdigest(),
        "blockSize": block_size,
        "blocks": [hashlib.sha256(patched[n:n + block_size]).hexdigest() for n in range(0, len(patched), block_size)],
    })
    raw = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()
    padding = b"\0" * (-len(raw) % 4)
    size = 8 + len(raw) + len(padding)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as target:
        target.write(struct.pack("<IIII", 4, size, size - 4, len(raw)))
        target.write(raw + padding)
        stream.seek(start)
        shutil.copyfileobj(stream, target, 1024 * 1024)
        target.write(patched)
    stream.close()
    os.chmod(output, 0o644)
    check, checked, base = read_archive(output)
    actual = read_entry(check, base, entry(checked, MAIN_BUNDLE))
    if actual != patched:
        raise ValueError("Patched ASAR verification failed")
    check.close()
    if len(sys.argv) > 3 and recovery:
        recovery["patched"] = gpu_recovery.section(actual.decode())
        Path(sys.argv[3]).write_text(json.dumps(recovery))
    elif len(sys.argv) > 3:
        patched_text = patched.decode()
        policy = {name: function(patched_text, name) for name in ("resolveLinuxGpuMode", "configureLinuxGpu")}
        if package["main"] == "./out/main/start.js":
            policy["readLinuxGpuMode"] = function(patched_text, "readLinuxGpuMode")
            if "function runsWebGlOnCpu(" in patched_text:
                policy["runsWebGlOnCpu"] = function(patched_text, "runsWebGlOnCpu")
            if "startGpuProcessOnSwiftShader(" in policy["configureLinuxGpu"]:
                policy["startGpuProcessOnSwiftShader"] = function(patched_text, "startGpuProcessOnSwiftShader")
        if "server-gpu-restart-loop" in policy["resolveLinuxGpuMode"]:
            if "wayland-gpu-process-crash" in policy["resolveLinuxGpuMode"]:
                reviewed = extract_wayland_policy(patched_text, split_x11)
                # The isolated harness stubs OS/filesystem functions; retain actual
                # recordGpuCrash and blameWaylandForOldCrash for policy checks.
                for name in ("windowPlatform", "readGpuFailure", "readUnfinishedStart", "writeGpuFailure", "usesX11Windows"):
                    reviewed.pop(name)
            else:
                reviewed = extract_restart_loop_policy(patched_text)
            reviewed.pop("quitOnGpuRestartLoop")  # VM harness supplies an instrumented stub.
            policy.update(reviewed)
        elif "gpuMode(" in policy["resolveLinuxGpuMode"]:
            policy.update(extract_refactored_policy(patched_text))
        Path(sys.argv[3]).write_text(json.dumps(policy))
    print(f"Patched OpenBot {package['version']}; GPU crash policy and ASAR integrity metadata retained")


if __name__ == "__main__":
    main()

