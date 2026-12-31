"""Review and patch the versioned Linux GPU recovery policy (OpenBot 0.98+)."""
import hashlib
import re

# Lock *all* packaged code, including the bootstrap, call site and split dependencies.
# Independently check the recovery code below so renewing a release pin alone cannot
# approve changed policy. Never execute an unreviewed bundle to discover its layout.
REVIEWED_ASARS = {
    "0.98.1": "48affcca9680e45a25c088fdb9f8200223dda157700f54f156ada0a9f616c6fa",
}
POLICY_DIGEST = "19a117084b8501e8a26b1583baf31c090b1942b3615c31b176ae02f3b9292be1"
# Imported name, local dependencies in that chunk, SHA256 of the exact source
# joined with newlines. Resolve import/export bindings, not generated filenames.
DEPENDENCIES = {
    "usesX11Windows": (("currentWindowPlatform", "resolveLinuxWindowPlatform",
                        "inWaylandSessionEnvironment"),
                       "32c985b4080fd405e38da0177c73d801eb69a1ba257735f0392c871bb4769984"),
    "isString": (("isDynamicRecord",),
                 "af6b6e3641efc93dd28435f39101b620b5803e20581d565bf86461982e57acce"),
    "countCrashDumps": ((), "3cb389a9e397bb9253d4a6450f66bd015a13509c8f0d3512a6ace397c8ebf8a7"),
    "isMissingFileError": ((), "edaf8bdd051daa5c6b4db2ef769d6589c6f5904e8588b983df8b228f12640477"),
}
BEGIN = "// src/main/linux-gpu-mode.ts\n"
END = "// src/main/linux-password-store.ts\n"
CALL = """var linuxGpuMode = configureLinuxGpu({
\tuserDataPath: app.getPath("userData"),
\townsInstance: hasSingleInstanceLock,
\tserver: hostedServer !== null || serverMode !== null,
\tmovedForSoftwareRendering
});"""


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def section(text):
    if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) >= text.index(END):
        raise ValueError("Ambiguous Linux GPU module boundaries")
    return text[text.index(BEGIN):text.index(END)]


def imported_chunk(main, name, read):
    matches = []
    for bindings, chunk in re.findall(r'^import \{ (.+?) \} from "(\./[\w-]+\.js)";$', main, re.M):
        for binding in bindings.split(", "):
            symbol, _, alias = binding.partition(" as ")
            if (alias or symbol) == name:
                matches.append((symbol, chunk[2:]))
    if len(matches) != 1:
        raise ValueError(f"Expected a unique import of {name}")
    symbol, chunk = matches[0]
    source = read("out/main/" + chunk).decode()
    exports = re.findall(r"^export \{ (.+?) \};$", source, re.M)
    expected = name if name == symbol else f"{name} as {symbol}"
    if sum(line.split(", ").count(expected) for line in exports) != 1:
        raise ValueError(f"Unexpected export of {name} from {chunk}")
    return chunk, source


def review(version, asar_digest, main, read, function):
    """Print a review inventory even on digest drift. Return only verified JS."""
    print(f"OpenBot {version} ASAR {asar_digest}, index.js {digest(main)}", flush=True)
    module = section(main)
    print(f"Linux GPU module {digest(module)}", flush=True)
    drift = []
    if REVIEWED_ASARS.get(version) != asar_digest:
        drift.append("release/ASAR")
    if digest(module) != POLICY_DIGEST:
        drift.append("Linux GPU module")
    if (main.count(CALL) != 1 or main.count("app.enableSandbox();") != 1
            or main.index("app.enableSandbox();") > main.index(CALL)
            or "configureOpenBotServerGraphics" in main or "OPENBOT_SERVER_GPU" in main):
        raise ValueError("Unexpected GPU call site, sandbox setup or duplicate patch")
    helpers = []
    for name, (local, expected) in DEPENDENCIES.items():
        chunk, source = imported_chunk(main, name, read)
        if name == "isString" and imported_chunk(main, "isDynamicRecord", read)[0] != chunk:
            raise ValueError("Unexpected record guard import")
        code = "\n".join(function(source, key) for key in (name, *local))
        print(f"{chunk} {digest(source)}: {name} and dependencies {digest(code)}", flush=True)
        if digest(code) != expected:
            drift.append(name)
        if name == "countCrashDumps":
            depth = "var CRASH_DUMP_DEPTH = 3;"
            if source.count(depth) != 1:
                drift.append("crash dump depth")
            helpers.append(depth)
        helpers.append(code)
    if drift:
        raise ValueError("GPU recovery requires review: " + ", ".join(drift))
    return module, "\n".join(helpers)


def replace_once(text, before, after):
    if text.count(before) != 1:
        raise ValueError(f"Expected exactly one GPU patch site: {before}")
    return text.replace(before, after, 1)


def patch(module):
    # Preserve server=true (no desktop force-on override). The upstream restart
    # marker is Chromium-only. Only crash/start records use activeGpuFailure.
    module = replace_once(module,
        'if (server) return gpuMode(restartLoop?.chromium === chromiumMajor ? "server-gpu-restart-loop" : "server");',
        'if (server && restartLoop?.chromium === chromiumMajor) return gpuMode("server-gpu-restart-loop");\n'
        '\tif (server && process.env.OPENBOT_SERVER_GPU !== "1") return gpuMode("server");')
    module = replace_once(module, 'const linux = process.platform === "linux" && !server;',
        'const linux = process.platform === "linux" && (!server || process.env.OPENBOT_SERVER_GPU === "1");')
    # The server has no desktop Wayland-to-XWayland restart path.
    crash = "const crash = activeGpuFailure(input.crash, chromiumMajor, appVersion, now);"
    module = replace_once(module, crash, crash + '\n\tif (server && crash) return gpuMode("gpu-process-crash");')
    swiftshader = 'if (mode.reason !== "environment-off" && mode.reason !== "server-gpu-restart-loop")'
    return replace_once(module, swiftshader,
        'const arcServer = server && process.env.OPENBOT_SERVER_GPU === "1";\n'
        '\tif (arcServer) configureOpenBotServerGraphics(app, { userDataPath, server, ownsInstance, movedForSoftwareRendering }, mode);\n'
        '\tif (!(arcServer && mode.hardwareAcceleration) && mode.reason !== "environment-off" && mode.reason !== "server-gpu-restart-loop")')
