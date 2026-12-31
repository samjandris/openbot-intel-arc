# Deployment and exact rollback procedure

These scripts target the inspected Unraid installation. Run as root on Unraid
from a clean checkout of this repository. Never run a second OpenBot instance
against the same `/data` directory. Build only through GitHub Actions.

## Initial replacement

1. Confirm the workflow built the intended upstream version, and copy the published digest
   from its summary. Confirm public, anonymous pulling works before stopping
   production. Verify the A380 PCI node and device group still match the script.
2. Obtain action-time approval for mapping only `/dev/dri/renderD128` and adding
   numeric group `18`. Preserve seccomp, no-new-privileges, nonroot user, 1 GiB
   shared memory, all original ports/mounts/environment, and the stop timeout.
3. Run, replacing the timestamp and digest with the concrete reviewed values:

```sh
cd /mnt/user/appdata/openbot-intel-arc-source
bash scripts/deploy.sh --device-access-approved \
  /mnt/user/appdata/openbot/.a380-private/YYYYMMDDTHHMMSSZ \
  ghcr.io/samjandris/openbot-intel-arc:unraid \
  sha256:PUBLISHED_DIGEST
```

Before stopping, the script pulls and verifies the approved image. It privately
captures the complete Docker inspect, image configuration, original managed
template, seccomp, Unraid autostart and updater settings. It stops only OpenBot,
requires a non-OOM/non-forced-kill exit, archives **all** `/data` including hidden
keyring/config material with ownership, ACLs, xattrs and sparse files, compares
the archive against the stopped source, tests gzip, and records SHA-256.
Private directories are root-owned mode 0700; records are mode 0600.

The original stopped container is renamed and retained with restart disabled.
The replacement inherits the original configuration through the host Docker API;
only image and the approved device/group change. The socket is never mounted
inside OpenBot. The managed template retains the new repository/device/group so
future Unraid edits and updates preserve them. The script checks configuration
preservation, real nonroot iHD/H.264 encode and decode, and OpenBot status. On
failure after replacement it attempts to restore the retained original container.

Verify the existing account/server and configuration in the OpenBot client. Raw
status and application logs remain private. Only synthetic test logs may be
copied into a sanitized report after review.

## Roll back the initial image/configuration, retaining current data

Use the **same concrete private directory printed by deployment**:

```sh
cd /mnt/user/appdata/openbot-intel-arc-source
bash scripts/rollback.sh /mnt/user/appdata/openbot/.a380-private/YYYYMMDDTHHMMSSZ
```

This stops/removes only the replacement container (without `-v`), copies the
original template back, renames the retained original container to `openbot`,
restores its restart policy and starts it. The complete current data directory
stays in place. Never start the retained original while the replacement runs.

## Restore the pre-deployment data as well, if necessary

This deliberately moves the current data aside instead of deleting it. Run only
with OpenBot stopped; make sure the backup path is the correct verified one.

```sh
docker stop --time 60 openbot
cd /mnt/user/appdata/openbot/.a380-private/YYYYMMDDTHHMMSSZ
sha256sum -c data.tar.gz.sha256
gzip -t data.tar.gz
mv /mnt/user/appdata/openbot/data /mnt/user/appdata/openbot/data-before-restore-YYYYMMDDTHHMMSSZ
mkdir -m 0700 /mnt/user/appdata/openbot/data
tar --xattrs --acls --numeric-owner --same-owner -xzpf data.tar.gz -C /mnt/user/appdata/openbot/data
docker start openbot
```

Archive extraction restores ownership and permissions, including the data root.
Do not recursively chown shared appdata or change host device permissions.

## Normal Unraid updates

Use the installed CA Auto Update Applications plugin and its existing schedule.
Confirm `openbot` is included in its current global/per-container policy. No
replacement scheduler, Docker socket mount, or extra OpenBot instance is needed.
The rolling `unraid` tag is updated separately, after CI and target A380 hardware checks succeed.
An immutable tag/digest can be put in the managed template to pin or roll back a
later version. A later upstream database migration may require a matching data
backup; preserve complete `/data` before such a restore.
# Browser graphics updates

Use the Unraid Docker tab for image pulls and replacement. Keep the production template's name,
mounts, ports, security options, nonroot user and numeric device group. Keep only the render node
identified on the target machine. Do not add a primary DRM device, privileged mode or a Docker socket.

1. Build an immutable candidate with
   GitHub Actions. This leaves the existing `:unraid` tag available for scheduled updates.
2. Trial the update on the existing `openbot` container only, after the backup below. Do not create
   a separate test installation. Keep the current image available until all target-machine checks pass.
3. Define the acceptance checks before replacement: the actual Intel renderer, hardware compositing,
   working browser input/navigation, correct screenshots and JPEG capture, and effective security settings.
4. Privately save the complete current container/image inspect, template, seccomp, autostart and
   updater configuration. Give the current working image a local rollback tag and record its digest.
   Unraid may remove all tags on the old image during force-update. Keep its immutable registry
   digest available, then check and restore the local rollback tag after the update if needed.
5. Run `scripts/backup.sh NEW_PRIVATE_BACKUP_DIRECTORY` on the server. It stops only `openbot`,
   archives all of `/data`, compares the archive with the stopped source, tests gzip and verifies
   SHA256. The destination must be outside `/data`. Success deliberately leaves OpenBot stopped
   for immediate replacement. Failure attempts to restart the working container.
6. Pin the existing `openbot` template to the exact immutable CI-tested candidate tag/digest, keeping
   the rolling `:unraid` tag unchanged. Do not rebuild between review and hardware testing. In the
   Docker tab, update only `openbot`, then start it if Unraid retained its stopped state. Verify the
   running image digest and that the managed template still has all required options.
7. Keep the new private graphics report and logs. Check existing account/configuration/history,
   GPU process security, exactly one running production-data user, and `openbot-gpu-test` hardware
   encode/ffprobe/decode output. Software CI does not replace this hardware test.
8. After successful A380 checks and verified rollback readiness, promote the verified digest with the
   **Promote a reviewed image digest** workflow, then return the template to `:unraid` if desired.
   Future scheduled builds publish candidates only. If the trial fails, leave `:unraid` unchanged,
   restore the saved repository/template through the Docker tab, and use the pinned local image if registry access fails.
   Restore the data archive only if required; first preserve the current data directory separately.

Reports, profiles, inspect output, keyrings and data backups must never enter Git or CI artifacts.
If the Docker tab cannot restore the image, the host-side emergency command is
`bash scripts/rollback-graphics.sh VERIFIED_BACKUP_DIRECTORY PINNED_LOCAL_IMAGE_TAG`.
It checks the pinned image against the saved image ID, restores the complete saved configuration,
pins the managed template to that local image and retains the current data. It does not change
global autostart or updater settings. Restore the public rolling tag separately before resuming it.

## Acceptance gates for the 0.98.1 review

The read-only compatibility job produces no deployable image. Keep the existing
version in service until a release build is separately authorized and a specific
immutable digest has passed the software checks. A new build can change OS packages.
Record the exact digest being tested and never promote a rebuild in its place.

Before an approved trial on Unraid, check the working digest, local rollback
image ID and ability to retrieve that digest. Verify the stopped backup and a
restore to a private scratch directory, including ownership, keyrings and hidden
files. Preserve the template, seccomp profile and updater state. Prevent an
automatic replacement during the trial. Never share the production data directory
between instances or use a billable model call as a health check.

Require all of the following on the target host.

* Only the verified A380 render node (`8086:56a5`, `renderD128`), read/write,
  with its actual numeric group. Recheck the PCI path. Keep UID/GID 1000:1000,
  seccomp, user namespaces, no-new-privileges, 1 GiB shared memory and the
  upstream entrypoint. Reject sandbox bypasses, remote debugging, extra devices,
  privileged mode and host socket mounts. Check the effective GPU and renderer
  process restrictions as well as the browser preferences.
* Confirm iHD initialization and H.264 encode support. Require 60 decoded
  1280×720 frames from the two-second VA-API encode, with no CPU substitution.
* Require a fresh private browser report with status `pass`, Intel A380/DG2,
  hardware GPU compositing and WebGL, a green capture, live JPEG frames, input
  and navigation. Check sandbox, context isolation and web security enabled,
  Node integration disabled. Reject software renderers, skipped reports,
  restart loops or new crash markers. Check a clean restart past the 30-second
  grace period and normal account, history and local server operation.
* On failure stop the trial, leave the rolling tag alone and restore the verified
  old image and template. If data migrated, keep the newer data separately and
  restore the matching verified backup **before** starting the older binary.
  The emergency image-only script starts the old image immediately and is
  unsuitable in that case. Recheck service, data, device and sandbox before
  resuming normal updates.
