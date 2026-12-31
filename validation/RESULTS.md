# OpenBot 0.98.1 graphics review

**Software checks passed. A380 hardware and deployment remain unverified.**
[Draft run 52977996502](https://github.com/samjandris/openbot-intel-arc/actions/runs/52977996502)
stopped at the GPU policy guard on `375ae152`. [Isolated run 52988055399](https://github.com/samjandris/openbot-intel-arc/actions/runs/52988055399/job/164063384143)
tested [the repair](https://github.com/samjandris/openbot-intel-arc/commit/d176421deaeee2b50ea27de269c6820fbcffcdd8)
with a read-only token on the same official image. It had no registry login,
push, promotion or artifact upload. The runner's local image ID is disposable.

## Exact inputs

| Object | SHA-256 |
| --- | --- |
| Official `ghcr.io/nightly-labs/openbot:0.98.1` index | `8f40663c9d71d9b202ba25c340a740851b8cf250455f934c5c76335d4036c4a6` |
| Linux amd64 manifest | `3286423987a5844c1d5d54dcc20a637faa05fcb384f3b7e970f673939baa3997` |
| Application layer | `dd880c129d7e18fc900c3ea287fb1e04cdef6a587206699b06046f6c9c15d72a` |
| Original `app.asar` | `48affcca9680e45a25c088fdb9f8200223dda157700f54f156ada0a9f616c6fa` |
| Original `out/main/index.js` | `228ce7c0e841fc27a2c338e46fdd0c118f378a1ddaf3aeb8894ab7a600462f58` |
| Original Linux GPU module | `19a117084b8501e8a26b1583baf31c090b1942b3615c31b176ae02f3b9292be1` |
| Locally patched `out/main/index.js` | `03d2f0206bb54ab002d1ff2afdb6fc9efee716b9f2263bfe2f32f97fa17fcc8b` |
| Locally patched `app.asar` | `b945704a4894e0bb5500aa2a0dbb771c05ba8d034c77087c980cc7b668e01bdf` |

The official image reports revision `1965d95f88ef7f734eebad4b3f8a8f84713027f1`.
The packaged bootstrap imports `index.js`. Its call to `app.enableSandbox()`
precedes GPU configuration. The owner comes from the single-instance lock.
The import graph leads to `team-webrtc-file-transfer-BJ_LHvZU.js` for X11,
`avatar-images-Oo1DAdy4.js` for record guards, `windows-gpu-recovery-BbSCc0uK.js`
for crash dumps and `game-source-files-DH4O9NUZ.js` for missing files. Inspection
prints the resolved chunk and helper digests. No downloaded application code
belongs in this repository.

## What the tests establish

* Only the explicit server opt-in can reach the A380 extension. The server
  input stays true, so the desktop force-on override cannot clear a guard.
  Matching Chromium restart-loop records block even after an app update.
  Crash and startup records use the upstream version-2 reader, Chromium major,
  optional app version and an absolute age below 259,200,000 ms. The reader
  caps recorded time at file mtime. A clean interrupted start gets one retry.
* The original monitor and tracker remain unchanged. The sixth qualifying
  crash within 600 seconds persists fallback once. Ten unexpected GPU exits
  within 60 seconds quit, including exits that do not count as crashes. Clean,
  non-GPU and context-loss exits are ignored. Tests cover exact boundaries,
  shutdown, owner-only writes, 30-second confirmation and both loop handlers.
* Desktop Wayland recovery and stock server SwiftShader behavior are compared
  with the unpatched module. The packaged X11 helper checks Ozone, session type
  and Wayland environment variables. Any active server crash selects software.
  Only an accessible A380 character device under the expected identity enables
  Vulkan. Synthetic browser responses exercise preference and rendering checks.
* CI verifies that the tested policy came from the actual ASAR, all original
  payload bytes and unrelated entries are intact, modified JavaScript parses,
  and altered policy or dependencies are rejected even with a matching release
  pin. The official 0.92.0 and 0.97.0 archives also passed local patch, payload,
  syntax and legacy policy checks.
* The isolated image retained the upstream `openbot` user, UID/GID 1000:1000,
  Tini entrypoint and null command. The first run installed FFmpeg
  `7:6.1.1-3ubuntu5`, vainfo `2.12.0+ds1-1` and intel-media-va-driver-non-free
  `24.1.0+ds1-1`. It verified iHD, h264_vaapi and Vulkan availability and both
  helpers' missing-device failures with networking disabled. It did not start
  OpenBot, use a profile or perform a GPU encode.

## Reviewing the next release

1. On the review machine, resolve the official stable tag, record the index
   and amd64 manifest, then extract the ASAR by digest without starting OpenBot.
   Keep it in private temporary storage. Use Python 3.11 or later.
2. Run `python3 scripts/patch-graphics.py --inspect /path/to/app.asar` there.
   The read-only command reports the module and split helper fingerprints.
   Unknown releases fail closed. Review the actual source, bootstrap, server
   and owner wiring, sandbox, imported bindings and recovery behavior. Inspect
   the official entrypoint and container defaults too.
3. Update the reviewed image and archive pins only after that review. If any
   policy or helper changed, adapt the integration and its behavioral tests
   first. Do not relax the checks, normalize away changes or regenerate pins
   automatically. Repeat the isolated job on a dedicated test branch with
   the updated version, branch filter and concurrency group. Keep the workflow
   read-only and out of release commits.
4. A passing job permits review for a future candidate build. Follow the
   [target hardware and rollback gates](../DEPLOYMENT.md#acceptance-gates-for-the-0981-review)
   before any promotion. If a future browser integration cannot preserve
   recovery, evaluate stock browser plus iHD helpers only in a distinct
   nonpublishing experiment. Never select it automatically for a live update.

Keep raw logs, profiles, backup records, screenshots and private reports outside
Git and CI artifacts.
