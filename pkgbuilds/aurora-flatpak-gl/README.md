# aurora-flatpak-gl

Builds and installs the `aarch64` Flatpak GL extension
`org.freedesktop.Platform.GL.aurora//26.08` from the exact `omacom/mesa` commit
shipped by `pkgbuilds/mesa-aurora` (enforced by
`tests/aurora-edge/metadata.py`), giving Flatpak apps on the `26.08` runtime
hardware OpenGL/EGL and Vulkan (Borealis/Honeykrisp) acceleration on Apple
Silicon running `linux-aurora` 7.3. Only apps on the `26.08` runtime (or
runtimes based on it, such as GNOME 51) are GPU-accelerated. Apps on `25.08`
stay on `GL.default`, which rendered with llvmpipe for both OpenGL and Vulkan
when tested on an M1 Pro and an M3.

## How activation works

- `aurora-flatpak-gl.install` runs `/usr/lib/aurora-flatpak-gl/aurora-flatpak-gl enable`
  on install and `enable --if-enabled` on upgrade. It registers a local
  read-only OSTree remote (`aurora-gl` at
  `file:///usr/share/aurora-flatpak-gl/repo`), installs and pins every active
  `aarch64` branch in that repository into the system Flatpak installation so
  `flatpak uninstall --unused` keeps it, and writes two system-wide driver
  environment overrides (`__EGL_VENDOR_LIBRARY_FILENAMES` and
  `LIBGL_DRIVERS_PATH`) while preserving any administrator-customized or
  symlinked override file, then restarts unmasked active users'
  `aurora-flatpak-gl-user.service` units so mirrored per-user overrides update
  immediately in existing sessions. On a first install, users must log out and
  back in (or reboot) before desktop-launched apps inherit
  `FLATPAK_GL_DRIVERS=aurora:default:host` and mount `GL.aurora`; upgrades and
  re-enables in a session that already has `FLATPAK_GL_DRIVERS` take effect
  without logging out.
- `VK_DRIVER_FILES` is intentionally not set globally so runtime branches
  without `GL.aurora` (such as `25.08`, which renders in software) keep their
  own Vulkan ICDs. On `26.08`,
  `GL.aurora`'s priority-10 `aurora_icd.aarch64.json` and non-ICD
  `asahi_icd.aarch64.json` shadow mask win the merged directory directly.
- `LD_LIBRARY_PATH` is intentionally not set globally so apps' own
  `finish-args` `LD_LIBRARY_PATH` entries are preserved (`GL.aurora`'s
  `priority=10` places its Mesa libraries ahead of `GL.default` in
  `ld.so.cache` via `add-ld-path`; a Mesa-only symlink directory at
  `/usr/lib/aarch64-linux-gnu/GL/aurora/lib/mesa` remains available for per-app
  overrides if an app bundles its own Mesa in `/app/lib`).
- `/usr/lib/environment.d/60-aurora-flatpak-gl.conf` and
  `/etc/profile.d/aurora-flatpak-gl.sh` default `FLATPAK_GL_DRIVERS` to
  `aurora:default:host` so Flatpak mounts `GL.aurora` (priority 10) ahead of
  Flathub's `GL.default`.
- `aurora-flatpak-gl-user.service` is vendor-enabled via
  `/usr/lib/systemd/user/default.target.wants/` and runs `user-gl.py` in user
  sessions to mirror those two driver defaults into per-user Flatpak overrides
  (leaving explicit user choices untouched) and remove them cleanly on stop.

## Administration, retirement, and manual cleanup

- **System-wide opt-out:** run `sudo /usr/lib/aurora-flatpak-gl/aurora-flatpak-gl disable`.
  This stops active users' `aurora-flatpak-gl-user.service` units, removes the
  managed overrides, uninstalls `GL.aurora` and the `aurora-gl` remote, and
  writes `/var/lib/aurora-flatpak-gl/disabled` so subsequent package upgrades
  stay disabled until `aurora-flatpak-gl enable` is run explicitly.
- **Per-user opt-out:** because `aurora-flatpak-gl-user.service` is
  vendor-enabled, disabling it for a single user account requires masking it:
  `systemctl --user mask --now aurora-flatpak-gl-user.service`.
- **Per-app exceptions:** set per-app overrides for `LIBGL_DRIVERS_PATH` or
  `__EGL_VENDOR_LIBRARY_FILENAMES` as the desktop user with `--user` (for
  example `flatpak override --user --env=LIBGL_DRIVERS_PATH=... <app-id>`).
  Flatpak merges overrides in the order system global, system per-app, user
  global, then user per-app, so the mirrored user `global` defaults take
  precedence over a `--system` per-app override for the same key.
- **Branch retirement:** when a future package drops an older runtime branch
  (for example moving from `26.08` to `27.08`), `enable` unpins the retired
  installed branch without uninstalling it so apps still using the old runtime
  keep working until `flatpak uninstall --unused` reclaims it.
- **Manual cleanup after an unclean logout and package removal:** if a user
  session ended uncleanly and `aurora-flatpak-gl` was removed before that user
  logged back in, remove Aurora's mirrored override lines (avoiding
  `flatpak override --unset-env`, which writes `[Context] unset-environment=`
  and would opt out of future reinstalls) with the commands below. Skip the
  `sed` command if the overrides file is a symlink: Aurora leaves symlinked
  override files alone, and `sed -i` would replace the link with a regular file.
  ```bash
  sed -i -E '\#^(LIBGL_DRIVERS_PATH|__EGL_VENDOR_LIBRARY_FILENAMES)=/usr/lib/aarch64-linux-gnu/GL/#d' \
    "${FLATPAK_USER_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/flatpak}/overrides/global"
  rm -f "${FLATPAK_USER_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/flatpak}/.aurora-gl-defaults"
  ```

## Build-environment note

`build()` runs `flatpak-builder`, which invokes `bwrap` (bubblewrap) to create
nested user, mount, and PID namespaces. `bin/build --package aurora-flatpak-gl`
handles this through the `master`-owned `package_needs_userns` allowlist in
`helpers/package-metadata.sh`, scoping the relaxed confinement to this
package's build container only:

- On AppArmor hosts (including Ubuntu 24.04 CI runners), `bin/build` loads the
  `omarchy-builder-userns` profile from `helpers/apparmor-userns`.
- Rootless Podman and user-namespace-remapped or rootless Docker work directly.
- Rootful Docker without AppArmor or user-namespace remapping is refused by
  default unless `OMARCHY_ALLOW_UNCONFINED_USERNS=1` is set for a trusted local
  build.

See [Scoped user namespaces](../../docs/builds.md#scoped-user-namespaces-flatpak-builder--bwrap)
for full details.
