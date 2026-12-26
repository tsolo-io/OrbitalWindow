<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# Operations

## Users

**Users** page, **Actions** menu per user:

| Action | Effect |
|---|---|
| Reset password | New password (generated and shown once, or entered). Also changes the Windows file sharing password and signs the user out. A running desktop keeps running. |
| CPU, RAM and disk quota | Limits apply at the next desktop start. Empty = unlimited. The disk quota is soft: a warning at 90%, nothing is blocked. |
| Software access | Grant or revoke restricted add-ons (MATLAB). Revoking switches it off and stops a desktop that uses it. |
| Make / remove administrator | Admins manage everything but never get into other users' desktops or files. Admins always have GPU access. |
| Give / remove GPU access | Without GPU access the user's desktop gets no GPU devices from its next start (it renders in software), and the user cannot be an AI manager: removing GPU access also removes that role. New users have GPU access; untick **GPU access** in **Add user** to make one without. The **Role** column shows *user, no GPU*. |
| Stop desktop | Stops and removes the container; files are kept. The user sees "stopped by an administrator". |
| Disable / enable | Disable: signed out, no login, desktop, VS Code and file manager stopped, Windows sharing blocked. Enable restores access (the user starts the desktop again). |
| Delete | Removes the desktop, VS Code, file manager, software image, Windows share and settings. The home folder is kept unless you tick the box. User numbers are never reused. |

You cannot disable or delete yourself or the last administrator.

## Groups

**Groups** creates a shared folder (`/groups/<name>` in desktops, `\\host\<name>` in Windows) for
its members. Windows sharing and file managers update at once; members with a running desktop see the
folder after they restart it. Deleting a group keeps its folder unless you tick the box. Group names
and user names must differ.

## Desktops and add-ons

- **Desktops**: add a LinuxServer webtop tag to build a new desktop; **Rebuild** picks up base image
  updates (do this regularly for security updates). Users' own images are rebuilt automatically
  afterwards. A desktop can only be removed when nobody uses it. Below the box, **Available
  images** lists the webtop tags (read from LinuxServer once a day; a built-in list when the server
  has no internet) and some base images for terminal only, with the logo of each system. Click one
  to put it in the box, then press **Add**. Images already on the server are marked *added*.
- **Other systems**: desktops and terminal-only images can be built on Ubuntu, Debian, Fedora,
  Alpine or Arch (webtop tags such as `fedora-xfce`, base images such as
  `baseimage-fedora:42`). Users' packages then come from that system. Add-ons that don't support it
  (VS Code, RStudio and MATLAB are Ubuntu/Debian only; conda not on Alpine) are greyed out for
  its users. The **Packages** column shows each image's package manager.
- **Terminal only**: choose *Terminal only* and give a LinuxServer base image with a tag (for
  example `baseimage-ubuntu:noble` or `baseimage-alpine:3.22`, or a full reference such as
  `lscr.io/linuxserver/baseimage-ubuntu:noble`)
  for users who work in the terminal and want a little more performance. It has the same GPU, CPU,
  memory and folders as a desktop, but no desktop: users reach it with **Open terminal** and SSH.
  Choosing one switches SSH on for the user (unless SSH is restricted and not granted). Add-ons
  marked as needing a desktop (VS Code, RStudio, MATLAB) are not offered with it.
- **Add-ons** are folders in `addons/` (format in `addons/README.md`). After editing one, press
  **Reload add-ons**; images that include it are rebuilt. Invalid add-ons are listed with their error.

## Your own logo and name

**Admin → Settings → Appearance** changes what users see at the top of each page and on the login page:

| Item | Rules |
|---|---|
| Text in the menu bar | 1 to 40 characters. The browser tab shows it too. A short text is better on a phone. |
| Logo | PNG or SVG, not larger than 1 MB. |
| Logo for the dark mode | Optional, with the same rules. Without it, the dark mode shows the same logo. |
| Favicon (the picture in the browser tab) | PNG, SVG or ICO, not larger than 256 KB. Use a square picture. |

Each change is saved immediately; users see it when they load the next page. **Use the default** brings
the Tsolo logo or the name OrbitalWindow back. The bottom of each page always shows OrbitalWindow and
its version. The files are in `state/branding`, and a system backup contains them.

## Monitoring

- **System**: each desktop's state and CPU/RAM use, GPUs, disk use per user/group/scratch and the
  free space on the server (warning at 85%), and the audit log of every action.
- **System → cAdvisor**: detailed container metrics (containers are listed by ID).
- **System → Logs** (Dozzle): live logs of every container. Useful first stops:
  `orbitalwindow`, `ow-traefik`, `ow-samba`, `ow-sshpiper`, `ow-<user>`.

Background jobs: every 30 s OrbitalWindow repairs drift (file managers running, Traefik and the SSH
gateway connected, leftovers of deleted users removed); disk use is measured hourly; scratch files
older than the retention are removed nightly after 02:00 (service time).

### Traefik access log

For connection problems (pages or desktops that don't load, WebSocket errors), set
`OW_TRAEFIK_ACCESS_LOG=true` in `.env` and run `make start`. Traefik then writes one JSON line
per request (time, client address, path, status, duration; no headers or cookies) to its log:

```bash
docker logs -f ow-traefik | grep '"RequestPath":"/desktop/'
```

`DownstreamStatus` 0 on `…/api/websockets` is a working stream connection; 400 or 502 there means
the desktop's stream server refused it or was not ready. Switch it off again when done: on a busy day
it grows quickly (Docker rotates it at 3 × 10 MB).

## Updating OrbitalWindow

Run the install script again. It keeps `.env`, `acme.env` and the data folder, replaces the deploy
files (compose files, `Makefile`, scripts) with those of the new release, sets `OW_VERSION` and pulls
the new images:

```bash
curl -fsSLO https://github.com/tsolo-io/OrbitalWindow/releases/latest/download/install.sh
sudo bash install.sh                     # or: sudo bash install.sh --version v1.2.0
```

To pull newer images of the same version only (for example with `OW_VERSION=main`), run
`make update` in the deploy folder.
On a development checkout, `git pull && make update` rebuilds the images from source instead. Database changes are applied automatically
at start. Running desktops keep running; the web pages are unavailable for under a minute while the
service restarts. `make start` applies changes to `.env`. (`make restart` stops the
whole stack first, which interrupts every service; it is rarely needed.) `make stop` also stops
the containers that OrbitalWindow made itself: the desktops, the AI session, the LLM gateway and
the chat. Their data stays.

When a release changes the desktop base image (`deploy/image/`), for example to add tmux for the
browser terminal, rebuild the desktops (**Desktops → Rebuild**). Users get the new image at their
next start.

## Updating Docker

A restart of containerd or Docker disturbs every desktop and the AI model. In the worst case
containerd forgets the running containers: they keep running, but nobody can reach them. So the
install script stops Ubuntu's automatic updates from restarting them. It writes two files:

- `/etc/needrestart/conf.d/orbitalwindow.conf`: after a library update (such as libc),
  `needrestart` does not restart `docker` and `containerd` by itself.
- `/etc/apt/apt.conf.d/52orbitalwindow`: `unattended-upgrades` does not upgrade the packages
  `containerd`, `docker.io`, `docker-ce` and `runc`, because their upgrade restarts the service.

**You must therefore install the security updates of these packages yourself**, for example once a
month, at a time when nobody works. This stops all desktops and the AI model:

```bash
cd /opt/orbitalwindow && make stop
sudo apt update && sudo apt full-upgrade     # also upgrades Docker, containerd and runc
sudo reboot                                  # everything then uses the new libraries
cd /opt/orbitalwindow && make start
```

Users start their desktops again; the AI model must be started again on the **AI** page.

### Moving Docker's data

Stop Docker **and** containerd before you move `/var`, `/var/lib/docker` or `/var/lib/containerd` to
another disk, and restart the server after the move:

```bash
cd /opt/orbitalwindow && make stop
sudo systemctl stop docker.socket docker containerd
```

If containerd keeps running, it writes to the old files. At its next restart it reads the copy, which
is out of date, and most containers cannot start any more.

## Backup and restore

### System backups (Backups page)

OrbitalWindow makes a **system backup** every day: open **Backups** in the admin menu.

- **What is in it:** the databases (users, groups, settings, the audit log, the chats and chat
  keys), the server's certificate authority (so the users' PCs keep trusting the server), the Samba
  passwords, the SSH keys and the file manager settings. Users' home folders and group folders are
  **not** in it (see *User data* below).
- **When:** every day at 03:00 server time, by default. Set the time and how many backups to keep
  (default 5; after each backup the oldest ones are deleted). **Back up now** makes one at once.
- **Where:** `$OW_ROOT/backups/ow-backup-<date>-<time>.tar` on the server. **Copy them to another
  place yourself**: use **Download** on the Backups page, `make backup` (below), or copy them as
  root (the folder belongs to the service). A backup holds the certificate authority's key and the
  Samba password hashes, so keep the copies safe.
- **Switched off or failed:** you can switch the daily backup off, but then (and after a failed
  backup) every admin page shows a warning.

Restore a system backup on this server, or on a new server where OrbitalWindow was installed and
started once (`make start`):

```bash
make restore FILE=/srv/orbitalwindow/backups/ow-backup-20261105-030000.tar
```

It checks the backup's checksums, stops OrbitalWindow, the chat, Samba and the SSH gateway for a
moment, replaces the databases, the certificate authority and the keys, and starts the stack again.
Running desktops keep running. Then rebuild the desktops (**Desktops → Rebuild**); users' software
images are rebuilt automatically.

### User data

`make backup` copies the users' homes, the group folders and the system backups to another disk or
share, into a dated folder, and removes copies older than N days. Shared software is not included
(reinstall it with `make install-conda` / `install-matlab`). Nothing is stopped.

```bash
make backup DEST=/backup/orbitalwindow KEEP=14
```

Daily at 04:00 (after the system backup), as an admin in the `docker` group (`crontab -e`):

```
0 4 * * * make -C /opt/orbitalwindow backup DEST=/backup/orbitalwindow KEEP=14 >> /var/log/ow-backup.log 2>&1
```

Each copy has a `SHA256SUMS` file (`sha256sum -c SHA256SUMS`). To restore the user data:

```bash
B=/backup/orbitalwindow/ow-backup-<date>
sudo tar -C /srv/orbitalwindow -xzf $B/users.tar.gz
sudo tar -C /srv/orbitalwindow -xzf $B/groups.tar.gz
```

## Locked out

If nobody can log in as an administrator (a forgotten password, or the only admin was disabled or
deleted), run this on the server, in the folder with `.env`:

```bash
make reset-admin-password                # the user "admin"
make reset-admin-password NAME=jsmith    # another user
```

It stops OrbitalWindow for a few seconds (desktops and the AI session keep running), and then:

1. gives the user a new password and prints it once;
2. enables the account if it was disabled, and makes it an administrator;
3. creates the user again (as an administrator) if it was deleted;
4. sets the same password for Windows file sharing;
5. records the reset in the audit log (*system*, `user.recover`);
6. starts OrbitalWindow again, also when something failed.

Log in with the new password and change it (**Change my password** on the dashboard).

If the Samba step fails, the command prints a warning, but the new password works for
OrbitalWindow. Set the password again on **Users** to fix Windows file sharing.

After 5 failed logins within 5 minutes OrbitalWindow blocks logins from that address, and for
that user name, for the rest of the 5 minutes. The block is kept in memory: the reset (or
`make restart`) clears it.

## Troubleshooting

| Symptom | Check |
|---|---|
| Web page shows 404/500 for a minute | The service is starting (`make status`, `make logs`). |
| "Docker lost contact with the running containers" (Server status page, and above every page for administrators) | containerd restarted and does not know the containers any more: `docker exec` fails with `NotFound … in namespace "moby"`, and all containers become *unhealthy*. Restart Docker at a good time (this stops the desktops and the AI model): `sudo systemctl restart containerd docker`, then `make start`. If containers still cannot start, `docker logs`, `docker ps -a` and `journalctl -u containerd` show why; see also [Updating Docker](#updating-docker). |
| A desktop stays "Starting…" | `ow-<user>` in Logs; a desktop is *Running* once its stream server (Selkies) answers, up to a minute after the container starts. |
| Desktop tab: "websocket disconnected", console "WebSocket connection … failed" (code 1006) | The browser refuses the certificate on the stream connection. After a change of `OW_HOSTNAME` (new certificate), close all OrbitalWindow tabs and accept the certificate again; or trust it on the PC (see Installing → TLS). |
| Desktop tab: "websocket disconnected" (other cases) | Each desktop start has its own address (`/desktop/<user>/<start id>/`); an open tab moves to the new one by itself once the desktop runs. Otherwise press **Open desktop** again. If it persists, turn on the Traefik access log. |
| "Your software is being installed" | A build is running; see the user's build log or the Desktops page. |
| Windows says the password is wrong | Reset the password; Windows may cache the old one (*Credential Manager*). |
| SSH: "Connection closed" | The user's desktop is not running, or the SSH add-on is off. After 5 failed logins the gateway blocks that address for 60 minutes. |
| GPU numbers missing | No GPU, or **Settings → GPU** is not the host's vendor. NVIDIA and Intel: the vendor's compose file is not active: `compose.nvidia.yaml` (NVML) or `compose.intel.yaml` (`ow-gpu-stats`; see its log). AMD: `cat /sys/class/drm/card*/device/gpu_busy_percent` on the host must give numbers (amdgpu driver). |
