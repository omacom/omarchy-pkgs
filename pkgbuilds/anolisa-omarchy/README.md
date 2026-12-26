# ANOLISA for Omarchy

This package provides the ANOLISA top-bar panel, cosh AI terminal, and the AW integration with sec-core and Tokenless. It uses the official ANOLISA Omarchy release for Linux x86_64. Qoder CLI is downloaded from its official service during account setup.

## Enable

After installing the package, run this from your Omarchy desktop terminal as your normal user:

```bash
anolisa-omarchy enable
```

The command asks for sudo to start the system safety service. It adds a small entry in your desktop configuration that loads the package-owned plugin. It does not replace another plugin with the same ID or migrate an existing standalone installation.

Open ANOLISA in the top bar. Configure the cosh model and Qoder account in first-run setup or Settings. Both can be skipped and configured later. English is the default; Settings also offers Simplified Chinese.

```bash
anolisa-omarchy help
anolisa-omarchy status
anolisa-omarchy doctor
```

The safety service is shared by desktop users. Account configuration and Tokenless records stay private to each user. Disabling one user's panel does not stop the shared service.

## Upgrade

Use the normal pacman update process. The package keeps user configuration and statistics, and restarts the safety service if it was running. Sign out and back in, or reboot, to load the updated panel.

## Remove

Each desktop user who enabled the panel should disable it before removing the package:

```bash
anolisa-omarchy disable
sudo pacman -R anolisa-omarchy
```

Package removal stops the safety service. User account configuration and statistics are retained. If the package was removed before the panel was disabled, remove the remaining entry with:

```bash
omarchy plugin remove community.anolisa --yes
```

Omarchy removes the user plugin entry and keeps a backup. The package manager owns the application files under /usr.
