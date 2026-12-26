# NVIDIA AI Workbench on Arch Linux ARM

This package repackages NVIDIA's pinned arm64 Debian release of AI Workbench
for the DGX Spark and adds small adapters so it runs on Arch Linux ARM. It is a
temporary compatibility layer until NVIDIA supports the platform directly.
It is an optional install that nothing in Omarchy installs or sets up, and its
setup runs only on NVIDIA GB10 systems.

## Why the adapters exist

The vendor app and backend only accept Ubuntu. On other systems the backend
skips GPU and NVIDIA Container Toolkit detection and tries to start Docker
Desktop, and the desktop app refuses to start. The adapters work around this
without changing the host:

- The backend runs as the user service `nvwb-spark.service`. It and the desktop app use bubblewrap to see Ubuntu metadata at `/etc/os-release` and the user's Docker configuration at `/etc/docker/daemon.json`. Host files are untouched.
- A private `PATH` supplies a `dpkg-query` that answers only the toolkit query
  from `pacman -Q`, and an `nvidia-smi` wrapper that strips driver 610's
  deprecation notes from two version fields. There is no apt.
- The CLI adapter starts and stops the service for the `local` context and
  passes everything else to NVIDIA's CLI.
- The app's self-updater and helper repair pass are disabled. Update Workbench
  with pacman.

## Setup

New setups need an initialized Omarchy rootless Docker account, an active `systemctl --user` Docker service, and a GB10 driver with NVML and GPU devices accessible to that user. If Docker setup is pending, complete `omarchy-migrate` first. Workbench pins `unix:///run/user/<uid>/docker.sock`, not your current Docker context. It won't fall back to the system engine.

On first launch, stop your containers and confirm setup. If the NVIDIA runtime is missing, setup uses `nvidia-ctk` to register it in `~/.config/docker/daemon.json` and restarts **only your user Docker service**. It refuses to restart with running or paused containers. NVIDIA Container Toolkit 1.20.3 or newer with [automatic JIT-CDI on NVML](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html#jit-cdi-mode) is required. Setup checks user CDI discovery; it does not enable a privileged refresh service or change system-wide cgroup settings.

Setup backs up changed files under `~/.nvwb/spark-backups/` and enables the user service after checking the backend and its Docker and GPU reports. Retry with `nvwb-spark-setup` (`--configure-runtime` permits registration and restart). Inspect `journalctl --user -u nvwb-spark.service` on failure.

## Existing installations and removal

Previously configured accounts keep their existing system instance and socket until migration. This package grants no Docker group membership or sudoers access. Before switching, stop the old instance with `sudo systemctl disable --now nvwb-spark@<username>.service`. Relaunch Workbench after Docker migration to set up the user service. Workbench does not transfer projects, images or volumes between engines.

To remove the user service, run `systemctl --user disable --now nvwb-spark.service` before uninstalling. Remove `~/.nvwb/bin/{nvwb-cli,wb-svc,credential-manager}` if still linked to this package. Keep `~/.nvwb` for your projects and backups. Docker runtime registrations remain available to other GPU containers.

On legacy installations, also disable the old instance as above, remove `/etc/sudoers.d/nvwb-spark-<username>` and revoke any old Workbench Docker membership with `sudo gpasswd -d <username> docker`, then log out and back in.

## Limitations

- The [Workbench runtime guide](https://docs.nvidia.com/ai-workbench/reference/workbench-application/runtimes) explicitly documents rootless Podman, not rootless Docker. GB10 hardware validation is still required: verify the pinned backend honors `DOCKER_HOST` and build and run a GPU project. Host discovery alone does not prove GPU access inside containers.

- One user per machine: the backend uses fixed loopback port 10001, and the
  home directory must be `/home/<username>`.
- Remote locations and third-party authentication have not been validated.
- The desktop app's integrated installer still assumes Ubuntu and is not used.
