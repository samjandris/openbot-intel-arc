# OpenBot with Intel Arc A380 graphics and video encoding

This compatibility branch tests OpenBot **0.98.1** on an isolated GitHub runner.
It builds from the reviewed official amd64 image and exercises the packaged GPU
policy, Intel media setup and a simulated browser fixture. It never publishes a
candidate or updates `:unraid`. See [validation](validation/RESULTS.md) for
evidence, limitations and the next release review procedure.

The extension adds Ubuntu FFmpeg, `vainfo`, Intel's full-feature iHD media driver
and explicit video helpers. The image also opts the X11 server into A380 browser
graphics. Setting `OPENBOT_SERVER_GPU=0` restores upstream server graphics policy.
Video helpers select iHD only for their own processes. Neither the virtual display
servers nor remote-desktop encoding or inference are accelerated by this patch.

## Video commands

On Unraid, run as OpenBot's configured UID/GID 1000:1000 with the render device's numeric
supplementary group. The tested deployment maps only `/dev/dri/renderD128` for
PCI `0000:2b:00.0` (Intel A380 `8086:56a5`) with group `18`; recheck these values
before deploying to a different host or after hardware changes.

```sh
docker exec openbot openbot-gpu-test /dev/dri/renderD128
docker exec openbot openbot-video-encode /data/input.mp4 /data/output.mp4
docker exec openbot openbot-video-encode /data/input.mp4 /data/cropped.mp4 'crop=1280:720:0:0'
```

CPU crop/subtitle filters run before `format=nv12,hwupload`; H.264 encoding uses
`h264_vaapi` in CQP mode. Existing outputs are not overwritten automatically.
`LIBVA_DRIVER_NAME=iHD` is scoped to the video commands. No CPU encoder fallback
is used by the hardware helper. `OPENBOT_VAAPI_DEVICE` selects a verified mapped
render node for the encode helper.

## Updates

Use [the review procedure](validation/RESULTS.md) on each new upstream release.
Keep the isolated workflow commit separate from changes intended for the release
branch. The release workflow can publish immutable candidates. Only a separately
approved digest promotion can move the rolling tag. Unraid pulls images and
never builds them. See [deployment and rollback](DEPLOYMENT.md).

## Source boundary

The image context includes only `Dockerfile`, `.dockerignore`, the two video
helpers, `patch-graphics.py`, `gpu_recovery.py` and `graphics-runtime.mjs`.
The additional `.dockerignore` allowlist provides a second boundary. Git has an
explicit source allowlist. No appdata, inspect snapshots, credentials, keyrings,
browser profiles, backups, or deployment logs belong in this repository.

See the [official OpenBot source](https://github.com/nightly-labs/openbot/tree/1965d95f88ef7f734eebad4b3f8a8f84713027f1),
[Intel media driver](https://github.com/intel/media-driver) and
[GHCR authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry).

## Browser graphics candidate

The Linux image has an explicit `OPENBOT_SERVER_GPU=1` opt-in. The extension adjusts only the
server decision and mode setup in the released GPU policy. `OPENBOT_DISABLE_GPU=1`,
a matching restart loop, an active GPU crash or a crashed/retried unfinished start
selects software rendering. A clean interrupted start gets one retry. The patch fails the build when the
upstream policy or expected configuration changes. It retains the original Electron binary, fuses,
entrypoint and sandbox. No host driver, primary DRM device or Docker socket is needed.

ANGLE uses Vulkan through the container's Intel Mesa driver. The X11 displays stay in place.
The explicit A380 opt-in selects Chromium's native Vulkan compositor with pixel-copy presentation.
This forces its Vulkan compatibility decision only for the expected Intel device; driver
workarounds and the sandbox stay in place. Hardware operation must be checked on the target GPU;
software CI cannot certify it. Another or missing render device selects software rendering.

Each opted-in startup writes a private GPU feature report in a newly created
`/tmp/openbot-graphics-*/report.json`. With hardware selected, the default `OPENBOT_GPU_SELF_TEST=1` runs a transient browser
fixture in an in-memory partition. It checks Intel rendering, GPU compositing, WebGL, text input,
navigation, a green WebGL screenshot and CDP JPEG capture. It opens no remote debug port and reads
no existing browser profile. Set it to `0` to skip the fixture. These reports and images must stay private.
