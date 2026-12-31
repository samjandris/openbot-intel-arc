#!/usr/bin/env python3
"""Failure-path and ASAR round-trip checks. Never read a user profile."""
import hashlib
import importlib.util
import json
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch as mock_patch
from pathlib import Path

spec = importlib.util.spec_from_file_location("patch", Path(__file__).with_name("patch-graphics.py"))
patch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(patch)
CONFIGURE = '''function configureLinuxGpu(options) {
  const mode = resolveLinuxGpuMode({ platform: process.platform, server: options.server, disableGpu: process.env.OPENBOT_DISABLE_GPU });
  if (mode.reason === "not-linux") return mode;
  if (!mode.hardwareAcceleration) {
    app.disableHardwareAcceleration();
    return mode;
  }
  writeGpuFailure(startPath, chromiumMajor);
  app.on("child-process-gone", () => {
    writeGpuFailure(crashPath, chromiumMajor);
  });
  return mode;
}'''


class PatchTest(unittest.TestCase):
    def test_policy_drift_and_duplicate_patch_fail(self):
        original = patch.EXPECTED_RESOLVER + "\n" + CONFIGURE
        updated = patch.patch_main(original)
        self.assertIn('server: options.server && process.env.OPENBOT_SERVER_GPU !== "1",', updated)
        self.assertIn(patch.EXPECTED_RESOLVER, updated)
        with self.assertRaises(ValueError):
            patch.patch_main(updated)
        with self.assertRaises(ValueError):
            patch.patch_main(original.replace('reason: "gpu-process-crash"', 'reason: "changed"'))
        with self.assertRaises(ValueError):
            patch.patch_main(original.replace('writeGpuFailure(crashPath, chromiumMajor);', ''))

    def test_refactored_policy_guard(self):
        original = "\n".join(patch.EXPECTED_REFACTORED_POLICY.values())
        updated = patch.patch_main(original)
        self.assertIn('if (server && process.env.OPENBOT_SERVER_GPU !== "1")', updated)
        self.assertIn('configureOpenBotServerGraphics(app, { userDataPath, server, ownsInstance, startConfirmMs }, mode);', updated)
        self.assertIn(patch.EXPECTED_REFACTORED_POLICY["monitorGpu"], updated)
        self.assertIn(patch.EXPECTED_REFACTORED_POLICY["accelerationByReason"], updated)
        with self.assertRaises(ValueError):
            patch.patch_main(updated)
        # Changes to each reviewed part must fail closed, including the separate map and monitor.
        for name, fixture in patch.EXPECTED_REFACTORED_POLICY.items():
            mutated = original.replace(fixture, fixture.replace("server", "serverDrift", 1), 1)
            if mutated == original:
                mutated = original.replace(fixture, fixture.replace("return", "throw", 1), 1)
            if mutated == original:
                mutated = original.replace(fixture, fixture.replace("app.", "other.", 1), 1)
            self.assertNotEqual(mutated, original, name)
            with self.subTest(name=name), self.assertRaises(ValueError):
                patch.patch_main(mutated)

    def test_restart_loop_policy_guard(self):
        original = "\n".join(patch.EXPECTED_RESTART_LOOP_POLICY.values())
        updated = patch.patch_main(original)
        self.assertIn('if (server && restartLoop?.chromium === chromiumMajor)', updated)
        self.assertIn('(!server || process.env.OPENBOT_SERVER_GPU === "1")', updated)
        self.assertIn(patch.EXPECTED_RESTART_LOOP_POLICY["quitOnGpuRestartLoop"], updated)
        for name, fixture in patch.EXPECTED_RESTART_LOOP_POLICY.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                patch.patch_main(original.replace(fixture, fixture.replace("{", "{/*drift*/", 1), 1))

    def test_wayland_policy_guard(self):
        original = "\n".join(patch.EXPECTED_WAYLAND_POLICY.values())
        updated = patch.patch_main(original)
        self.assertIn('if (server && input.crash?.chromium === chromiumMajor) return gpuMode("gpu-process-crash");', updated)
        self.assertIn('if (server && restartLoop?.chromium === chromiumMajor)', updated)
        self.assertIn('(!server || process.env.OPENBOT_SERVER_GPU === "1")', updated)
        for name in ("recordGpuCrash", "blameWaylandForOldCrash", "quitOnGpuRestartLoop", "accelerationByReason", "monitorGpu"):
            self.assertIn(patch.EXPECTED_WAYLAND_POLICY[name], updated)
        with self.assertRaises(ValueError):
            patch.patch_main(updated)
        for name, fixture in patch.EXPECTED_WAYLAND_POLICY.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                patch.patch_main(original.replace(fixture, fixture.replace("{", "{/*drift*/", 1), 1))

    def test_wayland_logger_renumbering_is_exact(self):
        original = "\n".join(patch.EXPECTED_WAYLAND_POLICY.values())
        variant = original.replace("logger$7", "logger$8")
        self.assertNotEqual(variant, original)
        updated = patch.patch_main(variant)
        self.assertIn(patch.EXPECTED_WAYLAND_POLICY["monitorGpu"].replace("logger$7", "logger$8"), updated)
        self.assertIn('if (server && restartLoop?.chromium === chromiumMajor)', updated)
        for changed in (variant.replace("logger$8", "logger$9"),
                        variant.replace("logger$8", "logger$7", 1),
                        variant.replace('return gpuMode("gpu-process-crash")', 'return gpuMode("default")', 1)):
            self.assertNotEqual(changed, variant)
            with self.assertRaises(ValueError):
                patch.patch_main(changed)

    def test_split_wayland_policy_requires_verified_external_helper(self):
        helper = patch.EXPECTED_WAYLAND_POLICY["usesX11Windows"]
        variant = "\n".join(v for k, v in patch.EXPECTED_WAYLAND_POLICY.items() if k != "usesX11Windows")
        variant = variant.replace("logger$7", "logger$8").replace("isDynamicRecord$1", "isDynamicRecord").replace("isString$1", "isString")
        with self.assertRaises(ValueError):
            patch.patch_main(variant)
        updated = patch.patch_main(variant, helper)
        self.assertIn('if (server && restartLoop?.chromium === chromiumMajor)', updated)
        self.assertIn('if (server && input.crash?.chromium === chromiumMajor)', updated)
        for bad in (variant.replace("logger$8", "logger$9"),
                    variant.replace("isDynamicRecord(value)", "true"),
                    variant + "\n" + helper):
            with self.assertRaises(ValueError):
                patch.patch_main(bad, helper)
        with self.assertRaises(ValueError):
            patch.patch_main(variant, helper.replace('!== "wayland"', '=== "wayland"'))

        # Exercise the exact-release gate with synthetic chunks; do not bundle
        # the real proprietary application or any downloaded artifacts in git.
        original = variant.encode()
        chunks = {"out/main/system-hour-cycle-D26CXRNG.js": helper.encode(),
                  "out/main/ipc-DBtLhJy-.js": b"type guard fixture"}
        digests = {name: hashlib.sha256(data).hexdigest() for name, data in chunks.items()}
        with mock_patch.object(patch, "SPLIT_WAYLAND_MAIN", hashlib.sha256(original).hexdigest()), \
                mock_patch.object(patch, "SPLIT_WAYLAND_CHUNKS", digests), \
                mock_patch.object(patch, "entry", side_effect=lambda h, n: n), \
                mock_patch.object(patch, "read_entry", side_effect=lambda s, o, n: chunks[n]):
            self.assertEqual(patch.reviewed_split_x11(None, None, 0, original, "0.96.7"), helper)
            self.assertIsNone(patch.reviewed_split_x11(None, None, 0, original, "0.96.8"))
            self.assertIsNone(patch.reviewed_split_x11(None, None, 0, original + b"drift", "0.96.7"))
            chunks["out/main/ipc-DBtLhJy-.js"] += b"drift"
            with self.assertRaises(ValueError):
                patch.reviewed_split_x11(None, None, 0, original, "0.96.7")

    def test_split_wayland_0969_requires_exact_main_and_both_chunks(self):
        helper = patch.EXPECTED_WAYLAND_POLICY["usesX11Windows"]
        original = b"synthetic 0.96.9 main"
        chunks = {"out/main/relayed-messaging-installs-CW__wFU3.js": helper.encode(),
                  "out/main/ipc-CLJqQXrU.js": b"type guard fixture"}
        digests = {name: hashlib.sha256(data).hexdigest() for name, data in chunks.items()}
        with mock_patch.object(patch, "SPLIT_WAYLAND_0969_MAIN", hashlib.sha256(original).hexdigest()), \
                mock_patch.object(patch, "SPLIT_WAYLAND_0969_CHUNKS", digests), \
                mock_patch.object(patch, "entry", side_effect=lambda h, n: n), \
                mock_patch.object(patch, "read_entry", side_effect=lambda s, o, n: chunks[n]):
            self.assertEqual(patch.reviewed_split_x11(None, None, 0, original, "0.96.9"), helper)
            self.assertIsNone(patch.reviewed_split_x11(None, None, 0, original, "0.96.10"))
            self.assertIsNone(patch.reviewed_split_x11(None, None, 0, original + b"drift", "0.96.9"))
            for name in chunks:
                saved = chunks[name]
                chunks[name] += b"drift"
                with self.assertRaises(ValueError):
                    patch.reviewed_split_x11(None, None, 0, original, "0.96.9")
                chunks[name] = saved

    def test_split_wayland_0970_requires_exact_main_and_both_chunks(self):
        helper = patch.EXPECTED_WAYLAND_POLICY["usesX11Windows"]
        original = b"synthetic 0.97.0 main"
        chunks = {"out/main/relayed-messaging-installs-B4GvTl3f.js": helper.encode(),
                  "out/main/ipc-CHFQQKJN.js": b"type guard fixture"}
        digests = {name: hashlib.sha256(data).hexdigest() for name, data in chunks.items()}
        with mock_patch.object(patch, "SPLIT_WAYLAND_0970_MAIN", hashlib.sha256(original).hexdigest()), \
                mock_patch.object(patch, "SPLIT_WAYLAND_0970_CHUNKS", digests), \
                mock_patch.object(patch, "entry", side_effect=lambda h, n: n), \
                mock_patch.object(patch, "read_entry", side_effect=lambda s, o, n: chunks[n]):
            self.assertEqual(patch.reviewed_split_x11(None, None, 0, original, "0.97.0"), helper)
            self.assertIsNone(patch.reviewed_split_x11(None, None, 0, original, "0.97.1"))
            self.assertIsNone(patch.reviewed_split_x11(None, None, 0, original + b"drift", "0.97.0"))
            for name in chunks:
                saved = chunks[name]
                chunks[name] += b"drift"
                with self.assertRaises(ValueError):
                    patch.reviewed_split_x11(None, None, 0, original, "0.97.0")
                chunks[name] = saved

    def test_archive_round_trip_preserves_other_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            contents = {
                "package.json": json.dumps({"name": "openbot", "version": "0.52.1", "main": "./out/main/index.js"}).encode(),
                "out/main/index.js": (patch.EXPECTED_RESOLVER + "\n" + CONFIGURE).encode(),
                "untouched.txt": b"unchanged public fixture\n",
            }
            header = {"files": {}}
            offset = 0
            for name, data in contents.items():
                node = header
                parts = name.split('/')
                for part in parts[:-1]:
                    node = node['files'].setdefault(part, {"files": {}})
                digest = hashlib.sha256(data).hexdigest()
                node['files'][parts[-1]] = {"size": len(data), "offset": str(offset), "integrity": {
                    "algorithm": "SHA256", "hash": digest, "blockSize": 4194304, "blocks": [digest]}}
                offset += len(data)
            header['files']['native.node'] = {"size": 100, "unpacked": True}
            raw = json.dumps(header).encode()
            pad = b'\0' * (-len(raw) % 4)
            size = 8 + len(raw) + len(pad)
            source = root / 'original.asar'
            source.write_bytes(struct.pack('<IIII', 4, size, size - 4, len(raw)) + raw + pad + b''.join(contents.values()))
            output = root / 'patched.asar'
            subprocess.run(['python3', str(Path(patch.__file__)), str(source), str(output)], check=True)
            stream, actual, start = patch.read_archive(output)
            for name in ('package.json', 'untouched.txt'):
                self.assertEqual(patch.read_entry(stream, start, patch.entry(actual, name)), contents[name])
            changed = patch.read_entry(stream, start, patch.entry(actual, 'out/main/index.js')).decode()
            self.assertIn('configureOpenBotServerGraphics(app, options, mode);', changed)
            self.assertEqual(actual['files']['native.node'], header['files']['native.node'])
            stream.close()


if __name__ == '__main__':
    unittest.main()

