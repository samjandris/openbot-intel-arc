#!/usr/bin/env bash
# GitHub runner only. Unraid pulls the published image and never builds it.
set -euo pipefail
[[ ${CI:-} == true ]] || { echo 'Run through the GitHub Actions image workflow.' >&2; exit 1; }
task_version=${1:?upstream version required}
[[ $task_version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
task_repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
task_base_tag=ghcr.io/nightly-labs/openbot:$task_version
docker pull --platform linux/amd64 "$task_base_tag"
task_base=$(docker image inspect "$task_base_tag" --format '{{index .RepoDigests 0}}')
[[ $task_base == ghcr.io/nightly-labs/openbot@sha256:* ]] || exit 1
if [[ $task_version == 0.98.1 ]]; then
  [[ ${task_base#*@} == sha256:8f40663c9d71d9b202ba25c340a740851b8cf250455f934c5c76335d4036c4a6 ]] || {
    echo "Official 0.98.1 image changed. Review the new digest before building." >&2; exit 1
  }
fi
task_context=$(mktemp -d)
trap 'rm -rf -- "$task_context"' EXIT
mkdir "$task_context/scripts"
for task_file in Dockerfile .dockerignore scripts/gpu-test.sh scripts/video-encode.sh scripts/patch-graphics.py scripts/gpu_recovery.py scripts/graphics-runtime.mjs; do
  [[ -f $task_repo/$task_file && ! -L $task_repo/$task_file ]] || exit 1
  cp -- "$task_repo/$task_file" "$task_context/$task_file"
done
docker build --platform linux/amd64 --build-arg "BASE_IMAGE=$task_base" \
  --label "org.opencontainers.image.source=https://github.com/$GITHUB_REPOSITORY" \
  --label "org.opencontainers.image.revision=$GITHUB_SHA" \
  --label "io.openbot.a380.upstream.version=$task_version" \
  --label "io.openbot.a380.upstream.digest=${task_base#*@}" \
  --tag openbot-a380-ci "$task_context"
docker image inspect openbot-a380-ci "$task_base" --format \
  'image={{.Id}} user={{.Config.User}} entrypoint={{json .Config.Entrypoint}} cmd={{json .Config.Cmd}}'
[[ $(docker image inspect -f '{{.Config.User}}' openbot-a380-ci) == openbot ]] || {
  echo 'Derived image must retain the openbot user.' >&2; exit 1;
}
[[ $(docker image inspect -f '{{json .Config.Entrypoint}}' openbot-a380-ci) == \
   "$(docker image inspect -f '{{json .Config.Entrypoint}}' "$task_base")" ]] || {
  echo 'Derived image entrypoint differs from upstream.' >&2; exit 1;
}
[[ $(docker image inspect -f '{{json .Config.Cmd}}' openbot-a380-ci) == \
   "$(docker image inspect -f '{{json .Config.Cmd}}' "$task_base")" ]] || {
  echo 'Derived image command differs from upstream.' >&2; exit 1;
}
docker run --rm --network none --entrypoint /bin/bash openbot-a380-ci -euxc '
  test "$(id -u):$(id -g)" = 1000:1000
  test -s /usr/lib/x86_64-linux-gnu/dri/iHD_drv_video.so
  test -x /usr/local/bin/openbot-gpu-test
  test -x /usr/local/bin/openbot-video-encode
  test -z "${LIBVA_DRIVER_NAME:-}"
  test "$OPENBOT_SERVER_GPU" = 1
  test "$OPENBOT_GPU_SELF_TEST" = 1
  command -v ffprobe vainfo
  test -z "${ELECTRON_DISABLE_SANDBOX:-}"
  test -s /usr/lib/x86_64-linux-gnu/libvulkan_intel.so
  test -s /usr/share/vulkan/icd.d/intel_icd.json || test -s /usr/share/vulkan/icd.d/intel_icd.x86_64.json
  test -s /usr/local/lib/openbot-graphics/runtime.mjs
  ffmpeg -hide_banner -encoders 2>/dev/null | grep -q h264_vaapi
  bash -n /usr/local/bin/openbot-gpu-test
  bash -n /usr/local/bin/openbot-video-encode
  dpkg-query -W ffmpeg vainfo intel-media-va-driver-non-free
  if openbot-gpu-test /dev/dri/renderD128 >/tmp/no-device.log 2>&1; then
    echo "Hardware test must fail when no render device is mapped." >&2; exit 1
  fi
  grep -q "Required render device is missing" /tmp/no-device.log
  if openbot-video-encode /tmp/in.mp4 /tmp/out.mp4 >/tmp/no-encode.log 2>&1; then
    echo "Encoding must fail without a render device." >&2; exit 1
  fi
  grep -q "no CPU encoder fallback" /tmp/no-encode.log
'
docker run --rm --network none --entrypoint cat openbot-a380-ci /usr/local/share/openbot-graphics/policy.json >"$task_context/policy.json"
docker run --rm --network none --entrypoint cat openbot-a380-ci /usr/local/lib/openbot-graphics/runtime.mjs |
  cmp - "$task_repo/scripts/graphics-runtime.mjs"
if [[ $task_version == 0.98.1 ]] || jq -e 'has("patched")' "$task_context/policy.json" >/dev/null; then
  task_asar=/opt/OpenBot/app/resources/app.asar
  docker run --rm --network none --entrypoint cat "$task_base" "$task_asar" >"$task_context/upstream.asar"
  docker run --rm --network none --entrypoint cat openbot-a380-ci "$task_asar" >"$task_context/derived.asar"
  python3 "$task_repo/scripts/test-graphics-patch.py" --release "$task_context/upstream.asar" \
    "$task_context/derived.asar" "$task_context/policy.json"
fi
node "$task_repo/scripts/test-graphics-policy.mjs" "$task_context/policy.json"
printf 'Validated derived image from %s. GPU encoding requires the Unraid hardware test.\n' "$task_base"
