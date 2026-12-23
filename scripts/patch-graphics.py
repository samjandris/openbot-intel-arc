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


def patch_main(text):
    resolver = function(text, "resolveLinuxGpuMode")
    normalized = lambda value: re.sub(r"\s+", "", value)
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
    return data


def main():
    source, output = map(Path, sys.argv[1:3])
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
    patched = patch_main(original.decode()).encode()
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
    assert read_entry(check, base, entry(checked, MAIN_BUNDLE)) == patched
    check.close()
    if len(sys.argv) > 3:
        patched_text = patched.decode()
        policy = {name: function(patched_text, name) for name in ("resolveLinuxGpuMode", "configureLinuxGpu")}
        if package["main"] == "./out/main/start.js":
            policy["readLinuxGpuMode"] = function(patched_text, "readLinuxGpuMode")
            if "function runsWebGlOnCpu(" in patched_text:
                policy["runsWebGlOnCpu"] = function(patched_text, "runsWebGlOnCpu")
            if "startGpuProcessOnSwiftShader(" in policy["configureLinuxGpu"]:
                policy["startGpuProcessOnSwiftShader"] = function(patched_text, "startGpuProcessOnSwiftShader")
        if "server-gpu-restart-loop" in policy["resolveLinuxGpuMode"]:
            reviewed = extract_restart_loop_policy(patched_text)
            reviewed.pop("quitOnGpuRestartLoop")  # VM harness supplies an instrumented stub.
            policy.update(reviewed)
        elif "gpuMode(" in policy["resolveLinuxGpuMode"]:
            policy.update(extract_refactored_policy(patched_text))
        Path(sys.argv[3]).write_text(json.dumps(policy))
    print(f"Patched OpenBot {package['version']}; GPU crash policy and ASAR integrity metadata retained")


if __name__ == "__main__":
    main()
